import copy

import pytest

from gateflow.amounts import to_stroops
from gateflow.wallet import AgentWallet, Policy, PolicyError


def _challenge(gateway, kind="call"):
    status, body, _ = gateway.handle_premium({}, kind=kind)
    assert status == 402
    return body


def test_check_challenge_accepts_valid_invoice(gateway, wallet):
    inv = wallet.check_challenge(_challenge(gateway))
    assert inv["amount_stroops"] == "100000"


def test_per_call_cap_blocks_express_invoice(gateway, wallet):
    ch = _challenge(gateway, kind="express")  # 1 XLM
    with pytest.raises(PolicyError) as exc:
        wallet.check_challenge(ch)
    assert exc.value.code == "per_call_cap_exceeded"


def test_destination_allowlist(gateway, wallet):
    from stellar_sdk import Keypair
    stranger = Keypair.random().public_key  # a valid account that is not on the allow list
    ch = copy.deepcopy(_challenge(gateway))
    ch["invoice"]["pay_to"] = stranger
    with pytest.raises(PolicyError) as exc:
        wallet.check_challenge(ch)
    assert exc.value.code == "destination_not_allowed"


def test_invalid_destination_rejected(gateway, wallet):
    ch = copy.deepcopy(_challenge(gateway))
    ch["invoice"]["pay_to"] = "G" + "C" * 55  # not a valid StrKey
    with pytest.raises(PolicyError) as exc:
        wallet.check_challenge(ch)
    assert exc.value.code == "bad_destination"


def test_bad_memo_and_amount(gateway, wallet):
    ch = copy.deepcopy(_challenge(gateway))
    ch["invoice"]["memo"] = "hello"
    with pytest.raises(PolicyError) as exc:
        wallet.check_challenge(ch)
    assert exc.value.code == "bad_memo"

    ch = copy.deepcopy(_challenge(gateway))
    ch["invoice"]["amount_stroops"] = "-5"
    with pytest.raises(PolicyError) as exc:
        wallet.check_challenge(ch)
    assert exc.value.code == "bad_amount"


def test_expired_invoice(gateway, wallet, clock):
    ch = _challenge(gateway)
    clock.advance(301)
    with pytest.raises(PolicyError) as exc:
        wallet.check_challenge(ch)
    assert exc.value.code == "invoice_expired"


def test_daily_cap(gateway, fake, keys, clock):
    policy = Policy(per_call_cap_stroops=to_stroops("0.6"), daily_cap_stroops=to_stroops("0.5"),
                    allowlist={keys["seller"].public_key})
    w = AgentWallet(fake, keys["buyer"].secret, policy, now=clock)
    ch = copy.deepcopy(_challenge(gateway))
    ch["invoice"]["amount_stroops"] = str(to_stroops("0.3"))
    w.check_challenge(ch)  # 0 spent so far — passes
    w.pay_challenge(ch)    # spends 0.3
    assert w.spent_today_stroops() == to_stroops("0.3")
    with pytest.raises(PolicyError) as exc:
        w.check_challenge(ch)  # 0.3 + 0.3 > 0.5
    assert exc.value.code == "daily_cap_exceeded"
    # next UTC day the budget resets (a fresh challenge is needed: the old invoice expired)
    clock.advance(86400)
    assert w.spent_today_stroops() == 0
    w.check_challenge(_challenge(gateway))


def test_pay_challenge_sends_memo_bound_payment(gateway, wallet, fake, keys):
    ch = _challenge(gateway)
    paid = wallet.pay_challenge(ch)
    tx = fake.get_transaction(paid["tx_hash"])
    assert tx["memo"] == ch["invoice"]["memo"]
    assert tx["source_account"] == keys["buyer"].public_key
    assert fake.payment_ops(paid["tx_hash"])[0]["to"] == keys["seller"].public_key
    assert wallet.spent_today_stroops() == to_stroops("0.01")


def test_top_up_sends_gf_top_memo(gateway, wallet, fake):
    res = wallet.top_up(gateway.seller_public, to_stroops("0.5"))
    tx = fake.get_transaction(res["tx_hash"])
    assert tx["memo"] == "GF-TOP"
    assert wallet.spent_today_stroops() == to_stroops("0.5")


def test_wallet_state_persists(tmp_path, fake, keys, clock):
    state_file = str(tmp_path / "wallet.json")
    policy = Policy(per_call_cap_stroops=to_stroops("0.05"), daily_cap_stroops=to_stroops("1.0"),
                    allowlist={keys["seller"].public_key})
    w1 = AgentWallet(fake, keys["buyer"].secret, policy, state_path=state_file, now=clock)
    w1.top_up(keys["seller"].public_key, to_stroops("0.2"))
    w2 = AgentWallet(fake, keys["buyer"].secret, policy, state_path=state_file, now=clock)
    assert w2.spent_today_stroops() == to_stroops("0.2")
