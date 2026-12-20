"""Thin wrapper around stellar-sdk for the Stellar testnet operations GateFlow uses.

Everything here talks to the public Horizon testnet endpoint and the public
friendbot — no API keys, no paid services.
"""
from __future__ import annotations

import hashlib
import time
from datetime import datetime, timezone

from stellar_sdk import (
    Asset,
    ClaimPredicate,
    Claimant,
    Keypair,
    Network,
    Server,
    TransactionBuilder,
)
from stellar_sdk.exceptions import NotFoundError

from .amounts import from_stroops, to_stroops
from .net import FRIENDBOT_TESTNET, HORIZON_TESTNET, NETWORK_PASSPHRASE, fund_with_friendbot


class StellarError(RuntimeError):
    pass


def _parse_iso(ts: str) -> float:
    """Horizon timestamps look like 2026-12-20T12:00:00Z."""
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()


class StellarClient:
    """The subset of Stellar operations GateFlow needs (testnet friendly)."""

    def __init__(self, horizon_url: str = HORIZON_TESTNET, network_passphrase: str = NETWORK_PASSPHRASE,
                 friendbot_url: str = FRIENDBOT_TESTNET):
        self.horizon_url = horizon_url
        self.network_passphrase = network_passphrase
        self.friendbot_url = friendbot_url
        self.server = Server(horizon_url=horizon_url)

    # ── accounts ─────────────────────────────────────────────────────────
    def fund(self, address: str) -> dict:
        """Fund a testnet account through friendbot (10,000 XLM)."""
        return fund_with_friendbot(address, url=self.friendbot_url)

    def account_exists(self, address: str) -> bool:
        try:
            self.server.load_account(address)
            return True
        except NotFoundError:
            return False

    def xlm_balance_stroops(self, address: str) -> int:
        acct = self.server.accounts().account_id(address).call()
        for b in acct.get("balances", []):
            if b.get("asset_type") == "native":
                return to_stroops(b["balance"])
        return 0

    # ── payments ─────────────────────────────────────────────────────────
    def send_payment(self, secret: str, destination: str, amount_stroops: int,
                     memo_text: str | None = None, timeout_s: int = 60) -> dict:
        keypair = Keypair.from_secret(secret)
        account = self.server.load_account(keypair.public_key)
        builder = TransactionBuilder(
            source_account=account,
            network_passphrase=self.network_passphrase,
            base_fee=self.server.fetch_base_fee(),
        )
        builder.append_payment_op(
            destination=destination,
            amount=from_stroops(amount_stroops),
            asset=Asset.native(),
        )
        if memo_text:
            builder.add_text_memo(memo_text)
        builder.set_timeout(timeout_s)
        tx = builder.build()
        tx.sign(keypair)
        resp = self.server.submit_transaction(tx)
        return {"tx_hash": resp["hash"], "ledger": resp.get("ledger")}

    def get_transaction(self, tx_hash: str) -> dict | None:
        try:
            rec = self.server.transactions().transaction(tx_hash).call()
        except NotFoundError:
            return None
        return {
            "hash": rec["hash"],
            "successful": bool(rec["successful"]),
            "memo": rec.get("memo"),
            "memo_type": rec.get("memo_type"),
            "source_account": rec.get("source_account"),
            "created_at": rec.get("created_at"),
            "created_at_epoch": _parse_iso(rec["created_at"]) if rec.get("created_at") else None,
            "ledger": rec.get("ledger"),
            "fee_charged": rec.get("fee_charged"),
        }

    def payment_ops(self, tx_hash: str) -> list[dict]:
        """Native XLM payment operations inside a transaction."""
        page = self.server.operations().for_transaction(tx_hash).limit(200).call()
        out = []
        for op in page.get("_embedded", {}).get("records", []):
            if op.get("type") != "payment":
                continue
            out.append({
                "from": op.get("from"),
                "to": op.get("to"),
                "asset_type": op.get("asset_type"),
                "asset_code": op.get("asset_code"),
                "amount": op.get("amount"),
                "amount_stroops": to_stroops(op.get("amount", "0")),
            })
        return out

    def recent_transactions(self, account: str, limit: int = 30) -> list[dict]:
        page = self.server.transactions().for_account(account).order(desc=True).limit(limit).call()
        out = []
        for rec in page.get("_embedded", {}).get("records", []):
            out.append({
                "hash": rec["hash"],
                "successful": bool(rec["successful"]),
                "memo": rec.get("memo"),
                "memo_type": rec.get("memo_type"),
                "source_account": rec.get("source_account"),
                "created_at": rec.get("created_at"),
                "created_at_epoch": _parse_iso(rec["created_at"]) if rec.get("created_at") else None,
                "ledger": rec.get("ledger"),
            })
        return out

    # ── claimable balances (refunds) ─────────────────────────────────────
    def create_claimable_balance(self, secret: str, claimant: str, amount_stroops: int,
                                 memo_text: str | None = None, timeout_s: int = 60) -> dict:
        """Lock `amount` so only `claimant` can take it (unconditional claim predicate)."""
        keypair = Keypair.from_secret(secret)
        account = self.server.load_account(keypair.public_key)
        builder = TransactionBuilder(
            source_account=account,
            network_passphrase=self.network_passphrase,
            base_fee=self.server.fetch_base_fee(),
        )
        builder.append_create_claimable_balance_op(
            asset=Asset.native(),
            amount=from_stroops(amount_stroops),
            claimants=[Claimant(destination=claimant, predicate=ClaimPredicate.predicate_unconditional())],
        )
        if memo_text:
            builder.add_text_memo(memo_text)
        builder.set_timeout(timeout_s)
        tx = builder.build()
        tx.sign(keypair)
        resp = self.server.submit_transaction(tx)

        balance_id = self._find_claimable_balance(keypair.public_key, claimant, amount_stroops)
        return {"tx_hash": resp["hash"], "balance_id": balance_id, "ledger": resp.get("ledger")}

    def _find_claimable_balance(self, sponsor: str, claimant: str, amount_stroops: int) -> str | None:
        page = self.server.claimable_balances().for_sponsor(sponsor).order(desc=True).limit(20).call()
        for rec in page.get("_embedded", {}).get("records", []):
            try:
                amt = to_stroops(rec.get("amount", "0"))
            except ValueError:
                continue
            claimants = [c.get("destination") for c in rec.get("claimants", [])]
            if amt == int(amount_stroops) and claimant in claimants:
                return rec["id"]
        return None

    def get_claimable_balance(self, balance_id: str) -> dict | None:
        try:
            rec = self.server.claimable_balances().claimable_balance(balance_id).call()
        except NotFoundError:
            return None
        return {"id": rec["id"], "amount": rec.get("amount"), "sponsor": rec.get("sponsor"),
                "claimants": [c.get("destination") for c in rec.get("claimants", [])]}

    def claim_claimable_balance(self, secret: str, balance_id: str, timeout_s: int = 60) -> dict:
        keypair = Keypair.from_secret(secret)
        account = self.server.load_account(keypair.public_key)
        builder = TransactionBuilder(
            source_account=account,
            network_passphrase=self.network_passphrase,
            base_fee=self.server.fetch_base_fee(),
        )
        builder.append_claim_claimable_balance_op(balance_id=balance_id)
        builder.set_timeout(timeout_s)
        tx = builder.build()
        tx.sign(keypair)
        resp = self.server.submit_transaction(tx)
        return {"tx_hash": resp["hash"], "ledger": resp.get("ledger")}

    # ── premium content source ───────────────────────────────────────────
    def latest_ledger(self) -> dict:
        page = self.server.ledgers().order(desc=True).limit(1).call()
        rec = page["_embedded"]["records"][0]
        return {
            "sequence": rec.get("sequence"),
            "closed_at": rec.get("closed_at"),
            "protocol_version": rec.get("protocol_version"),
            "base_fee_in_stroops": rec.get("base_fee_in_stroops"),
            "base_reserve_in_stroops": rec.get("base_reserve_in_stroops"),
            "max_tx_set_size": rec.get("max_tx_set_size"),
            "total_coins": rec.get("total_coins"),
            "hash": rec.get("hash"),
        }


def fake_tx_hash(seed: str) -> str:
    """Deterministic 64-hex helper used by tests and docs."""
    return hashlib.sha256(seed.encode()).hexdigest()


def utc_iso(epoch: float | None = None) -> str:
    return datetime.fromtimestamp(time.time() if epoch is None else epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
