ALTER TABLE products
    ADD COLUMN IF NOT EXISTS brand varchar(100),
    ADD COLUMN IF NOT EXISTS sub_brand varchar(100);
