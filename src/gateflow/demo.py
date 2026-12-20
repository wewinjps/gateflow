"""End-to-end demo: a real 402 -> pay -> 200 handshake against the Stellar testnet.

`python -m gateflow.demo --out results/testnet_run.json` starts the gateway on a
local port, drives a buyer agent through purchases, the policy guard, a prepaid
top-up, credit calls and a claimable-balance refund, then writes the evidence
(tx hashes + explorer links) to JSON.
"""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

from .amounts import to_stroops, xlm
from .gateway import Gateway, serve
from .net import EXPLORER_TESTNET, HORIZON_TESTNET, explorer_account, explorer_tx
from .state import create_state, load_state, state_path
from .stellar import StellarClient
from .store import Store
from .wallet import AgentWallet, Policy, PolicyError, X_ACCOUNT, X_PAYMENT

DEFAULT_PRICE = "0.01"        # XLM per call
DEFAULT_EXPRESS = "1.0"       # XLM — deliberately above the demo wallet's per-call cap
DEMO_PER_CALL_CAP = "0.05"    # XLM
DEMO_DAILY_CAP = "2.0"        # XLM — enough for the demo run plus the UI session
DEFAULT_TOPUP = "0.5"         # XLM


def http_json(method: str, url: str, headers: dict | None = None, payload: dict | None = None,
              timeout: float = 40.0) -> tuple[int, dict, dict]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    hdrs = {"Accept": "application/json"}
    if payload is not None:
        hdrs["Content-Type"] = "application/json"
    hdrs.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - localhost
            return resp.status, json.loads(resp.read().decode("utf-8")), dict(resp.headers)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw)
        except ValueError:
            body = {"raw": raw[:800]}
        return exc.code, body, dict(exc.headers or {})


class DemoAgent:
    """The buyer side wired to a running gateway (used by the web demo + CLI demo)."""

    def __init__(self, gateway: Gateway, wallet: AgentWallet, base_url: str):
        self.gateway = gateway
        self.wallet = wallet
        self.base_url = base_url.rstrip("/")

    # ── single paid call: 402 -> pay -> retry ────────────────────────────
    def buy(self, kind: str = "call") -> dict:
        path = "/api/premium-express" if kind == "express" else "/api/premium"
        url = f"{self.base_url}{path}"
        status, challenge, _ = http_json("GET", url)
        out: dict = {"kind": kind, "url": path, "request": {"status": status}}
        if status != 402 or "invoice" not in challenge:
            out["error"] = "expected a 402 challenge"
            out["body"] = challenge
            return out
        out["challenge"] = challenge
        paid = self.wallet.pay_challenge(challenge)
        out["payment"] = paid
        status2, body2, hdr2 = http_json("GET", url, headers={X_PAYMENT: paid["tx_hash"]})
        out["response"] = {"status": status2, "body": body2,
                           "headers": {k: v for k, v in hdr2.items()
                                       if k.lower().startswith("x-gateflow")}}
        return out

    def guarded_buy(self) -> dict:
        """Ask for the 1 XLM express endpoint and watch the wallet refuse to sign."""
        url = f"{self.base_url}/api/premium-express"
        status, challenge, _ = http_json("GET", url)
        out: dict = {"kind": "express", "url": "/api/premium-express",
                     "request": {"status": status}, "challenge": challenge}
        if status != 402 or "invoice" not in challenge:
            out["error"] = "expected a 402 challenge"
            return out
        try:
            self.wallet.check_challenge(challenge)
            out["blocked"] = None
            out["error"] = "policy did not block (unexpected)"
        except PolicyError as exc:
            out["blocked"] = {"code": exc.code, "message": exc.message}
            out["payment_sent"] = None
        return out

    def credit_call(self) -> dict:
        url = f"{self.base_url}/api/premium"
        status, body, hdr = http_json("GET", url, headers={X_ACCOUNT: self.wallet.public_key})
        return {"status": status, "body": body,
                "headers": {k: v for k, v in hdr.items() if k.lower().startswith("x-gateflow")}}

    def topup(self, amount_xlm: str = DEFAULT_TOPUP) -> dict:
        amount_stroops = to_stroops(amount_xlm)
        pay = self.wallet.top_up(self.gateway.seller_public, amount_stroops)
        sync_status, sync_body, _ = http_json("POST", f"{self.base_url}/api/admin/sync", payload={})
        return {"amount_xlm": amount_xlm, "amount_stroops": str(amount_stroops),
                "payment": pay, "sync": {"status": sync_status, "body": sync_body},
                "credit_stroops": str(self.gateway.store.get_credit(self.wallet.public_key))}

    def refund(self) -> dict:
        # make sure any recent top-up is credited before refunding
        http_json("POST", f"{self.base_url}/api/admin/sync", payload={})
        st, rb, _ = self.gateway.refund(self.wallet.public_key)
        if st != 200:
            return {"error": "refund_failed", "status": st, "body": rb}
        refund = rb["refund"]
        st2, cb, _ = self.gateway.claim_refund(refund["id"], self.wallet.secret)
        return {"create": {"status": st, "body": rb}, "claim": {"status": st2, "body": cb}}


# ── stack builder ─────────────────────────────────────────────────────────
def build_stack(state: dict, db_path: str, *, client: StellarClient | None = None,
                wallet_state_path: str | None = None, now=None):
    stellar = client or StellarClient()
    store = Store(db_path)
    gateway = Gateway(
        store, stellar, seller_public=state["seller_public"], seller_secret=state["seller_secret"],
        price_stroops=to_stroops(DEFAULT_PRICE), express_price_stroops=to_stroops(DEFAULT_EXPRESS),
        invoice_ttl_s=300, now=now,
    )
    policy = Policy(per_call_cap_stroops=to_stroops(DEMO_PER_CALL_CAP),
                    daily_cap_stroops=to_stroops(DEMO_DAILY_CAP),
                    allowlist={state["seller_public"]})
    wallet = AgentWallet(stellar, state["buyer_secret"], policy,
                         state_path=wallet_state_path, now=now)
    return stellar, store, gateway, wallet


def _collect_txs(results: dict) -> list[dict]:
    """Every transaction hash produced by the demo, with explorer links."""
    out: list[dict] = []

    def add(label: str, tx_hash: str | None):
        if tx_hash:
            out.append({"label": label, "tx_hash": tx_hash, "explorer": explorer_tx(tx_hash)})

    for i, p in enumerate(results.get("purchases", []), 1):
        add(f"purchase_{i}", (p.get("payment") or {}).get("tx_hash"))
    add("topup", (results.get("topup", {}).get("payment") or {}).get("tx_hash"))
    create = (results.get("refund", {}).get("create") or {}).get("body", {}).get("refund", {})
    claim = (results.get("refund", {}).get("claim") or {}).get("body", {}).get("refund", {})
    add("refund_claimable_balance_create", create.get("create_tx_hash"))
    add("refund_claim", claim.get("claim_tx_hash"))
    return out


def run_demo(out_path: str | None = None, state_file: str | None = None, db_path: str | None = None,
             wallet_state_file: str | None = None) -> dict:
    state = load_state(state_file)
    if not state:
        state = create_state(StellarClient(), state_file)
        state = load_state(state_file) or state
    if not state.get("funded"):
        stellar = StellarClient()
        stellar.fund(state["seller_public"])
        stellar.fund(state["buyer_public"])
        state["funded"] = True
        with open(state_file or state_path(), "w", encoding="utf-8") as fh:
            json.dump(state, fh, ensure_ascii=False, indent=2)

    base_dir = os.path.dirname(os.path.abspath(state_file or state_path()))
    db_path = db_path or os.path.join(base_dir, "gateflow.db")
    wallet_state_file = wallet_state_file or os.path.join(base_dir, "wallet.json")
    if os.path.exists(db_path):
        os.remove(db_path)
    for suffix in ("-wal", "-shm"):
        if os.path.exists(db_path + suffix):
            os.remove(db_path + suffix)
    if os.path.exists(wallet_state_file):
        os.remove(wallet_state_file)

    stellar, store, gateway, wallet = build_stack(state, db_path, wallet_state_path=wallet_state_file)
    httpd = serve(gateway, host="127.0.0.1", port=0)
    port = httpd.server_address[1]
    base_url = f"http://127.0.0.1:{port}"
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    agent = DemoAgent(gateway, wallet, base_url)

    started = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    results: dict = {
        "run_at": started,
        "network": "testnet",
        "horizon": HORIZON_TESTNET,
        "price_call_xlm": DEFAULT_PRICE,
        "price_express_xlm": DEFAULT_EXPRESS,
        "policy": policy_dict(wallet),
        "accounts": {
            "seller": state["seller_public"], "seller_explorer": explorer_account(state["seller_public"]),
            "buyer": state["buyer_public"], "buyer_explorer": explorer_account(state["buyer_public"]),
        },
        "steps": [],
    }
    try:
        # 1) bare request -> 402
        st, ch, _ = http_json("GET", f"{base_url}/api/premium")
        results["steps"].append("1. GET /api/premium with no proof -> 402 challenge")
        results["unpaid_request"] = {"status": st, "body": ch}

        # 2) three paid calls: 402 -> Stellar payment -> retry with tx hash -> 200
        results["purchases"] = []
        for i in range(1, 4):
            p = agent.buy("call")
            results["purchases"].append(p)
            results["steps"].append(
                f"2.{i} paid call: invoice {p['challenge']['invoice']['id']} -> tx "
                f"{p['payment']['tx_hash'][:16]}… -> HTTP {p['response']['status']}")
            time.sleep(0.3)

        # 3) the guard: a 1 XLM invoice is refused by the wallet (nothing is signed)
        results["guard"] = agent.guarded_buy()
        results["steps"].append(
            "3. 1 XLM express invoice -> wallet refused: "
            + str((results["guard"].get("blocked") or {}).get("code")))

        # 4) prepaid credit: top-up 0.5 XLM with memo GF-TOP, sync, two credit calls
        results["topup"] = agent.topup(DEFAULT_TOPUP)
        results["steps"].append(f"4. top-up {DEFAULT_TOPUP} XLM -> credit "
                                f"{xlm(int(results['topup']['credit_stroops']))} XLM")
        results["credit_calls"] = [agent.credit_call(), agent.credit_call()]
        results["steps"].append("5. two credit calls (no per-call tx) -> HTTP "
                                + ",".join(str(c["status"]) for c in results["credit_calls"]))

        # 5) refund the unused credit as a claimable balance the buyer claims
        results["refund"] = agent.refund()
        results["steps"].append("6. unused credit refunded via Stellar claimable balance and claimed")

        # 6) final ledger of the gateway books
        results["stats"] = gateway.stats()
        results["steps"].append("7. stats snapshot written")
    finally:
        httpd.shutdown()
        httpd.server_close()

    results["transactions"] = _collect_txs(results)
    results["finished_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    if out_path:
        os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
        with open(out_path, "w", encoding="utf-8") as fh:
            json.dump(results, fh, ensure_ascii=False, indent=2)
    return results


def policy_dict(wallet: AgentWallet) -> dict:
    d = wallet.policy.to_dict()
    d["per_call_cap_xlm"] = xlm(d["per_call_cap_stroops"])
    d["daily_cap_xlm"] = xlm(d["daily_cap_stroops"])
    return d


def main() -> int:  # pragma: no cover - thin CLI wrapper
    import argparse
    ap = argparse.ArgumentParser(description="GateFlow end-to-end testnet demo")
    ap.add_argument("--out", default="results/testnet_run.json")
    args = ap.parse_args()
    res = run_demo(args.out)
    print(f"saved {args.out}")
    print(f"purchases: {len(res['purchases'])} · tx hashes: {len(res['transactions'])}")
    for t in res["transactions"]:
        print(f"  {t['label']:<32} {t['tx_hash']}")
    print("guard:", (res['guard'].get('blocked') or {}).get('code'))
    print("stats:", json.dumps(res['stats'], ensure_ascii=False)[:300])
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
