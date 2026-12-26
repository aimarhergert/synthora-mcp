#!/usr/bin/env python3
"""Adaptador MCP local para el catálogo HTTP x402 de Hergert Synthora."""
import argparse
import hashlib
import json
import math
from pathlib import Path
import re
import sys

# Permite arrancar con python3 -I desde cualquier directorio.
ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from x402_bridge import Bridge, NETWORK, PAY_TO, Route, decode, encode  # noqa: E402

CATALOG_SHA256 = "b04e00fd49e45223e821f0b6cb661ae55a20b125eb190fbac394a93fa0a790e1"
PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
MAX_LINE = 1_000_000
SEARCH = {
    "name": "synthora_search",
    "description": ("Free local search in the reviewed SYNTHORA price list. Returns example "
                    "arguments and USDC prices. Only a fresh HTTP challenge confirms availability."),
    "annotations": {"title": "Search SYNTHORA", "readOnlyHint": True, "destructiveHint": False,
                    "idempotentHint": True, "openWorldHint": False},
    "inputSchema": {"type": "object", "additionalProperties": False, "properties": {
        "query": {"type": "string", "maxLength": 200},
        "max_price_usdc": {"type": "number", "minimum": 0}
    }, "examples": [{"query": "defi yields", "max_price_usdc": 0.01}]}
}


def load_catalog(path=None):
    if path is not None or not hasattr(__loader__, "archive"):
        raw = (path or ROOT / "synthora_catalog.json").read_bytes()
    else:
        raw = __loader__.get_data("synthora_catalog.json")
    catalog = decode(raw)
    if hashlib.sha256(encode(catalog)).hexdigest() != CATALOG_SHA256:
        raise ValueError("unreviewed catalog")
    return catalog


def _valid(value, schema):
    """Subconjunto del esquema presente en el catálogo local revisado."""
    if "oneOf" in schema:
        return sum(_valid(value, s) for s in schema["oneOf"]) == 1
    if "not" in schema and _valid(value, schema["not"]):
        return False
    if "const" in schema and value != schema["const"]:
        return False
    if "enum" in schema and value not in schema["enum"]:
        return False
    kind = schema.get("type")
    if kind == "object":
        fields = schema["properties"]
        return (isinstance(value, dict) and set(schema.get("required", [])) <= value.keys()
                and all(k in fields and _valid(v, fields[k]) for k, v in value.items()))
    if kind == "array":
        return isinstance(value, list) and all(_valid(v, schema["items"]) for v in value)
    if kind == "string":
        return (isinstance(value, str) and schema.get("minLength", 0) <= len(value)
                <= schema.get("maxLength", MAX_LINE)
                and ("pattern" not in schema or re.search(schema["pattern"], value) is not None))
    if kind in {"number", "integer"}:
        return (type(value) in (float, int) and math.isfinite(value)
                and (kind == "number" or type(value) is int)
                and schema.get("minimum", -math.inf) <= value <= schema.get("maximum", math.inf)
                and schema.get("exclusiveMinimum", -math.inf) < value)
    if kind == "boolean":
        return type(value) is bool
    return kind is None and "const" in schema


def _terms(text):
    return re.findall(r"[^\W_]+", text.casefold())


class Server:
    def __init__(self, bridge):
        self.bridge = bridge
        catalog = load_catalog()
        self.observed = catalog["observed"]
        self.routes = {}
        self.tools = {SEARCH["name"]: SEARCH}
        for product in catalog["products"]:
            name = product["name"]
            route = Route(name, product["url"], product["amount"])
            price = int(route.amount) / 1_000_000
            self.routes[name] = route
            self.tools[name] = {
                "name": name, "inputSchema": product["inputSchema"],
                "description": f"[x402: {price:g} USDC on Base] " + product["description"],
                "annotations": {"title": product["title"], "readOnlyHint": not bridge.allow_signed,
                                "destructiveHint": False, "idempotentHint": False,
                                "openWorldHint": True}
            }

    def search(self, args):
        terms = _terms(args.get("query", ""))
        matches = []
        for name, route in self.routes.items():
            price = int(route.amount) / 1_000_000
            if price > args.get("max_price_usdc", math.inf):
                continue
            tool = self.tools[name]
            haystack = " ".join(_terms(name + " " + tool["annotations"]["title"] + " " +
                                       tool["description"]))
            if all(word in haystack for word in terms):
                matches.append({"tool": name, "price_usdc": price, "amount_atomic": route.amount,
                                "url": route.url, "example_input": tool["inputSchema"]["examples"][0],
                                "summary": tool["description"][:220]})
        matches.sort(key=lambda t: (t["tool"] != "_".join(terms), t["price_usdc"], t["tool"]))
        result = {"observed": self.observed, "network": NETWORK, "payTo": PAY_TO,
                  "signed_relay": self.bridge.allow_signed, "matches": len(matches), "tools": matches}
        return {"structuredContent": result, "content": [{"type": "text", "text": encode(result).decode()}]}

    def handle(self, request):
        rid = request.get("id") if isinstance(request, dict) else None

        def error(code, message):
            return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}}

        if not isinstance(request, dict) or request.get("jsonrpc") != "2.0" \
                or not isinstance(request.get("method"), str):
            return error(-32600, "Invalid Request")
        if "id" not in request:
            return None
        if type(rid) not in (int, str):
            rid = None
            return error(-32600, "Invalid request ID")
        params = request.get("params", {})
        method = request["method"]
        if not isinstance(params, dict):
            return error(-32602, "Invalid params")
        if method == "initialize":
            version = params.get("protocolVersion")
            if not isinstance(version, str):
                return error(-32602, "protocolVersion required")
            mode = ("Only forward explicit, already signed x402 payments after approval."
                    if self.bridge.allow_signed else "Quotes only. Do not sign payments.")
            result = {"protocolVersion": version if version in PROTOCOLS else PROTOCOLS[0],
                      "serverInfo": {"name": "synthora-stdio-x402", "version": "1.0.0"},
                      "capabilities": {"tools": {"listChanged": False}},
                      "instructions": "Start with synthora_search. " + mode}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": list(self.tools.values())}
        elif method == "tools/call":
            name = params.get("name")
            if not isinstance(name, str) or name not in self.tools:
                return error(-32602, "Unknown tool")
            args = params.get("arguments", {})
            if not _valid(args, self.tools[name]["inputSchema"]):
                return error(-32602, "Arguments do not match tool schema")
            if name == SEARCH["name"]:
                if not isinstance(params.get("_meta", {}), dict) or "x402/payment" in params.get("_meta", {}):
                    return error(-32602, "Free search accepts no payment")
                result = self.search(args)
            else:
                result = self.bridge.call_tool(params, self.routes[name])
        else:
            return error(-32601, "Method not found")
        return {"jsonrpc": "2.0", "id": rid, "result": result}


def serve(server, source, output):
    while line := source.readline(MAX_LINE + 1):
        try:
            if len(line) > MAX_LINE:
                while line and not line.endswith(b"\n"):
                    line = source.readline(MAX_LINE + 1)
                raise ValueError("oversized request")
            request = decode(line)
            # Evita recibir números no finitos o sustitutos UTF-16 huérfanos.
            encode(request)
            reply = server.handle(request)
        except (ValueError, OverflowError, TypeError, RecursionError):
            reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
        if reply is not None:
            output.write(encode(reply) + b"\n")
            output.flush()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--allow-signed", action="store_true",
                        help="Relay buyer-authorized EIP-3009 payments after checking a fresh quote")
    parser.add_argument("--check", action="store_true", help="Check the catalog offline and exit")
    args = parser.parse_args()
    try:
        server = Server(Bridge(allow_signed=args.allow_signed))
    except (OSError, ValueError, KeyError, TypeError):
        parser.error("Catalog missing or changed. Reinstall the reviewed bundle.")
    if args.check:
        print(json.dumps({"products": len(server.routes), "tools": len(server.tools),
                          "observed": server.observed, "signed_relay": args.allow_signed}))
        return
    serve(server, sys.stdin.buffer, sys.stdout.buffer)


if __name__ == "__main__":
    main()
