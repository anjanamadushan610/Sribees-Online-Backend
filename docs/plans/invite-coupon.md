# Invite coupon (owner, 2026-12-03)

## What the owner asked for

One coupon, made in the admin Coupons page, for **every customer who joined with an invite
code** (the code from Invite Friends in the app, or a Partner's code). A customer who signed up
without a code never sees it and cannot use it. The coupon has the usual settings: fixed or %,
max discount, min order, uses per customer, dates, budget.

## Decisions (owner, in chat 2026-12-03)

1. Where: the existing coupon form. "Target Customers" gets a fourth choice, **Invite Code
   Sign-ups** (`target_customer_type = 'invited'`). No new page.
2. Partner codes count the same as customer codes.
3. A code entered **after the customer had already ordered** does not count. The app takes the
   code on the Complete Profile screen after sign-up, and the server accepts it once, at any time.
   Without this rule an old customer could get the coupon with a friend's code.
4. Customers who joined with a code before this feature, and have not ordered yet, qualify.
5. **Both coupons, never one lost:** while a first-order coupon is open to the customer, the
   invite coupon waits for the second order. The app shows it locked: "ඔබේ දෙවෙනි ඇණවුමට වෙන්
   කර ඇත." When no first-order coupon is open, it works on the first order.
6. An invite coupon must have a **Total campaign budget**. It cannot be First order only, and it is
   always Public, but only invited customers see it.
7. The old "Referral Campaigns" (Partners page, `REFERRAL_PROMOTIONS_ENABLED`, off on prod) stays
   off and untouched, so nobody gets two invite rewards.
8. Later, not in this change: the app showing an error for a wrong invite code (needs an app
   release), and the invite share text naming the coupon value.

## How it works

`CouponService.invite_state(db, user_id, branch_id)`:

| State | When |
|---|---|
| `not_invited` | no `referred_by_user_id` / `referred_by_partner_id`, or a live order exists from before `referred_at` |
| `ok` | invited, and either already has a live order, or no first-order coupon is open to them |
| `wait` | invited, no live order yet, and a first-order coupon is open to them at this branch |

"Live order" means the same as for first-order coupons: cancelled, delivery-failed and
returned-to-origin orders don't count. A first-order coupon is "open" when it is active, in date,
has budget and uses left at the branch, and is the customer's to use. That means it is issued
to them or to nobody in particular, they are on its whitelist if it has one, and they already
hold its loyalty level if it has one (a 0-point level holds everyone). Private typed codes count
too: a WELCOME code handed out on a flyer is still a coupon the customer would lose.

`CouponService.validate(..., invite_state=)` refuses an invite coupon unless the state is `ok`.
It fails closed: a caller that does not pass the state gets a refusal. Every caller passes it:
cart apply, cart re-check, quote, order create, `/coupons/evaluate`, the popup. Offers lists
(`/available`, `/collected`, `/evaluate`, `/collect`, `/collect-many`, popup) hide an invite
coupon from anyone who is `not_invited`.

Push ("Notify customers"): sent to invited customers whose state is `ok`. Like a whitelist coupon,
it keeps checking for the coupon's whole life, so a new invitee, or one whose coupon stops waiting
after the first order, gets one push. A **branch** invite coupon is pushed only to invitees that
branch has already served. A new invitee's branch is unknown until they order, and a code that
checkout refuses as "wrong branch" is worse than no push. So **All branches** is the
recommended setting. The expiry reminder also skips anyone whose state is not `ok`.

Known limit: someone can make a second account with their own invite code. The budget cap and
"once per customer" bound the cost; phone OTP is the only identity check at sign-up.

No migration: `target_customer_type` is a free `VARCHAR(20)`.

## Done = these pass

- `tests/integration/test_invite_coupon.py` (real Postgres, over HTTP):
  - an invited customer sees and redeems it at checkout; a customer without a code does not see
    it and is refused;
  - a customer's code and a Partner's code, typed through `/referrals/redeem`, both count;
  - a code entered after an order does not count; a code then an order does;
  - with a first-order coupon open: the invite card is locked with the Sinhala reason and is
    refused; after the first order with the first-order coupon, the invite coupon applies;
  - a first-order coupon issued to someone else does not hold it back;
  - checkout refuses an invite coupon already in the cart if a first-order coupon opens meanwhile;
  - whitelisted and 0-point-level first-order coupons also make it wait;
  - admin: no budget, First order only, Private, or a loyalty level are refused (create and edit,
    including switching an existing coupon to invite and clearing its budget later);
  - the push reaches invitees once, never others, and later invitees too; a waiting invitee gets
    it after their first order; a branch coupon reaches only that branch's invitees.
- Full backend suite and `ruff check .` green.
- Admin: `tsc -b` clean.
