import asyncio
import importlib
import io
import json
import sys
import types
import unittest
from unittest import mock
from urllib.error import HTTPError, URLError


class _Server:
    registered_tools = []
    http_app_options = {}

    def __init__(self, name):
        self.name = name

    def tool(self, *_args):
        def register(function):
            self.registered_tools.append(function.__name__)
            return function

        return register

    def http_app(self, **kwargs):
        self.http_app_options.update(kwargs)
        return object()


class _Mangum:
    def __init__(self, app, **kwargs):
        self.app = app
        self.kwargs = kwargs


class _Response:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return False

    def read(self):
        return self.payload


class GeoLookupTests(unittest.TestCase):
    def setUp(self):
        _Server.registered_tools = []
        _Server.http_app_options = {}
        self.module_patch = mock.patch.dict(
            sys.modules,
            {
                "fastmcp": types.SimpleNamespace(Server=_Server),
                "mangum": types.SimpleNamespace(Mangum=_Mangum),
            },
        )
        self.module_patch.start()
        sys.modules.pop("service.service", None)
        self.service = importlib.import_module("service.service")

    def tearDown(self):
        sys.modules.pop("service.service", None)
        self.module_patch.stop()

    def test_registers_geo_lookup_with_stateless_http_transport(self):
        self.assertIn("geo_lookup", _Server.registered_tools)
        self.assertTrue(_Server.http_app_options["stateless_http"])

    def test_forwards_tool_arguments_to_geo_api(self):
        def fake_urlopen(request, timeout):
            self.assertEqual(request.full_url, "https://api.lukach.io/geo")
            self.assertEqual(
                request.data,
                b'{"ip": "1.1.1.1", "ips": ["8.8.8.8"]}',
            )
            self.assertEqual(request.get_header("Content-type"), "application/json")
            self.assertEqual(timeout, 20)
            return _Response(b'{"results":[{"ip":"1.1.1.1"}],"requested_count":1}')

        with mock.patch.object(self.service, "urlopen", fake_urlopen):
            result = asyncio.run(self.service.geo_lookup("1.1.1.1", ["8.8.8.8"]))

        self.assertEqual(result["requested_count"], 1)
        self.assertEqual(result["results"][0]["ip"], "1.1.1.1")

    def test_returns_structured_error_when_geo_is_unavailable(self):
        with mock.patch.object(self.service, "urlopen", side_effect=URLError("unavailable")):
            result = asyncio.run(self.service.geo_lookup(ips=["1.1.1.1"]))

        self.assertEqual(result["error"], "geo_lookup_unavailable")
        self.assertEqual(result["message"], "unavailable")

    def test_preserves_geo_json_errors(self):
        error = HTTPError(
            "https://api.lukach.io/geo",
            400,
            "Bad Request",
            {},
            io.BytesIO(b'{"error":"At least one IP address is required"}'),
        )

        with mock.patch.object(self.service, "urlopen", side_effect=error):
            result = asyncio.run(self.service.geo_lookup())

        self.assertEqual(result, {"error": "At least one IP address is required"})

    def test_geo_blueprint_advertises_complete_http_and_mcp_requirements(self):
        blueprint = json.loads(asyncio.run(self.service.get_api_instructions("geo")))

        self.assertEqual(blueprint["supported_http_methods"], ["GET", "POST"])
        self.assertEqual(blueprint["mcp"]["protocol_version"], "2025-06-18")
        self.assertEqual(blueprint["mcp"]["tool_name"], "geo_lookup")
        self.assertNotIn("timestamp_utc", blueprint["response_summary"])
        self.assertIn("geolite2-asn.mmdb", blueprint["response_summary"])
        self.assertIn("original input order", blueprint["duplicate_ip_behavior"]["server_behavior"])
        self.assertEqual(
            blueprint["mcp"]["headers"]["Accept"],
            "application/json, text/event-stream",
        )

    def test_lists_new_cidr_and_osint_endpoints(self):
        available = json.loads(asyncio.run(self.service.list_available_endpoints()))
        self.assertEqual(
            available["available_endpoints"],
            ["cidr", "dns", "geo", "ips", "osint"],
        )

        cidr = json.loads(asyncio.run(self.service.get_api_instructions("cidr")))
        self.assertEqual(cidr["endpoint"], "https://api.lukach.io/cidr")
        self.assertEqual(cidr["mcp"]["tool_name"], "cidr_lookup")
        self.assertEqual(cidr["mcp"]["protocol_version"], "2025-03-26")
        self.assertEqual(
            cidr["mcp"]["headers"]["Accept"],
            "application/json, text/event-stream",
        )
        self.assertEqual(len(cidr["payload_schema"]["anyOf"]), 2)
        self.assertEqual(cidr["payload_schema"]["anyOf"][0]["properties"]["ips"]["maxItems"], 300)
        self.assertEqual(cidr["payload_schema"]["anyOf"][1]["type"], "array")
        self.assertEqual(
            cidr["payload_schema"]["anyOf"][0]["properties"]["ip"]["anyOf"],
            [{"format": "ipv4"}, {"format": "ipv6"}],
        )
        self.assertIn("createDate", cidr["response_summary"])
        self.assertIn(
            "original input order",
            cidr["duplicate_ip_behavior"]["server_behavior"],
        )

        attribution = json.loads(asyncio.run(self.service.get_api_instructions("osint")))
        self.assertEqual(attribution["endpoint"], "https://api.lukach.io/osint")
        self.assertIn("attribution object", attribution["response_summary"])
        self.assertIn(
            "attribution",
            attribution["response_schema"]["required"],
        )
        self.assertIn("Duplicate", attribution["response_summary"])
        for section in ("addresses", "domains"):
            source_schema = attribution["response_schema"]["properties"]["attribution"][
                "properties"
            ][section]["properties"]["sources"]["items"]
            self.assertEqual(source_schema["type"], "object")
            self.assertEqual(source_schema["required"], ["source", "status"])
            self.assertEqual(
                source_schema["properties"],
                {"source": {"type": "string"}, "status": {"type": "string"}},
            )

        ips = json.loads(asyncio.run(self.service.get_api_instructions("ips")))
        self.assertEqual(ips["mcp"]["tool_name"], "ips_lookup")
        self.assertEqual(ips["mcp"]["protocol_version"], "2025-03-26")
        self.assertEqual(
            ips["mcp"]["headers"]["Accept"],
            "application/json, text/event-stream",
        )
        self.assertEqual(len(ips["payload_schema"]["anyOf"]), 2)
        self.assertEqual(ips["payload_schema"]["anyOf"][0]["properties"]["ips"]["maxItems"], 300)
        self.assertEqual(ips["payload_schema"]["anyOf"][1]["type"], "array")
        self.assertEqual(
            ips["payload_schema"]["anyOf"][0]["properties"]["ips"]["items"]["anyOf"],
            [{"format": "ipv4"}, {"format": "ipv6"}],
        )
        self.assertIn("database build time", ips["response_summary"])
        self.assertIn("CSV files", ips["response_summary"])

        dns = json.loads(asyncio.run(self.service.get_api_instructions("dns")))
        self.assertEqual(
            dns["endpoint"],
            "https://api.lukach.io/osint/dns/{domain}",
        )

        for endpoint in ("cidr", "osint", "ips", "dns"):
            blueprint = json.loads(
                asyncio.run(self.service.get_api_instructions(endpoint))
            )
            for key in (
                "endpoint",
                "method",
                "supported_http_methods",
                "mcp",
                "direct_lambda",
                "curl_examples",
                "response_summary",
                "agent_instructions",
            ):
                self.assertIn(key, blueprint, endpoint)
            self.assertEqual(
                list(blueprint["endpoints"]["regional"]),
                ["us-east-1", "us-east-2", "us-west-2"],
            )
            self.assertEqual(
                blueprint["endpoints"]["failover"]["primary_region"],
                "us-east-1",
            )
            self.assertEqual(
                blueprint["endpoints"]["failover"]["secondary_region"],
                "us-west-2",
            )
            self.assertIn("standalone", blueprint["endpoints"]["failover"]["notes"])

        self.assertEqual(cidr["direct_lambda"]["function_name"], "cidr")
        self.assertEqual(ips["direct_lambda"]["function_name"], "ips")
        self.assertEqual(attribution["direct_lambda"]["function_name"], "attrib")
        self.assertEqual(dns["direct_lambda"]["function_name"], "dns")
        self.assertEqual(dns["payload_schema"]["required"], ["domain"])
        self.assertIn("lowercase", dns["agent_instructions"])
        self.assertEqual(
            dns["response_schema"]["properties"]["matches"]["required"],
            ["sld_exact", "subdomains", "sld_contains", "permutations"],
        )
        self.assertEqual(
            dns["response_schema"]["$defs"]["domain_match"]["required"],
            ["domain", "attribution"],
        )
        self.assertTrue(cidr["mcp"]["supported"])
        self.assertTrue(ips["mcp"]["supported"])
        self.assertEqual(
            cidr["mcp"]["endpoints"]["regional"],
            cidr["endpoints"]["regional"],
        )
        self.assertEqual(
            ips["mcp"]["endpoints"]["regional"],
            ips["endpoints"]["regional"],
        )
        self.assertEqual(
            cidr["mcp"]["endpoints"]["failover"]["primary_region"],
            "us-east-1",
        )
        self.assertEqual(
            ips["mcp"]["endpoints"]["failover"]["secondary_region"],
            "us-west-2",
        )
        self.assertFalse(attribution["mcp"]["supported"])
        self.assertFalse(dns["mcp"]["supported"])


if __name__ == "__main__":
    unittest.main()