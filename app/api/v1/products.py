"""
Product API Endpoints

Enforces **Strict Branch-Specific Visibility**:
  - Every customer-facing listing / detail / search endpoint resolves the
    user's ``branch_id`` from Redis session context.
  - Products are only returned when a ``branch_inventory`` row exists for
    that branch, ``is_active = True``, and ``stock_quantity > 0``.
  - Prices, discounts and stock use COALESCE fallback (branch → global).
"""
import math
from decimal import Decimal
from typing import List, Literal, Optional
from unicodedata import normalize
from uuid import UUID

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    HTTPException,
    Query,
    Request,
    status,
)
from loguru import logger
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.database import async_session_maker, get_db
from app.config.redis import get_redis
from app.config.settings import settings
from app.core.dependencies import (
    get_current_user_optional,
    require_super_admin,
)
from app.core.media import media_path, media_url
from app.schemas.product import (
    ProductCreate,
    ProductImageCreate,
    ProductUpdate,
    ProductVariantCreate,
)
from app.services import (
    branch_service,
    festival_offer,
    search_insights_service,
    weight_options_service,
)
from app.services.category_service import CategoryService
from app.services.product_review_service import ProductReviewService
from app.services.product_service import ProductService
from app.utils.i18n import DEFAULT_LANGUAGE, localized, resolve_language

# Prefix "/products" is applied by app/api/v1/router.py — do not repeat it here.
router = APIRouter(tags=["Products"])


# ============================================================================
# Helper Functions
# ============================================================================

def format_product(
    product,
    include_variants: bool = False,
    branch_overrides: dict = None,
    rating: dict = None,
    lang: str = DEFAULT_LANGUAGE,
    include_translations: bool = False,
    weight_options: list = None,
    options: list = None,
) -> dict:
    """
    Format product for API response.

    If *branch_overrides* (from ``ProductService.compute_effective_data``)
    is provided, those effective values are merged into the response
    instead of the raw global fields.

    *rating* (optional) carries the aggregated review stats
    ``{"average": float, "count": int}``; when omitted both default to 0.

    *lang* resolves the customer-visible copy (name, description, category
    names) to that language, per-field, falling back to English wherever a
    translation is missing — so the client always gets a plain ``name`` and
    never has to know which languages a given product has been translated
    into. Defaults to English, which is exactly the pre-i18n behaviour.

    *include_translations* additionally emits the raw per-language columns
    (``name_si``, ``name_ta``, …) so the admin console can edit every language
    on one form. Off for customer traffic, which only ever needs the one
    resolved value and should not carry the others over the wire.
    """
    eff = branch_overrides or {}
    rating = rating or {}
    data = {
        "_id": str(product.product_id),
        "product_id": str(product.product_id),
        "name": localized(product, "name", lang),
        "slug": product.slug,
        "description": localized(product, "description", lang),
        "short_description": localized(product, "short_description", lang),
        "sku": product.sku,
        "is_returnable": bool(getattr(product, "is_returnable", True)),
        "expiry_alert_days": getattr(product, "expiry_alert_days", None),
        "price": eff.get("effective_price", float(product.price) if product.price else 0),
        "global_price": float(product.price) if product.price else 0,
        "compare_at_price": float(product.compare_at_price) if product.compare_at_price else None,
        "discount_percentage": eff.get("effective_discount", product.discount_percentage),
        "discount_price": eff.get("effective_discount_price", float(product.discount_price) if product.discount_price else None),
        # Branch-resolved cashback for this product, so the storefront badge
        # shows what the customer actually earns here rather than a fixed rate.
        # A running festival offer (11.11) shows its rate, matching what
        # checkout will freeze (ProductService.get_cashback_map).
        "cashback_percentage": festival_offer.apply_cashback(eff.get(
            "effective_cashback",
            product.cashback_percentage
            if product.cashback_percentage is not None
            else float(settings.cashback_rate) * 100,
        )),
        # The raw, unresolved override on the product itself (null = none set,
        # inherits the platform rate). Distinct from the resolved value above —
        # the admin edit form needs this one so saving without touching the
        # field doesn't silently pin whatever the platform rate happened to be.
        "global_cashback_percentage": (
            float(product.cashback_percentage)
            if product.cashback_percentage is not None
            else None
        ),
        "is_on_sale": eff.get("is_on_sale", product.is_on_sale),
        # The branch's own price, distinct from the resolved `price` above:
        # null means this branch has set no override and is selling at the
        # global catalog price. The admin Products table needs the two apart
        # so it can label the column honestly per viewer.
        "branch_price": eff.get("branch_price"),
        "is_perishable": bool(getattr(product, "is_perishable", False)),
        "price_review_level": getattr(product, "price_review_level", None),
        "sold_by_weight": bool(getattr(product, "sold_by_weight", False)),
        "stock_mode": getattr(product, "stock_mode", None) or "unit",
        # "Shade" / "Colour": the customer must pick one of the product's options
        # (migration 123). Cards show "choose a shade" and open the product page.
        "option_label": getattr(product, "option_label", None),
        "weight":float(product.weight) if getattr(product, "weight", None) is not None else None,
        "delivery_fee_per_kg": float(product.delivery_fee_per_kg) if getattr(product, "delivery_fee_per_kg", None) is not None else None,
        "weight_unit": getattr(product, "weight_unit", None) or "kg",
        "display_size": getattr(product, "display_size", None),
        "display_size_unit": getattr(product, "display_size_unit", None),
        "stock_quantity": eff.get("stock_quantity", product.stock_quantity),
        "is_active": eff.get("is_active", product.is_active),
        "is_featured": product.is_featured,
        "view_count": product.view_count,
        "average_rating": rating.get("average", 0),
        "review_count": rating.get("count", 0),
        "created_at": product.created_at.isoformat() if product.created_at else None,
        "updated_at": product.updated_at.isoformat() if product.updated_at else None,
    }

    if include_translations:
        for field in ("name", "description", "short_description"):
            for code in ("si", "ta"):
                key = f"{field}_{code}"
                data[key] = getattr(product, key, None)
        # Search-only alternate names: the admin form edits them, shoppers
        # never see them.
        data["search_keywords"] = product.search_keywords

    # Category. The flat ids sit alongside the nested objects so clients can
    # filter/group without having to reach into the nested shape.
    data["category_id"] = str(product.category_id) if product.category_id else None
    data["subcategory_id"] = str(product.subcategory_id) if product.subcategory_id else None
    data["extra_category_ids"] = sorted(str(row.subcategory_id) for row in getattr(product, "extra_categories", []))

    if product.category:
        data["category"] = {
            "category_id": str(product.category.category_id),
            "name": localized(product.category, "name", lang),
            "slug": product.category.slug,
            "image_url": media_url(product.category.image_url),
        }
    else:
        data["category"] = None

    # Sub-category (a Category row whose parent_category_id == category_id)
    subcategory = getattr(product, "subcategory", None)
    if subcategory:
        data["subcategory"] = {
            "category_id": str(subcategory.category_id),
            "name": localized(subcategory, "name", lang),
            "slug": subcategory.slug,
            "image_url": media_url(subcategory.image_url),
        }
    else:
        data["subcategory"] = None

    # Images. Shoppers see a running festival offer's design (11.11); the
    # admin console (include_translations) always gets the stored picture.
    def _picture(path):
        if include_translations:
            return media_url(path)
        return festival_offer.offer_image_url(path, data["cashback_percentage"])

    data["images"] = [
        {
            "image_id": str(img.image_id),
            "image_url": _picture(img.image_url),
            "alt_text": img.alt_text,
            "is_primary": img.is_primary,
            "sort_order": img.sort_order,
        }
        for img in (product.images or [])
    ]

    # Weight options (sold by weight): passed in already priced for the branch
    # by weight_options_service; listed separately from generic variants.
    if weight_options is not None:
        data["weight_options"] = weight_options

    # Shades / colours, priced and counted for the branch (product_options.py).
    if options is not None:
        data["options"] = options

    # Variants
    generic = [
        v for v in (getattr(product, "variants", None) or [])
        if getattr(v, "weight_grams", None) is None
    ] if include_variants else []
    if generic:
        data["has_variants"] = True
        data["variants"] = [
            {
                "variant_id": str(v.variant_id),
                "name": v.name,
                "sku": v.sku,
                # No price of its own = the product's (migration 123).
                "price": float(v.price) if v.price is not None else data["price"],
                "compare_at_price": float(v.compare_at_price) if v.compare_at_price else None,
                "stock_quantity": v.stock_quantity,
                "image_url": media_url(v.image_url),
                "is_active": v.is_active,
            }
            for v in generic
        ]
    else:
        data["has_variants"] = False
        data["variants"] = []

    return data


def _request_lang(request: Request) -> str:
    """
    Catalog language for this request, from the client's ``Accept-Language``.

    Guests and logged-in users alike carry their language in the header (the
    mobile client sets it from the in-app language picker), so this needs no
    session lookup and works identically on every customer endpoint.
    """
    return resolve_language(request.headers.get("accept-language"))


async def _get_branch_context_for_request(
    redis: Redis, request: Request, current_user
):
    """
    Resolve branch context for either an authenticated user or a guest.

    Mirrors the session-id convention used by branch resolution
    (see ``branch.py`` POST /resolve-by-location): authenticated users are
    keyed by ``user_id``, guests are keyed by ``guest:{X-Device-Id}``.
    """
    if current_user is not None:
        session_id = str(current_user.user_id)
    else:
        device_id = request.headers.get("X-Device-Id") or request.headers.get("x-device-id")
        if not device_id or not device_id.strip():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "success": False,
                    "error": {
                        "message": "X-Device-Id header required for guest requests",
                        "code": "DEVICE_ID_REQUIRED",
                    },
                },
            )
        session_id = f"guest:{device_id.strip()}"

    context = await branch_service.get_branch_context(redis, session_id)
    if context is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "success": False,
                "error": {
                    "message": (
                        "No branch selected. Please select a delivery address "
                        "to view products."
                    ),
                    "code": "NO_BRANCH_CONTEXT",
                },
            },
        )
    return context


async def _format_listing(db: AsyncSession, items: list, lang: str) -> list:
    """Format a page of branch listing items, each with its review stars."""
    ratings = await ProductReviewService.get_rating_summaries(
        db, [item["product"].product_id for item in items]
    )
    from app.services import inventory_batches

    prices = await inventory_batches.catalog_prices(
        db, [item["effective"]["inventory_id"] for item in items if item["effective"].get("inventory_id")],
    )
    return [
        format_product(
            item["product"],
            branch_overrides=inventory_batches.apply_catalog_price(item["effective"], prices),
            rating=ratings.get(item["product"].product_id),
            lang=lang,
        )
        for item in items
    ]


def _uuid_list(raw: Optional[str]) -> Optional[list]:
    """Comma-separated ids to UUIDs; malformed entries are skipped, as before."""
    if not raw:
        return None
    ids = []
    for part in raw.split(","):
        try:
            ids.append(UUID(part.strip()))
        except ValueError:
            pass
    return ids or None


# ============================================================================
# Public Endpoints  (all require branch context for visibility)
# ============================================================================

@router.get("", response_model=dict)
async def get_products(
    request: Request,
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    category_id: Optional[str] = None,
    subcategory_id: Optional[str] = None,
    is_featured: Optional[bool] = None,
    search: Optional[str] = None,
    min_price: Optional[float] = None,
    max_price: Optional[float] = None,
    min_rating: Optional[int] = Query(
        None, ge=1, le=5,
        description="Only products whose approved reviews average this many stars or more",
    ),
    promotion: Optional[List[Literal["sale", "cashback"]]] = Query(
        None,
        description=(
            "Repeatable. 'sale' = on sale in the branch (the Quick Sale set); "
            "'cashback' = above the standard cashback rate. Several match any."
        ),
    ),
    sort_by: str = Query("created_at", pattern="^(created_at|price|name|view_count|rating)$"),
    sort_order: str = Query("desc", pattern="^(asc|desc)$"),
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
    current_user=Depends(get_current_user_optional),
):
    """
    Get products with filtering, pagination and **branch visibility enforcement**.

    Works for guests as well as authenticated users — guests are resolved
    via the ``X-Device-Id`` header (same convention as branch resolution).

    Only products that exist in ``branch_inventory`` for the resolved branch
    with ``is_active=True`` and ``stock_quantity > 0`` are returned.

    ``category_id`` matches the category and every sub-category under it;
    several comma-separated ids match any of them. ``subcategory_id``
    narrows to a single leaf. ``min_rating`` and ``promotion`` drive the
    storefront's filter panel; ``sort_by=rating`` puts unrated products last.
    """
    try:
        context = await _get_branch_context_for_request(redis, request, current_user)
        lang = _request_lang(request)
        branch_id = UUID(context["branch_id"])
        offset = (page - 1) * limit

        category_ids = _uuid_list(category_id)

        subcat_uuid = None
        if subcategory_id:
            try:
                subcat_uuid = UUID(subcategory_id)
            except ValueError:
                pass

        items, total = await ProductService.get_all_for_branch(
            db,
            branch_id=branch_id,
            limit=limit,
            offset=offset,
            category_ids=category_ids,
            subcategory_id=subcat_uuid,
            is_featured=is_featured,
            search=search,
            min_price=Decimal(str(min_price)) if min_price else None,
            max_price=Decimal(str(max_price)) if max_price else None,
            sort_by=sort_by,
            sort_order=sort_order,
            min_rating=min_rating,
            promotions=promotion,
        )

        return {
            "success": True,
            "data": {
                "products": await _format_listing(db, items, lang),
                "pagination": {
                    "total": total,
                    "page": page,
                    "limit": limit,
                    "pages": (total + limit - 1) // limit if limit else 1,
                },
                "branch": {
                    "branchId": context["branch_id"],
                    "branchName": context.get("branch_name"),
                },
            },
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error fetching products: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to fetch products",
        )


@router.get("/featured", response_model=dict)
async def get_featured_products(
    request: Request,
    limit: int = Query(10, ge=1, le=50),
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
    current_user=Depends(get_current_user_optional),
):
    """
    Get featured products visible in the resolved branch.

    Works for guests as well as authenticated users — guests are resolved
    via the ``X-Device-Id`` header (same convention as branch resolution).
    """
    try:
        context = await _get_branch_context_for_request(redis, request, current_user)
        lang = _request_lang(request)
        branch_id = UUID(context["branch_id"])

        items = await ProductService.get_featured_for_branch(db, branch_id, limit)

        return {
            "success": True,
            "data": {
                "products": await _format_listing(db, items, lang),
            },
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error fetching featured products: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to fetch featured products",
        )


def _half_up(value: float) -> int:
    """Round like the app's Dart ``round()`` (half away from zero)."""
    return int(math.floor(value + 0.5))


async def _quick_sale_page(
    db: AsyncSession,
    items: list,
    lang: str,
    *,
    offset: int,
    limit: int,
    sort: str,
    category_id: Optional[str],
) -> dict:
    """One page of the Quick Sale feed plus the numbers for the whole feed.

    Every offer is priced (catalog batch prices included, as the cards show
    them) so the headline numbers, the category counts and the sort cover all
    offers, not just the page sent. Only the page is formatted for the app.
    """
    from app.services import inventory_batches

    prices = await inventory_batches.catalog_prices(
        db,
        [i["effective"]["inventory_id"] for i in items if i["effective"].get("inventory_id")],
    )
    rows = []
    for index, item in enumerate(items):
        eff = inventory_batches.apply_catalog_price(item["effective"], prices)
        price = float(eff.get("effective_price") or 0)
        sale = eff.get("effective_discount_price")
        on_sale = sale is not None and price > 0 and float(sale) < price
        pays = float(sale) if on_sale else price
        rows.append({
            "index": index,
            "item": item,
            "pays": pays,
            "percent": _half_up((price - pays) / price * 100) if on_sale else 0,
            "save": round(price - pays, 2) if on_sale else 0.0,
        })

    categories: dict = {}
    for row in rows:
        product = row["item"]["product"]
        if product.category_id is None or product.category is None:
            continue
        key = str(product.category_id)
        if key not in categories:
            categories[key] = {
                "id": key,
                "name": localized(product.category, "name", lang),
                "count": 0,
            }
        categories[key]["count"] += 1

    chosen = [
        r for r in rows
        if not category_id or str(r["item"]["product"].category_id) == category_id
    ]
    if sort == "discount":
        chosen.sort(key=lambda r: (-r["percent"], r["pays"], r["index"]))
    elif sort == "price":
        chosen.sort(key=lambda r: (r["pays"], r["index"]))

    page = chosen[offset:offset + limit]
    has_more = offset + len(page) < len(chosen)
    return {
        "products": await _format_listing(db, [r["item"] for r in page], lang),
        "hasMore": has_more,
        "nextOffset": offset + len(page) if has_more else None,
        "summary": {
            "count": len(rows),
            "matching": len(chosen),
            "maxPercent": max((r["percent"] for r in rows), default=0),
            "maxSave": max((r["save"] for r in rows), default=0.0),
            "categories": list(categories.values()),
        },
    }


@router.get("/home-feed", response_model=dict)
async def get_home_feed(
    request: Request,
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0, le=100_000),
    sort: str = Query("discover", pattern="^(discover|discount|price)$"),
    category_id: Optional[str] = Query(None, max_length=64),
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
    current_user=Depends(get_current_user_optional),
):
    """
    Home-page Quick Sale feed, a page at a time.

    Works for guests as well as authenticated users — guests are resolved
    via the ``X-Device-Id`` header (same convention as branch resolution).

    Returns the highest-discount products for the resolved branch.
    Prices, discounts and stock are resolved via COALESCE fallback
    (branch override -> global default).

    Paging (2026-12-04, so the feed keeps working past 100 offers):
    ``offset``/``limit`` pick the page, ``sort`` is discover (the feed's own
    order) | discount | price, ``category_id`` narrows to one category.
    ``hasMore``/``nextOffset`` say whether to ask again, and ``summary``
    carries the numbers for every offer (count, matching, maxPercent,
    maxSave, categories with counts). Without the new parameters the
    products are the same as before, so older apps are unaffected.

    Returns ``400 NO_BRANCH_CONTEXT`` if no branch is selected, or
    ``400 DEVICE_ID_REQUIRED`` if called as a guest without X-Device-Id.
    """
    context = await _get_branch_context_for_request(redis, request, current_user)
    lang = _request_lang(request)
    branch_id = UUID(context["branch_id"])
    items = await ProductService.get_quick_sale_products(db, branch_id, limit=None)
    page = await _quick_sale_page(
        db, items, lang,
        offset=offset, limit=limit, sort=sort, category_id=category_id,
    )

    return {
        "success": True,
        "data": {
            "products": page["products"],
            "branch": {
                "branchId": context["branch_id"],
                "branchName": context["branch_name"],
            },
            "total": len(page["products"]),
            "offset": offset,
            "hasMore": page["hasMore"],
            "nextOffset": page["nextOffset"],
            "summary": page["summary"],
        },
    }


@router.get("/popular", response_model=dict)
async def get_popular_products(
    request: Request,
    limit: int = Query(10, ge=1, le=10),
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
    current_user=Depends(get_current_user_optional),
):
    """
    Popular Picks: up to 10 best sellers of the last 30 days that the
    customer's branch can sell now, topped up with featured and then
    most-viewed products when fewer have sold — see
    ``ProductService.get_popular_for_branch``.

    Works for guests via ``X-Device-Id``; ``400 NO_BRANCH_CONTEXT`` until a
    delivery location is chosen, like every branch listing.
    """
    context = await _get_branch_context_for_request(redis, request, current_user)
    lang = _request_lang(request)
    items = await ProductService.get_popular_for_branch(
        db, UUID(context["branch_id"]), limit
    )
    return {
        "success": True,
        "data": {
            "products": await _format_listing(db, items, lang),
            "branch": {
                "branchId": context["branch_id"],
                "branchName": context.get("branch_name"),
            },
            "total": len(items),
        },
    }


_RICE_SEARCH_ALIASES = frozenset({"rice", "sahal", "hal", "haal", "සහල්", "හාල්"})
_RICE_SUBCATEGORY_SLUG = "grocery-essentials-rice"


async def _search_storefront(db, branch_id, query, limit, offset):
    if normalize("NFC", query).strip().casefold() not in _RICE_SEARCH_ALIASES:
        return await ProductService.get_all_for_branch(
            db, branch_id=branch_id, limit=limit, offset=offset, search=query,
        )

    rice = await CategoryService.get_by_slug(db, _RICE_SUBCATEGORY_SLUG)
    if rice is None or not rice.is_active:
        return [], 0
    shelf = await CategoryService.get_branch_category(db, rice.category_id, branch_id)
    if shelf is None or not shelf.is_active:
        return [], 0
    return await ProductService.get_all_for_branch(
        db, branch_id=branch_id, limit=limit, offset=offset,
        subcategory_id=rice.category_id, sort_by="name", sort_order="asc",
    )


@router.get("/search", response_model=dict)
async def search_products(
    request: Request,
    background_tasks: BackgroundTasks,
    q: str = Query(..., min_length=1, max_length=200),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
    current_user=Depends(get_current_user_optional),
):
    """
    Search products in any script or spelling, filtered by branch visibility
    and ranked by relevance (see catalog_search_service).

    Works for guests as well as authenticated users — guests are resolved
    via the ``X-Device-Id`` header (same convention as branch resolution).
    A search that finds nothing is queued for the admin's missed-search
    inbox after the response is sent (search_insights_service).
    """
    try:
        context = await _get_branch_context_for_request(redis, request, current_user)
        lang = _request_lang(request)
        branch_id = UUID(context["branch_id"])
        offset = (page - 1) * limit

        items, total = await _search_storefront(db, branch_id, q, limit, offset)

        if page == 1:
            session_id = (
                str(current_user.user_id)
                if current_user is not None
                else f"guest:{request.headers.get('X-Device-Id', '').strip()}"
            )
            background_tasks.add_task(
                search_insights_service.note_search,
                async_session_maker, redis, session_id, q, total, branch_id,
            )

        return {
            "success": True,
            "data": {
                "products": await _format_listing(db, items, lang),
                "pagination": {
                    "total": total,
                    "page": page,
                    "limit": limit,
                    "pages": (total + limit - 1) // limit if limit else 1,
                },
                "query": q,
            },
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error searching products: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to search products",
        )


@router.get("/category/{category_id}", response_model=dict)
async def get_products_by_category(
    request: Request,
    category_id: str,
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
    current_user=Depends(get_current_user_optional),
):
    """
    Get products by category, filtered by branch visibility.

    Works for guests as well as authenticated users — guests are resolved
    via the ``X-Device-Id`` header (same convention as branch resolution).
    """
    try:
        context = await _get_branch_context_for_request(redis, request, current_user)
        lang = _request_lang(request)
        branch_id = UUID(context["branch_id"])
        offset = (page - 1) * limit

        try:
            cat_uuid = UUID(category_id)
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid category ID",
            )

        items, total = await ProductService.get_all_for_branch(
            db,
            branch_id=branch_id,
            limit=limit,
            offset=offset,
            category_id=cat_uuid,
        )

        return {
            "success": True,
            "data": {
                "products": await _format_listing(db, items, lang),
                "pagination": {
                    "total": total,
                    "page": page,
                    "limit": limit,
                    "pages": (total + limit - 1) // limit if limit else 1,
                },
            },
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error fetching category products: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to fetch products",
        )


@router.get("/{product_id}", response_model=dict)
async def get_product(
    request: Request,
    product_id: str,
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
    current_user=Depends(get_current_user_optional),
):
    """
    Get a single product by ID or slug.

    Works for guests as well as authenticated users — guests are resolved
    via the ``X-Device-Id`` header (same convention as branch resolution).

    Returns ``404`` if the product is not active / stocked in the
    resolved branch — even if it exists in the Global Catalog.
    """
    context = await _get_branch_context_for_request(redis, request, current_user)
    lang = _request_lang(request)
    branch_id = UUID(context["branch_id"])

    # Resolve the product_id (may be UUID or slug)
    try:
        product_uuid = UUID(product_id)
    except ValueError:
        product_obj = await ProductService.get_by_slug(db, product_id)
        if product_obj is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={
                    "success": False,
                    "error": {
                        "message": "Product not found or not available in your branch",
                        "code": "PRODUCT_NOT_FOUND",
                    },
                },
            )
        product_uuid = product_obj.product_id

    result = await ProductService.get_by_id_for_branch(db, product_uuid, branch_id)
    if result is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "success": False,
                "error": {
                    "message": "Product not found or not available in your branch",
                    "code": "PRODUCT_NOT_FOUND",
                },
            },
        )

    # Increment view count (fire and forget)
    try:
        await ProductService.increment_view_count(db, product_uuid)
    except Exception:
        pass

    # Aggregate review stats for this product.
    average, count, _ = await ProductReviewService.get_rating_summary(db, product_uuid)

    product = result["product"]
    weight_options = None
    if product.sold_by_weight:
        weight_options = (await weight_options_service.options_for(
            db, [product.product_id], branch_id
        )).get(str(product.product_id), [])
        # How many of each weight the branch can still sell (null = not tracked there),
        # so the app can grey out a size that has run out (stock_keeping.py).
        from app.services import stock_keeping

        for option in weight_options:
            option["available"] = (
                await stock_keeping.available(db, branch_id, product.product_id, option["variant_id"])
                if branch_id else None
            )

    options = None
    if getattr(product, "option_label", None):
        from app.services import product_options

        options = await product_options.options_for(db, product, branch_id)

    from app.services import inventory_batches

    effective = result["effective"]
    inventory_id = effective.get("inventory_id")
    prices = await inventory_batches.catalog_prices(db, [inventory_id] if inventory_id else [])
    return {
        "success": True,
        "data": format_product(
            product,
            include_variants=True,
            branch_overrides=inventory_batches.apply_catalog_price(effective, prices),
            rating={"average": average, "count": count},
            lang=lang,
            weight_options=weight_options,
            options=options,
        ),
    }


@router.get("/{product_id}/variants", response_model=dict)
async def get_product_variants(
    request: Request,
    product_id: str,
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
    current_user=Depends(get_current_user_optional),
):
    """
    Get variants for a product (only if the product is visible in the branch).

    Works for guests as well as authenticated users — guests are resolved
    via the ``X-Device-Id`` header (same convention as branch resolution).
    """
    context = await _get_branch_context_for_request(redis, request, current_user)
    branch_id = UUID(context["branch_id"])

    try:
        product_uuid = UUID(product_id)
    except ValueError:
        product_obj = await ProductService.get_by_slug(db, product_id)
        if product_obj is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")
        product_uuid = product_obj.product_id

    result = await ProductService.get_by_id_for_branch(db, product_uuid, branch_id)
    if result is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Product not found or not available in your branch",
        )

    variants = await ProductService.get_variants(db, product_uuid)
    own_price = (result.get("effective") or {}).get("effective_price") or 0

    return {
        "success": True,
        "data": {
            "variants": [
                {
                    "variant_id": str(v.variant_id),
                    "name": v.name,
                    "sku": v.sku,
                    # No price of its own = the product's (migration 123).
                    "price": float(v.price) if v.price is not None else float(own_price),
                    "compare_at_price": float(v.compare_at_price) if v.compare_at_price else None,
                    "stock_quantity": v.stock_quantity,
                    "image_url": media_url(v.image_url),
                    "is_active": v.is_active,
                }
                for v in variants
            ]
        },
    }


# ============================================================================
# Admin Endpoints
# ============================================================================

@router.post("", response_model=dict, status_code=status.HTTP_201_CREATED)
async def create_product(
    data: ProductCreate,
    db: AsyncSession = Depends(get_db),
    current_user = Depends(require_super_admin)
):
    """
    Create a new product. (Admin only)
    """
    # Check for duplicate slug
    existing = await ProductService.get_by_slug(db, data.slug, include_inactive=True)
    if existing:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Product with this slug already exists"
        )

    try:
        await CategoryService.validate_subcategory(db, data.category_id, data.subcategory_id)
        await CategoryService.validate_extra_categories(db, data.extra_category_ids)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    if not data.images or len(data.images) == 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="At least one product image (thumbnail) is required",
        )

    if data.weight is None or data.weight <= 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Product weight is required and must be greater than 0",
        )

    if not data.weight_unit or not str(data.weight_unit).strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Product weight unit is required",
        )

    # Normalize image URLs to storage paths
    for img in data.images:
        img.image_url = media_path(img.image_url) or img.image_url

    try:
        product = await ProductService.create(db, data)
        # Re-fetch with relationships loaded so format_product is safe (as
        # admin_catalog does): without it every create answered 500.
        product = await ProductService.get_by_id(db, product.product_id, include_inactive=True)
        logger.info(f"Product created: {product.product_id} - {product.name}")

        return {
            "success": True,
            "data": format_product(product),
            "message": "Product created successfully"
        }
    except Exception as e:
        logger.error(f"Error creating product: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to create product"
        )


@router.put("/{product_id}", response_model=dict)
async def update_product(
    product_id: str,
    data: ProductUpdate,
    db: AsyncSession = Depends(get_db),
    current_user = Depends(require_super_admin)
):
    """
    Update a product. (Admin only)
    """
    if data.weight is not None and data.weight <= 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Product weight must be greater than 0",
        )

    product = await ProductService.get_by_id_or_slug(db, product_id, include_inactive=True)

    if not product:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Product not found"
        )

    # Check for duplicate slug if changing
    if data.slug and data.slug != product.slug:
        existing = await ProductService.get_by_slug(db, data.slug, include_inactive=True)
        if existing:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Product with this slug already exists"
            )

    # Validate the category/sub-category pair the product ends up with, since a
    # partial update may move only one half of it.
    fields = data.model_dump(exclude_unset=True)
    if "extra_category_ids" in fields:
        try:
            await CategoryService.validate_extra_categories(db, data.extra_category_ids)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    try:
        await CategoryService.validate_subcategory(
            db,
            fields.get("category_id", product.category_id),
            fields.get("subcategory_id", product.subcategory_id),
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    try:
        updated_product = await ProductService.update(db, product, data)
        updated_product = await ProductService.get_by_id(
            db, updated_product.product_id, include_inactive=True
        )
        logger.info(f"Product updated: {updated_product.product_id}")

        return {
            "success": True,
            "data": format_product(updated_product),
            "message": "Product updated successfully"
        }
    except Exception as e:
        logger.error(f"Error updating product: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to update product"
        )


@router.delete("/{product_id}", response_model=dict)
async def delete_product(
    product_id: str,
    db: AsyncSession = Depends(get_db),
    current_user = Depends(require_super_admin)
):
    """
    Delete a product. (Admin only)
    """
    product = await ProductService.get_by_id_or_slug(db, product_id, include_inactive=True)

    if not product:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Product not found"
        )

    try:
        await ProductService.delete(db, product)
        logger.info(f"Product deleted: {product_id}")

        return {
            "success": True,
            "message": "Product deleted successfully"
        }
    except Exception as e:
        logger.error(f"Error deleting product: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to delete product"
        )


@router.post("/{product_id}/images", response_model=dict, status_code=status.HTTP_201_CREATED)
async def add_product_image(
    product_id: str,
    data: ProductImageCreate,
    db: AsyncSession = Depends(get_db),
    current_user = Depends(require_super_admin)
):
    """
    Add an image to a product. (Admin only)
    """
    product = await ProductService.get_by_id_or_slug(db, product_id, include_inactive=True)

    if not product:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Product not found"
        )

    try:
        image = await ProductService.add_image(db, product.product_id, data)

        return {
            "success": True,
            "data": {
                "image_id": str(image.image_id),
                "image_url": media_url(image.image_url),
                "alt_text": image.alt_text,
                "is_primary": image.is_primary,
                "sort_order": image.sort_order,
            },
            "message": "Image added successfully"
        }
    except Exception as e:
        logger.error(f"Error adding product image: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to add image"
        )


@router.delete("/{product_id}/images/{image_id}", response_model=dict)
async def remove_product_image(
    product_id: str,
    image_id: str,
    db: AsyncSession = Depends(get_db),
    current_user = Depends(require_super_admin)
):
    """
    Remove an image from a product. (Admin only)
    """
    try:
        await ProductService.remove_image(db, UUID(image_id))

        return {
            "success": True,
            "message": "Image removed successfully"
        }
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid image ID"
        )
    except Exception as e:
        logger.error(f"Error removing product image: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to remove image"
        )


@router.post("/{product_id}/variants", response_model=dict, status_code=status.HTTP_201_CREATED)
async def add_product_variant(
    product_id: str,
    data: ProductVariantCreate,
    db: AsyncSession = Depends(get_db),
    current_user = Depends(require_super_admin)
):
    """
    Add a variant to a product. (Admin only)
    """
    product = await ProductService.get_by_id_or_slug(db, product_id, include_inactive=True)

    if not product:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Product not found"
        )

    try:
        variant = await ProductService.add_variant(db, product.product_id, data)

        return {
            "success": True,
            "data": {
                "variant_id": str(variant.variant_id),
                "name": variant.name,
                "sku": variant.sku,
                "price": float(variant.price) if variant.price is not None else None,
                "compare_at_price": float(variant.compare_at_price) if variant.compare_at_price else None,
                "stock_quantity": variant.stock_quantity,
                "image_url": media_url(variant.image_url),
                "is_active": variant.is_active,
            },
            "message": "Variant added successfully"
        }
    except Exception as e:
        logger.error(f"Error adding product variant: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to add variant"
        )


@router.patch("/{product_id}/stock", response_model=dict)
async def update_product_stock(
    product_id: str,
    quantity: int = Query(..., ge=0),
    variant_id: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
    current_user = Depends(require_super_admin)
):
    """
    Update product or variant stock quantity. (Admin only)
    """
    product = await ProductService.get_by_id_or_slug(db, product_id, include_inactive=True)

    if not product:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Product not found"
        )

    try:
        var_uuid = UUID(variant_id) if variant_id else None
        await ProductService.update_stock(db, product.product_id, quantity, var_uuid)

        return {
            "success": True,
            "message": "Stock updated successfully"
        }
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid variant ID"
        )
    except Exception as e:
        logger.error(f"Error updating stock: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to update stock"
        )
