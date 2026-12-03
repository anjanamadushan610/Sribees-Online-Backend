-- A super admin's manual wallet credit or debit from the admin web (owner,
-- 2026-12-03). The money is the wallet_transactions row (reason = category);
-- this keeps why, who, and the idempotency key. Safe to run twice.
CREATE TABLE IF NOT EXISTS wallet_adjustments (
    adjustment_id UUID PRIMARY KEY,
    user_id UUID NOT NULL REFERENCES users(user_id),
    transaction_id UUID NOT NULL UNIQUE REFERENCES wallet_transactions(transaction_id),
    category VARCHAR(40) NOT NULL,
    amount NUMERIC(10,2) NOT NULL,
    note TEXT NOT NULL,
    admin_id UUID REFERENCES admins(admin_id),
    idempotency_key VARCHAR(100) UNIQUE,
    notified BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_wallet_adjustments_user_id ON wallet_adjustments (user_id);

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ck_wallet_adjustments_category') THEN
        ALTER TABLE wallet_adjustments ADD CONSTRAINT ck_wallet_adjustments_category CHECK (
            category IN ('promo_credit', 'goodwill_credit', 'correction_credit', 'correction_debit'));
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ck_wallet_adjustments_amount') THEN
        ALTER TABLE wallet_adjustments ADD CONSTRAINT ck_wallet_adjustments_amount CHECK (amount > 0);
    END IF;
END $$;

-- Largest single adjustment, in rupees. Change the value to change the limit.
INSERT INTO app_settings (setting_id, key, value, description, is_active)
VALUES (gen_random_uuid(), 'wallet_adjustment_max', '5000',
        'Largest single manual wallet credit/debit a super admin can make (LKR)', TRUE)
ON CONFLICT (key) DO NOTHING;
