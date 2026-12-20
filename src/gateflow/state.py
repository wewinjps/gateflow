"""Local testnet key state for the GateFlow demo (.gateflow/state.json).

The secrets here are throw-away Stellar **testnet** keys created by friendbot —
never reuse this pattern with mainnet keys. The directory is git-ignored.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone

from stellar_sdk import Keypair

DEFAULT_DIR = ".gateflow"


def state_dir(root: str | None = None) -> str:
    return os.path.join(root or os.getcwd(), DEFAULT_DIR)


def state_path(root: str | None = None) -> str:
    return os.path.join(state_dir(root), "state.json")


def load_state(path: str | None = None) -> dict | None:
    path = path or state_path()
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def save_state(state: dict, path: str | None = None) -> str:
    path = path or state_path()
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False, indent=2)
    try:
        os.chmod(path, 0o600)
    except OSError:  # pragma: no cover
        pass
    return path


def create_state(stellar, path: str | None = None, fund: bool = True) -> dict:
    """Create a seller and a buyer keypair and fund both from the testnet friendbot."""
    seller = Keypair.random()
    buyer = Keypair.random()
    state = {
        "network": "testnet",
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "seller_public": seller.public_key,
        "seller_secret": seller.secret,
        "buyer_public": buyer.public_key,
        "buyer_secret": buyer.secret,
        "funded": False,
    }
    if fund:
        stellar.fund(seller.public_key)
        stellar.fund(buyer.public_key)
        state["funded"] = True
    return save_and_return(state, path)


def save_and_return(state: dict, path: str | None = None) -> dict:
    save_state(state, path)
    state["_path"] = path or state_path()
    return state
