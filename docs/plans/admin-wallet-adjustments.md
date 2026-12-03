# Plan: customer wallet in the admin web (view + manual credit/debit)

Owner interview: 2026-12-03 (two MCQ rounds). Risk tier: **HIGH** (wallet money). A separate
reviewer agent with a fresh context must review the backend before main.

## Why

The admin web cannot show a customer's wallet. Money can only be added by raw prod SQL. On 2026-12-03
Rs 1,500 went to one customer (NIC 200173802255) for a YouTube "how to use cashback" video that way. It
skipped `WalletService.apply_transaction`, so Sribees Finance never booked it.

## Owner decisions

| # | Question | Decision |
|---|---|---|
| 1 | Scope | View, add money, and deduct money. A deduction never takes the balance below 0. |
| 2 | Who can add or deduct | `super_admin` only. Anyone who can open a customer can view the wallet. |
| 3 | Limit | At most Rs 5,000 per adjustment. The limit is an `app_settings` key, so it can change without a deploy. |
| 4 | Tell the customer | Optional push, ticked by default, in en/si/ta. Never SMS. |
| 5 | Finance booking | A separate marketing expense: Dr 6120 "Marketing, SMS and push", Cr 2100 wallet liability (a deduction is the reverse). Not 6100 order cashback. |
| 6 | Reason | Required: a category and a short note. Who did it and when is stored too. |
| 7 | Title the customer sees | A fixed title per category, localised. The admin's note stays internal. |
| 8 | The 2026-12-03 Rs 1,500 | Convert it to the new form and send it to Finance once. The customer sees no change. |

## Categories

| Code | Direction | Title the customer sees (en) | Finance |
|---|---|---|---|
| `promo_credit` | add | SriBees Bonus Cashback | Dr 6120 / Cr 2100 |
| `goodwill_credit` | add | SriBees Goodwill Credit | Dr 6120 / Cr 2100 |
| `correction_credit` | add | Wallet adjustment | Dr 6120 / Cr 2100 |
| `correction_debit` | deduct | Wallet adjustment | Dr 2100 / Cr 6120 |

The Sinhala and Tamil titles go in `notification_i18n` next to the English ones. The owner approves the
Sinhala wording before main.

## Build

### Backend (`fastapi_backend`, on `development`)

1. **Migration 136** `wallet_adjustments`: id, user_id, wallet_transaction_id (unique FK), category,
   amount, note (required, 3-300 characters), admin_id, notified (bool), created_at. Also an
   `app_settings` key `wallet_adjustment_max` = 5000. The migration must be safe to run twice.
2. **Wallet reasons**: add the four codes to `finance_outbox.WalletReason` (and to `ALL`).
3. **`WalletAdjustmentService.adjust()`**: goes through `WalletService.apply_transaction`, so the wallet
   row lock, ledger row, balance and outbox event happen in one DB transaction. It refuses:
   - an amount of 0 or less, or above the limit;
   - a deduction larger than the current balance;
   - a deleted or inactive customer;
   - a repeat of the same request. An `Idempotency-Key` header is stored on the adjustment row, so a
     double click credits once.
4. **Endpoints**, mounted under `/admin/customers` next to the promo endpoints:
   - `GET /admin/customers/{user_id}/wallet`: balance, pending (held) cashback, and paged history.
     Each row shows type, reason, title, amount, balance after, order number, and for manual rows the
     note and the admin. Any admin role that can open the customer can call it.
   - `POST /admin/customers/{user_id}/wallet/adjustments` with
     `{category, amount, note, notify}`. `super_admin` only.
5. **Push** (when `notify` is true): a localised "Rs X added to your SriBees wallet" sent after the DB
   commit. If the push fails, the money is still credited and the response says the push failed.
   Deductions never send a push.
6. **Tests**: credit, deduct, deduct over the balance (refused), over the limit (refused), non-super-admin
   (403), the same idempotency key twice (one credit), outbox row staged with the right reason, and
   `balance == SUM(ledger)` after each.

### Finance (`Sribees-Online-Finance-Backend`, on `development`)

7. Add the four reasons to `WALLET_RULES` in `app/services/online_feed.py` (6120 against 2100), with tests.
   Deploy this **before** the Online backend, so Finance never receives a reason it cannot book.

### Admin web (`admin`, push to legacy-310 only)

8. Customer profile drawer: a new **Wallet** tab.
   - Balance, pending cashback, and the history table. Manual rows have an info icon that shows the note
     and the admin's name.
   - **Add / Deduct** buttons, shown only to `super_admin`. The modal asks for the category, amount and
     note, plus "Send push" (ticked). The confirm step repeats the customer's name, NIC and amount.
9. A Vitest test for the modal: required fields, the limit, and buttons hidden for other roles.

### The 2026-12-03 credit

10. A one-off, replay-safe SQL script: add a `wallet_adjustments` row for transaction
    `reason='promo_credit'` (user fafd75d0-...), admin = the owner's admin account, note = the
    YouTube video. Then stage one `wallet.movement` outbox event with reason `promo_credit`. The wallet
    balance and ledger row are not touched. Run it only after steps 1-7 are live.

## Must not change

- No existing wallet row, balance, cashback hold or refund path.
- Customers' app wallet screen works as today. It already shows the server's `title`, so the mobile app
  needs no release.
- No SMS, and no test push to real customers.

## Done (each one passes or fails)

1. Backend and Finance test suites are green in CI on `development`, including the new tests.
2. Invariant SQL on dev, and on prod after release, returns 0 rows:
   `SELECT w.wallet_id FROM wallets w LEFT JOIN wallet_transactions t ON t.wallet_id = w.wallet_id GROUP BY w.wallet_id, w.balance HAVING w.balance <> COALESCE(SUM(CASE WHEN t.type = 'spent' THEN -t.amount ELSE t.amount END), 0);`
3. On dev, a test customer gets +Rs 100 then -Rs 100 from the admin web. Both rows show in the Wallet tab
   and the app. Both are booked in Finance dev to 6120/2100 (the net is 0).
4. A `branch_manager` login sees the Wallet tab but no Add/Deduct buttons. The POST returns 403.
5. Rs 5,001 and a deduction above the balance are both refused with a clear message.
6. After step 10 on prod, the customer's balance is still Rs 1,500.00, and Finance prod shows Rs 1,500 on
   6120 for 2026-12-03.
7. The fresh-context reviewer agent finds no open high-severity issue (3 rounds at most).

## Release order (each step to main asks the owner first)

Finance rules → Online backend + migration → admin web (legacy-310) → step 10 SQL → done checks 2 and 6.
