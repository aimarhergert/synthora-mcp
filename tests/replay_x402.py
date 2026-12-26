"""Servidor stdio de prueba. Lee respuestas capturadas y jamás abre sockets."""
import base64
from pathlib import Path
import sys

ROOT = Path(sys.argv[2]).resolve() if len(sys.argv) > 2 else Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from synthora_stdio import Server, serve  # noqa: E402
from x402_bridge import Bridge, NETWORK, decode, encode  # noqa: E402


def no_sockets(event, _):
    if event.startswith("socket."):
        raise AssertionError("No network in offline replay")


def b64(obj):
    return base64.b64encode(encode(obj)).decode("ascii")


def main():
    sys.addaudithook(no_sockets)
    base = Path(sys.argv[1]) / "respuestas"
    captures = [decode(p.read_bytes()) for p in base.glob("*.json")]
    by_url = {entry["url"]: entry["challenge"] for entry in captures}
    if len(by_url) != 33:
        raise ValueError("Expected 33 local HTTP quote fixtures")
    quotes = {}
    delivered = set()

    def fixture(url, body, headers):
        key = (url, body)
        if "PAYMENT-SIGNATURE" not in headers:
            offer = by_url[url]
            quotes[key] = quotes.get(key, 0) + 1
            return 402, {"PAYMENT-REQUIRED": b64(offer)}, encode(offer)
        # Permite solo la firma nula del arnés de prueba y exactamente dos consultas previas.
        payment = decode(base64.b64decode(headers["PAYMENT-SIGNATURE"], validate=True))
        if payment["payload"]["signature"] != "0x" + "00" * 65 or quotes.get(key) != 2 or url in delivered:
            raise AssertionError("Unexpected replay transaction")
        delivered.add(url)
        receipt = {"success": True, "network": NETWORK, "transaction": "0x" + "33" * 32,
                   "payer": "0x" + "11" * 20}
        data = {"ok": True, "result": {"offline": True, "url": url, "body": decode(body)}}
        return 200, {"PAYMENT-RESPONSE": b64(receipt)}, encode(data)

    serve(Server(Bridge(allow_signed=True, post=fixture)), sys.stdin.buffer, sys.stdout.buffer)


if __name__ == "__main__":
    main()
