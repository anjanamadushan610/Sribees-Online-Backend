"""
Coupon Service — authoritative coupon validation & redemption.

All discount values come from the ``coupons`` table; client-supplied discounts
are never trusted. Used by the cart apply-coupon endpoint (validate only) and
by order creation (validate + atomically increment ``used_count``).
"""
from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional
from uuid import UUID

from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.coupon import Coupon


class CouponValidationError(ValueError):
    """Raised when a coupon is invalid or cannot be applied.

    Subclasses ``ValueError`` so existing endpoint handlers map it to a
    400 with the (user-friendly) message.

    ``code`` names the rule that failed and ``params`` carries its figures, so
    the refusal can be said in the customer's language (the presenter that
    does so is not written yet; tests/test_coupon_error_codes.py pins the
    codes). The English
    message stays exactly as it was: app builds already in the Play Store
    show it verbatim.
    """

    def __init__(self, message: str, code: str = "invalid", **params) -> None:
        super().__init__(message)
        self.code = code
        self.params = params


# Orders in these states never actually cost the branch money, so they release
# their coupon redemption and their share of the campaign budget.
_VOID_STATUSES = ("cancelled", "refunded", "rto_initiated")

# Where a customer stands with an "invited" coupon (target_customer_type
# 'invited', owner 2026-12-03, docs/plans/invite-coupon.md):
# - INVITE_OK: joined with an invite code and may use it now;
# - INVITE_WAIT: joined with a code, but a first-order coupon is still theirs
#   to use, so the invite coupon waits for the second order -- the customer
#   gets both instead of losing one;
# - INVITE_NO: no invite code, or the code was entered after they had already
#   ordered (an existing customer is not a new invitee).
INVITE_OK = "ok"
INVITE_WAIT = "wait"
INVITE_NO = "not_invited"
# Orders that never happened, for the invite rules (as has_completed_order).
INVITE_VOID_STATUSES = ("cancelled", "delivery_failed", "rto_initiated")


def _as_aware_utc(dt: datetime) -> datetime:
    """Coerce a possibly-naive datetime to timezone-aware UTC for comparison."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)



def _canonical_mobile(value: Optional[str]) -> Optional[str]:
    """+94 form, or the input stripped when it is not a mobile number."""
    if not value:
        return None
    from app.utils.identity import normalize_mobile

    try:
        return normalize_mobile(value)
    except ValueError:
        return value.strip() or None


class CouponService:
    """Business logic for validating and redeeming coupons."""

    # ------------------------------------------------------------------
    # Eligibility
    # ------------------------------------------------------------------

    @staticmethod
    def eligible_subtotal(coupon: Coupon, items: list[dict]) -> Decimal:
        """
        The part of the cart this coupon may actually discount.

        Catalog eligibility is the one restriction: when the coupon names
        categories and/or products, only lines matching one of them count, for
        ``min_order_value`` as well as the discount base -- otherwise Rs 2,900
        of other goods could clear a Rs 3,000 minimum for Rs 100 of eligible
        ones. Naming NEITHER means the entire catalog is eligible, which is why
        every coupon that predates the feature keeps working unchanged.

        Quick Sale lines count like any other. There used to be an "exclude
        Quick Sale" switch; its check was dropped on 2026-09-17 and the owner
        confirmed on 2026-09-26 that the rule is not wanted, so the switch left
        the admin too (the column stays, unread).

        Each item needs ``price``, ``quantity``, and (for the restriction to
        bite) ``product_id`` and ``category_id``. A caller that
        cannot supply those gets the full subtotal back rather than a silently
        wrong zero — checkout always supplies them; see
        ``CartService.items_for_coupon``.
        """
        total = Decimal("0")
        for item, eligible in zip(items, CouponService.eligible_mask(coupon, items), strict=True):
            if eligible:
                total += Decimal(str(item["price"])) * Decimal(str(item["quantity"]))
        return total

    @staticmethod
    def eligible_mask(coupon: Coupon, items: list[dict]) -> list[bool]:
        """
        Per line, whether this coupon may discount it -- the rule behind
        :meth:`eligible_subtotal`, kept separate so checkout can share the
        discount out over exactly the lines it came off.
        """
        category_ids = {str(c.category_id) for c in (coupon.eligible_categories or [])}
        product_ids = {str(pr.product_id) for pr in (coupon.eligible_products or [])}
        if not (category_ids or product_ids):
            return [True for _ in items]
        return [
            str(item.get("product_id") or "") in product_ids
            or str(item.get("category_id") or "") in category_ids
            for item in items
        ]

    @staticmethod
    async def enrich_items(
        db: AsyncSession, items: list[dict], branch_id: Optional[UUID]
    ) -> list[dict]:
        """
        Attach ``is_on_sale`` and ``category_id`` to cart lines.

        The Redis cart stores only what the customer chose — product, quantity,
        price — and deliberately not whether the item is on clearance, because
        that changes while the cart sits there. Eligibility must be decided
        against the CURRENT state of the branch's inventory, not a snapshot
        taken when the item was added, or a customer could add an item before a
        Quick Sale started and still stack a coupon on it afterwards.

        Returns copies; the caller's list is left alone.
        """
        from app.models.product import BranchInventory, Product

        ids = []
        for item in items:
            raw = item.get("product_id")
            if not raw:
                continue
            try:
                ids.append(UUID(str(raw)))
            except (ValueError, TypeError):
                continue
        if not ids:
            return [dict(i) for i in items]

        rows = (
            await db.execute(
                select(
                    Product.product_id,
                    Product.category_id,
                    BranchInventory.is_on_sale,
                )
                .select_from(Product)
                .outerjoin(
                    BranchInventory,
                    (BranchInventory.product_id == Product.product_id)
                    & (BranchInventory.branch_id == branch_id),
                )
                .where(Product.product_id.in_(ids))
            )
        ).all()
        meta = {
            str(r.product_id): {
                "category_id": str(r.category_id) if r.category_id else None,
                "is_on_sale": bool(r.is_on_sale),
            }
            for r in rows
        }

        enriched = []
        for item in items:
            copy = dict(item)
            copy.update(meta.get(str(item.get("product_id")), {}))
            enriched.append(copy)
        return enriched

    # ------------------------------------------------------------------
    # Redemption history (used by the per-customer and first-order rules)
    # ------------------------------------------------------------------

    @staticmethod
    async def redemptions_by_user(
        db: AsyncSession, coupon_code: str, user_id: UUID
    ) -> int:
        """
        How many times this customer has already redeemed this code.

        Counted from ``orders`` rather than a counter, and cancelled/refunded
        orders are excluded: a customer whose order was cancelled did not
        actually consume one of their allowed uses, and telling them otherwise
        makes support fix it by hand.
        """
        from app.models.order import Order

        return int(
            await db.scalar(
                select(func.count(Order.order_id)).where(
                    func.lower(Order.coupon_code) == coupon_code.strip().lower(),
                    Order.user_id == user_id,
                    Order.status.notin_(_VOID_STATUSES),
                )
            )
            or 0
        )

    @staticmethod
    async def has_completed_order(
        db: AsyncSession, user_id: UUID, branch_id: Optional[UUID] = None
    ) -> bool:
        """
        Whether this customer has ever placed an order (optionally, at one
        branch). Backs ``first_order_only``.

        Only cancelled or delivery-failed orders are excluded: any confirmed,
        processing, shipped or delivered order counts as a previous order so
        acquisition coupons cannot be reused.
        """
        from app.models.order import Order, OrderStatus

        void_statuses = [
            OrderStatus.CANCELLED.value,
            OrderStatus.DELIVERY_FAILED.value,
            OrderStatus.RTO_INITIATED.value,
        ]
        filters = [
            Order.user_id == user_id,
            Order.status.notin_(void_statuses),
        ]
        if branch_id is not None:
            filters.append(Order.branch_id == branch_id)
        return bool(await db.scalar(select(Order.order_id).where(*filters).limit(1)))

    # ------------------------------------------------------------------
    # Invite coupons (target_customer_type 'invited')
    # ------------------------------------------------------------------

    @staticmethod
    def is_invite_coupon(coupon: Coupon) -> bool:
        return (getattr(coupon, "target_customer_type", None) or "all") == "invited"

    @staticmethod
    async def invite_state(
        db: AsyncSession,
        user_id: Optional[UUID],
        branch_id: Optional[UUID] = None,
        *,
        first_order_coupons: Optional[list] = None,
    ) -> str:
        """
        INVITE_OK / INVITE_WAIT / INVITE_NO for this customer (see the
        constants). ``branch_id`` is the branch the order would go to; it
        decides which first-order coupons count for INVITE_WAIT (None = any).
        ``first_order_coupons`` lets a sweep over many customers pass
        :meth:`first_order_coupons` once instead of loading it per customer.

        Orders are counted as :meth:`has_completed_order` counts them:
        cancelled, delivery-failed and returned-to-origin orders never happened.
        """
        if user_id is None:
            return INVITE_NO
        from app.models.order import Order
        from app.models.user import User

        row = (
            await db.execute(
                select(
                    User.referred_by_user_id,
                    User.referred_by_partner_id,
                    User.referred_at,
                    User.phone,
                ).where(User.user_id == user_id)
            )
        ).first()
        if row is None or (row.referred_by_user_id is None and row.referred_by_partner_id is None):
            return INVITE_NO

        live_order = select(Order.order_id).where(
            Order.user_id == user_id, Order.status.notin_(INVITE_VOID_STATUSES)
        )
        # The code must have been entered before the customer's first order.
        # referred_at is NULL only on very old bindings; those count as entered
        # at sign-up.
        if row.referred_at is not None and await db.scalar(
            live_order.where(Order.created_at < row.referred_at).limit(1)
        ):
            return INVITE_NO
        if await db.scalar(live_order.limit(1)):
            return INVITE_OK  # their first order is behind them

        if first_order_coupons is None:
            first_order_coupons = await CouponService.first_order_coupons(db, branch_id)
        if await CouponService._any_open_to(db, first_order_coupons, user_id, row.phone):
            return INVITE_WAIT
        return INVITE_OK

    @staticmethod
    async def first_order_coupons(db: AsyncSession, branch_id: Optional[UUID] = None) -> list:
        """
        First-order coupons anyone could still redeem now at this branch (None
        = any branch): live, in date, budget and uses left. Private typed codes
        count too -- a WELCOME code handed out on a flyer is still a first-order
        coupon the customer would lose. Who among customers may use each is
        :meth:`_any_open_to`.
        """
        now = datetime.now(timezone.utc)
        stmt = select(Coupon).where(
            Coupon.is_active.is_(True),
            Coupon.first_order_only.is_(True),
            Coupon.target_customer_type != "invited",
            Coupon.valid_from <= now,
            Coupon.valid_until >= now,
        )
        if branch_id is not None:
            stmt = stmt.where(or_(Coupon.branch_id.is_(None), Coupon.branch_id == branch_id))
        return [
            c
            for c in (await db.execute(stmt)).scalars().all()
            if not c.is_budget_depleted
            and (c.usage_limit is None or (c.used_count or 0) < c.usage_limit)
        ]

    @staticmethod
    async def _any_open_to(
        db: AsyncSession, coupons: list, user_id: UUID, phone: Optional[str]
    ) -> bool:
        """Is one of these first-order coupons this customer's to use: issued to
        them or to nobody in particular, on its list if it has one, and from a
        loyalty level they already hold (a level from 0 points holds everyone)."""
        points: Optional[int] = None
        for coupon in coupons:
            if coupon.target_user_id is not None and coupon.target_user_id != user_id:
                continue
            if not CouponService.whitelist_allows(coupon, user_id, phone):
                continue
            if coupon.min_tier_id is not None:
                tier = getattr(coupon, "min_tier", None)
                if tier is None:
                    continue
                if points is None:
                    from app.services.loyalty_service import LoyaltyService

                    points = await LoyaltyService.get_points(db, user_id) or 0
                if points < tier.min_points:
                    continue
            return True
        return False

    @staticmethod
    async def invite_fact(
        db: AsyncSession, coupon: Coupon, user_id: Optional[UUID], branch_id: Optional[UUID]
    ) -> Optional[str]:
        """The ``invite_state`` argument :meth:`validate` needs: looked up only
        for an invite coupon, None (not needed) for any other."""
        if not CouponService.is_invite_coupon(coupon):
            return None
        return await CouponService.invite_state(db, user_id, branch_id)

    @staticmethod
    async def get_by_code(db: AsyncSession, code: str) -> Optional[Coupon]:
        """Look up a coupon by code (case-insensitive)."""
        result = await db.execute(
            select(Coupon).where(func.lower(Coupon.code) == code.strip().lower())
        )
        return result.scalar_one_or_none()

    @staticmethod
    def validate(
        coupon: Coupon,
        subtotal: Decimal,
        now: Optional[datetime] = None,
        branch_id: Optional[UUID] = None,
        *,
        user_id: Optional[UUID] = None,
        user_redemptions: Optional[int] = None,
        user_has_completed_order: Optional[bool] = None,
        user_points: Optional[int] = None,
        user_phone: Optional[str] = None,
        invite_state: Optional[str] = None,
    ) -> None:
        """
        Enforce all coupon rules. Raises :class:`CouponValidationError` with a
        user-friendly message on the first failure.

        ``branch_id`` is the branch fulfilling the order. A coupon owned by a
        branch is only redeemable there; ``coupon.branch_id IS NULL`` means
        network-wide and is accepted everywhere. Callers that genuinely have
        no branch context yet (a pre-cart code preview) may omit it, but the
        checkout path must always pass it — otherwise a Colombo promotion
        could be burned against a Galle order.

        ``subtotal`` must be the ELIGIBLE subtotal (see :meth:`eligible_subtotal`),
        not the raw cart total, so ``min_order_value`` is measured against the
        goods the coupon can actually discount.

        The three keyword arguments carry facts this synchronous method cannot
        look up itself. Each is checked only when supplied, so a caller with no
        customer context (the pre-cart preview) still gets every rule that does
        not need one — and ``OrderService`` supplies all of them, which is what
        makes checkout the authoritative gate:

        - ``user_id`` — checked against a targeted (1-to-1) coupon.
        - ``user_redemptions`` — this customer's prior redemptions, for
          ``per_user_limit``.
        - ``user_has_completed_order`` — for ``first_order_only``.
        - ``user_points`` — the customer's loyalty points, for a members-only
          coupon (``min_tier_id``). Unlike the others this one fails CLOSED:
          a members-only coupon is refused when the caller did not say who is
          asking, because "we didn't check" must never mean "anyone may".
        - ``invite_state`` -- :meth:`invite_fact` for an invite coupon. Fails
          CLOSED as well: an invite coupon is refused unless it says INVITE_OK.
        """
        now = now or datetime.now(timezone.utc)
        now = _as_aware_utc(now)

        # Checked BEFORE is_active: auto_stop_on_budget switches the coupon off
        # the moment the budget runs out, so a depleted campaign is also
        # inactive and the generic message would win the race. A customer
        # holding a code from a finished campaign should be told the promotion
        # ended, not handed something that reads like their code is broken.
        #
        # Distinct from "usage limit" for the same reason: the offer is over,
        # the customer did not do anything wrong.
        if coupon.is_budget_depleted:
            raise CouponValidationError("This promotion has ended.", "budget_ended")

        if not coupon.is_active:
            raise CouponValidationError("This coupon is no longer active.", "inactive")

        coupon_branch = getattr(coupon, "branch_id", None)
        if coupon_branch is not None and branch_id is not None and coupon_branch != branch_id:
            raise CouponValidationError(
                "This coupon is not valid for your delivery branch.", "wrong_branch"
            )

        if coupon.valid_from and now < _as_aware_utc(coupon.valid_from):
            raise CouponValidationError(
                "This coupon is not valid yet.", "not_started", starts_at=coupon.valid_from
            )

        if coupon.valid_until and now > _as_aware_utc(coupon.valid_until):
            raise CouponValidationError("This coupon has expired.", "expired")

        # A targeted coupon belongs to one named customer. Checked before the
        # generic rules so the wrong person is told it isn't theirs rather than
        # being walked through why it "expired".
        if coupon.target_user_id is not None:
            if user_id is None or coupon.target_user_id != user_id:
                raise CouponValidationError(
                    "This coupon was issued to a specific customer.", "not_yours"
                )

        if (
            coupon.usage_limit is not None
            and (coupon.used_count or 0) >= coupon.usage_limit
        ):
            raise CouponValidationError(
                "This coupon has reached its usage limit.", "usage_limit"
            )

        if (
            coupon.per_user_limit is not None
            and user_redemptions is not None
            and user_redemptions >= coupon.per_user_limit
        ):
            raise CouponValidationError(
                "You have already used this coupon the maximum number of times.",
                "per_user_limit",
                limit=coupon.per_user_limit,
            )

        if coupon.first_order_only and user_has_completed_order:
            raise CouponValidationError(
                "This coupon is only valid on a customer's first order.", "first_order"
            )

        # A 'specific' coupon is for the customers on its list. Fails closed
        # like the level check below: no customer, no match, no coupon.
        if not CouponService.whitelist_allows(coupon, user_id, user_phone):
            raise CouponValidationError(
                "This coupon is only for selected customers.", "not_whitelisted"
            )

        if CouponService.is_invite_coupon(coupon):
            if invite_state == INVITE_WAIT:
                raise CouponValidationError(
                    "This offer is for your second order.", "invite_second_order"
                )
            if invite_state != INVITE_OK:
                raise CouponValidationError(
                    "This offer is for customers who joined with an invite code.",
                    "not_invited",
                )

        if getattr(coupon, "min_tier_id", None) is not None:
            tier = getattr(coupon, "min_tier", None)
            if tier is None or user_points is None or user_points < tier.min_points:
                level = tier.name if tier is not None else "a higher level"
                raise CouponValidationError(
                    f"This coupon is for {level} members and above.", "tier", tier=tier
                )


        # Measured against the ELIGIBLE subtotal (see the docstring): otherwise
        # a cart of excluded clearance stock could clear the minimum for a few
        # eligible rupees of goods.
        min_order = Decimal(str(coupon.min_order_value or 0))
        if min_order > 0 and subtotal < min_order:
            raise CouponValidationError(
                f"This coupon requires a minimum order of Rs {min_order:.2f}.",
                "min_order",
                min_order=min_order,
                short_by=min_order - subtotal,
            )

    @staticmethod
    def whitelist_allows(
        coupon: Coupon, user_id: Optional[UUID], user_phone: Optional[str]
    ) -> bool:
        """Is this customer on a 'specific' coupon's list? True for any other
        coupon. Matched on the account it was listed for, or on the mobile
        number -- both sides in canonical form, since older rows may hold a
        number as typed."""
        if (getattr(coupon, "target_customer_type", None) or "all") != "specific":
            return True
        if user_id is None:
            return False
        phone = _canonical_mobile(user_phone)
        for entry in getattr(coupon, "whitelist", None) or []:
            if entry.user_id is not None and entry.user_id == user_id:
                return True
            if phone is not None and _canonical_mobile(entry.phone) == phone:
                return True
        return False

    @staticmethod
    async def whitelist_phone(
        db: AsyncSession, coupon: Coupon, user_id: Optional[UUID]
    ) -> Optional[str]:
        """The customer's mobile, fetched only when the coupon needs it."""
        if user_id is None or getattr(coupon, "target_customer_type", None) != "specific":
            return None
        from app.models.user import User

        return await db.scalar(select(User.phone).where(User.user_id == user_id))

    @staticmethod
    async def atomic_increment_usage(db: AsyncSession, coupon_id: UUID) -> bool:
        """
        Atomically bump ``used_count`` iff the coupon is not already maxed out.

        The ``used_count < usage_limit`` guard lives in the WHERE clause, so
        Postgres re-checks it under a row lock — concurrent redemptions of the
        last slot cannot both succeed. Returns True if incremented, False if the
        coupon was already at its limit. Does NOT commit (caller owns the txn).
        """
        stmt = (
            update(Coupon)
            .where(Coupon.coupon_id == coupon_id)
            .where(
                or_(
                    Coupon.usage_limit.is_(None),
                    Coupon.used_count < Coupon.usage_limit,
                )
            )
            .values(used_count=Coupon.used_count + 1)
        )
        result = await db.execute(stmt)
        return (result.rowcount or 0) == 1

    @staticmethod
    async def atomic_consume_budget(
        db: AsyncSession, coupon_id: UUID, discount: Decimal
    ) -> bool:
        """
        Atomically charge ``discount`` against the campaign budget.

        The ``budget_spent + discount <= budget_cap`` test lives in the WHERE
        clause so Postgres re-evaluates it under a row lock. Two checkouts
        racing for the last Rs 200 of budget therefore cannot both succeed —
        which is the entire point of a cap, and is not something an
        application-level "read then write" could guarantee.

        Returns True if the budget absorbed the charge (or the coupon is
        uncapped), False if this order would overrun the cap and must be
        refused. Does NOT commit (caller owns the txn).
        """
        amount = Decimal(str(discount or 0))
        if amount <= 0:
            return True

        stmt = (
            update(Coupon)
            .where(Coupon.coupon_id == coupon_id)
            .where(
                or_(
                    Coupon.budget_cap.is_(None),
                    Coupon.budget_spent + amount <= Coupon.budget_cap,
                )
            )
            .values(budget_spent=Coupon.budget_spent + amount)
        )
        result = await db.execute(stmt)
        if (result.rowcount or 0) != 1:
            return False

        # Auto-stop: flip the coupon off in the same transaction that exhausted
        # it, so it stops being offered the instant it stops being affordable.
        # Guarded on auto_stop_on_budget so a manager who wants to be alerted
        # rather than cut off still gets refusals at checkout (validate() tests
        # is_budget_depleted regardless) without the row flipping under them.
        await db.execute(
            update(Coupon)
            .where(
                Coupon.coupon_id == coupon_id,
                Coupon.auto_stop_on_budget.is_(True),
                Coupon.budget_cap.isnot(None),
                Coupon.budget_spent >= Coupon.budget_cap,
            )
            .values(is_active=False)
        )
        return True

    @staticmethod
    async def atomic_release_budget(
        db: AsyncSession, coupon_id: UUID, discount: Decimal
    ) -> None:
        """
        Return ``discount`` to the campaign budget when a redeeming order is
        cancelled or refunded.

        Money the branch never actually gave away must not keep a campaign
        switched off; ``GREATEST(..., 0)`` keeps a double-release (a cancel
        followed by a refund on the same order) from driving the figure
        negative. Deliberately does NOT re-activate the coupon: a manager who
        saw their campaign stop should decide whether it restarts, rather than
        having it silently resume because one customer cancelled.
        """
        amount = Decimal(str(discount or 0))
        if amount <= 0:
            return
        await db.execute(
            update(Coupon)
            .where(Coupon.coupon_id == coupon_id)
            .values(
                budget_spent=func.greatest(Coupon.budget_spent - amount, 0)
            )
        )

    @staticmethod
    async def atomic_decrement_usage(db: AsyncSession, coupon_id: UUID) -> bool:
        """
        Atomically release a redemption slot: ``used_count = used_count - 1``,
        guarded by ``used_count > 0`` so it can never go negative. Used when a
        redeeming order is cancelled. Returns True if a slot was released.
        Does NOT commit (caller owns the txn).
        """
        stmt = (
            update(Coupon)
            .where(Coupon.coupon_id == coupon_id)
            .where(Coupon.used_count > 0)
            .values(used_count=Coupon.used_count - 1)
        )
        result = await db.execute(stmt)
        return (result.rowcount or 0) == 1
