-- Island-wide delivery (owner, 2026-12-02; docs/plans/island-wide-delivery.md).
--
-- SribeesExpress tells us, per postal city, who carries the last mile:
-- its own riders ('own') or a partner courier it hands parcels to
-- ('partner', e.g. Koombiyo), and the delivery promise in working days.
-- The coverage sync stores that here; NULL = not reported yet = treated as
-- 'own', which is exactly how every postal city behaved before.
ALTER TABLE post_office_directory
    ADD COLUMN IF NOT EXISTS delivery_mode varchar(10),
    ADD COLUMN IF NOT EXISTS partner_name varchar(60),
    ADD COLUMN IF NOT EXISTS eta_min_days integer,
    ADD COLUMN IF NOT EXISTS eta_max_days integer;

-- The branch manager's switch: may this product be sent to a partner-carried
-- area? Default true; chilled products are switched off per branch by the
-- go-live data step, never here (this file replays on every deploy).
ALTER TABLE branch_inventory
    ADD COLUMN IF NOT EXISTS ships_out_of_area boolean NOT NULL DEFAULT true;

-- delivery_mode: who carries this order, fixed at checkout ('own' | 'partner';
-- NULL = an order from before = 'own'). Decides the handover code (own riders
-- only) and whether the customer may still cancel once the partner has it.
-- partner_*: filled from the courier webhook once Express hands it over.
ALTER TABLE orders
    ADD COLUMN IF NOT EXISTS delivery_mode varchar(10),
    ADD COLUMN IF NOT EXISTS partner_courier varchar(60),
    ADD COLUMN IF NOT EXISTS partner_tracking_no varchar(60),
    ADD COLUMN IF NOT EXISTS partner_tracking_url varchar(500);
