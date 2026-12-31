# GateFlow

**HTTP 402 metered API payments for AI agents on Stellar — a 402 → pay → retry → 200 handshake with a policy-guarded wallet and claimable-balance refunds.**

Built for **Stellar Hacks: Full Orbit** (Stellar Development Foundation, DoraHacks — Dec 14 2026 to Jan 1 2027 17:00 UTC; the deadline was extended from Dec 29). Every line of code in this repository was written during the hackathon window, and everything described below ran against the **Stellar testnet** — the transaction hashes are in [Evidence](#evidence-verified-on-stellar-testnet).

---

## What it is

When an AI agent calls an API, the API usually has no idea who is calling or how to charge for one request. GateFlow is a small, self-hostable gateway that turns any HTTP endpoint into a **pay-per-request resource on Stellar**:

1. The gateway answers an unpaid request with **`402 Payment Required`** and a JSON *invoice* (id, memo, amount, destination, expiry).
2. The agent's **AgentWallet** checks the invoice against its spending policy, signs a Stellar payment whose text memo is the invoice memo, and retries with `X-GateFlow-Payment: <tx hash>`.
3. The gateway re-reads the transaction from Horizon, verifies memo → destination → amount → time → replay, and returns **200 + the resource + a receipt**.
4. Or the agent **prepays credit** with memo `GF-TOP`; calls are then settled off-chain against that balance, and the unused remainder is returned as a **Stellar claimable balance** that only the buyer can claim.

Zero API keys, zero paid services, zero accounts: testnet Horizon + friendbot + `stellar-sdk`. The demo UI is served by the gateway itself.

**Who it is for** — indie API builders who want to sell per-call access without a billing stack, AI-agent developers who need a wallet that cannot be tricked into overpaying by a hostile 402, and Stellar builders who want a working reference for machine-to-machine payments (x402-style) on Stellar's native payment rails.

---

## How to run — quick start (what judges need to run it)

Requirements: Python 3.10+ and internet access to the Stellar testnet. No other accounts.

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt          # only stellar-sdk
pip install -e .                         # optional: installs the `gateflow` command (or use `PYTHONPATH=src python -m gateflow`)

python -m gateflow demo --out results/testnet_run.json   # headless end-to-end run on testnet (~30 s)
python -m gateflow serve                                # http://127.0.0.1:8787  ← demo UI, click through the handshake
python -m gateflow buy http://127.0.0.1:8787/api/premium  # CLI buyer flow against a running gateway (in a 2nd shell)
python -m pytest -q                                     # 31 offline tests (fake Horizon, no network)
```

`demo` and `serve` create throw-away **testnet** keys in `.gateflow/state.json` (git-ignored) and fund them from the testnet friendbot (10,000 XLM each). Never put mainnet keys in `.gateflow/`.

### Demo video

- **YouTube (57 s, 1920×1080, captioned slides, silent):** <https://www.youtube.com/watch?v=RSAOb8L-L6k> — an eight-slide walkthrough of the same 402 → pay → retry → 200 flow, built from captures of the live UI and the real testnet transaction hashes.
- **In-repo screen recording (76 s, captioned — no narration):** [`results/demo/gateflow-demo-2026-12-31.mp4`](results/demo/gateflow-demo-2026-12-31.mp4) — a screen recording of `python -m gateflow serve` driven in a real browser (Playwright, headless Chromium) on 2026-12-31: the six buttons of the live UI, each one hitting the gateway over HTTP and the real Stellar testnet. 1280×800 H.264, about 3.4 MB. It is the same flow as `python -m gateflow demo`, only clicked instead of scripted.

---

## What actually runs (and where)

| Piece | Module | What it does |
|---|---|---|
| Invoice book | `src/gateflow/store.py` | SQLite: invoices (`GF1:<12 hex>` memos), one-time-used tx hashes, prepaid credit ledger, top-ups, refunds |
| Stellar I/O | `src/gateflow/stellar.py` | `stellar-sdk` wrapper: friendbot, native payments with text memo, tx lookup, payment ops, claimable balance create/claim, latest ledger |
| Gateway core | `src/gateflow/gateway.py` | 402 challenges, settlement/verification, credit spend, top-up sync, refunds, HTTP server + embedded demo UI |
| AgentWallet | `src/gateflow/wallet.py` | Policy guard *before signing*: per-call cap, daily cap, destination allow list, memo/asset/expiry sanity |
| Demo driver | `src/gateflow/demo.py` | Runs the whole flow over real HTTP against the real testnet and writes `results/testnet_run.json` |
| CLI | `src/gateflow/cli.py` | `init` · `serve` · `buy` · `demo` · `stats` |
| Demo web UI | `src/gateflow/static/index.html` | Single self-contained page: buttons trigger each step, live 402 challenges/receipts, tx links to stellar.expert |

### Endpoints

| Method & path | Purpose |
|---|---|
| `GET /api/premium` | Paywalled resource (0.01 XLM/call). Sends 402 challenge without proof. |
| `GET /api/premium-express` | Same resource, 1 XLM — exists to show the wallet's per-call cap blocking an invoice. |
| `GET /api/stats` · `GET /api/health` · `GET /api/credit?account=G…` | Books and health |
| `POST /api/admin/sync` | Scan recent seller transactions for `GF-TOP` top-ups (idempotent) |
| `GET /api/demo/state` · `POST /api/demo/{buy,buy-guarded,topup,credit,refund}` | Demo-only helpers used by the UI (disabled with `--no-demo`) |

Headers: `X-GateFlow-Payment: <tx hash>` (per-request proof) · `X-GateFlow-Account: G…` (spend prepaid credit) · response `X-GateFlow-Receipt`, `X-GateFlow-Tx`, `X-GateFlow-Credit-Balance`.

### The 402 handshake

```
agent                                gateway                              Stellar testnet
  │  GET /api/premium (no proof)        │                                      │
  │ ──────────────────────────────────► │ create invoice (GF1:…)              │
  │ ◄────────────────────────────────── │ 402 {invoice: id, memo, amount, …}   │
  │                                                                             │
  │  AgentWallet.check_challenge()  (per-call cap · daily cap · allow list · expiry)
  │  send_payment(pay_to, amount, memo) ───────────────────────────────────────►│ payment tx
  │ ◄────────────────────────────────────────────────────────────────────────────│ tx hash
  │  GET /api/premium  X-GateFlow-Payment: <tx>                                  │
  │ ──────────────────────────────────► │ get_transaction + payment_ops        │
  │                                     │ verify memo/dest/amount/time/replay  │
  │ ◄────────────────────────────────── │ 200 {data, receipt} + X-GateFlow-Receipt
```

Full spec: [`docs/protocol.md`](docs/protocol.md).

---

## Evidence (verified on Stellar testnet)

Generated by `python -m gateflow demo --out results/testnet_run.json` on 2026-12-20 (UTC), and re-verified against Horizon. Seller `GDRHON7YLNWS4JWV5H4YFH7JR7HDHJYWDQ3B4RKYD4QDN7ZKY7TOU2YU` · buyer `GCO45U5QHL5SHV52YE6CWZFLU7PUF7SLK3G2YNPNIN64TFN4SZP4ON2E`.

| Step | What happened | Tx hash (Horizon/Explorer: `stellar.expert/explorer/testnet/tx/<hash>`) |
|---|---|---|
| 1 | bare `GET /api/premium` → **402** challenge, invoice `2e74cb75e474` | — |
| 2.1 | AgentWallet pays invoice `2e74cb75e474` (memo `GF1:2e74cb75e474`) → retry → **200** | `b32204893e35e9484dec8b6ace3a31195ec2107bbf3b2554cb57916346067dfb` |
| 2.2 | invoice `25dab8d47fa1` → **200** | `28670934d30be0e5171a774a6be254f03910ac188cad44ed4c63127a0de973d1` |
| 2.3 | invoice `718e473bcde6` → **200** | `ee3a936cc248c3f1589c1208634e34e1801b083fb6354b637c1e04181817ade9` |
| 3 | 1 XLM express invoice → wallet **refused before signing** (`per_call_cap_exceeded`: 10,000,000 > 500,000 stroops) | no tx sent |
| 4 | top-up 0.5 XLM with memo `GF-TOP` → credited | `81b8d871eb36785265e1b25cd742f56220dabff260d8e23ea12604ceeabcf875` |
| 5 | two credit calls (`X-GateFlow-Account`) → **200**, balance 0.49 → 0.48 XLM, no per-call tx | — |
| 6 | unused 0.48 XLM refunded as a claimable balance, buyer claims it | create `ad3e417629d73fb0fd9781a01c940d955f394035cb1659a756ca57127886cd1f` · claim `dc0b2af88a577623999261039848fcdd8b374f5a2087d97b8eb7845269ee2dea` |
| 7 | stats snapshot: 3 paid calls, 300,000 stroops volume, 1 top-up, 1 refund | `results/testnet_run.json` |

The Playwright UI session (`results/screenshots/`) added one more paid call (`0c911bd2d3e0fb31fa297dc728038f845528e40cfb60e814be413a8dbff61325`), a second top-up (`e0e8afd92c0a5d13f4a4c6970205abb0d01426ef166e747af5c5cc00109b2348`) and a second refund (`cdb99157…` → claim `5b318e2d…`); the final local gateway DB is in `results/gateway_db_snapshot.json`.

Reproduce: `python -m gateflow demo`, or click all six buttons in `python -m gateflow serve` (that is what the demo video shows).

### Re-run on 2026-12-31 (after the deadline was extended to Jan 1 2027 17:00 UTC)

`python -m gateflow demo` was run again on 2026-12-31 with fresh throw-away testnet accounts (seller `GB25GOCWBYYUNSFIYZISWYYRRGFH4QPQSIMSM4GJQNN5WT4MFJEKXVW6`, buyer `GDATLRG7BSJH7SUGM325CDMXPZJELZH3F7N3D6AAILHNME4JQ2QWSPG7`, funded by friendbot that day), and all six transactions were re-read from Horizon (`results/rerun-2026-12-31/testnet_run.json`):

| step | memo | tx hash | ledger |
|---|---|---|---|
| purchase 1 | `GF1:fdb5d5ee884b` | `3af52f4888dea20f45d621adc9a4d544029c7a64293008a0989cfdf9af1214fd` | 6531213 |
| purchase 2 | `GF1:85fee6757ab1` | `81c19c066ab7573b7a2833591ad7ffa64b48fb7d949b3bd35f7c0b9a0f26fefa` | 6531214 |
| purchase 3 | `GF1:748cadc00a8e` | `62e7cef29b88d75f1a97078e9ad2c56563ad141dd73367febe605f9c5367e2d4` | 6531215 |
| top-up 0.5 XLM | `GF-TOP` | `1cc899984c2b8670143f008db6894c7efe7230e1b82c382a28e93082dd82ab61` | 6531216 |
| refund claimable balance | `GF-REFUND` | `1ada9556ce934a24065ba50fdcc19e9e72c3d8659d99d1647c8ed9e90ed0822d` | 6531217 |
| refund claim (buyer) | — | `0f8217b72f8b8757487d3ab44cc84e51921b675af9c3ca36bc9895d236790b9b` | 6531218 |

`python -m pytest -q` on 2026-12-31: 31 passed. `tools/record_demo_video.py` is the Playwright script that recorded the demo video in `results/demo/`.

---

## Design decisions worth knowing

- **The memo is the invoice.** 12 hex chars (`secrets.token_hex(6)`) make memos unguessable (48 bits) yet fit Stellar's 28-byte text memo. A payment without the right memo cannot settle anything.
- **A transaction is consumed once.** `used_tx` is a primary key; presenting the same tx hash for any invoice is `409 payment_already_used`.
- **Expiry is enforced twice.** The invoice carries `expires_at`; payments created later than `expires_at + 30 s` grace are rejected, and an invoice in status `expired` can never be settled.
- **The wallet refuses before signing.** Per-call cap, daily cap (persisted across restarts in `.gateflow/wallet.json`), destination allow list, asset, memo prefix and expiry are checked before the secret key touches a transaction — a malicious 402 cannot make the agent overspend.
- **Refunds require the buyer's signature.** The seller creates an unconditional claimable balance for the buyer's account; only the buyer's key can claim it. No refund address the seller can redirect.
- **No private key ever reaches the browser.** The demo page only calls same-origin gateway endpoints; the testnet buyer key stays server-side in `.gateflow/`.
- **Honest failure.** If Horizon is unreachable, `premium_content()` returns `ledger: null` with `upstream_error` instead of making something up (covered by a test).

## What is not done / limitations

- **Testnet only.** Mainnet was not touched; no audit, no real funds.
- **Classic payments only.** No Soroban contract — the state machine lives in the gateway's SQLite book, not on-chain. That keeps the clone-and-run trivial, but it means the seller is trusted for its own books (settlement evidence is on-chain, accounting is not).
- **Not the x402 wire standard.** It is an x402-shaped HTTP 402 dialect of our own (JSON challenge + memo-bound payment); it does not claim compatibility with Coinbase's x402 or Stellar's MPP headers.
- **One seller instance, one asset (XLM).** USDC/issued assets, multi-tenant gateways, and webhooks are not implemented.
- **No concurrency beyond SQLite.** Fine for a demo gateway; not for production load.
- **Credit ledger is off-chain.** Prepaid credit is the seller's IOU until refunded as a claimable balance; it is not a token.
- **`/api/demo/*` endpoints are for the local demo** (they hold the demo buyer key); run `gateflow serve --no-demo` to remove them.
- **The in-repo demo video is a 76-second captioned screen recording (no narration)**; a 57-second silent slide-deck cut of the same demo is public on YouTube — see *Demo video* above.

## Repository layout

```
gateflow/
├── README.md
├── LICENSE (MIT)
├── pyproject.toml · requirements.txt
├── AGENTS.md                     # how an AI agent should run this repo
├── docs/protocol.md              # the 402 dialect: request/response, headers, verification rules
├── src/gateflow/
│   ├── amounts.py · net.py · state.py
│   ├── store.py                  # SQLite book
│   ├── stellar.py                # stellar-sdk wrapper (testnet)
│   ├── wallet.py                 # AgentWallet + Policy guard
│   ├── gateway.py                # Gateway core + HTTP server
│   ├── demo.py · cli.py
│   └── static/index.html         # demo UI
├── tests/                        # 31 pytest tests, offline
├── tools/make_screenshots.py     # Playwright driver for the UI screenshots
├── tools/record_demo_video.py    # Playwright screen recording of the demo UI (the demo video)
└── results/
    ├── testnet_run.json          # full demo output: challenges, receipts, tx hashes (2026-12-20)
    ├── gateway_db_snapshot.json  # local gateway DB after demo + UI session
    ├── screenshots/              # 8 PNGs of the live UI
    ├── rerun-2026-12-31/         # fresh `gateflow demo` run after the deadline extension
    └── demo/gateflow-demo-2026-12-31.mp4   # 76 s captioned screen recording of the demo UI
```

## License

MIT — see [`LICENSE`](LICENSE).
