"""Stellar testnet constants and the friendbot funding helper."""
from __future__ import annotations

import json
import urllib.request

from stellar_sdk import Network

HORIZON_TESTNET = "https://horizon-testnet.stellar.org"
FRIENDBOT_TESTNET = "https://friendbot.stellar.org"
NETWORK_PASSPHRASE = Network.TESTNET_NETWORK_PASSPHRASE
EXPLORER_TESTNET = "https://stellar.expert/explorer/testnet"

# Friendbot sits behind a CDN that rejects the default python-urllib User-Agent.
BROWSER_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0 Safari/537.36 GateFlow/0.1"
)


def fund_with_friendbot(address: str, url: str = FRIENDBOT_TESTNET, timeout: float = 45.0) -> dict:
    """Ask the Stellar testnet friendbot to fund `address` with 10,000 XLM."""
    req = urllib.request.Request(
        f"{url}?addr={address}",
        headers={"User-Agent": BROWSER_UA, "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - fixed https URL
        return json.loads(resp.read().decode("utf-8"))


def explorer_tx(tx_hash: str) -> str:
    return f"{EXPLORER_TESTNET}/tx/{tx_hash}"


def explorer_account(address: str) -> str:
    return f"{EXPLORER_TESTNET}/account/{address}"
