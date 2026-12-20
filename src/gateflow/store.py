"""SQLite store for GateFlow: invoices, used tx hashes, prepaid credits, refunds.

One connection guarded by a lock — the demo gateway runs a threaded HTTP server.
"""
from __future__ import annotations

import secrets
import sqlite3
import threading
import time
from typing import Optional

MEMO_CALL_PREFIX = "GF1:"


class StoreError(RuntimeError):
    pass


class ReplayError(StoreError):
    """The same Stellar transaction was presented more than once."""


class InvoiceStateError(StoreError):
    """The invoice is not in a state that allows the operation."""


class Store:
    def __init__(self, path: str = ":memory:"):
        self.path = path
        self._lock = threading.RLock()
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        with self._lock:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._init_schema()

    # ── schema ────────────────────────────────────────────────────────────
    def _init_schema(self) -> None:
        self._db.executescript(
            """
            CREATE TABLE IF NOT EXISTS invoices (
                id             TEXT PRIMARY KEY,
                memo           TEXT UNIQUE NOT NULL,
                amount_stroops INTEGER NOT NULL,
                asset          TEXT NOT NULL DEFAULT 'XLM',
                kind           TEXT NOT NULL DEFAULT 'call',
                created_at     REAL NOT NULL,
                expires_at     REAL NOT NULL,
                status         TEXT NOT NULL DEFAULT 'pending',
                tx_hash        TEXT,
                paid_at        REAL
            );
            CREATE TABLE IF NOT EXISTS used_tx (
                tx_hash    TEXT PRIMARY KEY,
                invoice_id TEXT NOT NULL,
                at         REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS credits (
                account    TEXT PRIMARY KEY,
                stroops    INTEGER NOT NULL DEFAULT 0,
                updated_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS topups (
                tx_hash        TEXT PRIMARY KEY,
                account        TEXT NOT NULL,
                amount_stroops INTEGER NOT NULL,
                at             REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS refunds (
                id             INTEGER PRIMARY KEY AUTOINCREMENT,
                account        TEXT NOT NULL,
                amount_stroops INTEGER NOT NULL,
                balance_id     TEXT,
                create_tx_hash TEXT,
                claim_tx_hash  TEXT,
                status         TEXT NOT NULL,
                created_at     REAL NOT NULL
            );
            """
        )
        self._db.commit()

    # ── invoices ──────────────────────────────────────────────────────────
    def create_invoice(self, amount_stroops: int, ttl_s: float, now: float, kind: str = "call") -> dict:
        if int(amount_stroops) <= 0:
            raise ValueError("amount_stroops must be positive")
        invoice_id = secrets.token_hex(6)  # 12 hex chars
        memo = f"{MEMO_CALL_PREFIX}{invoice_id}"  # 16 chars, Stellar text memo limit is 28 bytes
        with self._lock:
            self._db.execute(
                "INSERT INTO invoices (id, memo, amount_stroops, asset, kind, created_at, expires_at, status)"
                " VALUES (?, ?, ?, 'XLM', ?, ?, ?, 'pending')",
                (invoice_id, memo, int(amount_stroops), kind, float(now), float(now) + float(ttl_s)),
            )
            self._db.commit()
        return self.get_invoice(invoice_id)  # type: ignore[return-value]

    def get_invoice(self, invoice_id: str) -> Optional[dict]:
        with self._lock:
            row = self._db.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
        return dict(row) if row else None

    def get_invoice_by_memo(self, memo: str) -> Optional[dict]:
        with self._lock:
            row = self._db.execute("SELECT * FROM invoices WHERE memo = ?", (memo,)).fetchone()
        return dict(row) if row else None

    def is_used_tx(self, tx_hash: str) -> bool:
        with self._lock:
            row = self._db.execute("SELECT 1 FROM used_tx WHERE tx_hash = ?", (tx_hash,)).fetchone()
        return row is not None

    def mark_paid(self, invoice_id: str, tx_hash: str, now: float) -> dict:
        """Settle an invoice with a tx hash. Atomic; rejects replays and double settlement."""
        with self._lock:
            inv = self.get_invoice(invoice_id)
            if inv is None:
                raise InvoiceStateError(f"unknown invoice {invoice_id}")
            if inv["status"] != "pending":
                raise InvoiceStateError(f"invoice {invoice_id} is {inv['status']}")
            if self.is_used_tx(tx_hash):
                raise ReplayError(f"tx {tx_hash} was already used for another invoice")
            self._db.execute(
                "UPDATE invoices SET status = 'paid', tx_hash = ?, paid_at = ? WHERE id = ? AND status = 'pending'",
                (tx_hash, float(now), invoice_id),
            )
            self._db.execute(
                "INSERT INTO used_tx (tx_hash, invoice_id, at) VALUES (?, ?, ?)",
                (tx_hash, invoice_id, float(now)),
            )
            self._db.commit()
        return self.get_invoice(invoice_id)  # type: ignore[return-value]

    def expire_stale(self, now: float) -> int:
        with self._lock:
            cur = self._db.execute(
                "UPDATE invoices SET status = 'expired' WHERE status = 'pending' AND expires_at < ?",
                (float(now),),
            )
            self._db.commit()
        return cur.rowcount

    # ── prepaid credits ──────────────────────────────────────────────────
    def get_credit(self, account: str) -> int:
        with self._lock:
            row = self._db.execute("SELECT stroops FROM credits WHERE account = ?", (account,)).fetchone()
        return int(row["stroops"]) if row else 0

    def add_credit(self, account: str, stroops: int, now: float) -> int:
        if int(stroops) <= 0:
            raise ValueError("credit must be positive")
        with self._lock:
            self._db.execute(
                "INSERT INTO credits (account, stroops, updated_at) VALUES (?, ?, ?)"
                " ON CONFLICT(account) DO UPDATE SET stroops = stroops + excluded.stroops, updated_at = excluded.updated_at",
                (account, int(stroops), float(now)),
            )
            self._db.commit()
        return self.get_credit(account)

    def spend_credit(self, account: str, stroops: int, now: float) -> Optional[int]:
        """Deduct `stroops` if the balance covers it. Returns the new balance or None."""
        with self._lock:
            bal = self.get_credit(account)
            if bal < int(stroops):
                return None
            self._db.execute(
                "UPDATE credits SET stroops = ?, updated_at = ? WHERE account = ?",
                (bal - int(stroops), float(now), account),
            )
            self._db.commit()
        return bal - int(stroops)

    def topup_exists(self, tx_hash: str) -> bool:
        with self._lock:
            row = self._db.execute("SELECT 1 FROM topups WHERE tx_hash = ?", (tx_hash,)).fetchone()
        return row is not None

    def record_topup(self, tx_hash: str, account: str, amount_stroops: int, now: float) -> bool:
        """Record a top-up payment exactly once. Returns True if newly credited."""
        with self._lock:
            cur = self._db.execute(
                "INSERT OR IGNORE INTO topups (tx_hash, account, amount_stroops, at) VALUES (?, ?, ?, ?)",
                (tx_hash, account, int(amount_stroops), float(now)),
            )
            if cur.rowcount == 1:
                self.add_credit(account, int(amount_stroops), now)
                self._db.commit()
                return True
            self._db.commit()
            return False

    # ── refunds (claimable balance) ──────────────────────────────────────
    def create_refund(self, account: str, amount_stroops: int, balance_id: str, create_tx_hash: str, now: float) -> dict:
        with self._lock:
            cur = self._db.execute(
                "INSERT INTO refunds (account, amount_stroops, balance_id, create_tx_hash, status, created_at)"
                " VALUES (?, ?, ?, ?, 'created', ?)",
                (account, int(amount_stroops), balance_id, create_tx_hash, float(now)),
            )
            refund_id = cur.lastrowid
            self._db.execute(
                "UPDATE credits SET stroops = 0, updated_at = ? WHERE account = ?",
                (float(now), account),
            )
            self._db.commit()
        return self.get_refund(int(refund_id))  # type: ignore[arg-type]

    def get_refund(self, refund_id: int) -> Optional[dict]:
        with self._lock:
            row = self._db.execute("SELECT * FROM refunds WHERE id = ?", (refund_id,)).fetchone()
        return dict(row) if row else None

    def mark_refund_claimed(self, refund_id: int, claim_tx_hash: str) -> dict:
        with self._lock:
            self._db.execute(
                "UPDATE refunds SET status = 'claimed', claim_tx_hash = ? WHERE id = ?",
                (claim_tx_hash, refund_id),
            )
            self._db.commit()
        return self.get_refund(refund_id)  # type: ignore[return-value]

    # ── stats ────────────────────────────────────────────────────────────
    def stats(self, now: Optional[float] = None) -> dict:
        now = time.time() if now is None else now
        with self._lock:
            inv = self._db.execute(
                "SELECT status, COUNT(*) AS n, COALESCE(SUM(amount_stroops), 0) AS total FROM invoices GROUP BY status"
            ).fetchall()
            paid = self._db.execute(
                "SELECT COUNT(*) AS n, COALESCE(SUM(amount_stroops), 0) AS total FROM invoices WHERE status = 'paid'"
            ).fetchone()
            credits = self._db.execute("SELECT COALESCE(SUM(stroops), 0) AS total FROM credits").fetchone()
            topups = self._db.execute("SELECT COUNT(*) AS n, COALESCE(SUM(amount_stroops), 0) AS total FROM topups").fetchone()
            refunds = self._db.execute("SELECT COUNT(*) AS n, COALESCE(SUM(amount_stroops), 0) AS total FROM refunds").fetchone()
        by_status = {r["status"]: {"count": r["n"], "stroops": r["total"]} for r in inv}
        return {
            "invoices_by_status": by_status,
            "paid_calls": paid["n"],
            "paid_volume_stroops": int(paid["total"]),
            "credit_outstanding_stroops": int(credits["total"]),
            "topups": {"count": topups["n"], "volume_stroops": int(topups["total"])},
            "refunds": {"count": refunds["n"], "volume_stroops": int(refunds["total"])},
            "as_of": now,
        }

    def close(self) -> None:
        with self._lock:
            self._db.close()
