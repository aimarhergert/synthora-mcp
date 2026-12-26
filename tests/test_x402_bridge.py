"""Pruebas de transporte locales, sin conectividad, firmas reales ni fondos."""
import base64
import copy
from io import BytesIO
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from synthora_stdio import MAX_LINE, Server, load_catalog, serve  # noqa: E402
from x402_bridge import (ASSET, EXTRA, NETWORK, PAY_TO, Bridge, Route, _NoRedirect,
                         decode, encode, post_once)  # noqa: E402

NOW = 1_800_000_000
PAYER = "0x" + "11" * 20
TX = "0x" + "33" * 32


def b64(value):
    return base64.b64encode(encode(value)).decode()


def offer_for(route):
    return {"x402Version": 2, "resource": {"url": route.url, "tags": list("abcdef")},
            "accepts": [{"scheme": "exact", "network": NETWORK, "payTo": PAY_TO, "asset": ASSET,
                         "amount": route.amount, "maxTimeoutSeconds": 300, "extra": EXTRA.copy()}]}


def quote_reply(offer):
    return 402, {"Payment-Required": b64(offer)}, encode(offer)


def paid_reply(data=None, **changes):
    receipt = {"success": True, "transaction": TX, "network": NETWORK, "payer": PAYER, **changes}
    return 200, {"payment-response": b64(receipt)}, encode(
        data if data is not None else {"ok": True, "result": {"value": "fixture"}})


def mock_payment(offer):
    # La firma nula no es válida en blockchain. Se usa solo con un transporte simulado.
    return {"x402Version": 2, "resource": offer["resource"], "accepted": offer["accepts"][0],
            "payload": {"signature": "0x" + "00" * 65, "authorization": {
                "from": PAYER, "to": PAY_TO, "value": offer["accepts"][0]["amount"],
                "validAfter": str(NOW - 90), "validBefore": str(NOW + 100),
                "nonce": "0x" + "ab" * 32}}}


def rpc(method, params=None, rid=1):
    return {"jsonrpc": "2.0", "id": rid, "method": method, "params": {} if params is None else params}


def call(server, name, args=None, payment=None):
    params = {"name": name, "arguments": {} if args is None else args}
    if payment is not None:
        params["_meta"] = {"x402/payment": payment, "other": "never forward"}
    return server.handle(rpc("tools/call", params))


class TestServer(unittest.TestCase):
    def setUp(self):
        self.transport = Mock(side_effect=AssertionError("unexpected network"))
        self.server = Server(Bridge(post=self.transport))

    def test_stdio_protocol_and_limits(self):
        messages = [b"{", b'{"a":1,"a":2}', b'{"n":NaN}', b"x" * (MAX_LINE + 5),
                    encode(rpc("initialize", {"protocolVersion": "2025-11-25"})),
                    encode({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                    encode(rpc("ping", rid=7)), encode(rpc("tools/list", rid=8))]
        output = BytesIO()
        serve(self.server, BytesIO(b"\n".join(messages) + b"\n"), output)
        replies = [decode(s) for s in output.getvalue().splitlines()]
        self.assertEqual(len(replies), 7)
        self.assertEqual([r["error"]["code"] for r in replies[:4]], [-32700] * 4)
        self.assertEqual(replies[4]["result"]["protocolVersion"], "2025-11-25")
        self.assertEqual(replies[5]["id"], 7)
        self.assertEqual(len(replies[6]["result"]["tools"]), 34)
        self.transport.assert_not_called()

    def test_cli_isolated(self):
        result = subprocess.run([sys.executable, "-I", str(ROOT / "synthora_stdio.py"), "--check"],
                                cwd=ROOT, timeout=5, capture_output=True, check=True)
        self.assertEqual(decode(result.stdout)["products"], 33)
        self.assertFalse(decode(result.stdout)["signed_relay"])
        self.assertFalse(result.stderr)

    def test_search_prices(self):
        for price, count in [(0, 0), (0.001, 3), (0.005, 9), (0.0095, 11), (0.05, 33)]:
            data = call(self.server, "synthora_search", {"max_price_usdc": price})
            self.assertEqual(data["result"]["structuredContent"]["matches"], count)
        found = call(self.server, "synthora_search", {"query": "defi yields", "max_price_usdc": .01})
        candidate = found["result"]["structuredContent"]["tools"][0]
        self.assertEqual((candidate["tool"], candidate["price_usdc"]), ("defi_yields", .01))
        self.assertEqual(candidate["example_input"], {})
        self.assertEqual(candidate["url"], "https://api.hergertsynthora.com/v1/defi-yields")
        self.transport.assert_not_called()

    def test_bad_arguments_are_local(self):
        for tool, args in [("synthora_search", {"max_price_usdc": -1}),
                           ("synthora_search", {"max_price_usdc": False}),
                           ("defi-yields", {}), ("unknown", {}), ("dnsdomain", {}),
                           ("defi_yields", {"historial_dias": 91}),
                           ("defi_yields", {"url": "https://example.org"}),
                           ("bitcoin_fees", {"network": "other"}), ("ecb_macro", [])]:
            with self.subTest(tool=tool, args=args):
                self.assertEqual(call(self.server, tool, args)["error"]["code"], -32602)
        self.assertEqual(call(self.server, "synthora_search", {}, {})["error"]["code"], -32602)
        self.transport.assert_not_called()

    def test_catalog_drift_is_blocked(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as folder:
            copy_path = Path(folder) / "catalog.json"
            content = load_catalog()
            content["products"][0]["amount"] = "50000"
            copy_path.write_bytes(encode(content))
            with self.assertRaises(ValueError):
                load_catalog(copy_path)

    def test_restricted_targets(self):
        for url in ["http://api.hergertsynthora.com/v1/x", "https://other.hergertsynthora.com/service",
                    "https://api.hergertsynthora.com/v1/x?a=1", "https://example.org/v1/x"]:
            with self.assertRaises(ValueError):
                Route("a", url, "1000")
        with self.assertRaises(ValueError):
            Route("a", "https://api.hergertsynthora.com/v1/x", "50001")
        with patch("urllib.request.build_opener") as opener:
            with self.assertRaises(ValueError):
                post_once("https://example.org", b"{}", {})
            opener.assert_not_called()
        self.assertIsNone(_NoRedirect().redirect_request(None, 302, "", {}, "https://example.org"))

    def test_quote_only_never_forwards_payment(self):
        response = call(self.server, "defi_yields", {}, {"payload": "untrusted"})
        self.assertEqual(response["result"]["structuredContent"]["code"], "quotes_only")
        self.transport.assert_not_called()

    def test_quote_only_does_not_trigger_automatic_signers(self):
        offer = offer_for(self.server.routes["defi_yields"])
        self.transport.side_effect = None
        self.transport.return_value = quote_reply(offer)
        reply = call(self.server, "defi_yields")["result"]
        self.assertNotIn("accepts", reply["structuredContent"])
        self.assertNotIn("accepts", decode(reply["content"][0]["text"]))
        self.assertEqual(reply["structuredContent"]["price_usdc"], .01)


class TestBridge(unittest.TestCase):
    def setUp(self):
        self.now = NOW
        self.post = Mock()
        self.bridge = Bridge(allow_signed=True, post=self.post, clock=lambda: self.now)
        self.server = Server(self.bridge)
        self.name = "defi_yields"
        self.offer = offer_for(self.server.routes[self.name])
        self.quote = quote_reply(self.offer)

    def begin(self, args=None):
        self.post.return_value = self.quote
        result = call(self.server, self.name, args)["result"]
        self.assertTrue(result["isError"])
        return mock_payment(result["structuredContent"])

    def test_all_routes_and_mcp_examples(self):
        self.assertEqual(len(self.server.routes), 33)
        self.assertEqual(len({r.url for r in self.server.routes.values()}), 33)
        for name, route in self.server.routes.items():
            with self.subTest(name=name):
                offer = offer_for(route)
                self.post.return_value = quote_reply(offer)
                args = self.server.tools[name]["inputSchema"]["examples"][0]
                result = call(self.server, name, args)["result"]
                self.assertTrue(result["isError"])
                self.assertEqual(decode(result["content"][0]["text"]), result["structuredContent"])
                self.assertEqual(result["structuredContent"]["resource"]["tags"], list("abcde"))
                self.assertEqual(result["structuredContent"]["accepts"], offer["accepts"])
                dest, body, headers = self.post.call_args.args
                self.assertEqual(dest, route.url)
                self.assertEqual(headers, {"Content-Type": "application/json"})
                normalized = decode(body)
                if name in {"dnsdomain", "defi_llama_tvl_ranking"}:
                    normalized = decode(normalized["input"])
                self.assertEqual(normalized, args)
        self.assertEqual(self.post.call_count, 33)

    def test_success_forwards_once_and_preserves_delivery(self):
        args = {"activo": "USDC", "red": "base"}
        payment = self.begin(args)
        delivery = {"ok": True, "result": {"value": "á" * 9000}, "receipt": {"sig": "test"}}
        self.post.side_effect = [self.quote, paid_reply(delivery)]
        result = call(self.server, self.name, dict(reversed(list(args.items()))), payment)["result"]
        self.assertNotIn("isError", result)
        self.assertEqual(result["_meta"]["x402/payment-response"]["transaction"], TX)
        self.assertEqual(decode(result["content"][0]["text"]), delivery)
        unsigned, refresh, signed = self.post.call_args_list
        self.assertEqual(unsigned, refresh)
        self.assertEqual(unsigned.args[:2], signed.args[:2])
        self.assertEqual(signed.args[2], {"Content-Type": "application/json",
                                         "PAYMENT-SIGNATURE": b64(payment)})

    def test_no_quote_expired_and_other_arguments(self):
        p = mock_payment(self.offer)
        self.assertTrue(call(self.server, self.name, {}, p)["result"]["isError"])
        self.post.assert_not_called()
        p = self.begin()
        self.assertTrue(call(self.server, self.name, {"activo": "USDC"}, p)["result"]["isError"])
        self.now += 301
        self.assertTrue(call(self.server, self.name, {}, p)["result"]["isError"])
        self.assertEqual(self.post.call_count, 1)

    def test_refuse_new_terms_before_sending(self):
        for field, value in [("amount", "20000"), ("payTo", PAYER), ("asset", PAYER),
                             ("scheme", "upto"), ("network", "eip155:1"),
                             ("maxTimeoutSeconds", 999), ("extra", {}), ("maxAmountRequired", "1")]:
            with self.subTest(field=field):
                self.post.reset_mock(side_effect=True)
                payment = self.begin()
                changed = copy.deepcopy(self.offer)
                changed["accepts"][0][field] = value
                self.post.return_value = quote_reply(changed)
                result = call(self.server, self.name, {}, payment)["result"]
                self.assertTrue(result["isError"])
                self.assertFalse(any("PAYMENT-SIGNATURE" in c.args[2] for c in self.post.call_args_list))

    def test_nonmatching_quote_and_header(self):
        wrong = copy.deepcopy(self.offer)
        wrong["resource"]["url"] = "https://example.org"
        for reply in [(200, {}, b"{}"), (402, {}, encode(self.offer)),
                      (402, {"PAYMENT-REQUIRED": "not-base64"}, encode(self.offer)),
                      (402, self.quote[1], encode(wrong)), quote_reply(wrong),
                      (307, {"Location": "https://example.org"}, b"")]:
            self.post.return_value = reply
            result = call(self.server, self.name)["result"]
            self.assertTrue(result["isError"])
            self.assertNotIn("accepts", result["structuredContent"])
        self.post.return_value = (402, self.quote[1], b"{}")
        self.assertIn("accepts", call(self.server, self.name)["result"]["structuredContent"])

    def test_authorization_mismatch(self):
        p = self.begin()
        for path, value in [(("accepted", "amount"), "50000"), (("resource", "url"), "https://example.org"),
                            (("payload", "signature"), "invalid"), (("payload", "authorization", "to"), PAYER),
                            (("payload", "authorization", "value"), "12"),
                            (("payload", "authorization", "validAfter"), str(NOW + 5)),
                            (("payload", "authorization", "validBefore"), str(NOW - 1)),
                            (("payload", "authorization", "nonce"), "bad")]:
            mutated = copy.deepcopy(p)
            slot = mutated
            for key in path[:-1]:
                slot = slot[key]
            slot[path[-1]] = value
            result = call(self.server, self.name, {}, mutated)["result"]
            self.assertEqual(result["structuredContent"]["code"], "invalid_payment")
        self.assertEqual(self.post.call_count, 1)

    def test_extra_authorization_fields_never_forwarded(self):
        p = self.begin()
        p["extraData"] = "unused"
        result = call(self.server, self.name, {}, p)["result"]
        self.assertEqual(result["structuredContent"]["code"], "invalid_payment")
        self.assertEqual(self.post.call_count, 1)

    def test_invalid_or_duplicate_metadata_does_not_block_real_offer(self):
        offer = copy.deepcopy(self.offer)
        offer["resource"]["tags"] = ["Defi", "defi", "", 0, "sí", "a" * 33, "a", "b", "c", "d", "e"]
        self.post.return_value = quote_reply(offer)
        result = call(self.server, self.name)["result"]
        self.assertEqual(result["structuredContent"]["resource"]["tags"], ["Defi", "a", "b", "c", "d"])

    def test_modified_contract_same_price_is_rejected(self):
        p = self.begin()
        latest = copy.deepcopy(self.offer)
        latest["extensions"] = {"new_terms": {"currency": "USD"}}
        self.post.return_value = quote_reply(latest)
        result = call(self.server, self.name, {}, p)["result"]
        self.assertEqual(result["structuredContent"]["code"], "quote_changed")
        self.assertFalse(any("PAYMENT-SIGNATURE" in c.args[2] for c in self.post.call_args_list))

    def test_interrupted_payment_never_retried(self):
        p = self.begin()
        self.post.side_effect = [self.quote, TimeoutError("do not leak payment data")]
        result = call(self.server, self.name, {}, p)["result"]
        self.assertEqual(result["structuredContent"]["code"], "settlement_unconfirmed")
        self.assertNotIn("do not leak", str(result))
        self.post.side_effect = None
        self.begin()
        self.assertEqual(call(self.server, self.name, {}, p)["result"]["structuredContent"]["code"],
                         "invalid_payment")
        self.assertEqual(sum("PAYMENT-SIGNATURE" in c.args[2] for c in self.post.call_args_list), 1)

    def test_payment_never_inferred_from_200(self):
        for reply in [(200, {}, b'{"ok":true,"result":{}}'), paid_reply(success=False),
                      paid_reply(transaction=""), paid_reply(transaction="0x" + "00" * 32),
                      paid_reply(network="eip155:1"),
                      paid_reply(payer=PAY_TO), (500, {}, b"secret")]:
            with self.subTest(status=reply[0]):
                self.post.reset_mock(side_effect=True)
                self.bridge.used.clear()
                p = self.begin()
                self.post.side_effect = [self.quote, reply]
                result = call(self.server, self.name, {}, p)["result"]
                self.assertEqual(result["structuredContent"]["code"], "settlement_unconfirmed")
                self.assertNotIn("secret", str(result))
                self.assertNotIn("_meta", result)

    def test_settlement_reported_without_delivery(self):
        p = self.begin()
        self.post.side_effect = [self.quote, paid_reply({"ok": False})]
        result = call(self.server, self.name, {}, p)["result"]
        self.assertEqual(result["structuredContent"]["code"], "delivery_unconfirmed")
        self.assertEqual(result["_meta"]["x402/payment-response"]["transaction"], TX)

    def test_nested_error_is_not_a_delivery(self):
        p = self.begin()
        self.post.side_effect = [self.quote, paid_reply({"ok": True, "result": {"ok": False}})]
        result = call(self.server, self.name, {}, p)["result"]
        self.assertEqual(result["structuredContent"]["code"], "delivery_unconfirmed")


if __name__ == "__main__":
    unittest.main()
