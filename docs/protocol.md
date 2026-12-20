# GateFlow HTTP 402 dialect (v0.1)

GateFlow is a tiny dialect of *HTTP 402 Payment Required* for Stellar native payments.
It is x402-shaped (a 402 challenge the client satisfies and retries) but it is **not**
the Coinbase x402 wire format and does not claim compatibility with it.

## 1. Models

- **Seller / gateway** — holds a Stellar account (`seller_public`). Serves gated HTTP resources.
- **Buyer / agent** — holds a Stellar account (`buyer_public`) and an `AgentWallet` with a policy.
- **Invoice** — a server-side record: `id` (12 hex), `memo` (`GF1:<id>`), `amount_stroops`,
  `asset` (XLM), `kind` (`call` | `express`), `created_at`, `expires_at`, `status` (`pending` → `paid` | `expired`).

Amounts are integer **stroops** (1 XLM = 10,000,000) so no float arithmetic touches money.

## 2. Getting a challenge

Request the gated resource with no proof header:

```
GET /api/premium HTTP/1.1
```

Response:

```
HTTP/1.1 402 Payment Required
Content-Type: application/json

{
  "error": "payment_required",
  "message": "Pay this Stellar invoice, then retry the same request with header X-GateFlow-Payment: <tx_hash>.",
  "invoice": {
    "id": "2e74cb75e474",
    "memo": "GF1:2e74cb75e474",
    "amount_stroops": "100000",
    "amount_xlm": "0.0100000",
    "asset": "XLM",
    "pay_to": "GDRHON7Y…",
    "network": "testnet",
    "horizon": "https://horizon-testnet.stellar.org",
    "expires_at": "2026-12-20T11:34:03Z",
    "expires_at_epoch": 1797766443.32,
    "expires_in_s": 299
  },
  "options": {
    "per_request":      { "how": "Send a Stellar payment of 0.0100000 XLM to pay_to with text memo 'GF1:2e74cb75e474', then retry with X-GateFlow-Payment: <tx_hash>." },
    "prepaid_credit":   { "how": "Send any amount to pay_to with text memo 'GF-TOP', then call any endpoint with X-GateFlow-Account: <your account id>." }
  }
}
```

## 3. Settling a single call

1. Buyer sends a Stellar **Payment** operation: native XLM, destination `invoice.pay_to`,
   amount ≥ `invoice.amount_stroops`, **text memo = `invoice.memo`**.
2. Buyer retries the same URL with the header:

```
GET /api/premium HTTP/1.1
X-GateFlow-Payment: b32204893e35e9484dec8b6ace3a31195ec2107bbf3b2554cb57916346067dfb
```

The gateway verifies, in order:

| # | Check | Failure `error` | HTTP |
|---|---|---|---|
| 1 | header is 64 lowercase hex chars | `invalid_tx_hash` | 400 |
| 2 | tx hash not already consumed (`used_tx` PK) | `payment_already_used` | 409 |
| 3 | transaction exists on Horizon | `payment_not_found` | 402 |
| 4 | `successful == true` | `payment_failed` | 402 |
| 5 | `memo_type == "text"` and memo starts with `GF1:` | `memo_missing` / `memo_not_invoice` | 402 |
| 6 | invoice exists for the memo and matches this endpoint's `kind` | `unknown_invoice` / `invoice_kind_mismatch` | 402 |
| 7 | invoice is `pending` (not expired) | `invoice_expired` / `invoice_not_pending` | 402 |
| 8 | tx `created_at` ≤ `expires_at + 30 s` grace | `invoice_expired` | 402 |
| 9 | sum of native payments to seller in the tx ≥ invoice amount | `amount_too_low` | 402 |
| 10 | atomic settle: invoice → `paid`, insert `used_tx` | `payment_already_used` | 409 |

On success:

```
HTTP/1.1 200 OK
X-GateFlow-Receipt: 2e74cb75e474
X-GateFlow-Tx: b3220489…

{ "ok": true, "data": { "resource": "Stellar testnet ledger digest", "ledger": { … } },
  "receipt": { "method": "per_request", "invoice_id": "2e74cb75e474", "tx_hash": "b322…",
               "amount_stroops": "100000", "paid_stroops": "100000", "overpaid_stroops": "0",
               "settled_at": "…", "explorer": "https://stellar.expert/explorer/testnet/tx/b322…" } }
```

A rejection **does not consume** the transaction or the invoice (except where noted), so a
client that paid too little can top up and retry with the same invoice memo.

## 4. Prepaid credit

- **Top-up**: any payment to the seller with text memo exactly `GF-TOP`. The payer is the
  transaction's `source_account`. `POST /api/admin/sync` scans the seller's recent
  transactions and credits each top-up tx **once** (`topups.tx_hash` is a primary key).
- **Spend**: send `X-GateFlow-Account: G…` instead of a payment header. The gateway debits
  `price` from that account's credit and returns a receipt with `method: "prepaid_credit"`,
  `charged_stroops`, `credit_balance_stroops` and header `X-GateFlow-Credit-Balance`.
  No Stellar transaction per call.
- Insufficient credit → `402` with `error: "insufficient_credit"` plus a fresh per-call invoice.

## 5. Refund as a claimable balance

The seller refunds the **whole remaining credit** of an account:

- gateway → `create_claimable_balance(asset=XLM, amount=credit, claimant=buyer, predicate=unconditional)`
- gateway marks the credit zero, records the refund (`created`, `balance_id`, `create_tx_hash`)
- the buyer claims it with `claim_claimable_balance(balance_id)` → `claimed`, `claim_tx_hash`

Only the buyer's key can claim the balance; the seller cannot redirect it after creation.

## 6. AgentWallet policy (buyer side, checked before signing)

| Rule | Error code |
|---|---|
| `amount_stroops ≤ per_call_cap_stroops` | `per_call_cap_exceeded` |
| `spent_today + amount ≤ daily_cap_stroops` (UTC day, persisted to `wallet.json`) | `daily_cap_exceeded` |
| `pay_to` is a valid account and on the allow list (if non-empty) | `bad_destination` / `destination_not_allowed` |
| `asset == XLM` | `unsupported_asset` |
| memo starts with `GF1:` | `bad_memo` |
| `expires_at` is in the future | `invoice_expired` |
| `amount_stroops` is a positive integer | `bad_amount` |

A refusal raises `PolicyError` and **nothing is signed**.

## 7. Demo environment constants

| Constant | Value |
|---|---|
| Horizon | `https://horizon-testnet.stellar.org` |
| Network passphrase | `Test SDF Network ; September 2015` |
| Friendbot | `https://friendbot.stellar.org` |
| Price per call | 0.01 XLM (100,000 stroops) |
| Express price (guard demo) | 1 XLM (10,000,000 stroops) |
| Invoice TTL | 300 s (+30 s grace) |
| Policy (demo wallet) | per-call 0.05 XLM · daily 2 XLM · allow list = seller |
