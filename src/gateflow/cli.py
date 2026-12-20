"""GateFlow CLI — init / serve / buy / demo / stats."""
from __future__ import annotations

import argparse
import json
import os
import sys

from .amounts import to_stroops, xlm
from .demo import (DEFAULT_EXPRESS, DEFAULT_PRICE, DEMO_DAILY_CAP, DEMO_PER_CALL_CAP,
                   DemoAgent, build_stack, http_json, run_demo)
from .gateway import Gateway, serve
from .state import create_state, load_state, state_dir, state_path
from .stellar import StellarClient
from .store import Store
from .wallet import AgentWallet, Policy, X_PAYMENT


def _ensure_state(state_file: str | None = None) -> dict:
    state = load_state(state_file)
    if state:
        return state
    print("No .gateflow/state.json yet — creating testnet seller + buyer accounts via friendbot…")
    create_state(StellarClient(), state_file)
    state = load_state(state_file)
    assert state is not None
    print(f"  seller {state['seller_public']}")
    print(f"  buyer  {state['buyer_public']}")
    print("  (testnet-only throwaway keys, saved to .gateflow/state.json — git-ignored)")
    return state


def _default_db(state_file: str | None = None) -> str:
    base = os.path.dirname(os.path.abspath(state_file or state_path()))
    return os.path.join(base, "gateflow.db")


def _default_wallet_state(state_file: str | None = None) -> str:
    base = os.path.dirname(os.path.abspath(state_file or state_path()))
    return os.path.join(base, "wallet.json")


def cmd_init(args) -> int:
    state = _ensure_state(args.state)
    print(json.dumps({
        "state_file": args.state or state_path(),
        "seller": state["seller_public"],
        "buyer": state["buyer_public"],
        "funded": state.get("funded"),
    }, ensure_ascii=False, indent=2))
    return 0


def cmd_serve(args) -> int:
    state = _ensure_state(args.state)
    db_path = args.db or _default_db(args.state)
    stellar, store, gateway, wallet = build_stack(
        state, db_path, wallet_state_path=_default_wallet_state(args.state), now=None)
    demo = None if args.no_demo else DemoAgent(gateway, wallet, f"http://{args.host}:{args.port}")
    httpd = serve(gateway, host=args.host, port=args.port, demo=demo)
    print(f"GateFlow demo gateway on http://{args.host}:{args.port}  (Ctrl+C to stop)")
    print(f"  seller  {state['seller_public']}")
    print(f"  buyer   {state['buyer_public']}")
    print(f"  price   {args.price if hasattr(args, 'price') else DEFAULT_PRICE} XLM / call · express {DEFAULT_EXPRESS} XLM")
    print(f"  db      {db_path}")
    if demo is not None:
        demo.base_url = f"http://{args.host}:{args.port}"
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nstopping…")
    finally:
        httpd.server_close()
    return 0


def cmd_buy(args) -> int:
    state = _ensure_state(args.state)
    stellar = StellarClient()
    policy = Policy(per_call_cap_stroops=to_stroops(DEMO_PER_CALL_CAP),
                    daily_cap_stroops=to_stroops(DEMO_DAILY_CAP),
                    allowlist={state["seller_public"]})
    wallet = AgentWallet(stellar, state["buyer_secret"], policy,
                         state_path=_default_wallet_state(args.state))
    url = args.url
    status, challenge, _ = http_json("GET", url)
    if status != 402 or "invoice" not in challenge:
        print(json.dumps({"url": url, "status": status, "body": challenge}, ensure_ascii=False)[:2000])
        return 0
    print(f"402 Payment Required · invoice {challenge['invoice']['id']} · "
          f"{challenge['invoice']['amount_xlm']} XLM · memo {challenge['invoice']['memo']}")
    paid = wallet.pay_challenge(challenge)
    print(f"paid · tx {paid['tx_hash']}")
    status2, body2, _ = http_json("GET", url, headers={X_PAYMENT: paid["tx_hash"]})
    print(f"retry with {X_PAYMENT}: {paid['tx_hash'][:20]}… -> HTTP {status2}")
    print(json.dumps(body2, ensure_ascii=False, indent=2)[:4000])
    return 0 if status2 == 200 else 1


def cmd_demo(args) -> int:
    res = run_demo(out_path=args.out, state_file=args.state)
    print(f"saved {args.out}")
    print("steps:")
    for s in res["steps"]:
        print("  " + s)
    print("tx hashes:")
    for t in res["transactions"]:
        print(f"  {t['label']:<32} {t['tx_hash']}")
    print("guard:", json.dumps(res["guard"].get("blocked"), ensure_ascii=False))
    print("stats:", json.dumps(res["stats"], ensure_ascii=False))
    return 0


def cmd_stats(args) -> int:
    state = load_state(args.state)
    db_path = args.db or _default_db(args.state)
    if not os.path.exists(db_path):
        print("no gateway db yet — run `gateflow demo` or `gateflow serve` first")
        return 1
    store = Store(db_path)
    gw = Gateway(store, StellarClient(), seller_public=(state or {}).get("seller_public", ""))
    print(json.dumps(gw.stats(), ensure_ascii=False, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="gateflow", description="HTTP 402 metered API payments on Stellar testnet")
    ap.add_argument("--state", default=None, help="path to .gateflow/state.json (default: ./.gateflow/state.json)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("init", help="create + friendbot-fund a testnet seller and buyer")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("serve", help="run the gateway + demo web UI")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8787)
    p.add_argument("--db", default=None)
    p.add_argument("--no-demo", action="store_true", help="disable /api/demo/* endpoints")
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser("buy", help="run the buyer agent against a gated URL")
    p.add_argument("url")
    p.set_defaults(func=cmd_buy)

    p = sub.add_parser("demo", help="full end-to-end testnet run (purchases, guard, credit, refund)")
    p.add_argument("--out", default="results/testnet_run.json")
    p.set_defaults(func=cmd_demo)

    p = sub.add_parser("stats", help="print gateway book totals")
    p.add_argument("--db", default=None)
    p.set_defaults(func=cmd_stats)
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    return int(args.func(args) or 0)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
