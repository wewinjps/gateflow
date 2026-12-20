import pytest

from gateflow.amounts import STROOPS_PER_XLM, from_stroops, to_stroops, xlm
from gateflow.store import InvoiceStateError, ReplayError, Store


def test_amount_conversion():
    assert STROOPS_PER_XLM == 10_000_000
    assert to_stroops("0.01") == 100_000
    assert to_stroops(1) == 10_000_000
    assert from_stroops(100_000) == "0.0100000"
    assert xlm(100_000) == "0.01"
    assert xlm(5_000_000) == "0.5"
    with pytest.raises(ValueError):
        to_stroops("-1")


def test_invoice_lifecycle(store, clock):
    inv = store.create_invoice(100_000, 300, clock(), kind="call")
    assert len(inv["id"]) == 12
    assert inv["memo"] == f"GF1:{inv['id']}"
    assert inv["status"] == "pending"
    assert store.get_invoice_by_memo(inv["memo"])["id"] == inv["id"]
    assert store.is_used_tx("ab" * 32) is False

    tx = "cd" * 32
    paid = store.mark_paid(inv["id"], tx, clock())
    assert paid["status"] == "paid" and paid["tx_hash"] == tx
    assert store.is_used_tx(tx) is True

    # double settlement of the same invoice is refused
    with pytest.raises(InvoiceStateError):
        store.mark_paid(inv["id"], "ef" * 32, clock())
    # the same tx may not settle a second invoice (replay protection)
    inv2 = store.create_invoice(100_000, 300, clock())
    with pytest.raises(ReplayError):
        store.mark_paid(inv2["id"], tx, clock())


def test_expire_stale(store, clock):
    inv = store.create_invoice(100_000, 60, clock())
    clock.advance(61)
    assert store.expire_stale(clock()) == 1
    assert store.get_invoice(inv["id"])["status"] == "expired"


def test_credit_and_topup_dedupe(store, clock):
    acct = "G" + "A" * 55
    assert store.get_credit(acct) == 0
    assert store.add_credit(acct, 5_000_000, clock()) == 5_000_000
    assert store.spend_credit(acct, 100_000, clock()) == 4_900_000
    assert store.spend_credit(acct, 9_999_999, clock()) is None
    assert store.get_credit(acct) == 4_900_000

    tx = "11" * 32
    assert store.record_topup(tx, acct, 5_000_000, clock()) is True
    assert store.record_topup(tx, acct, 5_000_000, clock()) is False  # same tx, no double credit
    assert store.get_credit(acct) == 9_900_000


def test_refund_records(store, clock):
    acct = "G" + "B" * 55
    store.add_credit(acct, 4_800_000, clock())
    refund = store.create_refund(acct, 4_800_000, "bal-1", "aa" * 32, clock())
    assert refund["status"] == "created"
    assert store.get_credit(acct) == 0
    claimed = store.mark_refund_claimed(refund["id"], "bb" * 32)
    assert claimed["status"] == "claimed" and claimed["claim_tx_hash"] == "bb" * 32


def test_stats(store, clock):
    inv = store.create_invoice(100_000, 300, clock())
    store.mark_paid(inv["id"], "aa" * 32, clock())
    store.create_invoice(100_000, 300, clock())
    s = store.stats(clock())
    assert s["paid_calls"] == 1
    assert s["paid_volume_stroops"] == 100_000
    assert s["invoices_by_status"]["paid"]["count"] == 1
    assert s["invoices_by_status"]["pending"]["count"] == 1
