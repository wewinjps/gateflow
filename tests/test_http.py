"""HTTP-level tests against the real ThreadingHTTPServer with the in-memory Stellar double."""
import json
import threading
import urllib.error
import urllib.request

import pytest

from gateflow.demo import DemoAgent
from gateflow.gateway import serve
from gateflow.wallet import X_PAYMENT


@pytest.fixture
def server(gateway, wallet):
    demo = DemoAgent(gateway, wallet, "")
    httpd = serve(gateway, host="127.0.0.1", port=0, demo=demo)
    port = httpd.server_address[1]
    demo.base_url = f"http://127.0.0.1:{port}"
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield httpd, port, demo
    httpd.shutdown()
    httpd.server_close()


def request(port, method, path, headers=None, payload=None, timeout=10):
    data = json.dumps(payload).encode() if payload is not None else None
    hdrs = {"Accept": "*/*"}
    if payload is not None:
        hdrs["Content-Type"] = "application/json"
    hdrs.update(headers or {})
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read(), dict(resp.headers)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(), dict(exc.headers)


def j(raw):
    return json.loads(raw.decode())


def test_index_and_health(server):
    _, port, _ = server
    status, raw, headers = request(port, "GET", "/")
    assert status == 200
    assert b"GateFlow" in raw
    assert "text/html" in headers.get("Content-Type", "")

    status, raw, _ = request(port, "GET", "/api/health")
    assert status == 200 and j(raw)["ok"] is True


def test_paywalled_get_then_paid_retry_over_http(server, fake, keys):
    _, port, _ = server
    status, raw, _ = request(port, "GET", "/api/premium")
    assert status == 402
    challenge = j(raw)
    inv = challenge["invoice"]

    tx_hash = fake.add_transaction(keys["buyer"].public_key, keys["seller"].public_key,
                                   int(inv["amount_stroops"]), inv["memo"])
    status, raw, headers = request(port, "GET", "/api/premium", headers={X_PAYMENT: tx_hash})
    assert status == 200
    body = j(raw)
    assert body["ok"] is True and body["receipt"]["tx_hash"] == tx_hash
    assert headers.get("X-GateFlow-Receipt") == inv["id"]

    # replay blocked
    status, raw, _ = request(port, "GET", "/api/premium", headers={X_PAYMENT: tx_hash})
    assert status == 409


def test_demo_endpoints_through_http(server):
    _, port, demo = server

    status, raw, _ = request(port, "POST", "/api/demo/buy", payload={"kind": "call"})
    assert status == 200
    body = j(raw)
    assert body["request"]["status"] == 402
    assert body["response"]["status"] == 200
    assert len(body["payment"]["tx_hash"]) == 64

    status, raw, _ = request(port, "POST", "/api/demo/buy-guarded", payload={})
    assert status == 200
    assert j(raw)["blocked"]["code"] == "per_call_cap_exceeded"

    status, raw, _ = request(port, "POST", "/api/demo/topup", payload={"amount_xlm": "0.5"})
    assert status == 200
    topup = j(raw)
    assert topup["credit_stroops"] == "5000000"
    assert topup["sync"]["body"]["count"] == 1

    status, raw, _ = request(port, "POST", "/api/demo/credit", payload={})
    assert status == 200
    credit = j(raw)
    assert credit["status"] == 200
    assert credit["body"]["receipt"]["method"] == "prepaid_credit"

    status, raw, _ = request(port, "POST", "/api/demo/refund", payload={})
    assert status == 200
    refund = j(raw)
    assert refund["create"]["status"] == 200
    assert refund["claim"]["status"] == 200
    assert refund["claim"]["body"]["refund"]["status"] == "claimed"

    status, raw, _ = request(port, "GET", "/api/demo/state")
    state = j(raw)["body"] if "body" in j(raw) else j(raw)
    assert state["demo"] is True
    assert state["buyer"] == demo.wallet.public_key

    status, raw, _ = request(port, "GET", "/api/stats")
    stats = j(raw)
    assert stats["paid_calls"] == 1
    assert stats["topups"]["count"] == 1
    assert stats["refunds"]["count"] == 1


def test_demo_disabled_without_agent(gateway):
    httpd = serve(gateway, host="127.0.0.1", port=0, demo=None)
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        status, raw, _ = request(port, "POST", "/api/demo/buy", payload={})
        assert status == 403
    finally:
        httpd.shutdown()
        httpd.server_close()
