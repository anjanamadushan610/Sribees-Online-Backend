-- Island-wide delivery go-live data step (owner, 2026-12-02).
-- docs/plans/island-wide-delivery.md. Run ONCE per environment, by hand, AFTER
-- migration 134 and AFTER SribeesExpress serves every postal city
-- (partner zone deployed + one coverage sync, so courier ids are filled).
--
--   psql -v branch_code=BMA01 -v offer_min=30000 -v offer_months=2 -f island_rollout.sql
--
-- RUN ONCE. After it, Super Admin / Branch Manager choices (a district locked
-- again, a chilled item switched back on) belong to them; a second run would
-- undo them, so the script records a marker in app_settings and refuses to run
-- again. The serving branch is named by code here, never in application code.
\set ON_ERROR_STOP on
BEGIN;

SELECT EXISTS (SELECT 1 FROM app_settings WHERE key = 'ops.island_rollout_2026_12') AS already_done \gset
\if :already_done
  \echo 'island_rollout already ran here (app_settings ops.island_rollout_2026_12); nothing changed.'
  \quit
\endif

-- Express must already report partner areas (partner zone deployed + a
-- coverage sync); otherwise this would launch nothing new yet record the
-- marker, and could never be run again.
SELECT count(*) > 0 AS express_synced FROM post_office_directory
 WHERE delivery_mode = 'partner' AND courier_postal_city_id IS NOT NULL \gset
\if :express_synced
\else
  \echo 'No partner-area postal city synced from SribeesExpress yet; run the coverage sync first. Nothing changed.'
  \quit
\endif

SELECT branch_id AS serving_branch_id, name AS serving_branch_name
  FROM branches WHERE code = :'branch_code' AND is_active \gset
\if :{?serving_branch_id}
\else
  \echo 'No active branch with that code'
  \quit
\endif

-- 1. Every province and district unlocked.
UPDATE location_provinces SET is_unlocked = true, unlocked_at = COALESCE(unlocked_at, now()),
       updated_by = 'island-rollout-2026-12' WHERE NOT is_unlocked;
UPDATE location_districts SET is_unlocked = true, unlocked_at = COALESCE(unlocked_at, now()),
       updated_by = 'island-rollout-2026-12' WHERE NOT is_unlocked;

-- 2. Every postal area the courier delivers to AND has priced (a courier id from
--    the sync) is launched. Run before the sync, this launches nothing new, so
--    no customer is offered a town checkout would refuse.
UPDATE post_office_directory SET is_launched = true
 WHERE is_active AND courier_postal_city_id IS NOT NULL AND NOT is_launched;

-- 3. Every launched postal area with no branch is served by this branch.
--    Areas another branch already serves are left alone.
INSERT INTO post_office_branch_mapping
       (mapping_id, post_office, branch_id, branch_name, district, province, is_active, created_at, updated_at)
SELECT gen_random_uuid(), d.post_office, :'serving_branch_id'::uuid, :'serving_branch_name',
       d.district, d.province, true, now(), now()
  FROM post_office_directory d
 WHERE d.is_launched
   AND d.courier_postal_city_id IS NOT NULL
   AND NOT EXISTS (SELECT 1 FROM post_office_branch_mapping m
                    WHERE lower(m.post_office) = lower(d.post_office));

-- 4. Chilled products (backups/chilled-products-2026-11-02.csv, 57 rows)
--    are not sent to partner-courier areas from this branch.
UPDATE branch_inventory bi SET ships_out_of_area = false
  FROM (VALUES
    ('a68ae143-e88d-4e27-ad3d-c48cde46c3b9'::uuid),  -- Kotmale Cheese Wedges 120g
    ('9f23d3b7-2ba7-4049-9fba-c14ddf4e1aba'::uuid),  -- Kotmale Processed Cheese Wedges 120g
    ('23585ddb-732a-4297-a48b-c899a1d21ec7'::uuid),  -- Chello Set Kiri Dairy Dessert 250g
    ('9c6a190b-66c4-4360-ae7f-c42be9a08ab8'::uuid),  -- Chello Set Kiri Dairy Dessert 43g
    ('650b6fe4-7423-4602-9ee9-0ac82daa9295'::uuid),  -- Indra Watalappan 80g
    ('fc43a3c8-b82e-4927-858e-da3012805363'::uuid),  -- Niyamai Custard Jelly Pudding Green 80ml
    ('524be4bd-910b-4327-9f99-5f640ca0939e'::uuid),  -- Niyamai Custard Jelly Pudding Red 80ml
    ('d4db0a71-e2a0-4efd-9819-0ab2fc642103'::uuid),  -- Niyamai Custard Jelly Pudding Yellow 80ml
    ('e3c4b344-e6e5-457d-9801-32844cbbb8e7'::uuid),  -- Niyamai Watalappan 80ml
    ('777c5686-cf59-4242-a54e-3fdc4289ec0c'::uuid),  -- Chello Rich Yoghurt Drink 180ml
    ('14fa828c-8d16-438d-8a68-f5c02fe4363d'::uuid),  -- Chello With Basil Seeds Yoghurt Drink 180ml
    ('83c425a8-04bf-431c-b5df-e519307bf1f8'::uuid),  -- Richlife Vanilla Flavoured Drinking Yoghurt 180ml
    ('d1b9cab4-b630-4cd3-87f4-f4a1fce4d1c2'::uuid),  -- Astra Fat Spread 100g
    ('263c9a29-70f7-49bf-b045-7124e82cc35c'::uuid),  -- Astra Fat Spread 250g
    ('0bfe15ff-9dd8-4270-b57f-05521e0b841b'::uuid),  -- Astra Fat Spread 40g
    ('d45dc726-8a9e-4f87-a5e1-46fa848759cc'::uuid),  -- Astra Fat Spread 50g
    ('87da6ec9-2df5-451c-994f-79933deaa2db'::uuid),  -- Astra Soft Fat Spread 100g
    ('41121a37-2d85-483e-93e9-bd3524ddbc4f'::uuid),  -- Meadowlea Fat Spread 100g
    ('e90717fc-e481-45f9-8fce-3a9078995b3c'::uuid),  -- Meadowlea Fat Spread 40g
    ('6c209315-8c08-4b3a-ab3f-645f4ef85da5'::uuid),  -- Anchor Newdale Chocolate Flavoured Milk 150ml
    ('e5456ff9-aee8-4b7a-89ef-a9df00fd957a'::uuid),  -- Anchor Newdale Vanilla Flavoured Milk 150ml
    ('2ca371ab-f09d-4011-8d45-b40ebe514256'::uuid),  -- Daily Chocolate Flavoured Milk 180ml
    ('e1c67888-f507-44a1-9134-f19e4573244e'::uuid),  -- Daily Vanilla Flavoured Milk 180ml
    ('ece880f3-872d-4065-9661-a5edacd4f0d5'::uuid),  -- Heritage Dairies Chocolate Flavoured Milk 250ml
    ('1867d886-ebec-4658-9877-63bb9a4ec728'::uuid),  -- Heritage Dairies Vanilla Flavoured Milk 250ml
    ('5f55cc43-c6d4-40bb-a49e-856aa7af33de'::uuid),  -- Richlife Vanilla Flavoured Milk 180ml
    ('94ee1f70-2a14-4161-869d-3c7ef9cf9c98'::uuid),  -- Ambewela Fresh Milk 1l
    ('14db310e-e386-4ac0-a367-e3abca0df226'::uuid),  -- Ambewela Fresh Milk Full Cream 200ml
    ('c233e490-cb88-4f02-b027-3bb7173aae49'::uuid),  -- Suddhi From Fresh Milk 1000ml
    ('0711d85e-adc5-4f3f-a926-d43f1ca01384'::uuid),  -- Elephant House Double Delight Ice cream 1l
    ('9998d6c2-2d42-4f20-9433-bb6da1c2ad42'::uuid),  -- Elephant House Karutha Kolumban Ice Cream 900ml
    ('1463fb67-fb96-4622-aabd-a8d2b83645ea'::uuid),  -- Elephant House Kithul Hakuru Ice Cream 900ml
    ('389b50a2-06f1-4e67-880a-d96df2f3fa84'::uuid),  -- Elephant House Vanilla Flavoured Ice Cream 1l
    ('fbe8554b-4ae8-429e-8c4b-6464eda06dbb'::uuid),  -- Elephant House Vanilla Flavoured Ice Cream 2l
    ('75670fd6-cfb7-47c1-bd94-1595b59228ec'::uuid),  -- Elephant House Vanilla Flavoured Ice Cream 4l
    ('f34b1436-4894-41e3-a782-d3c6e0c16ecf'::uuid),  -- Elephant House Wonder Cone Ice Cream 120ml
    ('6362e49d-4a32-4c06-8726-24838283f380'::uuid),  -- Kotmale Vanilla Ice Cream 1l
    ('59180159-283a-4a6c-bcdd-b1423b5592a7'::uuid),  -- Kotmale Vanilla Ice Cream 80ml
    ('5dba6daa-ea71-4a9d-a38d-de162b02a834'::uuid),  -- Magic Choco Chocolate Ice Cream 75ml
    ('9e37a373-52f6-404f-ae95-36cf0be6901e'::uuid),  -- Magic Cone Chocolate Ice Cream 120ml
    ('6c5c1f5f-7484-41ba-8c00-cdd226532e71'::uuid),  -- Magic Cone Vanilla Ice Cream 120ml
    ('4b15e446-f892-4e78-903d-caad7e778359'::uuid),  -- Magic Divul Ice Cream 75ml
    ('8553876e-87a7-4782-bd42-b879c565bc63'::uuid),  -- Magic Faluda Ice Cream 75ml
    ('07c6aa9f-ec7d-42ac-b7d8-957203d2a3a7'::uuid),  -- Magic Kithul Ice Cream 80ml
    ('dcc2c6c0-438f-49a1-853b-52bb79842455'::uuid),  -- Magic Tango Mango Ice Cream 75ml
    ('ca1f2fbe-7580-411d-9a13-416ba601356f'::uuid),  -- Magic Vanilla Ice Cream 1l
    ('db3bdeeb-1e20-45b6-9956-8ffe5d3bb979'::uuid),  -- Magic Vanilla Ice Cream 500ml
    ('4da4db54-79de-41ee-8104-4d19ba8e12bb'::uuid),  -- Goldi Chicken Sausages 220g
    ('bfb4a78b-77f2-4d31-951c-5387252e3cba'::uuid),  -- Goldi Chicken Sausages 380g
    ('b7446373-de4b-4e50-9331-b85b2b326c64'::uuid),  -- Keells Krest Chicken Meatballs 100g
    ('8b9dc7ed-afa5-42bf-a28c-ec98d136b30d'::uuid),  -- Keells Krest Chicken Sausages Skinless 100g
    ('c62b3f39-ddd6-436f-8a4b-36a32c857325'::uuid),  -- Keells Krest Jumbo Tandoori Chicken Sausages 330g
    ('e5c136ed-22ed-49c4-9d23-15a80b9ac753'::uuid),  -- Ambewela Mango Flavoured Set Yoghurt 80g
    ('c4b84125-5ca4-4559-bb8b-46f0316e7b83'::uuid),  -- Ambewela Set Yoghurt 80g
    ('84d8671c-b8e7-45e9-944c-f055cf811cf4'::uuid),  -- Anchor Newdale Vanilla Flavoured Set Yoghurt 80g
    ('e099811f-79ac-480a-b404-8a9b4e615b86'::uuid),  -- Chello Jelly Fruit Set Yoghurt 80g
    ('107ea8f9-7674-4a38-8956-2ede01e79f7a'::uuid)  -- Ella Set Yoghurt 80g
  ) AS chilled(product_id)
 WHERE bi.product_id = chilled.product_id
   AND bi.branch_id = :'serving_branch_id'::uuid
   AND bi.ships_out_of_area;

-- 5. The branch's free-delivery offer: orders over offer_min only, running
--    offer_months from when it was switched on (owner 2026-12-02: one month
--    beyond the first = 2). Absolute, so a re-run changes nothing. It applies
--    only in own-rider areas -- enforced in code.
UPDATE free_delivery_branch_offers
   SET min_order = :'offer_min'::numeric,
       months = :'offer_months'::int
 WHERE branch_id = :'serving_branch_id'::uuid;

INSERT INTO app_settings (setting_id, key, value, description, is_active)
VALUES (gen_random_uuid(), 'ops.island_rollout_2026_12', now()::text,
        'Marker: scripts/island_rollout.sql ran (island-wide delivery go-live). Do not delete.', false);

-- Checks (read them before COMMIT is reached by the script's end).
SELECT count(*) FILTER (WHERE NOT is_unlocked) AS provinces_locked FROM location_provinces;
SELECT count(*) FILTER (WHERE NOT is_unlocked) AS districts_locked FROM location_districts;
SELECT count(*) AS launched,
       count(*) FILTER (WHERE courier_postal_city_id IS NULL) AS launched_without_courier_id
  FROM post_office_directory WHERE is_launched;
SELECT branch_name, count(*) AS mapped FROM post_office_branch_mapping WHERE is_active GROUP BY 1;
SELECT count(*) FILTER (WHERE NOT ships_out_of_area) AS not_shipping_out
  FROM branch_inventory WHERE branch_id = :'serving_branch_id'::uuid;
SELECT min_order, months, enabled, enabled_at FROM free_delivery_branch_offers
 WHERE branch_id = :'serving_branch_id'::uuid;

COMMIT;
