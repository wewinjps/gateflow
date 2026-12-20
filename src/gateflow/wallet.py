"""AgentWallet — the payer side of GateFlow.

An AI agent that holds a Stellar account should not be able to drain it when it
misreads a 402 challenge. The wallet enforces a small policy before it signs
anything:

  * per-call cap      — no single invoice may exceed it
  * daily cap         — total signed out today may not exceed it
  * destination allow list — pay only sellers the operator approved
  * invoice sanity    — memo prefix, asset, expiry, amount > 0

The daily spend is persisted to a small JSON file so restarts keep the budget.
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field

from stellar_sdk import Keypair, StrKey

from .amounts import to_stroops
from .store import MEMO_CALL_PREFIX

MEMO_TOPUP = "GF-TOP"
X_PAYMENT = "X-GateFlow-Payment"
X_ACCOUNT = "X-GateFlow-Account"


class PolicyError(RuntimeError):
    """The wallet refused to sign because of its spending policy."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message

    def __str__(self) -> str:  # pragma: no cover - trivial
        return f"{self.code}: {self.message}"


@dataclass
class Policy:
    per_call_cap_stroops: int = to_stroops("0.05")     # 0.05 XLM per request
    daily_cap_stroops: int = to_stroops("1.0")         # 1 XLM per UTC day
    allowlist: set[str] = field(default_factory=set)   # seller account IDs

    def to_dict(self) -> dict:
        return {
            "per_call_cap_stroops": self.per_call_cap_stroops,
            "daily_cap_stroops": self.daily_cap_stroops,
            "allowlist": sorted(self.allowlist),
        }


class AgentWallet:
    def __init__(self, stellar, secret: str, policy: Policy, state_path: str | None = None,
                 now=None):
        self.stellar = stellar
        self.secret = secret
        self.keypair = Keypair.from_secret(secret)
        self.public_key = self.keypair.public_key
        self.policy = policy
        self.state_path = state_path
        self._now = now or time.time
        self._state = self._load_state()

    # ── persisted daily budget ───────────────────────────────────────────
    def _today(self) -> str:
        return time.strftime("%Y-%m-%d", time.gmtime(self._now()))

    def _load_state(self) -> dict:
        if self.state_path and os.path.exists(self.state_path):
            try:
                with open(self.state_path, encoding="utf-8") as fh:
                    data = json.load(fh)
                if isinstance(data, dict):
                    return data
            except (OSError, ValueError):
                pass
        return {"day": self._today(), "spent_stroops": 0}

    def _save_state(self) -> None:
        if self.state_path:
            os.makedirs(os.path.dirname(os.path.abspath(self.state_path)), exist_ok=True)
            with open(self.state_path, "w", encoding="utf-8") as fh:
                json.dump(self._state, fh)

    def _roll_day(self) -> None:
        if self._state.get("day") != self._today():
            self._state = {"day": self._today(), "spent_stroops": 0}
            self._save_state()

    def spent_today_stroops(self) -> int:
        self._roll_day()
        return int(self._state.get("spent_stroops", 0))

    def remaining_today_stroops(self) -> int:
        return max(0, self.policy.daily_cap_stroops - self.spent_today_stroops())

    # ── policy guard ─────────────────────────────────────────────────────
    def check_challenge(self, challenge: dict) -> dict:
        """Validate a 402 challenge against the policy. Returns the parsed invoice."""
        inv = (challenge or {}).get("invoice") if isinstance(challenge, dict) else None
        if not isinstance(inv, dict):
            raise PolicyError("bad_challenge", "response has no invoice object")

        memo = str(inv.get("memo") or "")
        if not memo.startswith(MEMO_CALL_PREFIX):
            raise PolicyError("bad_memo", f"memo {memo!r} is not a GateFlow invoice memo")

        pay_to = str(inv.get("pay_to") or "")
        if not StrKey.is_valid_ed25519_public_key(pay_to):
            raise PolicyError("bad_destination", "pay_to is not a valid Stellar account")
        if self.policy.allowlist and pay_to not in self.policy.allowlist:
            raise PolicyError("destination_not_allowed", f"{pay_to[:8]}… is not on the allow list")

        asset = str(inv.get("asset") or "XLM").upper()
        if asset != "XLM":
            raise PolicyError("unsupported_asset", f"asset {asset} is not supported by this wallet")

        try:
            amount = int(inv.get("amount_stroops"))
        except (TypeError, ValueError):
            raise PolicyError("bad_amount", "amount_stroops is missing or not an integer")
        if amount <= 0:
            raise PolicyError("bad_amount", "amount must be positive")
        if amount > self.policy.per_call_cap_stroops:
            raise PolicyError(
                "per_call_cap_exceeded",
                f"invoice asks {amount} stroops, per-call cap is {self.policy.per_call_cap_stroops}",
            )

        expires_at = inv.get("expires_at") or inv.get("expires_at_epoch")
        if isinstance(expires_at, (int, float)):
            if float(expires_at) < self._now():
                raise PolicyError("invoice_expired", "the invoice has expired")
        elif isinstance(expires_at, str) and expires_at:
            # ISO-8601 UTC, e.g. 2026-12-20T12:34:56Z
            try:
                from datetime import datetime
                epoch = datetime.fromisoformat(expires_at.replace("Z", "+00:00")).timestamp()
            except ValueError:
                raise PolicyError("bad_expiry", f"cannot parse expires_at {expires_at!r}")
            if epoch < self._now():
                raise PolicyError("invoice_expired", "the invoice has expired")

        if self.spent_today_stroops() + amount > self.policy.daily_cap_stroops:
            raise PolicyError(
                "daily_cap_exceeded",
                f"spent {self.spent_today_stroops()} + {amount} > daily cap {self.policy.daily_cap_stroops}",
            )
        return inv

    # ── signing ──────────────────────────────────────────────────────────
    def pay_challenge(self, challenge: dict) -> dict:
        """Check the policy, pay the invoice on Stellar, return the payment result."""
        inv = self.check_challenge(challenge)
        result = self.stellar.send_payment(
            self.secret, inv["pay_to"], int(inv["amount_stroops"]), memo_text=inv["memo"]
        )
        self._roll_day()
        self._state["spent_stroops"] = self.spent_today_stroops() + int(inv["amount_stroops"])
        self._save_state()
        return {"tx_hash": result["tx_hash"], "ledger": result.get("ledger"),
                "invoice_id": inv.get("id"), "amount_stroops": int(inv["amount_stroops"]),
                "memo": inv["memo"]}

    def top_up(self, seller: str, amount_stroops: int) -> dict:
        """Prepay credit: payment to the seller with the GF-TOP memo."""
        if self.policy.allowlist and seller not in self.policy.allowlist:
            raise PolicyError("destination_not_allowed", f"{seller[:8]}… is not on the allow list")
        if int(amount_stroops) <= 0:
            raise PolicyError("bad_amount", "top-up must be positive")
        if self.spent_today_stroops() + int(amount_stroops) > self.policy.daily_cap_stroops:
            raise PolicyError(
                "daily_cap_exceeded",
                f"top-up {amount_stroops} would exceed the daily cap {self.policy.daily_cap_stroops}",
            )
        res = self.stellar.send_payment(self.secret, seller, int(amount_stroops), memo_text=MEMO_TOPUP)
        self._roll_day()
        self._state["spent_stroops"] = self.spent_today_stroops() + int(amount_stroops)
        self._save_state()
        return {"tx_hash": res["tx_hash"], "ledger": res.get("ledger"), "amount_stroops": int(amount_stroops)}

    def claim_refund(self, balance_id: str) -> dict:
        res = self.stellar.claim_claimable_balance(self.secret, balance_id)
        return {"tx_hash": res["tx_hash"], "ledger": res.get("ledger"), "balance_id": balance_id}
