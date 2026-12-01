# Island-wide delivery from the Matugama branch (with Koombiyo for out-of-area)

Owner brief, 2026-12-02 (Sinhala MCQ interview, three rounds). Spans
SRIBEESonline (backend, admin, mobile, web) and SribeesExpress (backend, frontend).

## The task

SRIBEESonline's Matugama branch takes orders from **every postal area in Sri
Lanka**. SribeesExpress accepts them all, but its own riders deliver only in
the areas it serves today (Kalutara district). Every other parcel is handed to
**Koombiyo Delivery** (koombiyodelivery.lk). Until the Koombiyo integration
module exists, staff hand those parcels over by hand and type the Koombiyo
tracking number into Express.

## Owner's decisions

| # | Decision |
|---|---|
| D1 | Third-party courier = Koombiyo Delivery. |
| D2 | Before the Koombiyo module: Express accepts the order, staff hand it to Koombiyo by hand and record the tracking number. |
| D3 | Out-of-area delivery fee = first kg **Rs 450**, every further kg **Rs 250** (editable later in Express > Locations). |
| D4 | Out-of-area orders: **online payment only** (no COD) until the Koombiyo COD remittance flow exists. |
| D5 | Matugama free-delivery offer: minimum order **Rs 1,000 -> Rs 30,000**, and the offer applies **only in own-fleet areas** (Kalutara). |
| D6 | The branch manager decides which products ship out of area, per branch, in the admin web branch inventory page (column + bulk select). |
| D7 | Starting default: **chilled products OFF**, everything else ON. |
| D8 | Out-of-area checkout shows **"2-4 working days"** instead of the branch's delivery runs. |
| D9 | The customer sees the **Koombiyo tracking number + track link** on the order. |

## Architecture (no hard-wired "Kalutara", no hard-wired "Matugama")

The only place that knows "own riders vs partner" is **SribeesExpress's zone**.
Everything else follows it.

```
Express zones.fulfilment = 'own' | 'partner'   (+ partner_name, eta_min_days, eta_max_days)
   |  GET /ecommerce/postal-cities  -> each city carries delivery_mode + eta
   v
Online post_office_directory.delivery_mode / eta_*   (filled by the coverage sync)
   |
   +-- catalogue/cart/checkout: partner area -> hide/refuse products with
   |       branch_inventory.ships_out_of_area = false
   +-- payment: partner area -> COD refused server-side; app hides it
   +-- free delivery branch offer: own-fleet areas only (grants unchanged)
   +-- ETA: partner area -> "2-4 working days" (from eta_*), not delivery runs
   +-- order tracking: partner tracking number + URL from the Express webhook
```

### SribeesExpress
1. Migration: `zones.fulfilment` (default `own`), `partner_name`, `eta_min_days`,
   `eta_max_days`. New zone **"Island (Koombiyo)"**: `partner`, first_kg 450,
   after_kg 250, return rates = same until the owner says otherwise, ETA 2-4.
   Every postal city with `zone_id IS NULL` is pointed at it (Kalutara's 84
   keep their own zone). Idempotent; never overwrites a city that already has a zone.
2. `GET /ecommerce/postal-cities` adds `delivery_mode`, `partner_name`,
   `eta_min_days`, `eta_max_days`; rate quote breakdown adds `delivery_mode`.
3. Partner handover: order fields `partner_courier`, `partner_tracking_no`,
   `partner_handed_over_at`; new status `handed_to_partner` (after
   `collected_at_sorting_center`, before `delivered`); staff endpoint + Express
   frontend button "Handed to Koombiyo" asking for the tracking number; partner
   orders never enter a rider's dispatch list. Webhook to Online carries the
   tracking number and the Koombiyo track URL. Staff mark delivered/returned by
   hand until the module exists.
4. Later (phase 5, separate plan): Koombiyo API module - auto booking, status
   sync, COD remittance.

### SRIBEESonline backend
1. Migration (one-shot, guarded by a marker so the per-deploy replay never
   re-applies it): directory columns `delivery_mode`, `eta_min_days`,
   `eta_max_days`; `branch_inventory.ships_out_of_area boolean NOT NULL DEFAULT true`,
   set **false** for chilled categories (same set as the chilled-off rule);
   all provinces + districts unlocked; every directory row Express serves set
   `is_launched`; every launched postal area without a branch mapped to the
   Matugama branch **by branch id looked up by code in the migration data
   step, not in application code**. Postal names held by two districts
   (Bopitiya, Galpatha, Makandura, Yatiyana) stay as today: the existing row
   only (logged as a known gap).
2. Coverage sync stores `delivery_mode` + ETA.
3. One helper `delivery_mode_for(address|postal_city)`; used by catalogue
   listing (when a delivery location is known), cart validation, quote, order
   creation (refuses non-shippable lines and COD in partner areas - the server
   is the truth, the app only mirrors it).
4. Free delivery branch offer only in `own` areas; Matugama offer
   `min_order = 30000` (data change).
5. Order: `partner_courier`, `partner_tracking_no`, `partner_tracking_url` from
   the courier webhook; exposed on order detail.
6. Delivery-time endpoint returns `{mode: partner, eta_min_days, eta_max_days}`
   for partner areas.

### Admin web
Branch inventory page: "Ships outside own area" column, toggle per row and bulk
select. Order detail: partner + tracking number.

### Mobile app + web storefront
COD hidden when the server says so; ETA text "2-4 working days" (en/si/ta);
tracking number + "Track on Koombiyo" link; non-shippable products shown
unavailable for that address. Mobile needs a Play release.

## Guardrails
- Dev first; production only after the owner says yes (MCQ). Express prod and
  Online prod deploy together: Online must not offer an area before Express quotes it.
- Kalutara behaviour must not change (prices, runs, COD, free delivery other than D5).
- No hard-coded district or branch in application code.
- Money paths (COD refusal, free-delivery scope) get a fresh-context review.
- Migrations replay-safe (Online replays every file each deploy).

## Done = these checks pass
1. **Express SQL:** `select count(*) from postal_cities where zone_id is null` = 0;
   Kalutara cities still on zone "Matugama"; quote for a Jaffna city, 2.5 kg =
   450 + 250 x 2 (or per the existing rounding rule, asserted in a test).
2. **Online SQL (dev):** 9/9 provinces and 25/25 districts unlocked;
   `post_office_branch_mapping` active rows >= launched directory rows - 4;
   chilled products `ships_out_of_area = false`, others true.
3. **Tests (both repos, CI gate green):** partner-area order with COD -> 4xx;
   partner-area cart with a chilled item -> refused; Kalutara COD order still
   accepted; free-delivery offer applies in Kalutara >= 30,000 and never in a
   partner area; webhook with tracking number shows on order detail.
4. **Dev E2E:** guest address in Jaffna -> quote shown, COD absent, ETA "2-4
   working days", order placed by card sandbox; Express shows it in the
   partner-handover queue; "Handed to Koombiyo" with a tracking number appears
   on the Online order.
