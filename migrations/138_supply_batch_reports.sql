-- Sribees Supply's stock batches, copied here for the Super Admin branch product report
-- (owner, 2026-12-05): expiry date, what Supply still records on hand, and Supply's base
-- price (what one unit cost us). Report only: nothing here moves stock or money.
-- Supply sends every batch (old ones too) by its own batch id; sending again overwrites.
-- Safe to replay.
CREATE TABLE IF NOT EXISTS supply_batch_reports (
    supply_batch_id UUID PRIMARY KEY,
    branch_id UUID NOT NULL,
    product_id UUID NOT NULL,
    variant_id UUID,
    receipt_line_id UUID,
    batch_no VARCHAR(40) NOT NULL,
    receipt_no VARCHAR(40),
    received_date DATE,
    expires_on DATE,
    quantity_received NUMERIC(14,3) NOT NULL CHECK (quantity_received >= 0),
    supply_remaining NUMERIC(14,3) NOT NULL CHECK (supply_remaining >= 0),
    unit VARCHAR(10) NOT NULL DEFAULT 'each',
    base_price NUMERIC(12,2) CHECK (base_price >= 0),
    status VARCHAR(12) NOT NULL DEFAULT 'available',
    synced_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_supply_batch_reports_branch_product
    ON supply_batch_reports (branch_id, product_id);
