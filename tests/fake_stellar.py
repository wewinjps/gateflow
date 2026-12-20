"""Offline doubles for the Stellar client and the clock (no network in tests)."""
from __future__ import annotations

import hashlib
from datetime import datetime, timezone

from stellar_sdk import Keypair

from gateflow.amounts import from_stroops

BASE_TIME = 1_800_000_000.0  # arbitrary fixed epoch for deterministic tests


class FakeClock:
    def __init__(self, t: float = BASE_TIME):
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


class FakeStellar:
    """In-memory stand-in for gateflow.stellar.StellarClient."""

    def __init__(self, clock: FakeClock):
        self.clock = clock
        self.txs: dict[str, dict] = {}
        self.ops: dict[str, list] = {}
        self.balances: dict[str, dict] = {}
        self._n = 0
        self.fail_latest_ledger = False

    # ── helpers ─────────────────────────────────────────────────────────
    def _hash(self, seed: str) -> str:
        self._n += 1
        return hashlib.sha256(f"{seed}-{self._n}".encode()).hexdigest()

    def _iso(self, epoch: float) -> str:
        return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def add_transaction(self, source: str, destination: str | None, amount_stroops: int,
                        memo_text: str | None = None, successful: bool = True,
                        created_at_epoch: float | None = None) -> str:
        tx_hash = self._hash("tx")
        epoch = self.clock() if created_at_epoch is None else created_at_epoch
        self.txs[tx_hash] = {
            "hash": tx_hash, "successful": successful, "memo": memo_text,
            "memo_type": "text" if memo_text else "none", "source_account": source,
            "created_at": self._iso(epoch), "created_at_epoch": epoch, "ledger": 1000 + self._n,
            "fee_charged": "100",
        }
        self.ops[tx_hash] = ([{
            "from": source, "to": destination, "asset_type": "native", "asset_code": None,
            "amount": from_stroops(amount_stroops), "amount_stroops": int(amount_stroops),
        }] if destination else [])
        return tx_hash

    # ── StellarClient interface ─────────────────────────────────────────
    def fund(self, address: str) -> dict:
        return {"hash": self._hash("fund")}

    def send_payment(self, secret: str, destination: str, amount_stroops: int,
                     memo_text: str | None = None, timeout_s: int = 60) -> dict:
        source = Keypair.from_secret(secret).public_key
        tx_hash = self.add_transaction(source, destination, amount_stroops, memo_text)
        return {"tx_hash": tx_hash, "ledger": self.txs[tx_hash]["ledger"]}

    def get_transaction(self, tx_hash: str) -> dict | None:
        return self.txs.get(tx_hash)

    def payment_ops(self, tx_hash: str) -> list:
        return self.ops.get(tx_hash, [])

    def recent_transactions(self, account: str, limit: int = 30) -> list:
        out = [t for t in self.txs.values()
               if t["source_account"] == account or any(o["to"] == account for o in self.ops.get(t["hash"], []))]
        out.sort(key=lambda t: (t["created_at_epoch"], t["ledger"]), reverse=True)
        return out[:limit]

    def latest_ledger(self) -> dict:
        if self.fail_latest_ledger:
            raise RuntimeError("horizon unavailable")
        return {"sequence": 6348999, "closed_at": self._iso(self.clock()), "protocol_version": 23,
                "base_fee_in_stroops": 100, "base_reserve_in_stroops": 5000000,
                "max_tx_set_size": 100, "total_coins": "105443902087.3472865", "hash": "ab" * 32}

    def create_claimable_balance(self, secret: str, claimant: str, amount_stroops: int,
                                 memo_text: str | None = None, timeout_s: int = 60) -> dict:
        tx_hash = self._hash("cb")
        balance_id = "00000000" + f"{self._n:056x}"
        self.balances[balance_id] = {"id": balance_id, "amount": from_stroops(amount_stroops),
                                     "claimant": claimant, "claimed": False, "tx_hash": tx_hash,
                                     "sponsor": Keypair.from_secret(secret).public_key}
        return {"tx_hash": tx_hash, "balance_id": balance_id, "ledger": 1000 + self._n}

    def claim_claimable_balance(self, secret: str, balance_id: str, timeout_s: int = 60) -> dict:
        bal = self.balances.get(balance_id)
        if bal is None:
            raise KeyError(f"unknown balance {balance_id}")
        if bal["claimed"]:
            raise RuntimeError("balance already claimed")
        bal["claimed"] = True
        bal["claimed_by"] = Keypair.from_secret(secret).public_key
        return {"tx_hash": self._hash("claim"), "ledger": 1000 + self._n}

    def get_claimable_balance(self, balance_id: str) -> dict | None:
        return self.balances.get(balance_id)
