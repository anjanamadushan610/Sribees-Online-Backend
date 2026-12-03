"""
Cart API Endpoints (Redis-based)

Every response that returns the cart returns it priced the same way: goods
totals plus the SribeesExpress delivery charge for the shopper's address, and a
``delivery`` block saying whether that charge exists (see
app/services/delivery_quote_service.py). ``totals.shipping`` is the delivery
charge when one was quoted and ``0`` when it was not — ``delivery.available``
is what tells those apart, never the number.
"""
from datetime import datetime, timezone
from typing import Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from loguru import logger
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.database import get_db
from app.config.redis import get_redis, get_redis_optional
from app.core.dependencies import get_current_user
from app.schemas.cart import (
    AddToCartRequest,
    ApplyCouponRequest,
    UpdateCartItemRequest,
)
from app.services import (
    coupon_presenter,
    delivery_area_service,
    delivery_quote_service,
    offer_cap_service,
    stock_keeping,
)
from app.services.app_settings_service import AppSettingsService
from app.services.cart_service import CartService
from app.services.coupon_service import CouponService, CouponValidationError
from app.services.loyalty_service import LoyaltyService
from app.services.order_service import OrderService
from app.services.pricing_service import PricingService
from app.utils.i18n import resolve_language

# Prefix "/cart" is applied by app/api/v1/router.py — do not repeat it here.
router = APIRouter(tags=["Cart"])


async def _optional_branch_id(redis: Redis, current_user) -> Optional[UUID]:
    """
    The shopper's currently selected delivery branch, or ``None``.

    Deliberately non-fatal: a shopper who has not chosen a delivery location
    yet has no branch context, and the cart must keep working for them. Used
    only to fail a branch-owned coupon early — checkout re-checks against the
    branch that actually fulfils the order and is the authoritative gate.
    """
    try:
        from app.services import branch_service

        context = await branch_service.get_branch_context(redis, str(current_user.user_id))
        if context and context.get("branch_id"):
            return UUID(context["branch_id"])
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning(f"Could not resolve branch context for coupon check: {exc}")
    return None


async def _guard_partner_area(db: AsyncSession, redis: Redis, request: Request, current_user, product_id) -> None:
    """Refuse, at add time, an item the branch does not send to the shopper's
    partner-carried area (checkout refuses it anyway; this says so early)."""
    from app.services import branch_service
    from app.utils.i18n import resolve_language

    try:
        context = await branch_service.get_branch_context(redis, str(current_user.user_id))
        if not context or not context.get("branch_id"):
            return
        area = await delivery_area_service.area_for(
            db, context.get("postal_city") or context.get("post_office"), context.get("district")
        )
        if not area.is_partner:
            return
        blocked = await delivery_area_service.not_shippable(db, UUID(context["branch_id"]), [product_id])
    except Exception as exc:  # pragma: no cover - never break add-to-cart on a lookup
        logger.warning(f"Partner-area check skipped: {exc}")
        return
    if blocked:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=delivery_area_service.refusal_text(
                "item_not_shippable", resolve_language(request.headers.get("accept-language"))
            ),
        )


async def _guard_offer_limit(
    db: AsyncSession,
    redis: Optional[Redis],
    current_user,
    product_id: str,
    variant_id: Optional[str],
    quantity: int,
    *,
    add: bool,
) -> None:
    """
    400 with the offer-limit message when this change would take the customer
    above an offer's cap (app/services/offer_cap_service.py). The app shows a
    400's ``detail`` as the cart's message, so no app release is needed.
    Checkout re-checks; a failure here never blocks the cart.
    """
    try:
        branch_id = await _optional_branch_id(redis, current_user) if redis else None
        if branch_id is None:
            return
        before = (await CartService.get_cart(str(current_user.user_id))).get("items", [])
        after = offer_cap_service.with_quantity(before, product_id, variant_id, quantity, add=add)
        await offer_cap_service.guard_cart_change(db, current_user.user_id, branch_id, before, after)
    except offer_cap_service.OfferLimitReached as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    except Exception as exc:  # pragma: no cover - checkout is the gate
        logger.warning(f"Offer limit check on a cart change failed: {exc}")


async def _validate_and_cleanup_coupon(
    db: AsyncSession,
    redis: Optional[Redis],
    current_user,
    cart: dict,
) -> dict:
    """
    Ensure an applied coupon is still valid against the cart's current items,
    active state, and eligibility rules. If not, automatically remove it from
    the cart session so the shopper never holds a stale or invalid coupon.
    """
    coupon_data = cart.get("coupon")
    if not coupon_data:
        return cart

    items = cart.get("items", [])
    if not items:
        try:
            await CartService.remove_coupon(str(current_user.user_id))
        except Exception:
            pass
        cart["coupon"] = None
        return cart

    code = coupon_data.get("code")
    if not code:
        cart["coupon"] = None
        return cart

    try:
        coupon = await CouponService.get_by_code(db, code)
        if coupon is None:
            await CartService.remove_coupon(str(current_user.user_id))
            cart["coupon"] = None
            return cart

        applied_branch_id = await _optional_branch_id(redis, current_user) if redis else None
        # Catalogue prices (see apply_coupon): a check on the client's numbers
        # removed coupons the real cart qualified for.
        priced = await OrderService._attach_server_prices(db, items, applied_branch_id, strict=False)
        enriched = await CouponService.enrich_items(db, priced, applied_branch_id)
        subtotal = CouponService.eligible_subtotal(coupon, enriched)

        user_redemptions = await CouponService.redemptions_by_user(
            db, coupon.code, current_user.user_id
        )
        target_branch = coupon.branch_id
        had_completed = (
            await CouponService.has_completed_order(
                db, current_user.user_id, target_branch
            )
            if coupon.first_order_only
            else None
        )

        CouponService.validate(
            coupon,
            subtotal,
            datetime.now(timezone.utc),
            branch_id=applied_branch_id,
            user_id=current_user.user_id,
            user_redemptions=user_redemptions,
            user_has_completed_order=had_completed,
            user_points=await LoyaltyService.get_points(db, current_user.user_id),
            user_phone=current_user.phone,
            invite_state=await CouponService.invite_fact(
                db, coupon, current_user.user_id, applied_branch_id
            ),
        )

        if coupon and cart.get("coupon"):
            cart["coupon"]["min_order_value"] = (
                float(coupon.min_order_value)
                if coupon.min_order_value is not None
                else 0.0
            )
            cart["coupon"]["max_discount_amount"] = (
                float(coupon.max_discount_amount)
                if coupon.max_discount_amount is not None
                else None
            )
            cart["coupon"]["discount_type"] = coupon.discount_type
            cart["coupon"]["discount_value"] = float(coupon.discount_value or 0)
    except Exception as e:
        logger.info(f"Auto-removing invalid coupon {code} from cart of user {current_user.user_id}: {e}")
        try:
            await CartService.remove_coupon(str(current_user.user_id))
        except Exception:
            pass
        cart["coupon"] = None

    return cart


async def _priced(
    db: AsyncSession,
    redis: Optional[Redis],
    current_user,
    cart: dict,
    address_id: Optional[str] = None,
) -> dict:
    """
    The cart with delivery priced in.

    A delivery failure never fails the cart: the shopper can still see and edit
    what they are buying, and the ``delivery`` block explains why there is no
    charge. Checkout is where an unpriced delivery stops the order.
    """
    cart = await _validate_and_cleanup_coupon(db, redis, current_user, cart)
    items = cart.get("items", [])
    cart["offer_limit"] = offer_cap_service.cart_block(offer_cap_service.Verdict())
    if items:
        try:
            limit_branch = await _optional_branch_id(redis, current_user) if redis else None
            cart["offer_limit"] = offer_cap_service.cart_block(
                await offer_cap_service.evaluate(db, current_user.user_id, limit_branch, items)
            )
        except Exception as exc:  # pragma: no cover - checkout is the gate
            logger.warning(f"Offer limit check for the cart failed: {exc}")
        try:
            applied_branch_id = await _optional_branch_id(redis, current_user) if redis else None
            # Show what checkout will charge, not the price the client sent.
            items = await OrderService._attach_server_prices(
                db, items, applied_branch_id, strict=False
            )
            # Cashback too: the rate the cart shows must be the one checkout
            # freezes, not the one stored when the item was added (a festival
            # offer starting or ending in between would otherwise disagree).
            items = await OrderService._attach_cashback_rates(db, items, applied_branch_id)
            cart["items"] = await CouponService.enrich_items(db, items, applied_branch_id)
            items = cart["items"]
        except Exception:
            pass

    try:
        quote, destination = await delivery_quote_service.quote_for_cart(
            db, redis, current_user.user_id, items, address_id=address_id
        )
        pricing_config = await AppSettingsService.get_pricing_config(db)
        breakdown = await PricingService.quote(
            items=items,
            coupon=cart.get("coupon"),
            tax_rate=pricing_config["tax_rate"],
            delivery=quote,
        )
    except Exception as exc:  # pragma: no cover - defensive, never break the cart
        logger.error(f"Pricing delivery into the cart failed: {exc}")
        return cart

    cart["totals"] = {
        "subtotal": float(breakdown.subtotal),
        "discount": float(breakdown.discount),
        "tax": float(breakdown.tax),
        "shipping": float(breakdown.delivery_fee),
        "cashback_earned": float(breakdown.cashback_earned),
        "total": float(breakdown.total),
    }
    blocked = (
        await delivery_area_service.not_shippable(
            db, destination.branch_id, [item.get("product_id") for item in items]
        )
        if delivery_quote_service.area_of(destination).is_partner
        else []
    )
    cart["delivery"] = delivery_quote_service.delivery_payload(quote, destination, blocked)
    return cart


# ============================================================================
# Cart Endpoints
# ============================================================================

@router.get("", response_model=dict)
async def get_cart(
    address_id: Optional[str] = Query(
        None, description="Price delivery to this saved address instead of the default one"
    ),
    db: AsyncSession = Depends(get_db),
    redis: Optional[Redis] = Depends(get_redis_optional),
    current_user = Depends(get_current_user)
):
    """
    Get current user's cart, with the delivery charge for their address.
    """
    try:
        cart = await CartService.get_cart(str(current_user.user_id))

        if redis and cart.get("items"):
            branch_id = await _optional_branch_id(redis, current_user)
            if branch_id:
                updated_any = False
                for item in list(cart["items"]):
                    try:
                        left = await stock_keeping.available(
                            db, branch_id, item["product_id"], item.get("variant_id"))
                        if left is not None and left < item["quantity"]:
                            if left > 0:
                                await CartService.update_item_quantity(
                                    user_id=str(current_user.user_id),
                                    product_id=item["product_id"],
                                    quantity=left,
                                    variant_id=item.get("variant_id")
                                )
                            else:
                                await CartService.remove_item(
                                    user_id=str(current_user.user_id),
                                    product_id=item["product_id"],
                                    variant_id=item.get("variant_id")
                                )
                            updated_any = True
                    except Exception:
                        pass
                if updated_any:
                    cart = await CartService.get_cart(str(current_user.user_id))

        return {
            "success": True,
            "data": await _priced(db, redis, current_user, cart, address_id)
        }
    except Exception as e:
        logger.error(f"Error getting cart: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to get cart"
        )


async def _guard_option(db: AsyncSession, request: Request, product_id, variant_id) -> None:
    """409 OPTION_REQUIRED when a product with shades comes without a valid shade
    (an app version that cannot pick one). The app shows the message as is."""
    from app.services import product_options

    try:
        await product_options.check_line(
            db, product_id, variant_id, resolve_language(request.headers.get("accept-language")))
    except product_options.OptionRequired as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail={
            "message": str(exc), "code": product_options.OPTION_REQUIRED})


@router.post("/items", response_model=dict)
async def add_to_cart(
    data: AddToCartRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    redis: Optional[Redis] = Depends(get_redis_optional),
    current_user = Depends(get_current_user)
):
    """
    Add an item to cart.
    """
    try:
        await _guard_option(db, request, data.product_id, data.variant_id)
        if redis:
            branch_id = await _optional_branch_id(redis, current_user)
            if branch_id:
                try:
                    UUID(data.product_id)
                    left = await stock_keeping.available(db, branch_id, data.product_id, data.variant_id)
                    if left is not None:
                        existing_cart = await CartService.get_cart(str(current_user.user_id))
                        existing_qty = sum(
                            item["quantity"]
                            for item in existing_cart.get("items", [])
                            if item.get("product_id") == data.product_id
                            and (item.get("variant_id") or None) == (data.variant_id or None)
                        )
                        if existing_qty + data.quantity > left:
                            raise HTTPException(
                                status_code=status.HTTP_400_BAD_REQUEST,
                                detail=f"Only {left} items available in stock for this branch"
                            )
                except ValueError:
                    pass

        if redis:
            await _guard_partner_area(db, redis, request, current_user, data.product_id)

        await _guard_offer_limit(
            db, redis, current_user, data.product_id, data.variant_id, data.quantity, add=True
        )

        cart = await CartService.add_item(
            user_id=str(current_user.user_id),
            product_id=data.product_id,
            quantity=data.quantity,
            price=float(data.price),
            name=data.name,
            image=data.image,
            sku=data.sku,
            variant_id=data.variant_id,
            category_id=data.category_id,
            original_price=float(data.original_price) if data.original_price is not None else None,
            cashback_percentage=float(data.cashback_percentage) if data.cashback_percentage is not None else None,
        )

        return {
            "success": True,
            "data": await _priced(db, redis, current_user, cart),
            "message": "Item added to cart"
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error adding to cart: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to add item to cart"
        )


@router.put("/items/{product_id}", response_model=dict)
async def update_cart_item(
    product_id: str,
    data: UpdateCartItemRequest,
    variant_id: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
    redis: Optional[Redis] = Depends(get_redis_optional),
    current_user = Depends(get_current_user)
):
    """
    Update item quantity in cart.
    """
    try:
        if redis and data.quantity > 0:
            branch_id = await _optional_branch_id(redis, current_user)
            if branch_id:
                try:
                    UUID(product_id)
                    left = await stock_keeping.available(db, branch_id, product_id, variant_id)
                    if left is not None and data.quantity > left:
                        raise HTTPException(
                            status_code=status.HTTP_400_BAD_REQUEST,
                            detail=f"Only {left} items available in stock for this branch"
                        )
                except ValueError:
                    pass

        if data.quantity > 0:
            await _guard_offer_limit(
                db, redis, current_user, product_id, variant_id, data.quantity, add=False
            )

        cart = await CartService.update_item_quantity(
            user_id=str(current_user.user_id),
            product_id=product_id,
            quantity=data.quantity,
            variant_id=variant_id
        )

        return {
            "success": True,
            "data": await _priced(db, redis, current_user, cart),
            "message": "Cart updated"
        }
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e)
        )
    except Exception as e:
        logger.error(f"Error updating cart: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to update cart"
        )


@router.delete("/items/{product_id}", response_model=dict)
async def remove_from_cart(
    product_id: str,
    variant_id: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
    redis: Optional[Redis] = Depends(get_redis_optional),
    current_user = Depends(get_current_user)
):
    """
    Remove an item from cart.
    """
    try:
        cart = await CartService.remove_item(
            user_id=str(current_user.user_id),
            product_id=product_id,
            variant_id=variant_id
        )

        return {
            "success": True,
            "data": await _priced(db, redis, current_user, cart),
            "message": "Item removed from cart"
        }
    except Exception as e:
        logger.error(f"Error removing from cart: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to remove item"
        )


@router.delete("", response_model=dict)
async def clear_cart(
    current_user = Depends(get_current_user)
):
    """
    Clear entire cart.
    """
    try:
        await CartService.clear_cart(str(current_user.user_id))

        return {
            "success": True,
            "message": "Cart cleared successfully"
        }
    except Exception as e:
        logger.error(f"Error clearing cart: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to clear cart"
        )


@router.post("/coupon", response_model=dict)
async def apply_coupon(
    data: ApplyCouponRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
    current_user = Depends(get_current_user)
):
    """
    Apply a coupon to the cart.

    The coupon is validated authoritatively against the ``coupons`` table:
    the client only supplies the *code* — the discount type/value come from the
    database, never from the request. All validation failures return a 400 with
    a user-friendly message.
    """
    # Every refusal in the customer's language -- builds already in the
    # store show `detail` as it comes, so they get the translation too.
    lang = resolve_language(request.headers.get("accept-language"))
    coupon = None
    try:
        cart = await CartService.get_cart(str(current_user.user_id))
        if not cart.get("items"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=coupon_presenter.text(lang, "reason.cart_empty"),
            )

        coupon = await CouponService.get_by_code(db, data.code)
        if coupon is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=coupon_presenter.text(lang, "reason.not_found"),
            )

        # Everything here is best-effort and exists so the shopper learns the
        # code will not work NOW, at the moment they type it, rather than at
        # checkout with their card out. Checkout re-runs all of it against the
        # branch that actually fulfils the order and is the authoritative gate.
        applied_branch_id = await _optional_branch_id(redis, current_user)

        # The eligible subtotal, not the cart total: a coupon that excludes
        # clearance stock, or is restricted to certain categories, must be
        # measured against the goods it can actually discount, or the shopper
        # is told the minimum is met and then refused at checkout.
        # Catalogue prices, as checkout will use: the cart holds what the
        # client sent, and a minimum-order check against that would say
        # yes or no on numbers the server never agreed to.
        priced = await OrderService._attach_server_prices(
            db, cart["items"], applied_branch_id, strict=False
        )
        enriched = await CouponService.enrich_items(db, priced, applied_branch_id)
        subtotal = CouponService.eligible_subtotal(coupon, enriched)

        user_redemptions = await CouponService.redemptions_by_user(
            db, coupon.code, current_user.user_id
        )
        target_branch = coupon.branch_id
        had_completed = (
            await CouponService.has_completed_order(
                db, current_user.user_id, target_branch
            )
            if coupon.first_order_only
            else None
        )

        CouponService.validate(
            coupon,
            subtotal,
            datetime.now(timezone.utc),
            branch_id=applied_branch_id,
            user_id=current_user.user_id,
            user_redemptions=user_redemptions,
            user_has_completed_order=had_completed,
            user_points=await LoyaltyService.get_points(db, current_user.user_id),
            user_phone=current_user.phone,
            invite_state=await CouponService.invite_fact(
                db, coupon, current_user.user_id, applied_branch_id
            ),
        )

        # Apply using the DATABASE discount values (client input ignored).
        updated_cart = await CartService.apply_coupon(
            user_id=str(current_user.user_id),
            code=coupon.code,
            discount_type=coupon.discount_type,
            discount_value=float(coupon.discount_value),
            max_discount_amount=(
                float(coupon.max_discount_amount)
                if coupon.max_discount_amount is not None
                else None
            ),
            min_order_value=(
                float(coupon.min_order_value)
                if coupon.min_order_value is not None
                else None
            ),
        )

        try:
            from app.api.v1.coupons import _add_collected_code
            await _add_collected_code(str(current_user.user_id), coupon.code)
        except Exception:
            pass

        return {
            "success": True,
            "data": await _priced(db, redis, current_user, updated_cart),
            "message": "Coupon applied successfully",
        }
    except CouponValidationError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=coupon_presenter.reason(
                e,
                lang,
                restricted=coupon is not None and coupon_presenter.is_restricted(coupon),
            ),
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error applying coupon: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to apply coupon"
        )


@router.delete("/coupon", response_model=dict)
async def remove_coupon(
    db: AsyncSession = Depends(get_db),
    redis: Optional[Redis] = Depends(get_redis_optional),
    current_user = Depends(get_current_user)
):
    """
    Remove coupon from cart.
    """
    try:
        cart = await CartService.remove_coupon(str(current_user.user_id))

        return {
            "success": True,
            "data": await _priced(db, redis, current_user, cart),
            "message": "Coupon removed"
        }
    except Exception as e:
        logger.error(f"Error removing coupon: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to remove coupon"
        )


@router.get("/count", response_model=dict)
async def get_cart_count(
    current_user = Depends(get_current_user)
):
    """
    Get total item count in cart.
    """
    try:
        count = await CartService.get_item_count(str(current_user.user_id))

        return {
            "success": True,
            "data": {
                "count": count
            }
        }
    except Exception as e:
        logger.error(f"Error getting cart count: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to get cart count"
        )


# ============================================================================
# Cart Sync/Merge Endpoints (for offline-first mobile)
# ============================================================================

@router.post("/merge", response_model=dict)
async def merge_cart(
    guest_cart: dict,
    db: AsyncSession = Depends(get_db),
    redis: Optional[Redis] = Depends(get_redis_optional),
    current_user = Depends(get_current_user)
):
    """
    Merge guest cart with user cart (on login).

    Used when a guest adds items to cart and then logs in.
    """
    try:
        cart = await CartService.merge_cart(
            user_id=str(current_user.user_id),
            guest_items=guest_cart.get("items", [])
        )

        return {
            "success": True,
            "data": await _priced(db, redis, current_user, cart),
            "message": "Cart merged successfully"
        }
    except Exception as e:
        logger.error(f"Error merging cart: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to merge cart"
        )


@router.post("/sync", response_model=dict)
async def sync_cart(
    local_cart: dict,
    db: AsyncSession = Depends(get_db),
    redis: Optional[Redis] = Depends(get_redis_optional),
    current_user = Depends(get_current_user)
):
    """
    Sync local cart with server (for offline-first mobile).

    Merges local changes with server state using timestamps.
    """
    try:
        cart = await CartService.sync_cart(
            user_id=str(current_user.user_id),
            local_cart=local_cart
        )

        return {
            "success": True,
            "data": await _priced(db, redis, current_user, cart),
            "message": "Cart synced successfully"
        }
    except Exception as e:
        logger.error(f"Error syncing cart: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to sync cart"
        )


@router.get("/sync/status", response_model=dict)
async def get_sync_status(
    current_user = Depends(get_current_user)
):
    """
    Get cart sync status.
    """
    try:
        cart = await CartService.get_cart(str(current_user.user_id))

        return {
            "success": True,
            "data": {
                "lastSyncedAt": cart.get("updated_at"),
                "itemCount": len(cart.get("items", [])),
                "synced": True
            }
        }
    except Exception as e:
        logger.error(f"Error getting sync status: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to get sync status"
        )


@router.post("/validate", response_model=dict)
async def validate_cart(
    current_user = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    redis: Optional[Redis] = Depends(get_redis_optional),
):
    """
    Validate cart before checkout.

    Checks stock availability and prices for all items, and whether delivery to
    the shopper's address can be priced — a cart that cannot be delivered is
    not ready for checkout.
    """
    try:
        cart = await _priced(
            db, redis, current_user, await CartService.get_cart(str(current_user.user_id))
        )
        delivery = cart.get("delivery") or {}
        issues = []
        if cart.get("items") and not delivery.get("available"):
            issues.append(
                {
                    "code": f"delivery_{delivery.get('status', 'unavailable')}",
                    "message": delivery.get("message") or "Delivery can't be priced right now.",
                }
            )

        # TODO: Add actual product validation against database
        validation_result = {
            "valid": not issues,
            "items": cart.get("items", []),
            "issues": issues,
            "totals": cart.get("totals", {}),
            "delivery": delivery,
        }

        return {
            "success": True,
            "data": validation_result,
            "message": "Cart validated"
        }
    except Exception as e:
        logger.error(f"Error validating cart: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to validate cart"
        )
