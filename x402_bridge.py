"""Relay x402 v2 entre un cliente MCP local y los destinos HTTP fijados.

Sin cartera ni claves. La verificación de la firma y la liquidación son del
servicio HTTP. Este adaptador solo admite exact, USDC en Base, EIP-3009.
"""
import base64
import hashlib
import json
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from http.client import HTTPException

PAY_TO = "0x6D9F318463168fF637b50E5b9a21392e97c7c167"
ASSET = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
NETWORK = "eip155:8453"
EXTRA = {"name": "USD Coin", "version": "2"}
TTL = 300
_ENDPOINT = re.compile(
    r"https://(?:api\.hergertsynthora\.com/v1/[a-z0-9-]+|"
    r"(?:dnsdomain|npm-downloads-range|who-gho-indicator-timeseries)\.hergertsynthora\.com/service)"
)
_MAX_REPLY = 4 * 1024 * 1024
_ACCEPT_FIELDS = {"scheme", "network", "asset", "amount", "payTo", "extra", "maxTimeoutSeconds",
                  "description", "resource", "maxAmountRequired", "mimeType"}


def encode(obj):
    return json.dumps(obj, ensure_ascii=False, allow_nan=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate key")
    return result


def decode(raw):
    return json.loads(raw, object_pairs_hook=_unique, parse_constant=_bad_number)


def _bad_number(_):
    raise ValueError("nonfinite")


def _hex(value, size):
    return isinstance(value, str) and re.fullmatch(r"0x[0-9A-Fa-f]{%d}" % (size * 2), value) is not None


def _address(left, right):
    return _hex(left, 20) and left.lower() == right.lower()


def _error(code, message):
    return {"isError": True, "structuredContent": {"code": code},
            "content": [{"type": "text", "text": message}]}


def _header(headers, name):
    values = [value for key, value in headers.items() if key.lower() == name.lower()]
    if len(values) != 1 or len(values[0]) > 8190:
        raise ValueError("header absent, duplicate or too large")
    obj = decode(base64.b64decode(values[0], validate=True))
    if not isinstance(obj, dict):
        raise ValueError("object required")
    return obj


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def post_once(url, body, headers):
    """Una petición. Ninguna redirección, firma, persistencia o reintento."""
    if not _ENDPOINT.fullmatch(url):
        raise ValueError("unapproved endpoint")
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        response = urllib.request.build_opener(_NoRedirect).open(req, timeout=60)
    except urllib.error.HTTPError as error:
        response = error
    with response:
        raw = response.read(_MAX_REPLY + 1)
        if len(raw) > _MAX_REPLY:
            raise ValueError("response too large")
        return response.status, response.headers, raw


@dataclass(frozen=True)
class Route:
    """La configuración viene del catálogo local revisado, nunca del comprador."""
    name: str
    url: str
    amount: str

    def __post_init__(self):
        if not (re.fullmatch(r"[a-z0-9_]{1,64}", self.name) and _ENDPOINT.fullmatch(self.url)
                and re.fullmatch(r"[1-9][0-9]{0,4}", self.amount) and int(self.amount) <= 50000):
            raise ValueError("invalid pinned route")

    def accepts(self, option):
        return (isinstance(option, dict) and option.keys() <= _ACCEPT_FIELDS and option.get("scheme") == "exact"
                and option.get("network") == NETWORK and option.get("amount") == self.amount
                and option.get("maxAmountRequired", self.amount) == self.amount
                and option.get("maxTimeoutSeconds") == TTL and option.get("extra") == EXTRA
                and _address(option.get("payTo"), PAY_TO) and _address(option.get("asset"), ASSET)
                and option.get("resource", self.url) == self.url)

    def matches(self, obj):
        return (isinstance(obj, dict) and obj.get("x402Version") == 2
                and isinstance(obj.get("resource"), dict) and obj["resource"].get("url") == self.url)

    def challenge(self, headers, raw):
        offer = _header(headers, "PAYMENT-REQUIRED")
        if not self.matches(offer) or not isinstance(offer.get("accepts"), list) or \
                len(offer["accepts"]) != 1 or not self.accepts(offer["accepts"][0]):
            raise ValueError("contract mismatch")
        if raw.strip():
            mirror = decode(raw)
            if mirror != {} and mirror != offer:
                raise ValueError("header and body disagree")
        # @x402/core 2.35 valida como máximo cinco etiquetas ASCII de 1–32 caracteres.
        resource = offer["resource"]
        tags = resource.pop("tags", None)
        if isinstance(tags, list):
            valid = {}
            for tag in tags:
                if isinstance(tag, str) and re.fullmatch(r"[ -~]{1,32}", tag):
                    valid.setdefault(tag.lower(), tag)
                if len(valid) == 5:
                    break
            if valid:
                resource["tags"] = list(valid.values())
        return offer

    def authorization(self, payment, now):
        if not self.matches(payment) or not self.accepts(payment.get("accepted")):
            raise ValueError("payment contract mismatch")
        if payment.keys() - {"x402Version", "resource", "accepted", "payload", "extensions"}:
            raise ValueError("unexpected payment fields")
        proof = payment.get("payload")
        if not isinstance(proof, dict) or set(proof) != {"signature", "authorization"} \
                or not _hex(proof["signature"], 65):
            raise ValueError("expected EIP-3009")
        auth = proof["authorization"]
        if not isinstance(auth, dict) or set(auth) != {"from", "to", "value", "nonce", "validAfter", "validBefore"} \
                or not _address(auth.get("to"), PAY_TO) \
                or not _hex(auth.get("from"), 20) or auth.get("value") != self.amount \
                or not _hex(auth.get("nonce"), 32):
            raise ValueError("invalid authorization")
        for field in ("validAfter", "validBefore"):
            if not isinstance(auth.get(field), str) or not re.fullmatch(r"[0-9]{1,12}", auth[field]):
                raise ValueError("bad validity")
        if not int(auth["validAfter"]) < now < int(auth["validBefore"]) <= now + TTL + 5:
            raise ValueError("authorization outside validity")
        return auth


class Bridge:
    """Cada instancia tiene un historial volátil para una sola conexión stdio."""

    def __init__(self, *, allow_signed=False, post=post_once, clock=time.time):
        self.allow_signed = allow_signed
        self.post = post
        self.clock = clock
        self.pending = {}
        self.used = {}

    def _quote(self, route, body):
        status, headers, raw = self.post(route.url, body, {"Content-Type": "application/json"})
        if status != 402:
            raise ValueError("expected HTTP 402")
        return route.challenge(headers, raw)

    def call_tool(self, params, route):
        """Recibe params de tools/call. No interpreta ni ejecuta destinos del comprador."""
        args = params.get("arguments", {})
        meta = params.get("_meta", {})
        if params.get("name") != route.name or not isinstance(args, dict) or not isinstance(meta, dict):
            return _error("invalid_request", "Invalid tool or arguments.")
        if route.name in {"dnsdomain", "defi_llama_tvl_ranking"}:
            args = {"input": encode(args).decode()}
        body = encode(args)
        key = (route.name, hashlib.sha256(body).digest())
        now = self.clock()
        self.pending = {k: v for k, v in self.pending.items() if v[0] > now}
        self.used = {k: v for k, v in self.used.items() if v > now}
        signed = "x402/payment" in meta
        if signed and not self.allow_signed:
            return _error("quotes_only", "Signed transfers are disabled in this session.")
        if signed and key not in self.pending:
            return _error("quote_required", "Get a fresh quote for these exact arguments first.")
        if signed:
            payment = meta["x402/payment"]
            try:
                auth = route.authorization(payment, now)
                nonce = (auth["from"].lower(), auth["nonce"].lower())
                header = base64.b64encode(encode(payment)).decode("ascii")
                if nonce in self.used or len(header) > 8190:
                    raise ValueError("replayed or oversized authorization")
            except (TypeError, ValueError):
                return _error("invalid_payment", "Invalid or reused authorization. Not forwarded.")
        earlier = self.pending.pop(key, None)
        try:
            offer = self._quote(route, body)
            text = encode(offer)
        except (HTTPException, OSError, TypeError, ValueError, RecursionError):
            return _error("quote_unavailable", "Unverified quote. No payment forwarded.")
        digest = hashlib.sha256(text).digest()
        if not signed:
            # Un comprador con autoPayment puede firmar en cuanto ve PaymentRequired.
            # Cuando no se admite el reenvío, solo se muestra un presupuesto.
            if not self.allow_signed:
                quote = {"code": "quotes_only", "tool": route.name, "url": route.url,
                         "price_usdc": int(route.amount) / 1_000_000, "network": NETWORK,
                         "payTo": PAY_TO, "message": "Quote only. No payment or delivery."}
                return {"isError": True, "structuredContent": quote,
                        "content": [{"type": "text", "text": encode(quote).decode()}]}
            if len(self.pending) >= 512:
                self.pending.pop(next(iter(self.pending)))
            self.pending[key] = (now + TTL, digest)
            return {"isError": True, "structuredContent": offer,
                    "content": [{"type": "text", "text": text.decode()}]}

        # La oferta se vuelve a leer SIN pago justo antes del único POST autorizado.
        if earlier[1] != digest or min(earlier[0], int(auth["validBefore"])) <= self.clock() \
                or ("extensions" in payment and payment["extensions"] != offer.get("extensions")):
            return _error("quote_changed", "Quote changed or expired. No payment forwarded.")
        self.used[nonce] = int(auth["validBefore"])
        try:
            status, headers, raw = self.post(route.url, body, {
                "Content-Type": "application/json", "PAYMENT-SIGNATURE": header})
            receipt = _header(headers, "PAYMENT-RESPONSE")
            if status != 200 or receipt.get("success") is not True \
                    or not _hex(receipt.get("transaction"), 32) or not int(receipt["transaction"], 16) \
                    or receipt.get("network", NETWORK) != NETWORK \
                    or not _address(receipt.get("payer", auth["from"]), auth["from"]):
                raise ValueError("unconfirmed payment")
        except (HTTPException, OSError, TypeError, ValueError, RecursionError):
            return _error("settlement_unconfirmed",
                          "Authorization sent. Check settlement before any new payment.")
        try:
            data = decode(raw)
            if not isinstance(data, dict) or data.get("ok") is not True or data.get("result") is None \
                    or (isinstance(data["result"], dict) and data["result"].get("ok") is False):
                raise ValueError("missing result")
            result = {"content": [{"type": "text", "text": raw.decode("utf-8")}]}
        except (TypeError, ValueError, RecursionError):
            result = _error("delivery_unconfirmed",
                            "Seller reported settlement but delivery was incomplete. Do not repay.")
        result["_meta"] = {"x402/payment-response": receipt}
        return result
