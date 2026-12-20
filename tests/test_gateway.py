from gateflow.amounts import to_stroops
from gateflow.wallet import X_ACCOUNT, X_PAYMENT


def _challenge(gateway, kind="call"):
    status, body, _ = gateway.handle_premium({}, kind=kind)
    assert status == 402
    return body


def test_unpaid_request_returns_402_challenge(gateway, keys):
    status, body, headers = gateway.handle_premium({})
    assert status == 402
    assert body["error"] == "payment_required"
    inv = body["invoice"]
    assert inv["pay_to"] == keys["seller"].public_key
    assert inv["amount_stroops"] == str(to_stroops("0.01"))
    assert inv["memo"].startswith("GF1:")
    assert inv["network"] == "testnet"
    assert headers == {}


def test_full_payment_flow(gateway, fake, keys, store, clock):
    ch = _challenge(gateway)
    inv = ch["invoice"]
    tx_hash = fake.add_transaction(keys["buyer"].public_key, keys["seller"].public_key,
                                   int(inv["amount_stroops"]), inv["memo"])
    status, body, headers = gateway.handle_premium({X_PAYMENT: tx_hash})
    assert status == 200
    assert body["ok"] is True
    assert body["receipt"]["invoice_id"] == inv["id"]
    assert body["receipt"]["tx_hash"] == tx_hash
    assert headers["X-GateFlow-Receipt"] == inv["id"]
    assert body["data"]["ledger"]["sequence"] == 6348999
    assert store.get_invoice(inv["id"])["status"] == "paid"


def test_replay_is_rejected(gateway, fake, keys):
    ch = _challenge(gateway)
    inv = ch["invoice"]
    tx_hash = fake.add_transaction(keys["buyer"].public_key, keys["seller"].public_key,
                                   int(inv["amount_stroops"]), inv["memo"])
    assert gateway.handle_premium({X_PAYMENT: tx_hash})[0] == 200
    # same tx again -> 409
    assert gateway.handle_premium({X_PAYMENT: tx_hash})[0] == 409
    # same tx for a second invoice -> still 409 (tx was consumed)
    ch2 = _challenge(gateway)
    status, body, _ = gateway.handle_premium({X_PAYMENT: tx_hash})
    assert status == 409 and body["error"] == "payment_already_used"


def test_wrong_memo_amount_and_state(gateway, fake, keys, clock):
    ch = _challenge(gateway)
    inv = ch["invoice"]

    # wrong memo
    tx_bad_memo = fake.add_transaction(keys["buyer"].public_key, keys["seller"].public_key,
                                       int(inv["amount_stroops"]), "GF1:000000000000")
    status, body, _ = gateway.handle_premium({X_PAYMENT: tx_bad_memo})
    assert status == 402 and body["error"] == "unknown_invoice"

    # not an invoice memo at all
    tx_plain = fake.add_transaction(keys["buyer"].public_key, keys["seller"].public_key,
                                    int(inv["amount_stroops"]), "hello")
    status, body, _ = gateway.handle_premium({X_PAYMENT: tx_plain})
    assert status == 402 and body["error"] == "memo_not_invoice"

    # too little money
    tx_low = fake.add_transaction(keys["buyer"].public_key, keys["seller"].public_key,
                                  to_stroops("0.005"), inv["memo"])
    status, body, _ = gateway.handle_premium({X_PAYMENT: tx_low})
    assert status == 402 and body["error"] == "amount_too_low"

    # failed transaction
    tx_fail = fake.add_transaction(keys["buyer"].public_key, keys["seller"].public_key,
                                   int(inv["amount_stroops"]), inv["memo"], successful=False)
    status, body, _ = gateway.handle_premium({X_PAYMENT: tx_fail})
    assert status == 402 and body["error"] == "payment_failed"

    # unknown tx hash
    status, body, _ = gateway.handle_premium({X_PAYMENT: "ab" * 32})
    assert status == 402 and body["error"] == "payment_not_found"

    # malformed hash
    status, body, _ = gateway.handle_premium({X_PAYMENT: "not-a-hash"})
    assert status == 400 and body["error"] == "invalid_tx_hash"


def test_expired_invoice_rejected(gateway, fake, keys, clock):
    ch = _challenge(gateway)
    inv = ch["invoice"]
    clock.advance(400)  # past expiry + grace
    tx_hash = fake.add_transaction(keys["buyer"].public_key, keys["seller"].public_key,
                                   int(inv["amount_stroops"]), inv["memo"])
    status, body, _ = gateway.handle_premium({X_PAYMENT: tx_hash})
    assert status == 402 and body["error"] == "invoice_expired"


def test_kind_mismatch(gateway, fake, keys):
    ch = _challenge(gateway, kind="express")
    inv = ch["invoice"]
    tx_hash = fake.add_transaction(keys["buyer"].public_key, keys["seller"].public_key,
                                   int(inv["amount_stroops"]), inv["memo"])
    status, body, _ = gateway.handle_premium({X_PAYMENT: tx_hash}, kind="call")
    assert status == 402 and body["error"] == "invoice_kind_mismatch"


def test_prepaid_credit_flow(gateway, store, keys, clock):
    acct = keys["buyer"].public_key
    store.add_credit(acct, to_stroops("0.5"), clock())
    status, body, headers = gateway.handle_premium({X_ACCOUNT: acct})
    assert status == 200
    assert body["receipt"]["method"] == "prepaid_credit"
    assert body["receipt"]["credit_balance_stroops"] == str(to_stroops("0.49"))
    assert headers["X-GateFlow-Credit-Balance"] == str(to_stroops("0.49"))

    # insufficient credit -> 402
    store.spend_credit(acct, store.get_credit(acct), clock())
    status, body, _ = gateway.handle_premium({X_ACCOUNT: acct})
    assert status == 402 and body["error"] == "insufficient_credit"
    assert body["credit_balance_stroops"] == "0"


def test_sync_topups_credits_once(gateway, fake, keys, store, clock):
    tx_hash = fake.add_transaction(keys["buyer"].public_key, keys["seller"].public_key,
                                   to_stroops("0.5"), "GF-TOP")
    res = gateway.sync_topups()
    assert res["count"] == 1
    assert res["credited"][0]["tx_hash"] == tx_hash
    assert store.get_credit(keys["buyer"].public_key) == to_stroops("0.5")
    # syncing again does not double credit
    assert gateway.sync_topups()["count"] == 0
    assert store.get_credit(keys["buyer"].public_key) == to_stroops("0.5")


def test_refund_and_claim(gateway, fake, keys, store, clock):
    acct = keys["buyer"].public_key
    store.add_credit(acct, to_stroops("0.48"), clock())
    status, body, _ = gateway.refund(acct)
    assert status == 200
    refund = body["refund"]
    assert refund["amount_stroops"] == str(to_stroops("0.48"))
    assert refund["balance_id"]
    assert store.get_credit(acct) == 0

    status2, body2, _ = gateway.claim_refund(refund["id"], keys["buyer"].secret)
    assert status2 == 200
    assert body2["refund"]["status"] == "claimed"
    assert body2["refund"]["claim_tx_hash"]
    assert fake.balances[refund["balance_id"]]["claimed"] is True
    # claiming again is refused
    assert gateway.claim_refund(refund["id"], keys["buyer"].secret)[0] == 409
    # no credit left to refund
    assert gateway.refund(acct)[0] == 400


def test_premium_content_degrades_honestly(gateway, fake):
    fake.fail_latest_ledger = True
    content = gateway.premium_content()
    assert content["ledger"] is None
    assert content["upstream_error"] == "RuntimeError"


def test_stats_shape(gateway, fake, keys, clock):
    ch = _challenge(gateway)
    inv = ch["invoice"]
    tx_sh = fake.add_transaction(keys["buyer"].public_key, keys["seller"].public_key,
                                 int(inv["amount_stroops"]), inv["memo"])
    gateway.handle_premium({X_PAYMENT: tx_sh})
    s = gateway.stats()
    assert s["paid_calls"] == 1
    assert s["paid_volume_stroops"] == to_stroops("0.01")
    assert s["seller"] == keys["seller"].public_key
