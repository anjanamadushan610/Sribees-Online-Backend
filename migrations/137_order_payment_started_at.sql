-- When the order's latest online payment try was started (owner 2026-12-05).
-- A bank transfer takes a few minutes to be confirmed; until a short wait has
-- passed the app does not offer "Pay now" again, so a customer cannot pay twice
-- while the first payment is still being confirmed. NULL = the first try,
-- which started when the order was created. Safe to replay.
ALTER TABLE orders ADD COLUMN IF NOT EXISTS payment_started_at TIMESTAMPTZ;
-- Orders already retrying when this ships: their latest try's start.
UPDATE orders o
   SET payment_started_at = a.started
  FROM (SELECT order_id, max(created_at) AS started FROM payment_attempts GROUP BY order_id) a
 WHERE a.order_id = o.order_id
   AND o.status = 'awaiting_payment'
   AND o.payment_started_at IS NULL;
