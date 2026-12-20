import os
import sys

import pytest
from stellar_sdk import Keypair

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.dirname(__file__))

from fake_stellar import FakeClock, FakeStellar  # noqa: E402
from gateflow.amounts import to_stroops  # noqa: E402
from gateflow.gateway import Gateway  # noqa: E402
from gateflow.store import Store  # noqa: E402
from gateflow.wallet import AgentWallet, Policy  # noqa: E402


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def keys():
    return {"seller": Keypair.random(), "buyer": Keypair.random()}


@pytest.fixture
def fake(clock):
    return FakeStellar(clock)


@pytest.fixture
def store():
    s = Store(":memory:")
    yield s
    s.close()


@pytest.fixture
def gateway(store, fake, keys, clock):
    return Gateway(store, fake, seller_public=keys["seller"].public_key,
                   seller_secret=keys["seller"].secret,
                   price_stroops=to_stroops("0.01"), express_price_stroops=to_stroops("1.0"),
                   invoice_ttl_s=300, now=clock)


@pytest.fixture
def wallet(fake, keys, clock):
    return AgentWallet(
        fake, keys["buyer"].secret,
        Policy(per_call_cap_stroops=to_stroops("0.05"), daily_cap_stroops=to_stroops("1.0"),
               allowlist={keys["seller"].public_key}),
        now=clock,
    )
