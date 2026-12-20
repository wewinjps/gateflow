"""GateFlow gateway core + HTTP server.

The paywall speaks HTTP 402 Payment Required:

  1. client asks for a gated resource with no proof
       -> 402 + a JSON challenge (invoice id, memo, amount, pay_to, expiry)
  2. client sends a Stellar payment whose text memo is the invoice memo
  3. client retries with header  X-GateFlow-Payment: <tx hash>
       -> the gateway re-reads the transaction from Horizon, verifies it and
          returns 200 + the resource + a receipt
  4. or: client prepays credit with memo GF-TOP (X-GateFlow-Account header)
       -> calls are deducted from the credit ledger; the rest can be refunded
          as a Stellar claimable balance only the buyer can claim.
"""
from __future__ import annotations

import json
import mimetypes
import os
import re
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from stellar_sdk import StrKey

from .amounts import from_stroops, to_stroops, xlm
from .net import EXPLORER_TESTNET, HORIZON_TESTNET
from .stellar import utc_iso
from .store import MEMO_CALL_PREFIX, InvoiceStateError, ReplayError, Store
from .wallet import MEMO_TOPUP, X_ACCOUNT, X_PAYMENT

GRACE_SECONDS = 30.0          # accept a payment that landed just after expiry
TX_HASH_RE = re.compile(r"^[0-9a-f]{64}$")
STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")


def _lower_headers(headers) -> dict:
    return {str(k).lower(): str(v) for k, v in dict(headers).items()}


class Gateway:
    def __init__(self, store: Store, stellar, seller_public: str, seller_secret: str | None = None,
                 price_stroops: int = 100_000, express_price_stroops: int = 10_000_000,
                 invoice_ttl_s: int = 300, network: str = "testnet", horizon_url: str = HORIZON_TESTNET,
                 now=None):
        self.store = store
        self.stellar = stellar
        self.seller_public = seller_public
        self.seller_secret = seller_secret
        self.prices = {"call": int(price_stroops), "express": int(express_price_stroops)}
        self.invoice_ttl_s = int(invoice_ttl_s)
        self.network = network
        self.horizon_url = horizon_url
        self._now = now or time.time

    # ── helpers ──────────────────────────────────────────────────────────
    def now(self) -> float:
        return float(self._now())

    def price_for(self, kind: str) -> int:
        return self.prices.get(kind, self.prices["call"])

    def endpoint_for(self, kind: str) -> str:
        return "/api/premium-express" if kind == "express" else "/api/premium"

    def build_challenge(self, invoice: dict) -> dict:
        return {
            "error": "payment_required",
            "message": "Pay this Stellar invoice, then retry the same request with header "
                       f"{X_PAYMENT}: <tx_hash>.",
            "invoice": {
                "id": invoice["id"],
                "memo": invoice["memo"],
                "amount_stroops": str(invoice["amount_stroops"]),
                "amount_xlm": from_stroops(invoice["amount_stroops"]),
                "asset": invoice["asset"],
                "pay_to": self.seller_public,
                "network": self.network,
                "horizon": self.horizon_url,
                "expires_at": utc_iso(invoice["expires_at"]),
                "expires_at_epoch": invoice["expires_at"],
                "expires_in_s": max(0, int(invoice["expires_at"] - self.now())),
            },
            "options": {
                "per_request": {
                    "how": f"Send a Stellar payment of {from_stroops(invoice['amount_stroops'])} XLM to pay_to "
                           f"with text memo '{invoice['memo']}', then retry with {X_PAYMENT}: <tx_hash>.",
                },
                "prepaid_credit": {
                    "how": f"Send any amount to pay_to with text memo '{MEMO_TOPUP}', then call any endpoint "
                           f"with {X_ACCOUNT}: <your account id>.",
                },
            },
            "docs": "docs/protocol.md in this repository",
        }

    # ── the paywalled resource ───────────────────────────────────────────
    def premium_content(self) -> dict:
        content = {
            "resource": "Stellar testnet ledger digest",
            "notice": "Live testnet ledger header read from Horizon when this response was served.",
            "served_at": utc_iso(self.now()),
        }
        try:
            content["ledger"] = self.stellar.latest_ledger()
        except Exception as exc:  # noqa: BLE001 - stay honest if Horizon hiccups
            content["ledger"] = None
            content["upstream_error"] = type(exc).__name__
        return content

    def paid_body(self, receipt: dict) -> dict:
        return {"ok": True, "data": self.premium_content(), "receipt": receipt}

    # ── request handling ─────────────────────────────────────────────────
    def handle_premium(self, headers, kind: str = "call") -> tuple[int, dict, dict]:
        h = _lower_headers(headers)
        price = self.price_for(kind)

        # Optional: spend from prepaid credit (no per-call transaction).
        account = h.get(X_ACCOUNT.lower())
        if account:
            if not StrKey.is_valid_ed25519_public_key(account):
                return 400, {"error": "invalid_account", "message": "X-GateFlow-Account is not a valid Stellar account id"}, {}
            remaining = self.store.spend_credit(account, price, self.now())
            if remaining is None:
                inv = self.store.create_invoice(price, self.invoice_ttl_s, self.now(), kind=kind)
                body = self.build_challenge(inv)
                body["error"] = "insufficient_credit"
                body["credit_balance_stroops"] = str(self.store.get_credit(account))
                return 402, body, {}
            receipt = {
                "method": "prepaid_credit",
                "account": account,
                "charged_stroops": str(price),
                "credit_balance_stroops": str(remaining),
                "settled_at": utc_iso(self.now()),
            }
            return 200, self.paid_body(receipt), {"X-GateFlow-Credit-Balance": str(remaining)}

        # Per-request payment: header carries the Stellar tx hash.
        tx_hash = h.get(X_PAYMENT.lower())
        if tx_hash:
            return self.settle(tx_hash, kind=kind)

        inv = self.store.create_invoice(price, self.invoice_ttl_s, self.now(), kind=kind)
        return 402, self.build_challenge(inv), {}

    def settle(self, tx_hash: str, kind: str = "call") -> tuple[int, dict, dict]:
        tx_hash = (tx_hash or "").strip().lower()
        if not TX_HASH_RE.match(tx_hash):
            return 400, {"error": "invalid_tx_hash", "message": "expected a 64-character hex transaction hash"}, {}

        if self.store.is_used_tx(tx_hash):
            return 409, {"error": "payment_already_used",
                         "message": "this transaction already settled another invoice (replay protection)"}, {}

        tx = self.stellar.get_transaction(tx_hash)
        if tx is None:
            inv = self.store.create_invoice(self.price_for(kind), self.invoice_ttl_s, self.now(), kind=kind)
            body = self.build_challenge(inv)
            body["error"] = "payment_not_found"
            return 402, body, {}

        def reject(code: str, message: str) -> tuple[int, dict, dict]:
            inv = self.store.create_invoice(self.price_for(kind), self.invoice_ttl_s, self.now(), kind=kind)
            body = self.build_challenge(inv)
            body["error"] = code
            body["reason"] = message
            return 402, body, {}

        if not tx.get("successful"):
            return reject("payment_failed", "the Stellar transaction did not succeed")
        if tx.get("memo_type") != "text":
            return reject("memo_missing", "the transaction has no text memo")
        memo = str(tx.get("memo") or "")
        if not memo.startswith(MEMO_CALL_PREFIX):
            return reject("memo_not_invoice", "the memo is not a GateFlow invoice memo")

        inv = self.store.get_invoice_by_memo(memo)
        if inv is None:
            return reject("unknown_invoice", "no invoice matches this memo")
        if inv["kind"] != kind:
            return reject("invoice_kind_mismatch", "this invoice was issued for another endpoint")
        if inv["status"] == "expired":
            return reject("invoice_expired", "the invoice expired before settlement")
        if inv["status"] != "pending":
            return reject("invoice_not_pending", f"invoice is {inv['status']}")

        created = tx.get("created_at_epoch")
        if created is not None and created > inv["expires_at"] + GRACE_SECONDS:
            return reject("invoice_expired", "the payment landed after the invoice expired")

        ops = self.stellar.payment_ops(tx_hash)
        paid = sum(op["amount_stroops"] for op in ops
                   if op.get("to") == self.seller_public and op.get("asset_type") == "native")
        if paid < inv["amount_stroops"]:
            return reject("amount_too_low",
                          f"paid {paid} stroops, invoice needs {inv['amount_stroops']}")

        try:
            settled = self.store.mark_paid(inv["id"], tx_hash, self.now())
        except ReplayError:
            return 409, {"error": "payment_already_used",
                         "message": "this transaction already settled another invoice"}, {}
        except InvoiceStateError as exc:
            return reject("invoice_not_pending", str(exc))

        receipt = {
            "method": "per_request",
            "invoice_id": settled["id"],
            "tx_hash": tx_hash,
            "amount_stroops": str(settled["amount_stroops"]),
            "paid_stroops": str(paid),
            "overpaid_stroops": str(max(0, paid - settled["amount_stroops"])),
            "settled_at": utc_iso(self.now()),
            "explorer": f"{EXPLORER_TESTNET}/tx/{tx_hash}",
        }
        headers = {"X-GateFlow-Receipt": settled["id"], "X-GateFlow-Tx": tx_hash}
        return 200, self.paid_body(receipt), headers

    # ── prepaid credit ───────────────────────────────────────────────────
    def sync_topups(self, limit: int = 30) -> dict:
        try:
            txs = self.stellar.recent_transactions(self.seller_public, limit=limit)
        except Exception as exc:  # noqa: BLE001
            return {"error": "horizon_unavailable", "detail": type(exc).__name__, "credited": []}
        credited = []
        for tx in txs:
            if not tx.get("successful") or tx.get("memo_type") != "text" or tx.get("memo") != MEMO_TOPUP:
                continue
            if self.store.topup_exists(tx["hash"]):
                continue
            try:
                ops = self.stellar.payment_ops(tx["hash"])
            except Exception:  # noqa: BLE001
                continue
            total = sum(op["amount_stroops"] for op in ops
                        if op.get("to") == self.seller_public and op.get("asset_type") == "native")
            if total <= 0:
                continue
            if self.store.record_topup(tx["hash"], tx["source_account"], total, self.now()):
                credited.append({
                    "tx_hash": tx["hash"],
                    "account": tx["source_account"],
                    "amount_stroops": str(total),
                    "credit_balance_stroops": str(self.store.get_credit(tx["source_account"])),
                    "explorer": f"{EXPLORER_TESTNET}/tx/{tx['hash']}",
                })
        return {"credited": credited, "count": len(credited)}

    def refund(self, account: str) -> tuple[int, dict, dict]:
        if not StrKey.is_valid_ed25519_public_key(account):
            return 400, {"error": "invalid_account", "message": "not a valid Stellar account id"}, {}
        balance = self.store.get_credit(account)
        if balance <= 0:
            return 400, {"error": "no_credit_to_refund", "message": "this account has no prepaid credit"}, {}
        if not self.seller_secret:
            return 500, {"error": "seller_secret_missing",
                         "message": "the gateway needs the seller secret to fund a refund"}, {}
        res = self.stellar.create_claimable_balance(self.seller_secret, account, balance, memo_text="GF-REFUND")
        refund = self.store.create_refund(account, balance, res.get("balance_id"), res["tx_hash"], self.now())
        return 200, {
            "ok": True,
            "refund": {
                "id": refund["id"],
                "account": account,
                "amount_stroops": str(balance),
                "amount_xlm": from_stroops(balance),
                "balance_id": res.get("balance_id"),
                "create_tx_hash": res["tx_hash"],
                "claim_tx_hash": None,
                "status": "created",
                "explorer": f"{EXPLORER_TESTNET}/tx/{res['tx_hash']}",
            },
        }, {}

    def claim_refund(self, refund_id: int, buyer_secret: str) -> tuple[int, dict, dict]:
        refund = self.store.get_refund(refund_id)
        if refund is None:
            return 404, {"error": "unknown_refund"}, {}
        if refund["status"] == "claimed":
            return 409, {"error": "already_claimed"}, {}
        res = self.stellar.claim_claimable_balance(buyer_secret, refund["balance_id"])
        updated = self.store.mark_refund_claimed(refund_id, res["tx_hash"])
        return 200, {
            "ok": True,
            "refund": {
                "id": updated["id"],
                "account": updated["account"],
                "amount_stroops": str(updated["amount_stroops"]),
                "balance_id": updated["balance_id"],
                "create_tx_hash": updated["create_tx_hash"],
                "claim_tx_hash": res["tx_hash"],
                "status": "claimed",
                "explorer": f"{EXPLORER_TESTNET}/tx/{res['tx_hash']}",
            },
        }, {}

    def stats(self) -> dict:
        s = self.store.stats(self.now())
        s["price_call_stroops"] = str(self.prices["call"])
        s["price_express_stroops"] = str(self.prices["express"])
        s["seller"] = self.seller_public
        return s


# ─────────────────────────────────────────────────────────────────────────
# HTTP layer
# ─────────────────────────────────────────────────────────────────────────
class _Handler(BaseHTTPRequestHandler):
    server_version = "GateFlow/0.1"
    protocol_version = "HTTP/1.1"
    gateway: Gateway
    demo = None

    # quiet logs unless GATEFLOW_HTTP_LOG=1
    def log_message(self, fmt, *args):  # noqa: A003
        if os.environ.get("GATEFLOW_HTTP_LOG") == "1":
            super().log_message(fmt, *args)

    def _send_json(self, status: int, body: dict, extra: dict | None = None) -> None:
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def _send_file(self, path: str) -> None:
        try:
            with open(path, "rb") as fh:
                raw = fh.read()
        except OSError:
            self._send_json(404, {"error": "not_found"})
            return
        ctype = mimetypes.guess_type(path)[0] or "application/octet-stream"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _read_json(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return {}
        if length <= 0:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except ValueError:
            return {}

    # ── GET ──────────────────────────────────────────────────────────────
    def do_GET(self):  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        gw = self.gateway

        if path in ("/", "/index.html"):
            self._send_file(os.path.join(STATIC_DIR, "index.html"))
            return
        if path == "/api/health":
            self._send_json(200, {"ok": True, "service": "gateflow", "seller": gw.seller_public,
                                  "price_call_stroops": str(gw.prices["call"])})
            return
        if path in ("/api/premium", "/api/premium-express"):
            kind = "express" if path.endswith("express") else "call"
            status, body, extra = gw.handle_premium(self.headers, kind=kind)
            self._send_json(status, body, extra)
            return
        if path == "/api/stats":
            self._send_json(200, gw.stats())
            return
        if path == "/api/credit":
            acct = (query.get("account") or [""])[0]
            if not StrKey.is_valid_ed25519_public_key(acct):
                self._send_json(400, {"error": "invalid_account"})
                return
            self._send_json(200, {"account": acct, "credit_stroops": str(gw.store.get_credit(acct))})
            return
        if path == "/api/demo/state":
            self._send_json(200, self._demo_state())
            return
        self._send_json(404, {"error": "not_found"})

    # ── POST ─────────────────────────────────────────────────────────────
    def do_POST(self):  # noqa: N802
        path = urllib.parse.urlparse(self.path).path
        gw = self.gateway
        body = self._read_json()

        if path == "/api/admin/sync":
            self._send_json(200, gw.sync_topups())
            return
        if path.startswith("/api/demo/"):
            if self.demo is None:
                self._send_json(403, {"error": "demo_disabled"})
                return
            try:
                if path == "/api/demo/buy":
                    kind = str(body.get("kind") or "call")
                    result = self.demo.buy(kind)
                elif path == "/api/demo/buy-guarded":
                    result = self.demo.guarded_buy()
                elif path == "/api/demo/topup":
                    result = self.demo.topup(body.get("amount_xlm") or "0.5")
                elif path == "/api/demo/credit":
                    result = self.demo.credit_call()
                elif path == "/api/demo/refund":
                    result = self.demo.refund()
                else:
                    self._send_json(404, {"error": "not_found"})
                    return
                status = int(result.pop("_status", 200))
                self._send_json(status, result)
            except Exception as exc:  # noqa: BLE001 - the demo reports errors as JSON
                self._send_json(500, {"error": "demo_error", "detail": f"{type(exc).__name__}: {exc}"})
            return
        self._send_json(404, {"error": "not_found"})

    def _demo_state(self) -> dict:
        gw = self.gateway
        out = {"demo": self.demo is not None, "seller": gw.seller_public,
               "price_call_stroops": str(gw.prices["call"]),
               "price_express_stroops": str(gw.prices["express"]),
               "stats": gw.stats()}
        if self.demo is not None:
            out["buyer"] = self.demo.wallet.public_key
            out["policy"] = self.demo.wallet.policy.to_dict()
            out["credit_stroops"] = str(gw.store.get_credit(self.demo.wallet.public_key))
            out["spent_today_stroops"] = str(self.demo.wallet.spent_today_stroops())
        return out


def make_handler(gateway: Gateway, demo=None):
    attrs = {"gateway": gateway, "demo": demo}
    return type("GateFlowHandler", (_Handler,), attrs)


def serve(gateway: Gateway, host: str = "127.0.0.1", port: int = 8787, demo=None) -> ThreadingHTTPServer:
    httpd = ThreadingHTTPServer((host, port), make_handler(gateway, demo))
    httpd.daemon_threads = True
    return httpd
