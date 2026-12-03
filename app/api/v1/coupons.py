"""
Shopper-facing Coupons API Endpoints
"""
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, status
from loguru import logger
from pydantic import BaseModel, Field
from redis.asyncio import Redis
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.database import get_db
from app.config.redis import get_redis_client, get_redis_optional
from app.core.dependencies import get_current_user, get_current_user_optional
from app.models.coupon import Coupon
from app.services import coupon_presenter
from app.services.coupon_service import INVITE_OK, INVITE_WAIT, CouponService
from app.services.loyalty_service import LoyaltyService
from app.utils.i18n import localized, resolve_language

router = APIRouter(tags=["Coupons"])


async def _redeemable_here(redis: Optional[Redis], current_user):
    """
    SQL filter limiting coupons to the ones this shopper could actually use:
    their delivery branch's own, plus the network-wide ones.

    Showing a shopper a code that will be refused at checkout is worse than
    showing them nothing, so this filters rather than annotates. A shopper with
    no branch context yet (guest, or no delivery location chosen) sees only the
    network-wide offers — those are valid wherever they end up ordering from.
    """
    branch_id = None
    if redis is not None and current_user is not None:
        try:
            from app.services import branch_service

            context = await branch_service.get_branch_context(
                redis, str(current_user.user_id)
            )
            if context and context.get("branch_id"):
                branch_id = UUID(context["branch_id"])
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning(f"Could not resolve branch context for coupons: {exc}")

    if branch_id is None:
        return Coupon.branch_id.is_(None)
    return or_(Coupon.branch_id == branch_id, Coupon.branch_id.is_(None))


def _as_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _serialize_coupon(
    coupon: Coupon,
    collected: bool = False,
    is_first_order_eligible: bool = True,
    user_redemptions: int = 0,
) -> Dict[str, Any]:
    now = datetime.now(timezone.utc)
    valid_until = _as_utc(coupon.valid_until)
    valid_from = _as_utc(coupon.valid_from)

    is_expired = valid_until is not None and now > valid_until
    is_not_started = valid_from is not None and now < valid_from
    is_maxed = (
        coupon.usage_limit is not None
        and (coupon.used_count or 0) >= coupon.usage_limit
    )
    is_user_maxed = (
        coupon.per_user_limit is not None
        and user_redemptions >= coupon.per_user_limit
    )

    usable = (
        coupon.is_active
        and not is_expired
        and not is_not_started
        and not is_maxed
        and not is_user_maxed
    )

    if is_expired:
        state = "expired"
    elif is_user_maxed:
        state = "used"
    elif collected:
        state = "collected"
    else:
        state = "available"

    return {
        "coupon_id": str(coupon.coupon_id),
        "code": coupon.code,
        "description": coupon.description,
        "discount_type": coupon.discount_type,
        "discount_value": (
            float(coupon.discount_value) if coupon.discount_value is not None else 0.0
        ),
        "min_order_value": (
            float(coupon.min_order_value)
            if coupon.min_order_value is not None
            else 0.0
        ),
        "max_discount_amount": (
            float(coupon.max_discount_amount)
            if coupon.max_discount_amount is not None
            else None
        ),
        "valid_until": (
            coupon.valid_until.isoformat() if coupon.valid_until else None
        ),
        "first_order_only": bool(coupon.first_order_only),
        "exclude_quick_sale": bool(coupon.exclude_quick_sale),
        "eligible_categories": [
            str(cat.category_id) for cat in (coupon.eligible_categories or [])
        ],
        "per_user_limit": coupon.per_user_limit,
        "user_redemptions": user_redemptions,
        "is_first_order_eligible": is_first_order_eligible,
        "times_redeemed": coupon.used_count or 0,
        "collected": collected,
        "usable": usable,
        "state": state,
        # Members-only coupons name their level so the app can badge them.
        "min_tier": (
            {"name": coupon.min_tier.name, "color": coupon.min_tier.color}
            if getattr(coupon, "min_tier", None) is not None
            else None
        ),
    }


def _audience_allows(coupon: Coupon, current_user, invite: Optional[str] = None) -> bool:
    """A 'specific' coupon is shown only to the customers on its list; an
    'invited' one only to customers who joined with an invite code (``invite``
    from :class:`_InviteLookup`; a waiting one is shown, locked)."""
    if CouponService.is_invite_coupon(coupon):
        return invite in (INVITE_OK, INVITE_WAIT)
    return CouponService.whitelist_allows(
        coupon,
        current_user.user_id if current_user else None,
        getattr(current_user, "phone", None),
    )


class _InviteLookup:
    """The customer's invite state for this request: looked up once, and only
    when an invite coupon is actually in play."""

    def __init__(self, db: AsyncSession, current_user, branch_id: Optional[UUID] = None):
        self._db = db
        self._user_id = current_user.user_id if current_user is not None else None
        self._branch_id = branch_id
        self._state: Optional[str] = None
        self._known = False

    async def __call__(self, coupon: Coupon) -> Optional[str]:
        if not CouponService.is_invite_coupon(coupon):
            return None
        if not self._known:
            self._state = await CouponService.invite_state(self._db, self._user_id, self._branch_id)
            self._known = True
        return self._state


def _level_allows(coupon: Coupon, points: Optional[int]) -> bool:
    """A members-only coupon is shown only to members; guests never see one."""
    if coupon.min_tier_id is None:
        return True
    tier = coupon.min_tier
    return tier is not None and points is not None and points >= tier.min_points


async def _get_collected_codes(user_id: Optional[str]) -> set:
    if not user_id:
        return set()
    r = get_redis_client()
    if r is None:
        return set()
    try:
        members = await r.smembers(f"user:{user_id}:collected_coupons")
        return set(members or [])
    except Exception as e:
        logger.warning(f"Failed to fetch collected coupons from Redis: {e}")
        return set()


async def _add_collected_code(user_id: str, code: str) -> None:
    r = get_redis_client()
    if r is None:
        return
    try:
        await r.sadd(f"user:{user_id}:collected_coupons", code.upper())
    except Exception as e:
        logger.warning(f"Failed to save collected coupon to Redis: {e}")


@router.get("/available", response_model=dict)
async def get_available_coupons(
    db: AsyncSession = Depends(get_db),
    redis: Optional[Redis] = Depends(get_redis_optional),
    current_user=Depends(get_current_user_optional),
):
    """
    Public offers this shopper can actually redeem: their delivery branch's
    coupons plus the network-wide ones.
    """
    try:
        now = datetime.now(timezone.utc)
        user_id = str(current_user.user_id) if current_user else None
        collected_codes = await _get_collected_codes(user_id)

        stmt = select(Coupon).where(
            Coupon.is_active.is_(True),
            Coupon.is_public.is_(True),
            Coupon.target_user_id.is_(None),
            await _redeemable_here(redis, current_user),
        )
        result = await db.execute(stmt)
        coupons = result.scalars().all()
        points = (
            await LoyaltyService.get_points(db, current_user.user_id)
            if current_user
            else None
        )

        invite = _InviteLookup(db, current_user, await _branch_id_for(redis, current_user))
        valid_coupons = []
        for c in coupons:
            if not _level_allows(c, points) or not _audience_allows(
                c, current_user, await invite(c)
            ):
                continue
            vu = _as_utc(c.valid_until)
            vf = _as_utc(c.valid_from)
            if (vu is None or now <= vu) and (vf is None or now >= vf):
                is_coll = c.code.upper() in collected_codes
                user_redemptions = 0
                is_first_order_eligible = True
                if current_user:
                    user_redemptions = await CouponService.redemptions_by_user(
                        db, c.code, current_user.user_id
                    )
                    if c.first_order_only:
                        has_completed = await CouponService.has_completed_order(
                            db, current_user.user_id, c.branch_id
                        )
                        is_first_order_eligible = not has_completed

                valid_coupons.append(
                    _serialize_coupon(
                        c,
                        collected=is_coll,
                        is_first_order_eligible=is_first_order_eligible,
                        user_redemptions=user_redemptions,
                    )
                )

        return {"success": True, "data": {"coupons": valid_coupons}}
    except Exception as e:
        logger.error(f"Error fetching available coupons: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to fetch available coupons",
        )


@router.get("/collected", response_model=dict)
async def get_collected_coupons(
    db: AsyncSession = Depends(get_db),
    redis: Optional[Redis] = Depends(get_redis_optional),
    current_user=Depends(get_current_user_optional),
):
    """
    Get customer's collected coupons.
    """
    try:
        if not current_user:
            return {"success": True, "data": {"coupons": []}}

        user_id = str(current_user.user_id)
        collected_codes = await _get_collected_codes(user_id)

        # A code collected before the shopper switched delivery area is dropped
        # here rather than shown as unusable — the wallet only ever lists codes
        # that would survive checkout right now.
        #
        # Coupons issued to this customer (a level reward, an Assign Promo) are
        # theirs whether or not the Redis "collected" set heard about it: the
        # set is best-effort, and a reward lost to a cache blip is a promise
        # quietly broken.
        stmt = select(Coupon).where(
            Coupon.is_active.is_(True),
            await _redeemable_here(redis, current_user),
            or_(
                func.upper(Coupon.code).in_(sorted(collected_codes) or [""]),
                Coupon.target_user_id == current_user.user_id,
            ),
        )
        result = await db.execute(stmt)
        coupons = result.scalars().all()
        points = await LoyaltyService.get_points(db, current_user.user_id)

        invite = _InviteLookup(db, current_user, await _branch_id_for(redis, current_user))
        user_coupons = []
        for c in coupons:
            if _level_allows(c, points) and _audience_allows(c, current_user, await invite(c)):
                user_redemptions = await CouponService.redemptions_by_user(
                    db, c.code, current_user.user_id
                )
                is_first_order_eligible = True
                if c.first_order_only:
                    has_completed = await CouponService.has_completed_order(
                        db, current_user.user_id, c.branch_id
                    )
                    is_first_order_eligible = not has_completed

                user_coupons.append(
                    _serialize_coupon(
                        c,
                        collected=True,
                        is_first_order_eligible=is_first_order_eligible,
                        user_redemptions=user_redemptions,
                    )
                )

        return {"success": True, "data": {"coupons": user_coupons}}
    except Exception as e:
        logger.error(f"Error fetching collected coupons: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to fetch collected coupons",
        )


@router.post("/collect", response_model=dict)
async def collect_coupon(
    payload: dict,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):
    """
    Add a coupon code to the user's wallet.
    """
    try:
        code = payload.get("code")
        if not code or not code.strip():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Coupon code is required.",
            )

        code_clean = code.strip()
        coupon = await CouponService.get_by_code(db, code_clean)
        if not coupon:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Coupon code not found.",
            )

        now = datetime.now(timezone.utc)
        vu = _as_utc(coupon.valid_until)
        vf = _as_utc(coupon.valid_from)

        if not coupon.is_active or (vu and now > vu) or (vf and now < vf):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="This coupon is not active or has expired.",
            )

        # Checked here too, not only at checkout: an offer that sits in
        # My Coupons and then fails at payment is worse than being told now.
        if not _audience_allows(
            coupon, current_user, await _InviteLookup(db, current_user)(coupon)
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    "This offer is for customers who joined with an invite code."
                    if CouponService.is_invite_coupon(coupon)
                    else "This offer is only for selected customers."
                ),
            )
        points = await LoyaltyService.get_points(db, current_user.user_id)
        if not _level_allows(coupon, points):
            level = coupon.min_tier.name if coupon.min_tier is not None else "a higher level"
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"This offer is for {level} members and above.",
            )

        user_id = str(current_user.user_id)
        await _add_collected_code(user_id, coupon.code)

        serialized = _serialize_coupon(coupon, collected=True)
        return {
            "success": True,
            "data": serialized,
            "message": "Offer added to My Coupons",
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error collecting coupon: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to collect coupon",
        )



# ---------------------------------------------------------------------------
# POST /coupons/evaluate -- every coupon, decided and worded by the server
# ---------------------------------------------------------------------------


class EvaluateItem(BaseModel):
    product_id: str
    variant_id: Optional[str] = None
    quantity: int = Field(1, ge=1, le=999)


class EvaluateCouponsRequest(BaseModel):
    """
    What the customer is choosing a coupon for.

    - ``items`` -- the lines of this order (the ticked cart lines, or the one
      Buy Now line). Only product, variant and quantity are read: prices come
      from the catalogue, exactly as checkout prices them.
    - ``use_cart`` -- evaluate against the whole server-side cart instead.
    - neither -- browsing the Offers page with no order in mind.
    - ``items: []`` -- an order with nothing ticked yet; the cards are shown
      as for browsing, with a notice asking for a selection.

    ``applied_code`` is the coupon already on this order, reported back in
    ``applied`` with its real discount (or the reason it no longer applies).
    ``include_offers: false`` skips the list and answers only that -- what the
    cart needs to show its coupon line.
    """

    items: Optional[List[EvaluateItem]] = Field(None, max_length=200)
    use_cart: bool = False
    applied_code: Optional[str] = Field(None, max_length=50)
    include_offers: bool = True
    # Sent by clients that draw the ``expiry`` line (countdown); the "Valid
    # till" term is then left out so the end is not shown twice.
    expiry_line: bool = False


async def _branch_id_for(redis: Optional[Redis], current_user) -> Optional[UUID]:
    if redis is None or current_user is None:
        return None
    try:
        from app.services import branch_service

        context = await branch_service.get_branch_context(redis, str(current_user.user_id))
        if context and context.get("branch_id"):
            return UUID(context["branch_id"])
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning(f"Could not resolve branch context for coupon evaluation: {exc}")
    return None


async def _category_names(db: AsyncSession, coupons: list, lang: str) -> dict[str, str]:
    from app.models.category import Category

    ids = {c.category_id for coupon in coupons for c in (coupon.eligible_categories or [])}
    if not ids:
        return {}
    rows = (await db.execute(select(Category).where(Category.category_id.in_(ids)))).scalars()
    return {str(row.category_id): localized(row, "name", lang) or row.name for row in rows}


def _in_window(coupon: Coupon, now: datetime) -> bool:
    until, since = _as_utc(coupon.valid_until), _as_utc(coupon.valid_from)
    return (until is None or now <= until) and (since is None or now >= since)


@router.post("/evaluate", response_model=dict)
async def evaluate_coupons(
    payload: EvaluateCouponsRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    redis: Optional[Redis] = Depends(get_redis_optional),
    current_user=Depends(get_current_user_optional),
):
    """
    Every coupon this customer can see, ready to draw, and the one on their
    order with its real discount.

    The app renders this and decides nothing: which section a card sits in,
    what its button does, what its fine print says and why it is locked all
    come from here, in the ``Accept-Language`` language, from the same rules
    checkout runs. A new kind of coupon, a new restriction, or a reworded
    reason is a backend change only.
    """
    lang = resolve_language(request.headers.get("accept-language"))
    now = datetime.now(timezone.utc)

    if (payload.items is not None or payload.use_cart) and current_user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Sign in to use coupons.")

    branch_id = await _branch_id_for(redis, current_user)

    # ---- the basket, priced the way checkout prices it -------------------
    raw_items: Optional[list[dict]] = None
    if payload.use_cart and current_user is not None:
        from app.services.cart_service import CartService

        cart = await CartService.get_cart(str(current_user.user_id))
        raw_items = list(cart.get("items") or [])
    elif payload.items is not None:
        raw_items = [i.model_dump(exclude_none=True) for i in payload.items]

    basket = bool(raw_items)
    priced: Optional[list[dict]] = None
    if raw_items:
        from app.services.order_service import OrderService

        lines = await OrderService._attach_server_prices(db, raw_items, branch_id, strict=False)
        priced = await CouponService.enrich_items(db, lines, branch_id)

    # ---- which coupons ---------------------------------------------------
    user_id = str(current_user.user_id) if current_user else None
    collected_codes = await _get_collected_codes(user_id)
    where_here = await _redeemable_here(redis, current_user)

    public: list = []
    wallet: list = []
    if payload.include_offers:
        rows = await db.execute(
            select(Coupon).where(
                Coupon.is_active.is_(True),
                Coupon.is_public.is_(True),
                Coupon.target_user_id.is_(None),
                where_here,
            )
        )
        public = [c for c in rows.scalars().all() if _in_window(c, now)]
        if current_user is not None:
            rows = await db.execute(
                select(Coupon).where(
                    Coupon.is_active.is_(True),
                    where_here,
                    or_(
                        func.upper(Coupon.code).in_(sorted(collected_codes) or [""]),
                        Coupon.target_user_id == current_user.user_id,
                    ),
                )
            )
            wallet = list(rows.scalars().all())

    by_code: dict[str, Coupon] = {}
    for c in [*public, *wallet]:
        by_code.setdefault(c.code.upper(), c)

    applied_code = (payload.applied_code or "").strip().upper() or None
    applied_row = None
    if applied_code:
        applied_row = by_code.get(applied_code) or await CouponService.get_by_code(db, applied_code)

    points = await LoyaltyService.get_points(db, current_user.user_id) if current_user else None
    invite = _InviteLookup(db, current_user, branch_id)
    candidates = [
        c
        for c in by_code.values()
        if _level_allows(c, points) and _audience_allows(c, current_user, await invite(c))
    ]
    if applied_row is not None and all(c.coupon_id != applied_row.coupon_id for c in candidates):
        candidates.append(applied_row)

    wallet_codes = {c.code.upper() for c in wallet} | {code.upper() for code in collected_codes}
    names = await _category_names(db, candidates, lang)

    completed_cache: dict[Optional[UUID], bool] = {}

    async def _facts(coupon: Coupon) -> dict:
        if current_user is None:
            return {}
        had_completed = None
        if coupon.first_order_only:
            key = coupon.branch_id
            if key not in completed_cache:
                completed_cache[key] = await CouponService.has_completed_order(
                    db, current_user.user_id, key
                )
            had_completed = completed_cache[key]
        return {
            "user_id": current_user.user_id,
            "user_phone": getattr(current_user, "phone", None),
            "user_points": points,
            "user_redemptions": await CouponService.redemptions_by_user(
                db, coupon.code, current_user.user_id
            ),
            "user_has_completed_order": had_completed,
            "invite_state": await invite(coupon),
        }

    cards: list[dict] = []
    applied_block = None
    for coupon in candidates:
        evaluation = coupon_presenter.evaluate(
            coupon,
            priced if basket else None,
            now=now,
            branch_id=branch_id,
            **(await _facts(coupon)),
        )
        is_applied = applied_row is not None and coupon.coupon_id == applied_row.coupon_id
        card = coupon_presenter.present(
            coupon,
            lang,
            evaluation=evaluation,
            collected=coupon.code.upper() in wallet_codes,
            applied=is_applied,
            basket=basket,
            category_names=names,
            now=now,
            expiry_line=payload.expiry_line,
        )
        if is_applied:
            applied_block = {
                "code": coupon.code,
                "label": card["label"],
                "eligible": evaluation.eligible,
                "discount": card["estimated_discount"],
                "saving": card["saving"],
                "reason": card["reason"],
            }
        if payload.include_offers:
            cards.append(card)

    if applied_code and applied_row is None:
        applied_block = {
            "code": applied_code,
            "label": None,
            "eligible": False,
            "discount": 0.0,
            "saving": None,
            "reason": coupon_presenter.text(lang, "reason.not_found"),
        }

    # Best first: the applied coupon, then the biggest saving, then whatever
    # ends soonest.
    cards.sort(
        key=lambda c: (
            coupon_presenter.SECTION_ORDER.index(c["section"]),
            not c["applied"],
            -c["estimated_discount"],
            c["valid_until"] or "9999",
        )
    )

    return {
        "success": True,
        "data": {
            "basket": basket,
            "notice": (
                coupon_presenter.text(lang, "notice.select_items")
                if raw_items is not None and not basket
                else None
            ),
            "sections": coupon_presenter.sections(cards, lang),
            "filters": coupon_presenter.filters(lang),
            "coupons": cards,
            "applied": applied_block,
        },
    }


# ---------------------------------------------------------------------------
# App-open "special offers" popup (2026-11-10)
# ---------------------------------------------------------------------------

SPOTLIGHT_LIMIT = 3
# Owner: once a day; the same day again only when a coupon not yet shown
# appears. Keyed by the Colombo calendar day, kept a little past midnight.
_SPOTLIGHT_TTL = 36 * 3600


def _spotlight_key(user_id, now: datetime) -> str:
    day = now.astimezone(coupon_presenter.COLOMBO).date().isoformat()
    return f"user:{user_id}:coupon_spotlight:{day}"


async def _spotlight_candidates(db, redis, current_user, now: datetime) -> list:
    rows = await db.execute(
        select(Coupon).where(
            Coupon.is_active.is_(True),
            Coupon.is_public.is_(True),
            Coupon.show_in_popup.is_(True),
            Coupon.target_user_id.is_(None),
            await _redeemable_here(redis, current_user),
        )
    )
    points = await LoyaltyService.get_points(db, current_user.user_id)
    branch_id = await _branch_id_for(redis, current_user)
    invite = _InviteLookup(db, current_user, branch_id)
    picked = []
    for c in rows.scalars().all():
        if not _in_window(c, now) or not _level_allows(c, points):
            continue
        if not _audience_allows(c, current_user, await invite(c)):
            continue
        evaluation = coupon_presenter.evaluate(
            c,
            None,
            now=now,
            branch_id=branch_id,
            user_id=current_user.user_id,
            user_phone=getattr(current_user, "phone", None),
            user_points=points,
            user_redemptions=await CouponService.redemptions_by_user(
                db, c.code, current_user.user_id
            ),
            invite_state=await invite(c),
        )
        # Browsing: an error here means the coupon can never be used by this
        # customer (used up, budget gone, ...) -- not worth a popup.
        if evaluation.error is not None:
            continue
        picked.append((c, evaluation))
    picked.sort(
        key=lambda pair: (
            -(pair[0].popup_priority or 0),
            -float(pair[0].discount_value or 0),
            _as_utc(pair[0].valid_until) or datetime.max.replace(tzinfo=timezone.utc),
        )
    )
    return picked[:SPOTLIGHT_LIMIT]


@router.get("/spotlight", response_model=dict)
async def coupon_spotlight(
    request: Request,
    db: AsyncSession = Depends(get_db),
    redis: Optional[Redis] = Depends(get_redis_optional),
    current_user=Depends(get_current_user_optional),
):
    """
    The coupons for the app-open popup, and whether to show it now.

    The client shows the popup only when ``show`` is true and then calls
    ``/spotlight/seen``; the server owns the once-a-day rule. Guests get
    ``show: false`` (collecting needs an account).
    """
    lang = resolve_language(request.headers.get("accept-language"))
    empty = {"success": True, "data": {"show": False, "coupons": []}}
    if current_user is None:
        return empty
    now = datetime.now(timezone.utc)
    picked = await _spotlight_candidates(db, redis, current_user, now)
    if not picked:
        return empty

    seen: set = set()
    if redis is not None:
        try:
            seen = set(await redis.smembers(_spotlight_key(current_user.user_id, now)) or [])
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning(f"Spotlight seen-set unavailable: {exc}")
    show = any(str(c.coupon_id) not in seen for c, _ in picked)

    collected = await _get_collected_codes(str(current_user.user_id))
    cards = [
        coupon_presenter.present(
            c,
            lang,
            evaluation=evaluation,
            collected=c.code.upper() in collected,
            basket=False,
            now=now,
            expiry_line=True,
        )
        for c, evaluation in picked
    ]
    return {
        "success": True,
        "data": {
            "show": show,
            "title": coupon_presenter.text(lang, "spotlight.title"),
            "button": coupon_presenter.text(lang, "spotlight.button"),
            "coupons": cards,
        },
    }


class SpotlightSeenRequest(BaseModel):
    coupon_ids: List[str] = Field(default_factory=list, max_length=SPOTLIGHT_LIMIT * 4)


@router.post("/spotlight/seen", response_model=dict)
async def coupon_spotlight_seen(
    payload: SpotlightSeenRequest,
    redis: Optional[Redis] = Depends(get_redis_optional),
    current_user=Depends(get_current_user),
):
    """The popup was drawn with these coupons; do not show them again today."""
    if redis is not None and payload.coupon_ids:
        key = _spotlight_key(current_user.user_id, datetime.now(timezone.utc))
        try:
            await redis.sadd(key, *[str(UUID(i)) for i in payload.coupon_ids])
            await redis.expire(key, _SPOTLIGHT_TTL)
        except ValueError:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid coupon id.")
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning(f"Spotlight seen-set not saved: {exc}")
    return {"success": True, "data": {}}


class CollectManyRequest(BaseModel):
    codes: List[str] = Field(..., min_length=1, max_length=10)


@router.post("/collect-many", response_model=dict)
async def collect_many(
    payload: CollectManyRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):
    """
    "Collect & shop now" on the popup: save every listed offer the customer may
    have. Ones they may not (ended, another level, not on the list) are skipped
    silently -- the popup only ever lists coupons that passed these checks.
    """
    lang = resolve_language(request.headers.get("accept-language"))
    now = datetime.now(timezone.utc)
    points = await LoyaltyService.get_points(db, current_user.user_id)
    invite = _InviteLookup(db, current_user)
    saved: list[str] = []
    for raw in dict.fromkeys(c.strip().upper() for c in payload.codes if c and c.strip()):
        coupon = await CouponService.get_by_code(db, raw)
        if coupon is None or not coupon.is_active or not _in_window(coupon, now):
            continue
        if coupon.target_user_id is not None and coupon.target_user_id != current_user.user_id:
            continue
        if not _audience_allows(coupon, current_user, await invite(coupon)) or not _level_allows(
            coupon, points
        ):
            continue
        await _add_collected_code(str(current_user.user_id), coupon.code)
        saved.append(coupon.code)
    return {
        "success": True,
        "data": {"collected": saved},
        "message": coupon_presenter.text(lang, "spotlight.collected", count=len(saved)),
    }
