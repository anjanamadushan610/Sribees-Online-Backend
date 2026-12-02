-- Rider cash-change credits our side refused (owner, 2026-12-03). Express
-- keeps such a request pending and still counts its cash for the merchant, so
-- a refusal must be visible to staff instead of a log line every 15 seconds.
-- One row per courier request; removed when it is finally credited.
CREATE TABLE IF NOT EXISTS courier_wallet_credit_issues (
    source VARCHAR(255) PRIMARY KEY,
    request_id INTEGER NOT NULL,
    shipment_id VARCHAR(80) NOT NULL,
    merchant_order_ref VARCHAR(150) NOT NULL,
    amount NUMERIC(12,2) NOT NULL,
    reason VARCHAR(255) NOT NULL,
    first_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    attempts INTEGER NOT NULL DEFAULT 1
);
