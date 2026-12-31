# AGENTS.md — how to run GateFlow

Short instructions for an automated agent (or a human in a hurry).

## Run the offline tests (no network)

```bash
pip install -r requirements.txt
python -m pytest -q          # 31 tests, in-memory fake Horizon
```

## Run the live testnet demo (network, ~30 s, free)

```bash
pip install -r requirements.txt
PYTHONPATH=src python -m gateflow demo --out results/testnet_run.json
```

This creates throw-away testnet keys in `.gateflow/state.json` (git-ignored), funds them via
the public friendbot, then over real HTTP: 402 → pay → retry ×3, blocks a 1 XLM invoice with the
wallet's per-call cap, tops up 0.5 XLM with memo `GF-TOP`, makes two credit calls, refunds the
remainder as a claimable balance and claims it. Every tx hash and explorer link lands in the JSON.

## Run the demo UI

```bash
PYTHONPATH=src python -m gateflow serve        # http://127.0.0.1:8787
```

Same-origin endpoints only. `--no-demo` disables `/api/demo/*` (which hold the testnet buyer key).
Add `--host 0.0.0.0` only if you know what you are doing (it is a demo wallet).

## Re-take the screenshots (optional, needs Playwright + Chromium)

```bash
PYTHONPATH=src python -m gateflow serve --port 8787 &
python tools/make_screenshots.py --url http://127.0.0.1:8787 --out results/screenshots
```

## Re-record the demo video (optional, needs Playwright + Chromium + ffmpeg)

```bash
PYTHONPATH=src python -m gateflow serve --port 8787 &
python tools/record_demo_video.py --url http://127.0.0.1:8787 --out demo_raw   # writes demo_raw/raw.webm (1280x800)
```

The published cut `results/demo/gateflow-demo-2026-12-31.mp4` is that recording with a title card and a summary end card.

## Rules of the road

- Testnet only. Never put a mainnet secret in `.gateflow/`.
- `.gateflow/` (keys + sqlite + wallet state) must never be committed.
- Amounts are integer stroops everywhere internally; convert at the edges with `gateflow.amounts`.
- If you change verification logic in `gateway.settle`, add a test in `tests/test_gateway.py`.
