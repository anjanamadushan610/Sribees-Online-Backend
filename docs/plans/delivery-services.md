# Delivery services and split payment plans

Owner interview, 2026-12-05 (3 MCQ rounds). Replaces the single "Island (Koombiyo)" partner zone of
`island-wide-delivery.md` with **delivery services** managed in the SribeesExpress dashboard, and replaces
"full online" payment with three payment plans.

## What the owner decided

1. **Services, not a courier.** Express staff add any number of delivery services in the Express dashboard.
   Each one has a courier name used inside the company only, a **customer-facing name** set in the dashboard,
   a price for the **first kg** and for **each further kg**, and an ETA in working days.
   SribeesExpress (own riders) is one of these services.
2. **The customer never sees a courier's name.** The app and web show only the name we set and the price range.
   Koombiyo becomes one service among others, with no "Koombiyo" anywhere in client code or strings.
3. **Who sees which service:** SribeesExpress is offered only where its zone covers the city, which is all of
   Kalutara district today. Outside that area the customer sees the other services' names and ranges and
   picks one. Which services serve which zone is set in the dashboard.
4. **Price range** (weights are unreliable): `fee(estimated weight)` to `fee(estimated weight + 1 kg)`.
   Example: first kg 450, each further kg 250, 1.2 kg parcel shows Rs 450 – 700.
   SribeesExpress inside Kalutara keeps **one exact fee**, as today.
5. **Payment plans.** "Full online" (goods + fee together) is **removed everywhere**.
   - **Plan A, `goods_online_fee_at_door`:** the customer pays the goods online (wallet, then card) and pays
     the delivery fee to the courier at the door. For our own riders, the rider collects that exact fee in cash.
   - **Plan B, `fee_online_goods_cod`:** the customer pays the delivery fee online **at the top of the range**
     and pays the goods by COD. When staff hand the parcel over they type the courier's **actual fee** in
     Express, and the COD to collect becomes `goods − (fee paid − actual fee)`. If the actual fee is higher
     than what was paid, the difference is added to the COD.
   - **Plan C, `full_cod`:** goods and fee are both COD. Offered only where SribeesExpress delivers
     (Kalutara today).
   - Plans A, B and C are all offered inside Kalutara. Outside it only A and B are offered, and only where the
     chosen service supports them.
6. **Service switches** in the dashboard: `accepts_goods_cod` (needed for plan B) and
   `collects_fee_at_door` (needed for plan A). A plan the chosen service cannot do is not offered.
7. **A refused COD parcel:** we keep the delivery fee that was paid. The courier's return fee is lower than
   the delivery fee, so there is no limit and no penalty on the customer.
8. **COD remittance:** Express tracks, per parcel and per service, the COD the courier owes us. Staff mark
   each parcel "money received from courier". The dashboard shows what each service still owes.
9. **Wallet** can pay the online part of plan A (goods) and of plan B (fee). Any remainder goes to card (Marx).
   The owner confirmed on 2026-12-05 that card payments work; the refunded Marx payments were tests.

## Guardrails (must not change)

- Own-area behaviour keeps the old rules: handover confirm code, delivery runs and the free-delivery offer
  apply only to the SribeesExpress service. The plug-in rule of [[koombiyo-temporary-plugin]] still holds:
  moving a city to an own zone flips everything, with no branching on a courier or district name.
- Cashback, referral commission and the coupon basis stay on goods only. The delivery fee never earns any of them.
- Refund rules of the money invariants still hold. A refund has two halves, a fee is its own ledger line, and
  a wallet never goes below zero.
- `ships_out_of_area` per product and the chilled-goods rule are unchanged.
- No courier name in any customer-facing API field, push, SMS, email, PDF or web page.
  The tracking link text is generic ("Track parcel").

## Design

### SribeesExpress (backend + dashboard)

- New table `delivery_services`, with these columns:
  - `id`, `code`, `courier_name`
  - `display_name_en`, `display_name_si`, `display_name_ta`
  - `kind` (own | partner)
  - `first_kg`, `after_kg`, `return_first_kg`, `return_after_kg`
  - `eta_min_days`, `eta_max_days`, `tracking_url_template`
  - `accepts_goods_cod`, `collects_fee_at_door`, `is_active`, `sort_order`
- New table `zone_services` (`zone_id`, `service_id`) records which services serve a zone.
- Migration:
  - Make an own service `SBX` that prices through the existing zone lanes.
  - Make a partner service from the "Island (Koombiyo)" zone's partner fields.
  - Link SBX to the own zones and the partner service to the Island zone.
  - The zone's `fulfilment` and `partner_*` columns stay readable until Online has moved (compat), and are
    dropped in a later migration.
- `/ecommerce/quotes` returns `options[]`, one per service available for the destination. Each option has:
  - `service_code`, `display_name{en,si,ta}`, `kind`, `eta_min_days`, `eta_max_days`
  - `fee` (own) or `fee_min` / `fee_max` (partner)
  - `plans[]`, the plans this service allows here
- Booking takes `service_code`, `payment_plan`, `fee_paid_online` and `goods_cod`. Partner handover needs the
  tracking number **and the actual fee**. Express computes the final `cod_amount` and sends it in the webhook.
- COD remittance:
  - Each parcel has `cod_expected`, `cod_received_at` and `cod_received_by`.
  - Staff mark parcels received, one at a time or in bulk.
  - A per-service "owed" view in the dashboard shows what each service still owes.
- Dashboard: a Services page (CRUD, the two switches, which zones each service serves) and the handover
  dialog with the "actual fee" field.

### Online backend

- The quote and cart carry `delivery.options[]` from Express, with no courier name.
- The checkout request carries `service_code` and `payment_plan`. The server checks the plan against the
  option's `plans[]` and refuses anything else, in en/si/ta.
- New order columns:
  - `delivery_service_code`, `delivery_service_label` (the snapshot the customer saw), `payment_plan`
  - `delivery_fee_min`, `delivery_fee_max`, `delivery_fee_paid_online`, `delivery_fee_actual`
  - `goods_cod_amount`, `cod_amount_final`
- Money:
  - The online amount is the goods (plan A) or `fee_max` (plan B). It runs through the existing
    awaiting_payment, Marx and wallet flow.
  - Plan C is the old COD path.
  - The adjustment from the webhook updates `cod_amount_final` and is recorded in Finance.
- Payment catalog: the "full online" choice disappears. Card and wallet become the means for the online part.
- Old app versions cannot place an order with these plans. At go-live, raise `mobile_minimum_version` to the
  new release so old apps must update.

### Clients (mobile + web)

- Checkout step 1: delivery options, each with the name we set, the range (or exact fee) and the days.
- Checkout step 2: payment plan cards, each stating "Pay now: X" and "Pay on delivery: Y" (Y is "to the
  delivery service" for plan A). Wallet applies to "pay now".
- Order details show the plan and the amounts. After handover they show the final COD amount.
- Every string is in en/si/ta. Neither client contains a courier name.

## Done = these checks pass

1. Express tests:
   - Service CRUD works.
   - A Kalutara city quotes only SBX with one exact fee.
   - An outside city quotes only partner services, with `fee_max − fee_min = after_kg` (the +1 kg rule).
   - Plans are filtered by the switches.
   - The final COD equals `goods − (paid − actual)`, including the case where actual is greater than paid.
2. Online tests:
   - The plan matrix holds. `full_cod` is refused outside own areas. A plan the service does not allow is
     refused.
   - The online amount is correct for each plan.
   - The wallet part plus the card part equals the online amount.
   - A test scans every customer-facing JSON for every `courier_name` and finds none.
3. Dev end to end: six orders on dev (plans A, B, C inside Kalutara; A and B outside, plus a refused plan-B
   parcel). They are booked, handed over with an actual fee, delivered and marked COD received, and every
   amount is correct.
4. Invariant SQL on dev and prod after go-live returns 0 rows:
   `cod_amount_final <> goods_cod_amount - (delivery_fee_paid_online - delivery_fee_actual)` for plan B
   orders that have been handed over.
5. The mobile and web checkouts build. Screenshots of both, in Sinhala, show no courier name.

## Rollout

Express first, backward compatible. Then the Online backend on dev, then web, then mobile (next release,
together with the CashBackBadge guard). A dev end-to-end run comes next. **Go-live to prod and the app
force-update are asked first** (main needs asking). The high-risk money paths (plan B adjustment, COD
remittance, refunds) get a fresh-context reviewer before prod.
