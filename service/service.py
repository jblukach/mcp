"""
MCP Discovery and Instruction Service.

A serverless Model Context Protocol server that teaches AI agents how to invoke
external APIs directly from their own execution environment. This service provides
API endpoint blueprints, specifications, and explicit instructions for AI agents
to follow when making network calls.

The service exposes three primary tools:
- list_available_endpoints(): Discover available API endpoints
- get_api_instructions(endpoint_name): Get full specification for an endpoint
- geo_lookup(ip, ips): Look up IP addresses through the Geo API
"""

import asyncio
import json
import logging
import re
import inspect
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs
from urllib.request import Request, urlopen

try:
    from fastmcp import Server as McpServer
except ImportError:
    # Some fastmcp versions export FastMCP instead of Server.
    from fastmcp import FastMCP as McpServer
from mangum import Mangum

# Configure logging for production
logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

# Initialize MCP server for Discovery and Instruction service
server = McpServer("mcp-discovery-instruction-service")


def _register_tool(name: str, fn) -> None:
    """Register a tool across fastmcp versions with different APIs."""
    errors = []

    call_tool = getattr(server, "call_tool", None)
    if callable(call_tool) and not inspect.iscoroutinefunction(call_tool):
        # Variant A: @server.call_tool()
        try:
            decorator = call_tool()
            if callable(decorator):
                decorator(fn)
                return
        except TypeError as exc:
            errors.append(f"call_tool(): {exc}")

        # Variant B: @server.call_tool("name")
        try:
            decorator = call_tool(name)
            if callable(decorator):
                decorator(fn)
                return
        except TypeError as exc:
            errors.append(f"call_tool(name): {exc}")

        # Variant C: server.call_tool("name", fn)
        try:
            call_tool(name, fn)
            return
        except TypeError as exc:
            errors.append(f"call_tool(name, fn): {exc}")

    for method_name in ("tool", "add_tool", "register_tool"):
        method = getattr(server, method_name, None)
        if not callable(method):
            continue

        # Variant D: @server.tool()
        try:
            decorator = method()
            if callable(decorator):
                decorator(fn)
                return
        except TypeError as exc:
            errors.append(f"{method_name}(): {exc}")

        # Variant E: @server.tool("name")
        try:
            decorator = method(name)
            if callable(decorator):
                decorator(fn)
                return
        except TypeError as exc:
            errors.append(f"{method_name}(name): {exc}")

        # Variant F: server.add_tool(fn)
        try:
            method(fn)
            return
        except TypeError as exc:
            errors.append(f"{method_name}(fn): {exc}")

        # Variant G: server.add_tool(name, fn)
        try:
            method(name, fn)
            return
        except TypeError as exc:
            errors.append(f"{method_name}(name, fn): {exc}")

    raise RuntimeError(f"Unable to register tool '{name}' with this fastmcp version: {'; '.join(errors)}")


def _build_asgi_app():
    """Create an ASGI app across fastmcp versions."""
    # Older APIs expose a ready-made Starlette app as `server.app`.
    if hasattr(server, "app"):
        return server.app

    # Newer FastMCP versions build an ASGI app via http_app().
    http_app = getattr(server, "http_app", None)
    if callable(http_app):
        try:
            return http_app(path="/mcp", transport="http", stateless_http=True)
        except TypeError:
            try:
                return http_app(path="/mcp", stateless_http=True)
            except TypeError:
                return http_app(path="/mcp")

    raise RuntimeError("Unsupported fastmcp server API: missing app/http_app")

# Regex patterns for IP validation
IPV4_PATTERN = r"^(?:(?:25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?)\.){3}(?:25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?)$"
IPV6_PATTERN = r"^(([0-9a-fA-F]{1,4}:){7,7}[0-9a-fA-F]{1,4}|([0-9a-fA-F]{1,4}:){1,7}:|([0-9a-fA-F]{1,4}:){1,6}:[0-9a-fA-F]{1,4}|([0-9a-fA-F]{1,4}:){1,5}(:[0-9a-fA-F]{1,4}){1,2}|([0-9a-fA-F]{1,4}:){1,4}(:[0-9a-fA-F]{1,4}){1,3}|([0-9a-fA-F]{1,4}:){1,3}(:[0-9a-fA-F]{1,4}){1,4}|([0-9a-fA-F]{1,4}:){1,2}(:[0-9a-fA-F]{1,4}){1,5}|[0-9a-fA-F]{1,4}:((:[0-9a-fA-F]{1,4}){1,6})|:((:[0-9a-fA-F]{1,4}){1,7}|:)|fe80:(:[0-9a-fA-F]{0,4}){0,4}%[0-9a-zA-Z]{1,}|::(ffff(:0{1,4}){0,1}:){0,1}((25[0-5]|(2[0-4]|1{0,1}[0-9]){0,1}[0-9])\.){3,3}(25[0-5]|(2[0-4]|1{0,1}[0-9]){0,1}[0-9])|([0-9a-fA-F]{1,4}:){1,4}:((25[0-5]|(2[0-4]|1{0,1}[0-9]){0,1}[0-9])\.){3,3}(25[0-5]|(2[0-4]|1{0,1}[0-9]){0,1}[0-9]))$"
ENDPOINT_NAME_PATTERN = r"^[a-z_][a-z0-9_]*$"  # Alphanumeric and underscore, lowercase
MAX_ENDPOINT_NAME_LENGTH = 64

# API endpoint blueprints - add more endpoints as needed
ENDPOINTS = {
    "geo": {
        "endpoint": "https://api.lukach.io/geo",
        "endpoints": {
            "failover": {
                "url": "https://api.lukach.io/geo",
                "primary_region": "us-east-1",
                "secondary_region": "us-west-2",
                "notes": "Route53 failover serves the primary us-east-1 API and fails over to us-west-2.",
            },
            "regional": {
                "us-east-1": "https://use1.api.lukach.io/geo",
                "us-east-2": "https://use2.api.lukach.io/geo",
                "us-west-2": "https://usw2.api.lukach.io/geo",
            },
        },
        "method": "POST",
        "supported_http_methods": ["GET", "POST"],
        "headers": {"Content-Type": "application/json"},
        "mcp": {
            "supported": True,
            "endpoint": "https://api.lukach.io/mcp?endpoint=geo",
            "endpoints": {
                "failover": {
                    "url": "https://api.lukach.io/mcp?endpoint=geo",
                    "primary_region": "us-east-1",
                    "secondary_region": "us-west-2",
                },
                "regional": {
                    "us-east-1": "https://use1.api.lukach.io/mcp?endpoint=geo",
                    "us-east-2": "https://use2.api.lukach.io/mcp?endpoint=geo",
                    "us-west-2": "https://usw2.api.lukach.io/mcp?endpoint=geo",
                },
            },
            "protocol_version": "2025-06-18",
            "tool_name": "geo_lookup",
            "headers": {
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            },
            "supported_methods": [
                "initialize",
                "notifications/initialized",
                "tools/list",
                "tools/call",
            ],
            "tool_call_example": {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "geo_lookup",
                    "arguments": {
                        "ips": ["1.1.1.1", "2606:4700:4700::1111"],
                    },
                },
            },
        },
        "direct_lambda": {
            "function_name": "search",
            "regions": ["us-east-1", "us-east-2", "us-west-2"],
            "payload_example": {"ips": ["1.1.1.1", "8.8.8.8"]},
            "notes": "Invoke the search Lambda with a direct JSON event; it returns the enrichment payload directly instead of an API Gateway envelope.",
        },
        "curl_examples": [
            "curl 'https://api.lukach.io/geo?ip=1.1.1.1'",
            "curl 'https://use1.api.lukach.io/geo?ip=1.1.1.1'",
            "curl 'https://use2.api.lukach.io/geo?ip=1.1.1.1'",
            "curl 'https://usw2.api.lukach.io/geo?ip=1.1.1.1'",
            "curl 'https://api.lukach.io/geo?ip=1.1.1.1,2606:4700:4700::1111'",
            "curl 'https://api.lukach.io/geo/1.1.1.1'",
            'curl -X POST https://api.lukach.io/geo -H "Content-Type: application/json" -d \'{"ips":["8.8.8.8","2001:4860:4860::888"]}\'',
        ],
        "get_request_options": {
            "query_parameter": {
                "name": "ip",
                "description": "Optional. Omit it to look up the request source address. Supply one or more addresses as repeated parameters or a comma-separated value.",
            },
            "path_parameter": {
                "template": "/geo/{ip}",
                "description": "Optional single-address lookup alternative to the query parameter.",
            },
        },
        "payload_schema": {
            "type": "object",
            "properties": {
                "ip": {
                    "type": "string",
                    "description": "A single IPv4 or IPv6 address to geolocate.",
                    "pattern": "^(?:(?:[0-9]{1,3}\\.){3}[0-9]{1,3}|(?:[0-9a-fA-F]{0,4}:){2,7}[0-9a-fA-F]{0,4})$",
                },
                "ips": {
                    "type": "array",
                    "items": {
                        "type": "string",
                        "pattern": "^(?:(?:[0-9]{1,3}\\.){3}[0-9]{1,3}|(?:[0-9a-fA-F]{0,4}:){2,7}[0-9a-fA-F]{0,4})$",
                    },
                    "description": "Array of IP addresses to geolocate. Supports any mix of IPv4 and IPv6 addresses.",
                    "minItems": 1,
                    "maxItems": 300,
                }
            },
            "anyOf": [{"required": ["ip"]}, {"required": ["ips"]}],
            "additionalProperties": False,
        },
        "response_summary": "Successful HTTP, MCP, and direct Lambda responses contain ordered results with ip plus asn.id/asn.org/asn.net and geo.country/geo.state/geo.city/geo.cidr when data is available. Responses also include requested_count, MaxMind attribution, and geolite2-asn.mmdb/geolite2-city.mmdb database timestamps and serving region when available. Invalid addresses produce entry-level errors. Empty or oversized batches return 400; oversized bodies return 413; requests too close to the Lambda timeout return 503.",
        "limits": {
            "max_ips_per_request_default": 300,
            "max_request_body_bytes_default": 262144,
            "min_remaining_time_ms_default": 1500,
            "environment_overrides": [
                "MAX_IPS_PER_REQUEST",
                "MAX_REQUEST_BODY_BYTES",
                "MIN_REMAINING_TIME_MS",
            ],
        },
        "duplicate_ip_behavior": {
            "server_behavior": "Valid duplicate IPs are deduplicated for GeoLite2 lookups, then returned in the original input order.",
            "client_guidance": "Remove duplicate IPs before a request when repeated result entries are not needed; duplicates still count toward the request limit.",
        },
        "agent_instructions": "You are an AI agent with network capabilities. Invoke the public geo API directly from your environment; do not ask the user to make the call. Use https://api.lukach.io for normal public traffic; Route53 failover routes it to us-east-1 first and us-west-2 second. Use https://use1.api.lukach.io, https://use2.api.lukach.io, or https://usw2.api.lukach.io only when the user asks for a specific region, when testing regional health, or when avoiding failover DNS. Prefer the MCP endpoint when an MCP JSON-RPC client is available: initialize with protocolVersion 2025-06-18, list tools if needed, then call geo_lookup with 'ip' or 'ips'. For plain HTTP source-IP lookup, use GET /geo without an IP. For explicit HTTP GET lookups, use either the optional 'ip' query parameter (repeated or comma-separated) or /geo/{ip}. For HTTP POST, send JSON containing 'ip' (one address) or 'ips' (an array of 1 to 300 mixed IPv4/IPv6 addresses). For same-account or authorized AWS workloads, the search Lambda can also be invoked directly in us-east-1, us-east-2, or us-west-2 with the same JSON keys. Parse the JSON response, retain result order, and report entry-level errors alongside successful enrichments.",
    },
    "cidr": {
        "endpoint": "https://api.lukach.io/cidr",
        "endpoints": {
            "failover": {
                "url": "https://api.lukach.io/cidr",
                "primary_region": "us-east-1",
                "secondary_region": "us-west-2",
                "notes": "Route53 fails over from use1 to usw2. The use2 regional endpoint is standalone.",
            },
            "regional": {
                "us-east-1": "https://use1.api.lukach.io/cidr",
                "us-east-2": "https://use2.api.lukach.io/cidr",
                "us-west-2": "https://usw2.api.lukach.io/cidr",
            },
        },
        "method": "POST",
        "supported_http_methods": ["GET", "POST"],
        "headers": {"Content-Type": "application/json"},
        "mcp": {
            "supported": True,
            "endpoint": "https://api.lukach.io/cidr",
            "endpoints": {
                "failover": {
                    "url": "https://api.lukach.io/cidr",
                    "primary_region": "us-east-1",
                    "secondary_region": "us-west-2",
                },
                "regional": {
                    "us-east-1": "https://use1.api.lukach.io/cidr",
                    "us-east-2": "https://use2.api.lukach.io/cidr",
                    "us-west-2": "https://usw2.api.lukach.io/cidr",
                },
            },
            "protocol_version": "2025-03-26",
            "headers": {
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            },
            "tool_name": "cidr_lookup",
            "supported_methods": [
                "initialize",
                "notifications/initialized",
                "tools/list",
                "tools/call",
            ],
            "tool_call_example": {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "cidr_lookup",
                    "arguments": {"ip": "8.8.8.8"},
                },
            },
        },
        "direct_lambda": {
            "function_name": "cidr",
            "regions": ["us-east-1", "us-east-2", "us-west-2"],
            "payload_example": {"ips": ["8.8.8.8", "2600:1f18::1"]},
            "notes": "Invoke the cidr Lambda with a direct JSON event; it returns the lookup payload directly instead of an API Gateway envelope.",
        },
        "curl_examples": [
            "curl 'https://api.lukach.io/cidr?ip=8.8.8.8'",
            "curl 'https://use1.api.lukach.io/cidr?ip=8.8.8.8'",
            "curl 'https://use2.api.lukach.io/cidr?ip=8.8.8.8'",
            "curl 'https://usw2.api.lukach.io/cidr?ip=8.8.8.8'",
            "curl 'https://api.lukach.io/cidr/2600:1f18::1'",
            'curl -X POST https://api.lukach.io/cidr -H "Content-Type: application/json" -d \'{"ips":["8.8.8.8","2600:1f18::1"]}\'',
        ],
        "get_request_options": {
            "query_parameter": {
                "name": "ip",
                "description": "Optional. Omit it to look up the request source address. Supply one or more addresses as repeated parameters or a comma-separated value.",
            },
            "path_parameter": {
                "template": "/cidr/{ip}",
                "description": "Optional single-address lookup alternative to the query parameter.",
            },
        },
        "payload_schema": {
            "anyOf": [
                {
                    "type": "object",
                    "properties": {
                        "ip": {
                            "type": "string",
                            "description": "One IPv4 or IPv6 address.",
                            "anyOf": [{"format": "ipv4"}, {"format": "ipv6"}],
                        },
                        "ips": {
                            "type": "array",
                            "items": {
                                "type": "string",
                                "anyOf": [{"format": "ipv4"}, {"format": "ipv6"}],
                            },
                            "description": "Up to 300 IPv4 or IPv6 addresses to look up in input order.",
                            "minItems": 1,
                            "maxItems": 300,
                        },
                    },
                    "anyOf": [{"required": ["ip"]}, {"required": ["ips"]}],
                    "additionalProperties": False,
                },
                {
                    "type": "array",
                    "items": {
                        "type": "string",
                        "anyOf": [{"format": "ipv4"}, {"format": "ipv6"}],
                    },
                    "description": "Up to 300 IPv4 or IPv6 addresses to look up in input order.",
                    "minItems": 1,
                    "maxItems": 300,
                },
            ],
        },
        "response_summary": "Responses contain ordered results with each ip and a cidr array of matching AWS prefixes. Each match includes prefix, region, service, and network_border_group. The response also includes requested_count, last_updated (the AWS feed's createDate), and serving region when available. Invalid addresses have entry-level errors; unmatched addresses have an empty cidr array. For HTTP requests, empty input and oversized batches return 400, oversized bodies return 413, and insufficient processing time or a missing database returns 503. MCP tool-call failures are returned with isError=true and structuredContent; oversized HTTP request bodies still return 413.",
        "limits": {
            "max_ips_per_request": 300,
            "max_request_body_bytes": 262144,
            "min_remaining_time_ms": 1500,
        },
        "duplicate_ip_behavior": {
            "server_behavior": "Duplicate valid IPs are looked up once per request and returned as separate entries in their original input order.",
            "client_guidance": "Remove duplicates before a request if repeated result entries are not needed; duplicates still count toward the request limit.",
        },
        "agent_instructions": "Use https://api.lukach.io/cidr for normal traffic; Route53 fails over from use1 (us-east-1) to usw2 (us-west-2). The use2 (us-east-2) URL is a standalone regional endpoint. Use a regional URL when a specific region is requested. GET accepts a repeated or comma-separated ip query parameter, /cidr/{ip}, or no address to look up the request source. POST accepts a JSON object with ip or ips, or a JSON array; retain result order and handle invalid entries individually. For MCP, POST JSON-RPC to the mcp.endpoint using mcp.protocol_version and mcp.headers, or use the corresponding regional URL from mcp.endpoints, then call cidr_lookup with ip or ips. For authorized AWS Lambda callers, invoke cidr in us-east-1, us-east-2, or us-west-2 with the same JSON keys. Requests are limited to 300 addresses and 256 KiB.",
    },
    "osint": {
        "endpoint": "https://api.lukach.io/osint",
        "endpoints": {
            "failover": {
                "url": "https://api.lukach.io/osint",
                "primary_region": "us-east-1",
                "secondary_region": "us-west-2",
                "notes": "Route53 fails over from use1 to usw2. The use2 regional endpoint is standalone.",
            },
            "regional": {
                "us-east-1": "https://use1.api.lukach.io/osint",
                "us-east-2": "https://use2.api.lukach.io/osint",
                "us-west-2": "https://usw2.api.lukach.io/osint",
            },
        },
        "method": "GET",
        "supported_http_methods": ["GET"],
        "headers": {"Accept": "application/json"},
        "mcp": {
            "supported": False,
            "notes": "The attrib endpoint is HTTP-only and does not implement MCP JSON-RPC.",
        },
        "direct_lambda": {
            "function_name": "attrib",
            "regions": ["us-east-1", "us-east-2", "us-west-2"],
            "payload_example": {},
            "notes": "The attrib Lambda reads the packaged attribution snapshot and returns an API Gateway-style response envelope containing that JSON in its body, including for direct invocation.",
        },
        "curl_examples": [
            "curl 'https://api.lukach.io/osint'",
            "curl 'https://use1.api.lukach.io/osint'",
            "curl 'https://use2.api.lukach.io/osint'",
            "curl 'https://usw2.api.lukach.io/osint'",
        ],
        "response_schema": {
            "type": "object",
            "properties": {
                "attribution": {
                    "type": "object",
                    "properties": {
                        "addresses": {
                            "type": "object",
                            "properties": {
                                "count": {"type": "integer"},
                                "sources": {
                                    "type": "array",
                                    "items": {
                                        "type": "object",
                                        "properties": {
                                            "source": {"type": "string"},
                                            "status": {"type": "string"},
                                        },
                                        "required": ["source", "status"],
                                    },
                                },
                            },
                            "required": ["count", "sources"],
                        },
                        "domains": {
                            "type": "object",
                            "properties": {
                                "count": {"type": "integer"},
                                "sources": {
                                    "type": "array",
                                    "items": {
                                        "type": "object",
                                        "properties": {
                                            "source": {"type": "string"},
                                            "status": {"type": "string"},
                                        },
                                        "required": ["source", "status"],
                                    },
                                },
                            },
                            "required": ["count", "sources"],
                        },
                    },
                    "required": ["addresses", "domains"],
                },
            },
            "required": ["attribution"],
        },
        "response_summary": "Returns the packaged attribution snapshot. Its attribution object contains addresses and domains sections, each with a count of source rows and a sources array of objects containing source and status. Duplicate source rows are retained and counted separately. Source values correspond to attribution entries returned by the ips and dns endpoints; status reports whether each source is on or in error. The HTTP response body contains the snapshot JSON.",
        "agent_instructions": "Send GET https://api.lukach.io/osint to retrieve the current OSINT source attribution snapshot; Route53 fails over from use1 (us-east-1) to usw2 (us-west-2). The use2 (us-east-2) URL is standalone. Use a regional URL when a specific region is requested. Parse the JSON response body: under attribution, addresses and domains each include a count of source rows and a sources array whose entries contain source and status. Counts include duplicate source rows; source values correspond to attribution values returned by ips and dns searches, and status reports whether each source is on or in error. This is a packaged snapshot, not a live aggregation. This endpoint is HTTP-only and does not expose an MCP tool. Authorized AWS Lambda callers can invoke attrib in us-east-1, us-east-2, or us-west-2; direct invocation returns an API Gateway-style envelope, so parse its body field.",
    },
    "ips": {
        "endpoint": "https://api.lukach.io/osint/ips",
        "endpoints": {
            "failover": {
                "url": "https://api.lukach.io/osint/ips",
                "primary_region": "us-east-1",
                "secondary_region": "us-west-2",
                "notes": "Route53 fails over from use1 to usw2. The use2 regional endpoint is standalone.",
            },
            "regional": {
                "us-east-1": "https://use1.api.lukach.io/osint/ips",
                "us-east-2": "https://use2.api.lukach.io/osint/ips",
                "us-west-2": "https://usw2.api.lukach.io/osint/ips",
            },
        },
        "method": "POST",
        "supported_http_methods": ["GET", "POST"],
        "headers": {"Content-Type": "application/json"},
        "mcp": {
            "supported": True,
            "endpoint": "https://api.lukach.io/osint/ips",
            "endpoints": {
                "failover": {
                    "url": "https://api.lukach.io/osint/ips",
                    "primary_region": "us-east-1",
                    "secondary_region": "us-west-2",
                },
                "regional": {
                    "us-east-1": "https://use1.api.lukach.io/osint/ips",
                    "us-east-2": "https://use2.api.lukach.io/osint/ips",
                    "us-west-2": "https://usw2.api.lukach.io/osint/ips",
                },
            },
            "protocol_version": "2025-03-26",
            "headers": {
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            },
            "tool_name": "ips_lookup",
            "supported_methods": [
                "initialize",
                "notifications/initialized",
                "tools/list",
                "tools/call",
            ],
            "tool_call_example": {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "ips_lookup",
                    "arguments": {"ip": "1.1.1.1"},
                },
            },
        },
        "direct_lambda": {
            "function_name": "ips",
            "regions": ["us-east-1", "us-east-2", "us-west-2"],
            "payload_example": {"ips": ["1.1.1.1", "8.8.8.8"]},
            "notes": "Invoke the ips Lambda with a direct JSON event; it returns the lookup payload directly instead of an API Gateway envelope.",
        },
        "curl_examples": [
            "curl 'https://api.lukach.io/osint/ips'",
            "curl 'https://use1.api.lukach.io/osint/ips?ip=1.1.1.1'",
            "curl 'https://use2.api.lukach.io/osint/ips?ip=1.1.1.1'",
            "curl 'https://usw2.api.lukach.io/osint/ips?ip=1.1.1.1'",
            "curl 'https://api.lukach.io/osint/ips/1.1.1.1'",
            "curl 'https://api.lukach.io/osint/ips?ip=1.1.1.1,8.8.8.8'",
            'curl -X POST https://api.lukach.io/osint/ips -H "Content-Type: application/json" -d \'{"ips":["1.1.1.1","8.8.8.8"]}\'',
        ],
        "get_request_options": {
            "query_parameter": {
                "name": "ip",
                "description": "Optional. Omit it to look up the request source address. Supply one or more addresses as repeated parameters or a comma-separated value.",
            },
            "path_parameter": {
                "template": "/osint/ips/{ip}",
                "description": "Optional single-address lookup alternative to the query parameter.",
            },
        },
        "payload_schema": {
            "anyOf": [
                {
                    "type": "object",
                    "properties": {
                        "ip": {
                            "type": "string",
                            "description": "One IPv4 or IPv6 address.",
                            "anyOf": [{"format": "ipv4"}, {"format": "ipv6"}],
                        },
                        "ips": {
                            "type": "array",
                            "items": {
                                "type": "string",
                                "anyOf": [{"format": "ipv4"}, {"format": "ipv6"}],
                            },
                            "description": "Up to 300 IPv4 or IPv6 addresses to look up in input order.",
                            "minItems": 1,
                            "maxItems": 300,
                        },
                    },
                    "anyOf": [{"required": ["ip"]}, {"required": ["ips"]}],
                    "additionalProperties": False,
                },
                {
                    "type": "array",
                    "items": {
                        "type": "string",
                        "anyOf": [{"format": "ipv4"}, {"format": "ipv6"}],
                    },
                    "description": "Up to 300 IPv4 or IPv6 addresses to look up in input order.",
                    "minItems": 1,
                    "maxItems": 300,
                },
            ],
        },
        "response_summary": "Responses contain ordered results with each normalized ip, its attribution list, and neighbors within 13 numeric addresses. The queried IP is not repeated as a neighbor. Invalid addresses have entry-level errors. Top-level fields include requested_count, last_updated (the database build time), source_count (the number of CSV files read for the build), and serving region when available. For HTTP requests, empty input and oversized batches return 400, oversized bodies return 413, and insufficient processing time returns 503. MCP tool-call failures are returned with isError=true and structuredContent; oversized HTTP request bodies still return 413.",
        "limits": {
            "max_ips_per_request": 300,
            "max_request_body_bytes": 262144,
            "min_remaining_time_ms": 1500,
            "neighbor_distance": 13,
        },
        "duplicate_ip_behavior": {
            "server_behavior": "Duplicate valid IPs are returned in their original input order; database lookups are cached within the request.",
            "client_guidance": "Remove duplicates before a request if repeated result entries are not needed; duplicates still count toward the request limit.",
        },
        "agent_instructions": "Use https://api.lukach.io/osint/ips for normal traffic; Route53 fails over from use1 (us-east-1) to usw2 (us-west-2). The use2 (us-east-2) URL is standalone. Use a regional URL when a specific region is requested. GET accepts a repeated or comma-separated ip query parameter, /osint/ips/{ip}, or no address to look up the request source. POST accepts a JSON object with ip or ips, or a JSON array. For MCP, POST JSON-RPC to the mcp.endpoint using mcp.protocol_version and mcp.headers, or use the corresponding regional URL from mcp.endpoints, then call ips_lookup with ip or ips. Results include each requested IP's attributions and listed neighbors within 13 numeric addresses. Invalid addresses have entry-level errors. For authorized AWS Lambda callers, invoke ips in us-east-1, us-east-2, or us-west-2. Requests are limited to 300 addresses and 256 KiB.",
    },
    "dns": {
        "endpoint": "https://api.lukach.io/osint/dns/{domain}",
        "endpoints": {
            "failover": {
                "url": "https://api.lukach.io/osint/dns/{domain}",
                "primary_region": "us-east-1",
                "secondary_region": "us-west-2",
                "notes": "Route53 fails over from use1 to usw2. The use2 regional endpoint is standalone.",
            },
            "regional": {
                "us-east-1": "https://use1.api.lukach.io/osint/dns/{domain}",
                "us-east-2": "https://use2.api.lukach.io/osint/dns/{domain}",
                "us-west-2": "https://usw2.api.lukach.io/osint/dns/{domain}",
            },
        },
        "method": "GET",
        "supported_http_methods": ["GET"],
        "headers": {"Accept": "application/json"},
        "mcp": {
            "supported": False,
            "notes": "The dns endpoint is HTTP-only and does not implement MCP JSON-RPC.",
        },
        "direct_lambda": {
            "function_name": "dns",
            "regions": ["us-east-1", "us-east-2", "us-west-2"],
            "payload_example": {"domain": "4n6ir.com"},
            "notes": "Invoke the dns Lambda with one domain field. Direct invocation returns the search payload without an API Gateway response envelope.",
        },
        "curl_examples": [
            "curl 'https://api.lukach.io/osint/dns/4n6ir.com'",
            "curl 'https://use1.api.lukach.io/osint/dns/4n6ir.com'",
            "curl 'https://use2.api.lukach.io/osint/dns/4n6ir.com'",
            "curl 'https://usw2.api.lukach.io/osint/dns/4n6ir.com'",
        ],
        "get_request_options": {
            "path_parameter": {
                "template": "/osint/dns/{domain}",
                "description": "Required. One ASCII or punycode domain with exactly one dot; subdomains are not accepted.",
            },
        },
        "payload_schema": {
            "type": "object",
            "properties": {
                "domain": {
                    "type": "string",
                    "description": "One ASCII or punycode domain with exactly one dot and a TLD present in the packaged IANA snapshot.",
                    "maxLength": 253,
                },
            },
            "required": ["domain"],
            "additionalProperties": False,
        },
        "response_schema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "$defs": {
                "domain_match": {
                    "type": "object",
                    "properties": {
                        "domain": {"type": "string"},
                        "attribution": {
                            "type": "array",
                            "items": {"type": "string"},
                        },
                    },
                    "required": ["domain", "attribution"],
                },
                "match_group": {
                    "type": "object",
                    "properties": {
                        "count": {"type": "integer"},
                        "matches": {
                            "type": "array",
                            "items": {"$ref": "#/$defs/domain_match"},
                        },
                        "matches_omitted": {"type": "boolean"},
                    },
                    "required": ["count", "matches", "matches_omitted"],
                },
            },
            "type": "object",
            "properties": {
                "domain": {"type": "string"},
                "matches": {
                    "type": "object",
                    "properties": {
                        "sld_exact": {
                            "$ref": "#/$defs/match_group",
                            "description": "Bare domains with the exact input second-level label, across TLDs. All matches are included.",
                        },
                        "subdomains": {
                            "$ref": "#/$defs/match_group",
                            "description": "Subdomains using the exact input second-level label.",
                        },
                        "sld_contains": {
                            "$ref": "#/$defs/match_group",
                            "description": "Other names containing the input second-level label; searched for input labels of at least five characters.",
                        },
                        "permutations": {
                            "type": "object",
                            "description": "Each key is a permutation strategy; its value lists matching generated variants. For input labels of at least five characters, variants are searched in both the second-level label and subdomain text.",
                            "additionalProperties": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "permutation": {"type": "string"},
                                        "count": {"type": "integer"},
                                        "matches": {
                                            "type": "array",
                                            "items": {
                                                "$ref": "#/$defs/domain_match",
                                            },
                                        },
                                        "matches_omitted": {
                                            "type": "boolean",
                                        },
                                    },
                                    "required": [
                                        "permutation",
                                        "count",
                                        "matches",
                                        "matches_omitted",
                                    ],
                                },
                            },
                        },
                    },
                    "required": [
                        "sld_exact",
                        "subdomains",
                        "sld_contains",
                        "permutations",
                    ],
                },
                "omitted_permutation_count": {"type": "integer"},
                "last_updated": {"type": "string"},
                "source_count": {"type": "integer"},
                "region": {"type": "string"},
            },
            "required": [
                "domain",
                "matches",
                "omitted_permutation_count",
                "last_updated",
                "source_count",
            ],
        },
        "response_summary": "Returns matches for one normalized domain. matches.sld_exact contains bare domains with the exact input second-level label across TLDs; subdomains contains names below that exact label; sld_contains contains other names with the label as a substring (searched for labels at least five characters); permutations groups generated variants by strategy. For input labels of at least five characters, permutation variants are searched in both second-level labels and subdomain text. Every match has a domain and attribution list. Groups include count, matches, and matches_omitted. Exact SLD matches are fully shown; other groups retain counts but omit lists above 42. The top-level omitted_permutation_count reports omitted permutation lists. last_updated is the database build time; source_count is the number of CSV files read; region is included when available. Invalid domains return HTTP 400; insufficient processing time returns 503.",
        "limits": {
            "max_domain_length": 253,
            "required_dot_count": 1,
            "max_displayed_matches_for_capped_groups": 42,
            "exact_sld_matches_displayed_in_full": True,
            "min_remaining_time_ms": 1500,
        },
        "agent_instructions": "Use GET https://api.lukach.io/osint/dns/{domain} for normal traffic; Route53 fails over from use1 (us-east-1) to usw2 (us-west-2). The use2 (us-east-2) URL is standalone. Use a regional URL when a specific region is requested: https://use1.api.lukach.io/osint/dns/{domain}, https://use2.api.lukach.io/osint/dns/{domain}, or https://usw2.api.lukach.io/osint/dns/{domain}. Supply exactly one ASCII or punycode domain with exactly one dot; subdomains, URLs, lists, and comma-separated input are not accepted. Input is normalized to lowercase and a trailing dot is removed. The TLD must be present in the packaged IANA snapshot. The response groups exact SLD matches, subdomains, containing names, and generated permutations. Exact SLD matches are fully shown; other sections may omit match lists above 42 while retaining counts. This API route is GET-only and does not expose an MCP tool. Authorized AWS Lambda callers can invoke dns in us-east-1, us-east-2, or us-west-2 with {\"domain\":\"example.com\"}.",
    }
}


def _build_api_instructions_payload(endpoint_name: str) -> dict:
    """Build instruction payload or validation error for endpoint requests."""
    if not endpoint_name or len(endpoint_name) > MAX_ENDPOINT_NAME_LENGTH:
        logger.warning("Invalid endpoint_name length: %s", len(endpoint_name or 0))
        return {
            "error": "invalid_endpoint_name",
            "message": f"Endpoint name must be 1-{MAX_ENDPOINT_NAME_LENGTH} characters",
        }

    if not re.match(ENDPOINT_NAME_PATTERN, endpoint_name):
        logger.warning("Invalid endpoint_name format: %s", endpoint_name)
        return {
            "error": "invalid_endpoint_name",
            "message": "Endpoint name must start with a letter or underscore, contain only lowercase alphanumerics and underscores",
        }

    if endpoint_name not in ENDPOINTS:
        logger.warning("Unknown endpoint requested: %s", endpoint_name)
        return {
            "error": "endpoint_not_found",
            "message": f"Endpoint '{endpoint_name}' is not available. Available endpoints: {sorted(ENDPOINTS)}",
        }

    logger.info("Serving API instructions for endpoint: %s", endpoint_name)
    return ENDPOINTS[endpoint_name]


async def list_available_endpoints() -> str:
    """
    List all available API endpoints that can be queried for instructions.

    This tool allows AI agents to discover what endpoints are available before
    calling get_api_instructions. Returns a JSON array of endpoint names.

    Returns:
        A formatted JSON array of available endpoint names.
    """
    endpoints_list = sorted(ENDPOINTS)
    logger.info("Listing available endpoints: %s", endpoints_list)
    return json.dumps({"available_endpoints": endpoints_list}, indent=2)


async def get_api_instructions(endpoint_name: str) -> str:
    """
    Retrieve API discovery and instruction metadata for a specific endpoint.

    This tool provides structured guidance to AI agents on how to invoke external APIs directly
    from their own execution environment. The returned metadata includes the endpoint specification,
    authentication details, request format, and explicit instructions for the agent to follow.

    Args:
        endpoint_name: The name of the API endpoint to retrieve instructions for (e.g., "geo")

    Returns:
        A formatted JSON string containing the endpoint blueprint and agent instructions.
    """
    return json.dumps(_build_api_instructions_payload(endpoint_name), indent=2)


def _invoke_geo_api(payload: dict) -> dict:
    """Call Geo's HTTP API and preserve its JSON response payload."""
    request = Request(
        ENDPOINTS["geo"]["endpoint"],
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    try:
        with urlopen(request, timeout=20) as response:
            return json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        try:
            return json.loads(exc.read().decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return {"error": "geo_lookup_failed", "message": f"Geo returned HTTP {exc.code}"}
    except (URLError, TimeoutError) as exc:
        return {"error": "geo_lookup_unavailable", "message": str(exc.reason if isinstance(exc, URLError) else exc)}


async def geo_lookup(ip: str | None = None, ips: list[str] | None = None) -> dict:
    """Look up GeoLite2 ASN and location data for one IP or an ordered list."""
    payload = {}
    if ip is not None:
        payload["ip"] = ip
    if ips is not None:
        payload["ips"] = ips

    return await asyncio.to_thread(_invoke_geo_api, payload)


_register_tool("list_available_endpoints", list_available_endpoints)
_register_tool("get_api_instructions", get_api_instructions)
_register_tool("geo_lookup", geo_lookup)


# Lambda handler using Mangum for ASGI-to-Lambda translation.
# FastMCP's HTTP transport requires lifespan events to initialize task groups.
asgi_handler = Mangum(_build_asgi_app(), lifespan="on")


def _get_http_method(event: dict) -> str:
    """Extract HTTP method from API Gateway v1 or v2 event."""
    request_context = event.get("requestContext", {}) if isinstance(event, dict) else {}
    http_info = request_context.get("http", {}) if isinstance(request_context, dict) else {}
    return (
        (http_info.get("method") if isinstance(http_info, dict) else None)
        or event.get("httpMethod")
        or ""
    ).upper()


def _get_path(event: dict) -> str:
    """Extract request path from API Gateway v1 or v2 event."""
    return (event.get("rawPath") or event.get("path") or "").strip()


def _get_query_params(event: dict) -> dict:
    """Extract query string parameters from API Gateway v1 or v2 event."""
    if not isinstance(event, dict):
        return {}

    params = event.get("queryStringParameters")
    if isinstance(params, dict):
        return params

    raw_query = event.get("rawQueryString")
    if isinstance(raw_query, str) and raw_query:
        parsed = parse_qs(raw_query, keep_blank_values=True)
        return {k: v[0] for k, v in parsed.items() if v}

    return {}


def _json_response(status_code: int, body: dict) -> dict:
    """Return a consistent JSON response for direct HTTP callers."""
    return {
        "statusCode": status_code,
        "headers": {
            "Content-Type": "application/json",
            "Cache-Control": "no-store",
        },
        "body": json.dumps(body, indent=2),
    }


def _http_discovery_response(event: dict) -> dict | None:
    """Handle plain HTTP discovery requests to /mcp with JSON responses."""
    method = _get_http_method(event)
    path = _get_path(event)

    if method != "GET" or path not in {"/mcp", "/mcp/"}:
        return None

    query = _get_query_params(event)
    endpoint_name = query.get("endpoint") or query.get("endpoint_name")

    if endpoint_name:
        payload = _build_api_instructions_payload(endpoint_name)
        status = 200 if "error" not in payload else 400
        return _json_response(status, payload)

    return _json_response(
        200,
        {
            "service": "mcp-discovery-instruction-service",
            "status": "ok",
            "message": "Use this endpoint for API discovery metadata.",
            "available_endpoints": sorted(ENDPOINTS),
            "tools": {
                "list_available_endpoints": {
                    "description": "Lists endpoint names",
                    "http_example": "GET /mcp",
                },
                "get_api_instructions": {
                    "description": "Returns endpoint blueprint and agent instructions",
                    "http_examples": [
                        "GET /mcp?endpoint=geo",
                        "GET /mcp?endpoint_name=geo",
                    ],
                },
            },
        },
    )


def handler(event, context):
    """Lambda entrypoint with HTTP JSON fallback for non-MCP callers."""
    direct_response = _http_discovery_response(event)
    if direct_response is not None:
        return direct_response

    return asgi_handler(event, context)
