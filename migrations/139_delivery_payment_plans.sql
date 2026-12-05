-- Delivery services and payment plans (owner 2026-12-05,
-- docs/plans/delivery-services.md). The customer sees one delivery range and
-- picks a payment plan; SribeesExpress picks the courier after packing and
-- tells us its real fee and the final cash to collect. NULL everywhere = an
-- order placed the old way (one fee, COD or full online). Safe to replay.
ALTER TABLE orders ADD COLUMN IF NOT EXISTS payment_plan VARCHAR(30);
-- The delivery range shown at checkout (our own fixed per-kg charges included).
ALTER TABLE orders ADD COLUMN IF NOT EXISTS delivery_fee_min NUMERIC(10, 2);
ALTER TABLE orders ADD COLUMN IF NOT EXISTS delivery_fee_max NUMERIC(10, 2);
-- The courier part of the fee the customer paid us online (plan B: the top of the range).
ALTER TABLE orders ADD COLUMN IF NOT EXISTS delivery_fee_paid_online NUMERIC(10, 2);
-- The courier's real fee, once SribeesExpress knows it (after handover).
ALTER TABLE orders ADD COLUMN IF NOT EXISTS delivery_fee_actual NUMERIC(10, 2);
-- The goods' cash the courier collects (plans B and C), before any fee adjustment.
ALTER TABLE orders ADD COLUMN IF NOT EXISTS goods_cod_amount NUMERIC(12, 2);
-- What the courier collects at the door, final once the service and its fee are known.
ALTER TABLE orders ADD COLUMN IF NOT EXISTS cod_amount_final NUMERIC(12, 2);
-- Delivery fee waived by an offer: the courier part is 0 and only our riders carry it.
ALTER TABLE orders ADD COLUMN IF NOT EXISTS delivery_fee_waived BOOLEAN NOT NULL DEFAULT FALSE;
-- Plan B overpayment beyond the goods, already credited to the wallet (the total so far).
ALTER TABLE orders ADD COLUMN IF NOT EXISTS delivery_refund_credited NUMERIC(10, 2) NOT NULL DEFAULT 0;
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ck_orders_payment_plan') THEN
        ALTER TABLE orders ADD CONSTRAINT ck_orders_payment_plan CHECK (
            payment_plan IS NULL OR payment_plan IN
            ('goods_online_fee_at_door', 'fee_online_goods_cod', 'full_cod')
        );
    END IF;
END $$;
