-- One-off (owner, 2026-12-03): the Rs 1,500 promo credit made by raw SQL that
-- morning, before the admin wallet tool existed, becomes a normal admin
-- adjustment and is sent to Sribees Finance once (Dr 6120 / Cr 2100).
--
-- Run ONLY after migration 136 is on prod and Finance knows the
-- `promo_credit` reason. The wallet balance and the ledger row are NOT
-- touched; the customer sees no change. Safe to run twice: both inserts skip
-- when their row already exists. Plan: docs/plans/admin-wallet-adjustments.md.
\set ON_ERROR_STOP on
BEGIN;

-- Exactly the one row this is about, or stop.
DO $$
BEGIN
    IF (SELECT count(*) FROM wallet_transactions
        WHERE user_id = 'fafd75d0-4be2-402a-a754-6c4552fabde7'
          AND reason = 'promo_credit' AND type = 'earned' AND amount = 1500.00
          AND order_id IS NULL) <> 1 THEN
        RAISE EXCEPTION 'expected exactly one Rs 1,500 promo_credit row for this customer';
    END IF;
END $$;

INSERT INTO wallet_adjustments
    (adjustment_id, user_id, transaction_id, category, amount, note, admin_id,
     idempotency_key, notified, created_at)
SELECT gen_random_uuid(), t.user_id, t.transaction_id, 'promo_credit', t.amount,
       'YouTube "how to use cashback" video. Added by SQL before the admin tool existed; owner approved 2026-12-03.',
       NULL, 'backfill-20261203-promo', FALSE, t.created_at
FROM wallet_transactions t
WHERE t.user_id = 'fafd75d0-4be2-402a-a754-6c4552fabde7'
  AND t.reason = 'promo_credit' AND t.type = 'earned' AND t.amount = 1500.00
  AND t.order_id IS NULL
  AND NOT EXISTS (SELECT 1 FROM wallet_adjustments a WHERE a.transaction_id = t.transaction_id);

-- The wallet.movement event apply_transaction would have staged, dated when
-- the money moved, so Finance books it on 2026-12-03.
INSERT INTO finance_outbox (event_id, event_type, aggregate_id, occurred_at, payload)
SELECT gen_random_uuid(), 'wallet.movement', NULL, t.created_at,
       jsonb_build_object(
           'transaction_id', t.transaction_id::text,
           'user_id', t.user_id::text,
           'order_id', NULL,
           'order_number', NULL,
           'branch_id', NULL,
           'type', t.type,
           'reason', t.reason,
           'amount', to_char(t.amount, 'FM999999990.00'),
           'balance_after', to_char(t.balance_after, 'FM999999990.00'),
           'title', t.title)
FROM wallet_transactions t
WHERE t.user_id = 'fafd75d0-4be2-402a-a754-6c4552fabde7'
  AND t.reason = 'promo_credit' AND t.type = 'earned' AND t.amount = 1500.00
  AND t.order_id IS NULL
  AND NOT EXISTS (
      SELECT 1 FROM finance_outbox o
      WHERE o.event_type = 'wallet.movement'
        AND o.payload->>'transaction_id' = t.transaction_id::text);

COMMIT;

SELECT a.category, a.amount, a.created_at, o.seq, o.occurred_at, o.payload->>'reason' AS reason
FROM wallet_adjustments a
JOIN finance_outbox o ON o.payload->>'transaction_id' = a.transaction_id::text
WHERE a.user_id = 'fafd75d0-4be2-402a-a754-6c4552fabde7';
