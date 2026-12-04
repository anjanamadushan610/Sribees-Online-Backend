"""
Product Service - Business Logic

Implements the **Global Catalog + Branch Overrides** pattern:
  - ``Product`` holds global / Super-Admin defaults.
  - ``BranchInventory`` holds per-branch overrides.
  - Effective values are resolved via COALESCE:
        effective_price    = branch_price    ?? product.price
        effective_discount = branch_discount ?? product.discount_percentage
        effective_cashback = branch_cashback ?? product.cashback_percentage
                                             ?? platform cashback rate
  - A ``BranchInventory.is_active = False`` row hides the product for that branch.
"""
import re
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Dict, List, Optional, Tuple
from uuid import UUID

from loguru import logger
from sqlalchemy import and_, case, delete, func, literal, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config.settings import settings
from app.models.branch import Branch
from app.models.order import Order, OrderItem, OrderStatus
from app.models.product import (
    BranchInventory,
    Product,
    ProductExtraCategory,
    ProductImage,
    ProductVariant,
    Review,
    VariantOption,
)
from app.schemas.product import (
    ProductCreate,
    ProductImageCreate,
    ProductUpdate,
    ProductVariantCreate,
)
from app.services import catalog_search_service as catalog_search
from app.services import festival_offer, sales_velocity_service
from app.services import weight_options_service as weight_options
from app.services.category_service import CategoryService
from app.services.storage import get_storage

# Values of the storefront's ``promotion`` filter.
#   sale     — on sale in the branch: the same set as the Quick Sale screen.
#   cashback — earns more cashback than the platform's standard rate.
PROMOTION_KINDS = ("sale", "cashback")

# Popular Picks: units sold over this many days, across every branch.
POPULAR_WINDOW_DAYS = 30

# Orders whose goods never reached (or came back from) a customer are not
# sales; everything else from checkout onwards is.
_NOT_A_SALE = (
    OrderStatus.AWAITING_PAYMENT.value,
    OrderStatus.CANCELLED.value,
    OrderStatus.DELIVERY_FAILED.value,
    OrderStatus.RTO_INITIATED.value,
    OrderStatus.RETURN_APPROVED.value,
    OrderStatus.REFUNDED.value,
)


def _sourcing_group_filter(group: str):
    if group == "external":
        return BranchInventory.sourcing_group.in_(("external_daily", "external_slow"))
    if group == "unclassified":
        return BranchInventory.sourcing_group.is_(None)
    return BranchInventory.sourcing_group == group


class ProductService:
    """Service class for product operations."""

    @staticmethod
    async def _category_filter(db: AsyncSession, category_id: UUID):
        """
        Build the WHERE clause for "products in this category".

        A category page must show everything filed underneath it, so this
        matches a product whose ``category_id`` is the category *or* whose
        ``subcategory_id`` is one of its children. Passing a sub-category's own
        id still works — it simply has no children, and products pinned to it
        carry it in ``subcategory_id``. A product given a second shelf
        (``product_extra_categories``) shows on that shelf too.
        """
        ids = await CategoryService.get_branch_ids(db, category_id)
        return or_(
            Product.category_id.in_(ids),
            Product.subcategory_id.in_(ids),
            Product.product_id.in_(
                select(ProductExtraCategory.product_id)
                .where(ProductExtraCategory.subcategory_id.in_(ids))
            ),
        )

    @staticmethod
    def _subcategory_filter(subcategory_id: UUID):
        """Products filed under *subcategory_id*, as their home or second shelf."""
        return or_(
            Product.subcategory_id == subcategory_id,
            Product.product_id.in_(
                select(ProductExtraCategory.product_id)
                .where(ProductExtraCategory.subcategory_id == subcategory_id)
            ),
        )

    @staticmethod
    def catalog_inventory_query(branch_id: Optional[UUID]):
        query = select(
            BranchInventory.product_id,
            func.sum(BranchInventory.stock_quantity).label("quantity"),
            func.max(case(
                (BranchInventory.is_active.is_(True) & BranchInventory.is_on_sale.is_(True), 1),
                else_=0,
            )).label("on_sale"),
        ).group_by(BranchInventory.product_id)
        if branch_id is not None:
            query = query.where(BranchInventory.branch_id == branch_id)
        return query

    @staticmethod
    async def get_all(
        db: AsyncSession,
        limit: int = 20,
        offset: int = 0,
        category_id: Optional[UUID] = None,
        subcategory_id: Optional[UUID] = None,
        is_featured: Optional[bool] = None,
        search: Optional[str] = None,
        min_price: Optional[Decimal] = None,
        max_price: Optional[Decimal] = None,
        in_stock: Optional[bool] = None,
        sort_by: str = "created_at",
        sort_order: str = "desc",
        include_inactive: bool = False,
        is_active: Optional[bool] = None,
        price_review_level: Optional[str] = None,
        brand: Optional[str] = None,
        sub_brand: Optional[str] = None,
        catalog_branch_id: Optional[UUID] = None,
        branch_inventory_only: bool = False,
        sourcing_group: Optional[str] = None,
        movement: Optional[str] = None,
        stock_state: Optional[str] = None,
        on_quick_sale: Optional[bool] = None,
        perishable_only: bool = False,
    ) -> Tuple[List[Product], int]:
        """Get all products with filtering and pagination.

        The default (``include_inactive=False``, ``is_active=None``) preserves
        the original behaviour of returning only active products. Admin
        catalog views pass ``include_inactive=True`` to see the full Global
        Catalog, optionally narrowing to a single status via ``is_active``.
        """

        # Base query
        query = (
            select(Product)
            .options(
                selectinload(Product.category),
                selectinload(Product.subcategory),
                selectinload(Product.images)
            )
        )

        if branch_inventory_only:
            query = query.join(BranchInventory, and_(
                BranchInventory.product_id == Product.product_id,
                BranchInventory.branch_id == catalog_branch_id,
            ))
            if sourcing_group:
                query = query.where(_sourcing_group_filter(sourcing_group))
            if is_active is not None:
                active_in_branch = Product.is_active.is_(True) & BranchInventory.is_active.is_(True)
                query = query.where(active_in_branch if is_active else ~active_in_branch)
        elif is_active is not None:
            query = query.where(Product.is_active == is_active)
        elif not include_inactive:
            query = query.where(Product.is_active.is_(True))

        # Apply filters
        if category_id:
            query = query.where(
                await ProductService._category_filter(db, category_id)
            )

        if subcategory_id:
            query = query.where(ProductService._subcategory_filter(subcategory_id))

        if is_featured is not None:
            query = query.where(Product.is_featured == is_featured)

        if price_review_level:
            query = query.where(Product.price_review_level == price_review_level)

        for column, requested in ((Product.brand, brand), (Product.sub_brand, sub_brand)):
            if not requested or not (label := requested.strip().lower()):
                continue
            matches = func.lower(column) == label
            # For unclassified entries, match complete words in the product name.
            phrase = " ".join(re.findall(r"[^\W_]+", label))
            if phrase:
                name_words = func.concat(" ", func.regexp_replace(
                    func.lower(Product.name), "[^[:alnum:]]+", " ", "g"
                ), " ")
                matches = or_(matches, and_(
                    column.is_(None), name_words.contains(f" {phrase} ", autoescape=True)
                ))
            query = query.where(matches)

        if search:
            search_pattern = f"%{search.strip()}%"
            query = query.where(
                or_(
                    Product.name.ilike(search_pattern),
                    Product.sku.ilike(search_pattern),
                    Product.description.ilike(search_pattern),
                )
            )

        if min_price is not None:
            query = query.where(Product.price >= min_price)

        if max_price is not None:
            query = query.where(Product.price <= max_price)

        if in_stock is not None:
            if in_stock:
                query = query.where(Product.stock_quantity > 0)
            else:
                query = query.where(Product.stock_quantity <= 0)

        if perishable_only:
            query = query.where(Product.is_perishable.is_(True))

        if stock_state or on_quick_sale is not None:
            inventory = ProductService.catalog_inventory_query(catalog_branch_id).subquery()
            query = query.outerjoin(inventory, inventory.c.product_id == Product.product_id)
            quantity = func.coalesce(inventory.c.quantity, 0)
            low_threshold = (
                BranchInventory.low_stock_threshold if branch_inventory_only
                else func.coalesce(func.nullif(Product.low_stock_threshold, 0), 10)
            )
            if stock_state:
                query = query.where({
                    "out": quantity <= 0,
                    "low": and_(quantity > 0, quantity < low_threshold),
                    "in": quantity >= low_threshold,
                    "low_or_out": quantity < low_threshold,
                }[stock_state])
            if on_quick_sale is not None:
                on_sale = Product.is_active.is_(True) & (func.coalesce(inventory.c.on_sale, 0) == 1)
                query = query.where(on_sale if on_quick_sale else ~on_sale)

        sort_column = getattr(Product, sort_by, Product.created_at)
        if movement or sort_by == "units_sold_30d":
            sales = sales_velocity_service.units_sold_query(catalog_branch_id).subquery()
            query = query.outerjoin(sales, sales.c.product_id == Product.product_id)
            units = func.coalesce(sales.c.units, 0)
            if movement:
                fast, steady = sales_velocity_service.thresholds_for(
                    sales_velocity_service.VELOCITY_WINDOW_DAYS
                )
                query = query.where({
                    "fast": units >= fast,
                    "steady": and_(units >= steady, units < fast),
                    "slow": and_(units > 0, units < steady),
                    "none": units == 0,
                }[movement])
            if sort_by == "units_sold_30d":
                sort_column = units

        # Count total
        count_query = select(func.count()).select_from(query.subquery())
        total_result = await db.execute(count_query)
        total = total_result.scalar()

        # Apply sorting
        if sort_order.lower() == "asc":
            query = query.order_by(sort_column.asc())
        else:
            query = query.order_by(sort_column.desc())

        # Apply pagination
        query = query.order_by(Product.product_id).limit(limit).offset(offset)

        # Execute
        result = await db.execute(query)
        products = result.scalars().all()

        return products, total

    @staticmethod
    async def get_by_id(
        db: AsyncSession,
        product_id: UUID,
        include_inactive: bool = False
    ) -> Optional[Product]:
        """Get product by ID with all related data."""
        query = (
            select(Product)
            .options(
                selectinload(Product.category),
                selectinload(Product.subcategory),
                selectinload(Product.images),
                selectinload(Product.variants).selectinload(ProductVariant.variant_options).selectinload(VariantOption.variant_type)
            )
            .where(Product.product_id == product_id)
        )

        if not include_inactive:
            query = query.where(Product.is_active == True)

        result = await db.execute(query)
        return result.scalar_one_or_none()

    @staticmethod
    async def get_by_slug(
        db: AsyncSession,
        slug: str,
        include_inactive: bool = False
    ) -> Optional[Product]:
        """Get product by slug."""
        query = (
            select(Product)
            .options(
                selectinload(Product.category),
                selectinload(Product.subcategory),
                selectinload(Product.images),
                selectinload(Product.variants)
            )
            .where(Product.slug == slug)
        )

        if not include_inactive:
            query = query.where(Product.is_active == True)

        result = await db.execute(query)
        return result.scalar_one_or_none()

    @staticmethod
    async def get_by_sku(
        db: AsyncSession,
        sku: str,
    ) -> Optional[Product]:
        """Get product by SKU."""
        query = select(Product).where(Product.sku == sku)
        result = await db.execute(query)
        return result.scalar_one_or_none()

    @staticmethod
    async def get_by_id_or_slug(
        db: AsyncSession,
        identifier: str,
        include_inactive: bool = False
    ) -> Optional[Product]:
        """Get product by ID or slug."""
        try:
            product_uuid = UUID(identifier)
            product = await ProductService.get_by_id(db, product_uuid, include_inactive)
            if product:
                return product
        except ValueError:
            pass

        return await ProductService.get_by_slug(db, identifier, include_inactive)

    @staticmethod
    async def search(
        db: AsyncSession,
        query_string: str,
        limit: int = 20,
        offset: int = 0
    ) -> Tuple[List[Product], int]:
        """Search products by name or description."""
        return await ProductService.get_all(
            db,
            limit=limit,
            offset=offset,
            search=query_string
        )

    @staticmethod
    async def create(
        db: AsyncSession,
        data: ProductCreate
    ) -> Product:
        """Create a new product."""
        product = Product(
            name=data.name,
            brand=(data.brand or "").strip() or None,
            sub_brand=(data.sub_brand or "").strip() or None,
            name_si=data.name_si,
            name_ta=data.name_ta,
            slug=data.slug,
            description=data.description,
            description_si=data.description_si,
            description_ta=data.description_ta,
            short_description=data.short_description,
            short_description_si=data.short_description_si,
            short_description_ta=data.short_description_ta,
            search_keywords=data.search_keywords,
            sku=data.sku,
            price=data.price if data.price is not None else Decimal("0.00"),
            stock_quantity=0,
            cashback_percentage=data.cashback_percentage,
            compare_at_price=data.compare_at_price,
            cost_price=data.cost_price,
            category_id=data.category_id,
            subcategory_id=data.subcategory_id,
            low_stock_threshold=data.low_stock_threshold,
            weight=data.weight,
            weight_unit=data.weight_unit,
            delivery_fee_per_kg=data.delivery_fee_per_kg,
            display_size=data.display_size.strip() if data.display_size else None,
            display_size_unit=data.display_size_unit.strip() if data.display_size_unit else None,
            is_active=data.is_active,
            is_featured=data.is_featured,
            is_perishable=data.is_perishable,
            is_returnable=data.is_returnable,
            price_review_level=data.price_review_level,
            sold_by_weight=data.sold_by_weight,
            # loose / packed only means something for a weight product
            stock_mode=data.stock_mode if data.sold_by_weight else "unit",
            meta_title=data.meta_title,
            meta_description=data.meta_description
        )

        db.add(product)
        await db.flush()
        await ProductService.replace_extra_categories(db, product, data.extra_category_ids)

        if data.images:
            has_primary = any(img.is_primary for img in data.images)
            seen_urls = set()
            for i, img_data in enumerate(data.images):
                if img_data.image_url in seen_urls:
                    continue
                seen_urls.add(img_data.image_url)
                is_primary = img_data.is_primary or (not has_primary and i == 0)
                product_image = ProductImage(
                    product_id=product.product_id,
                    image_url=img_data.image_url,
                    alt_text=img_data.alt_text,
                    is_primary=is_primary,
                    sort_order=img_data.sort_order if img_data.sort_order is not None else i,
                )
                db.add(product_image)

        await db.commit()
        await db.refresh(product)

        return product

    @staticmethod
    async def replace_extra_categories(db: AsyncSession, product: Product, category_ids: List[UUID]) -> None:
        # Replace the association set atomically with the product update. Never
        # duplicate stock, images or prices when placing a product on another shelf.
        await db.execute(delete(ProductExtraCategory).where(
            ProductExtraCategory.product_id == product.product_id
        ))
        for category_id in sorted(set(category_ids) - {product.category_id, product.subcategory_id}, key=str):
            db.add(ProductExtraCategory(product_id=product.product_id, subcategory_id=category_id))

    @staticmethod
    async def update(
        db: AsyncSession,
        product: Product,
        data: ProductUpdate,
        exclude: Optional[set] = None,
    ) -> Product:
        """
        Update an existing product.

        *exclude* drops fields from the write even though the caller supplied
        them — for a field the router redirected elsewhere (see
        admin_catalog.update_product's branch-scoped is_active handling).
        Reassigning ``data.is_active = None`` in the caller does NOT achieve
        this: Pydantic's ``exclude_unset`` tracks whether a field was ever
        supplied, not its current value, so an explicitly-provided field stays
        in ``model_dump(exclude_unset=True)`` as ``None`` even after being
        overwritten — silently nulling the column instead of leaving it alone.
        """
        update_data = data.model_dump(exclude_unset=True)
        if exclude:
            for key in exclude:
                update_data.pop(key, None)
        for label in ("brand", "sub_brand"):
            if label in update_data:
                update_data[label] = (update_data[label] or "").strip() or None
        # NOT NULL: an explicit null means "not changing it", not "unknown".
        for not_null in ("is_returnable", "price_review_level", "sold_by_weight", "stock_mode"):
            if not_null in update_data and update_data[not_null] is None:
                update_data.pop(not_null)
        if getattr(product, "option_label", None) and (
            update_data.get("sold_by_weight")
            or ("stock_mode" in update_data and update_data["stock_mode"] != product.stock_mode)
        ):
            # Shades are counted one by one (migration 123); only /options changes that.
            raise ValueError(
                "This product is sold in shades / colours; change that under its options first."
            )
        if update_data.get("sold_by_weight") or update_data.get("stock_mode", "unit") != "unit":
            from app.services import inventory_batches

            if await inventory_batches.product_has_batches(db, product.product_id):
                raise ValueError("Inventory is tracked in batches and cannot be converted to weight stock.")
        if "stock_mode" not in update_data or update_data["stock_mode"] == product.stock_mode:
            update_data.pop("stock_mode", None)
        else:
            weighed = update_data.get("sold_by_weight", product.sold_by_weight)
            if update_data["stock_mode"] != "unit" and not weighed:
                raise ValueError("Only a product sold by weight can be kept loose or pre-packed.")
            from app.config.settings import settings as _settings

            if _settings.finance_stock_authority:
                raise ValueError("Stock is kept by Sribees Finance; change how it is kept there first.")
            # The old figures are in the old measure (units, grams or packs): zero them so
            # nothing is sold on a wrong number; the branch counts it again.
            from app.models.product import (
                BranchInventory,
                BranchVariantInventory,
                ProductVariant,
            )

            await db.execute(BranchInventory.__table__.update()
                             .where(BranchInventory.__table__.c.product_id == product.product_id)
                             .values(stock_quantity=0, stock_grams=0))
            await db.execute(BranchVariantInventory.__table__.delete().where(
                BranchVariantInventory.__table__.c.variant_id.in_(
                    select(ProductVariant.variant_id).where(ProductVariant.product_id == product.product_id))))

        extra_category_ids = update_data.pop("extra_category_ids", None)
        old_price = product.price if "price" in update_data else None
        for field, value in update_data.items():
            setattr(product, field, value)
        if extra_category_ids is not None:
            await ProductService.replace_extra_categories(db, product, extra_category_ids)
        if "price" in update_data and product.sold_by_weight:
            # The price is the price per kg: every weight follows it.
            await weight_options.follow_product_price(db, product, old_price)

        await db.commit()
        await db.refresh(product)

        return product

    @staticmethod
    async def delete(db: AsyncSession, product: Product) -> None:
        """Delete a product."""
        await db.delete(product)
        await db.commit()

    @staticmethod
    async def increment_view_count(db: AsyncSession, product_id: UUID) -> None:
        """
        Increment product view count.

        A table-level UPDATE, not ``product.view_count += 1``: bumping the ORM
        object fires ``updated_at``'s onupdate, which expires that attribute on
        the very Product the caller is about to serialise -- and reading an
        expired attribute under asyncio is a MissingGreenlet 500 on the product
        page. A view is not an edit either, so ``updated_at`` is kept as is.
        """
        table = Product.__table__
        await db.execute(
            table.update()
            .where(table.c.product_id == product_id)
            .values(view_count=func.coalesce(table.c.view_count, 0) + 1, updated_at=table.c.updated_at)
        )
        await db.commit()

    @staticmethod
    async def add_image(
        db: AsyncSession,
        product_id: UUID,
        data: ProductImageCreate
    ) -> ProductImage:
        """Add an image to a product."""
        # If this is primary, unset other primary images
        if data.is_primary:
            await db.execute(
                ProductImage.__table__.update()
                .where(ProductImage.product_id == product_id)
                .values(is_primary=False)
            )

        # Check if this image_url already exists on the product
        existing = (
            await db.execute(
                select(ProductImage).where(
                    ProductImage.product_id == product_id,
                    ProductImage.image_url == data.image_url,
                )
            )
        ).scalar_one_or_none()

        if existing:
            existing.is_primary = data.is_primary
            if data.sort_order is not None:
                existing.sort_order = data.sort_order
            if data.alt_text is not None:
                existing.alt_text = data.alt_text
            await db.commit()
            await db.refresh(existing)
            return existing

        image = ProductImage(
            product_id=product_id,
            image_url=data.image_url,
            alt_text=data.alt_text,
            is_primary=data.is_primary,
            sort_order=data.sort_order
        )

        db.add(image)
        await db.commit()
        await db.refresh(image)

        return image

    @staticmethod
    async def remove_image(db: AsyncSession, image_id: UUID) -> None:
        """
        Remove a product image — both the row and the stored file.

        The file is deleted through the StorageProvider, so this works the same
        on disk today and in a bucket later. Deleting only the row would leak
        the file forever; on the local backend that is an EC2 volume filling up
        with images nothing references.
        """
        result = await db.execute(
            select(ProductImage).where(ProductImage.image_id == image_id)
        )
        image = result.scalar_one_or_none()

        if not image:
            return

        stored_path = image.image_url
        await db.delete(image)
        await db.commit()

        # After the commit: an orphaned file is a wasted byte, but a deleted file
        # whose row survived a rollback is a broken image on the storefront.
        if stored_path:
            try:
                get_storage().delete(stored_path)
            except Exception as exc:  # never fail the request over cleanup
                logger.warning(f"Could not delete media for image {image_id}: {exc}")

    @staticmethod
    async def set_primary_image(
        db: AsyncSession,
        product_id: UUID,
        image_id: UUID,
    ) -> ProductImage:
        """
        Mark one image as the primary thumbnail, unsetting all others for the
        same product. Raises ValueError if the image doesn't belong to the
        product.
        """
        result = await db.execute(
            select(ProductImage).where(
                ProductImage.image_id == image_id,
                ProductImage.product_id == product_id,
            )
        )
        image = result.scalar_one_or_none()
        if image is None:
            raise ValueError("Image not found for this product")

        # Clear primary on every image for this product, then set the target.
        await db.execute(
            ProductImage.__table__.update()
            .where(ProductImage.product_id == product_id)
            .values(is_primary=False)
        )
        image.is_primary = True
        await db.commit()
        await db.refresh(image)
        return image

    @staticmethod
    async def has_variants(db: AsyncSession, product_id: UUID) -> bool:
        """Check if product has variants."""
        result = await db.execute(
            select(func.count(ProductVariant.variant_id))
            .where(ProductVariant.product_id == product_id)
        )
        count = result.scalar()
        return count > 0

    @staticmethod
    async def get_variants(db: AsyncSession, product_id: UUID) -> List[ProductVariant]:
        """Get product variants."""
        result = await db.execute(
            select(ProductVariant)
            .options(selectinload(ProductVariant.variant_options).selectinload(VariantOption.variant_type))
            .where(ProductVariant.product_id == product_id)
            .order_by(ProductVariant.sort_order)
        )
        return result.scalars().all()

    @staticmethod
    async def add_variant(
        db: AsyncSession,
        product_id: UUID,
        data: ProductVariantCreate
    ) -> ProductVariant:
        """Add a variant to a product."""
        variant = ProductVariant(
            product_id=product_id,
            name=data.name,
            sku=data.sku,
            price=data.price,
            compare_at_price=data.compare_at_price,
            stock_quantity=data.stock_quantity,
            image_url=data.image_url,
            is_active=data.is_active,
            sort_order=data.sort_order
        )

        db.add(variant)
        await db.commit()
        await db.refresh(variant)

        return variant

    @staticmethod
    async def update_stock(
        db: AsyncSession,
        product_id: UUID,
        quantity: int,
        variant_id: Optional[UUID] = None
    ) -> None:
        """Update product or variant stock quantity."""
        if variant_id:
            result = await db.execute(
                select(ProductVariant).where(ProductVariant.variant_id == variant_id)
            )
            variant = result.scalar_one_or_none()
            if variant:
                variant.stock_quantity = quantity
        else:
            product = await ProductService.get_by_id(db, product_id, include_inactive=True)
            if product:
                product.stock_quantity = quantity

        await db.commit()

    # ================================================================
    # Branch-Aware Product Retrieval  (strict visibility enforcement)
    # ================================================================
    #
    # MANDATORY RULES (applied by every ``*_for_branch`` method):
    #   1. A ``branch_inventory`` row MUST exist for the (product, branch).
    #   2. ``branch_inventory.is_active`` MUST be True.
    #   3. ``branch_inventory.stock_quantity`` MUST be > 0.
    # If any rule fails the product is treated as "Hidden" for that branch.
    # ================================================================

    @staticmethod
    def _branch_visibility_join(query, branch_id: UUID):
        """
        Apply the mandatory branch-inventory JOIN + WHERE filters to *query*.

        Returns a tuple (query, eff_price_label, eff_discount_label) so
        callers can use the computed columns for sorting.
        """
        eff_price = func.coalesce(
            BranchInventory.branch_price, Product.price,
        ).label("effective_price")

        eff_discount = func.coalesce(
            BranchInventory.discount_percentage,
            Product.discount_percentage,
            literal(0),
        ).label("effective_discount")

        query = (
            query
            .join(
                BranchInventory,
                and_(
                    BranchInventory.product_id == Product.product_id,
                    BranchInventory.branch_id == branch_id,
                ),
            )
            .where(
                BranchInventory.is_active.is_(True),
                BranchInventory.stock_quantity > 0,
            )
        )
        return query, eff_price, eff_discount

    @staticmethod
    async def get_all_for_branch(
        db: AsyncSession,
        branch_id: UUID,
        limit: int = 20,
        offset: int = 0,
        category_id: Optional[UUID] = None,
        subcategory_id: Optional[UUID] = None,
        is_featured: Optional[bool] = None,
        search: Optional[str] = None,
        min_price: Optional[Decimal] = None,
        max_price: Optional[Decimal] = None,
        sort_by: str = "created_at",
        sort_order: str = "desc",
        category_ids: Optional[List[UUID]] = None,
        min_rating: Optional[int] = None,
        promotions: Optional[List[str]] = None,
    ) -> Tuple[List[Dict[str, Any]], int]:
        """
        Get products visible in *branch_id* with effective pricing.

        Enforces strict branch visibility (JOIN + active + in-stock). With
        *search*, results come back in relevance order and sort_by/sort_order
        are ignored — see catalog_search_service.

        *category_ids* matches any of several categories (each with its
        sub-categories); *min_rating* keeps products whose approved reviews
        average at least that many stars; *promotions* keeps products on any
        of the listed PROMOTION_KINDS.
        """
        filters = {
            "category_id": category_id,
            "subcategory_id": subcategory_id,
            "is_featured": is_featured,
            "min_price": min_price,
            "max_price": max_price,
            "category_ids": category_ids,
            "min_rating": min_rating,
            "promotions": promotions,
        }
        if search and search.strip():
            return await ProductService._search_for_branch(
                db, branch_id, search, limit, offset, **filters
            )

        base = (
            select(Product, BranchInventory)
            .options(
                selectinload(Product.category),
                selectinload(Product.subcategory),
                selectinload(Product.images),
            )
            .where(Product.is_active.is_(True))
        )
        base, eff_price, _ = ProductService._branch_visibility_join(base, branch_id)
        base = await ProductService._apply_listing_filters(db, base, eff_price, **filters)

        count_q = select(func.count()).select_from(base.subquery())
        total = (await db.execute(count_q)).scalar() or 0

        if sort_by == "rating":
            # Unrated products sort after every rated one, in either direction.
            stats = ProductService._rating_stats()
            base = base.outerjoin(stats, stats.c.product_id == Product.product_id)
            avg = stats.c.avg_rating
            base = base.order_by(
                (avg.desc() if sort_order == "desc" else avg.asc()).nulls_last(),
                stats.c.review_count.desc().nulls_last(),
                Product.name,
            )
        else:
            sort_col = getattr(Product, sort_by, Product.created_at)
            base = base.order_by(sort_col.desc() if sort_order == "desc" else sort_col.asc())
        base = base.limit(limit).offset(offset)

        rows = (await db.execute(base)).unique().all()
        items = []
        for product, inv in rows:
            items.append({
                "product": product,
                "effective": ProductService.compute_effective_data(product, inv),
            })
        return items, total

    @staticmethod
    async def _apply_listing_filters(
        db: AsyncSession,
        query,
        eff_price,
        category_id: Optional[UUID] = None,
        subcategory_id: Optional[UUID] = None,
        is_featured: Optional[bool] = None,
        min_price: Optional[Decimal] = None,
        max_price: Optional[Decimal] = None,
        category_ids: Optional[List[UUID]] = None,
        min_rating: Optional[int] = None,
        promotions: Optional[List[str]] = None,
    ):
        """
        Narrow a branch listing. *query* must already carry the branch
        inventory join (``_branch_visibility_join``) — the promotion filter
        reads the branch's own sale flag and cashback override.
        """
        if category_id:
            query = query.where(await ProductService._category_filter(db, category_id))
        if category_ids:
            query = query.where(or_(*[
                await ProductService._category_filter(db, cid) for cid in category_ids
            ]))
        if min_rating:
            rated = (
                select(Review.product_id)
                .where(Review.is_approved.is_(True))
                .group_by(Review.product_id)
                .having(func.avg(Review.rating) >= min_rating)
            )
            query = query.where(Product.product_id.in_(rated))
        if promotions:
            on_promotion = []
            if "sale" in promotions:
                on_promotion.append(BranchInventory.is_on_sale.is_(True))
            if "cashback" in promotions:
                # No override anywhere means the platform rate, which is not
                # a promotion — so a NULL here correctly fails the comparison.
                on_promotion.append(
                    func.coalesce(
                        BranchInventory.cashback_percentage,
                        Product.cashback_percentage,
                    ) > float(settings.cashback_rate) * 100
                )
            query = query.where(or_(*on_promotion))
        if subcategory_id:
            query = query.where(ProductService._subcategory_filter(subcategory_id))
        if is_featured is not None:
            query = query.where(Product.is_featured == is_featured)
        if min_price is not None:
            query = query.where(eff_price >= min_price)
        if max_price is not None:
            query = query.where(eff_price <= max_price)
        return query

    @staticmethod
    async def _search_for_branch(
        db: AsyncSession,
        branch_id: UUID,
        search: str,
        limit: int,
        offset: int,
        **filters,
    ) -> Tuple[List[Dict[str, Any]], int]:
        """
        Relevance-ranked search within a branch.

        Two queries: the candidates (ids and their token arrays only, via the
        GIN index), then the one page of full products. Matching and ranking
        happen in between, in memory — see catalog_search_service.
        """
        plan = await catalog_search.plan_search(db, search)
        if plan is None:
            return [], 0

        candidates = (
            select(*catalog_search.CANDIDATE_COLUMNS)
            .where(
                Product.is_active.is_(True),
                Product.search_tokens.overlap(plan.terms),
            )
        )
        candidates, eff_price, _ = ProductService._branch_visibility_join(candidates, branch_id)
        candidates = await ProductService._apply_listing_filters(
            db, candidates, eff_price, **filters
        )
        rows = (await db.execute(candidates.limit(catalog_search.MAX_CANDIDATES))).all()

        ranked = catalog_search.rank(rows, plan)
        page = ranked[offset:offset + limit]
        by_id = {
            item["product"].product_id: item
            for item in await ProductService.get_by_ids_for_branch(db, page, branch_id)
        }
        return [by_id[pid] for pid in page if pid in by_id], len(ranked)

    @staticmethod
    def _rating_stats():
        """Approved-review average and count per product, as a subquery."""
        return (
            select(
                Review.product_id.label("product_id"),
                func.avg(Review.rating).label("avg_rating"),
                func.count(Review.review_id).label("review_count"),
            )
            .where(Review.is_approved.is_(True))
            .group_by(Review.product_id)
            .subquery("rating_stats")
        )

    @staticmethod
    async def get_popular_for_branch(
        db: AsyncSession,
        branch_id: UUID,
        limit: int = 10,
    ) -> List[Dict[str, Any]]:
        """
        Popular Picks: the best sellers of the last POPULAR_WINDOW_DAYS,
        among the products this branch can sell right now.

        Units sold are counted across every branch — one branch alone has too
        few orders yet for a ranking to mean anything — but only products
        visible in *branch_id* are returned. When fewer than *limit* have
        sold, the list is topped up with featured products, then the most
        viewed, so the section is never half empty. Sales figures themselves
        are not returned.
        """
        since = datetime.now(timezone.utc) - timedelta(days=POPULAR_WINDOW_DAYS)
        sales = (
            select(
                OrderItem.product_id.label("product_id"),
                func.sum(OrderItem.quantity).label("units_sold"),
            )
            .join(Order, Order.order_id == OrderItem.order_id)
            .where(
                Order.created_at >= since,
                Order.status.not_in(_NOT_A_SALE),
            )
            .group_by(OrderItem.product_id)
            .subquery("sales")
        )

        query = (
            select(Product, BranchInventory)
            .options(
                selectinload(Product.category),
                selectinload(Product.subcategory),
                selectinload(Product.images),
            )
            .outerjoin(sales, sales.c.product_id == Product.product_id)
            .where(Product.is_active.is_(True))
        )
        query, _, _ = ProductService._branch_visibility_join(query, branch_id)
        query = query.order_by(
            func.coalesce(sales.c.units_sold, 0).desc(),
            Product.is_featured.desc(),
            func.coalesce(Product.view_count, 0).desc(),
            Product.name,
        ).limit(limit)

        rows = (await db.execute(query)).unique().all()
        return [
            {
                "product": product,
                "effective": ProductService.compute_effective_data(product, inv),
            }
            for product, inv in rows
        ]

    @staticmethod
    async def get_by_id_for_branch(
        db: AsyncSession,
        product_id: UUID,
        branch_id: UUID,
    ) -> Optional[Dict[str, Any]]:
        """
        Fetch a single product detail enforcing strict branch visibility.

        Returns None (→ 404) if the product is not active/stocked in the branch.
        """
        query = (
            select(Product, BranchInventory)
            .options(
                selectinload(Product.category),
                selectinload(Product.subcategory),
                selectinload(Product.images),
                selectinload(Product.variants)
                    .selectinload(ProductVariant.variant_options)
                    .selectinload(VariantOption.variant_type),
            )
            .where(Product.product_id == product_id, Product.is_active.is_(True))
        )
        query, _, _ = ProductService._branch_visibility_join(query, branch_id)

        row = (await db.execute(query)).unique().first()
        if row is None:
            return None
        product, inv = row
        return {
            "product": product,
            "effective": ProductService.compute_effective_data(product, inv),
        }

    @staticmethod
    async def get_by_ids_for_branch(
        db: AsyncSession,
        product_ids: List[UUID],
        branch_id: UUID,
    ) -> List[Dict[str, Any]]:
        """
        Fetch multiple products by ID list, enforcing branch visibility.

        Used by Semantic Search to post-filter vector-search results against
        the user's active branch.  IDs not visible in the branch are silently
        dropped.
        """
        if not product_ids:
            return []

        query = (
            select(Product, BranchInventory)
            .options(
                selectinload(Product.category),
                selectinload(Product.subcategory),
                selectinload(Product.images),
            )
            .where(
                Product.product_id.in_(product_ids),
                Product.is_active.is_(True),
            )
        )
        query, _, _ = ProductService._branch_visibility_join(query, branch_id)

        rows = (await db.execute(query)).unique().all()
        items = []
        for product, inv in rows:
            items.append({
                "product": product,
                "effective": ProductService.compute_effective_data(product, inv),
            })
        return items

    @staticmethod
    async def get_featured_for_branch(
        db: AsyncSession,
        branch_id: UUID,
        limit: int = 10,
    ) -> List[Dict[str, Any]]:
        """Get featured products visible in *branch_id*."""
        query = (
            select(Product, BranchInventory)
            .options(
                selectinload(Product.category),
                selectinload(Product.subcategory),
                selectinload(Product.images),
            )
            .where(
                Product.is_active.is_(True),
                Product.is_featured.is_(True),
            )
        )
        query, _, _ = ProductService._branch_visibility_join(query, branch_id)
        query = query.order_by(Product.created_at.desc()).limit(limit)

        rows = (await db.execute(query)).unique().all()
        return [
            {"product": p, "effective": ProductService.compute_effective_data(p, inv)}
            for p, inv in rows
        ]

    # ================================================================
    # Branch Inventory — COALESCE / fallback helpers
    # ================================================================

    @staticmethod
    async def get_branch_inventory(
        db: AsyncSession,
        product_id: UUID,
        branch_id: UUID,
    ) -> Optional[BranchInventory]:
        """Fetch the BranchInventory row for a (product, branch) pair."""
        result = await db.execute(
            select(BranchInventory).where(
                BranchInventory.product_id == product_id,
                BranchInventory.branch_id == branch_id,
            )
        )
        return result.scalar_one_or_none()

    @staticmethod
    async def get_or_create_branch_inventory(
        db: AsyncSession,
        product_id: UUID,
        branch_id: UUID,
    ) -> BranchInventory:
        """Get existing or create a new BranchInventory row (upsert-like)."""
        inv = await ProductService.get_branch_inventory(db, product_id, branch_id)
        if inv is not None:
            return inv

        inv = BranchInventory(
            product_id=product_id,
            branch_id=branch_id,
        )
        db.add(inv)
        await db.commit()
        await db.refresh(inv)
        return inv

    @staticmethod
    def compute_effective_data(
        product: Product,
        inv: Optional[BranchInventory],
    ) -> Dict[str, Any]:
        """
        Merge global product data with branch overrides using fallback logic.

        Returns a dict with all effective values for presentation.
        """
        global_price = product.price or Decimal("0")
        global_discount = product.discount_percentage
        global_on_sale = product.is_on_sale
        global_cashback = product.cashback_percentage

        if inv is not None:
            eff_price = Decimal(str(inv.branch_price)) if inv.branch_price is not None else global_price
            eff_discount = inv.discount_percentage if inv.discount_percentage is not None else global_discount
            eff_cashback = (
                inv.cashback_percentage
                if inv.cashback_percentage is not None
                else global_cashback
            )
            eff_on_sale = inv.is_on_sale
            stock = inv.stock_quantity
            is_active = inv.is_active
            branch_price = inv.branch_price
            branch_discount = inv.discount_percentage
            branch_cashback = inv.cashback_percentage
            inventory_id = inv.inventory_id
        else:
            eff_price = global_price
            eff_discount = global_discount
            eff_cashback = global_cashback
            eff_on_sale = global_on_sale
            stock = product.stock_quantity
            is_active = product.is_active
            branch_price = None
            branch_discount = None
            branch_cashback = None
            inventory_id = None

        # Last resort: neither the branch nor the product set a rate, so the
        # platform default applies. Stored as a fraction, surfaced as a percent.
        if eff_cashback is None:
            eff_cashback = float(settings.cashback_rate) * 100

        # Compute effective discount price
        eff_discount_price = None
        if eff_discount and eff_discount > 0 and eff_price:
            factor = Decimal(str(1 - eff_discount / 100))
            eff_discount_price = (
                eff_price * factor
            ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

        return {
            "inventory_id": inventory_id,
            "global_price": float(global_price),
            "branch_price": float(branch_price) if branch_price is not None else None,
            "effective_price": float(eff_price),
            "global_discount": global_discount,
            "branch_discount": branch_discount,
            "effective_discount": eff_discount,
            "effective_discount_price": float(eff_discount_price) if eff_discount_price else None,
            "global_cashback": global_cashback,
            "branch_cashback": branch_cashback,
            "effective_cashback": eff_cashback,
            "stock_quantity": stock,
            "is_on_sale": eff_on_sale,
            "is_active": is_active,
        }

    @staticmethod
    async def get_cashback_map(
        db: AsyncSession,
        product_ids: List[UUID],
        branch_id: Optional[UUID],
    ) -> Dict[str, float]:
        """
        Effective cashback percentage per product for one branch.

        Resolved in a single query so checkout does not fan out one lookup per
        cart line. Read straight from the database at quote/checkout time — the
        rate a customer earns must never come from the Redis cart, which is
        stale the moment a manager changes it (same reasoning as the coupon
        re-validation in OrderService).

        Products with no row for the branch, and any id not found at all, fall
        through to the product default and then the platform rate, so the caller
        always gets a usable number for every id it asked about.
        """
        platform_default = float(settings.cashback_rate) * 100
        if not product_ids:
            return {}

        query = select(
            Product.product_id,
            Product.cashback_percentage,
            BranchInventory.cashback_percentage,
        ).outerjoin(
            BranchInventory,
            and_(
                BranchInventory.product_id == Product.product_id,
                BranchInventory.branch_id == branch_id,
            ),
        ).where(Product.product_id.in_(product_ids))

        rows = (await db.execute(query)).all()

        resolved: Dict[str, float] = {}
        for product_id, global_cashback, branch_cashback in rows:
            rate = branch_cashback
            if rate is None:
                rate = global_cashback
            if rate is None:
                rate = platform_default
            resolved[str(product_id)] = float(rate)

        # An id we could not resolve still needs a rate, or the line would
        # silently earn nothing.
        for pid in product_ids:
            resolved.setdefault(str(pid), platform_default)

        # A running festival offer (11.11) sets every non-zero rate to its own;
        # outside one this changes nothing. See festival_offer.
        return {pid: float(festival_offer.apply_cashback(rate)) for pid, rate in resolved.items()}

    @staticmethod
    async def get_price_map(
        db: AsyncSession,
        product_ids: List[UUID],
        branch_id: Optional[UUID],
    ) -> Dict[str, Decimal]:
        """
        The price a customer pays per product in one branch, from the database.

        Same resolution the storefront shows (``compute_effective_data``):
        branch price, else the global price, less the effective discount. Only
        sellable products appear -- an unknown id, a deactivated product, or one
        switched off for this branch is absent, and the caller must refuse it.

        This is what checkout charges. A price that arrived with the request or
        sits in the Redis cart is only what the client *said*, and the client
        is not the one who decides what things cost.
        """
        if not product_ids:
            return {}

        rows = (
            await db.execute(
                select(
                    Product.product_id,
                    Product.price,
                    Product.discount_percentage,
                    Product.is_active,
                    BranchInventory.inventory_id,
                    BranchInventory.branch_price,
                    BranchInventory.discount_percentage,
                    BranchInventory.is_active,
                )
                .outerjoin(
                    BranchInventory,
                    and_(
                        BranchInventory.product_id == Product.product_id,
                        BranchInventory.branch_id == branch_id,
                    ),
                )
                .where(Product.product_id.in_(product_ids))
            )
        ).all()

        prices: Dict[str, Decimal] = {}
        for (
            product_id,
            global_price,
            global_discount,
            product_active,
            inventory_id,
            branch_price,
            branch_discount,
            branch_active,
        ) in rows:
            if product_active is False or (inventory_id is not None and branch_active is False):
                continue
            price = Decimal(str(branch_price)) if branch_price is not None else Decimal(str(global_price or 0))
            discount = global_discount
            if inventory_id is not None and branch_discount is not None:
                discount = branch_discount
            if discount and discount > 0 and price:
                factor = Decimal(str(1 - discount / 100))
                price = (price * factor).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            prices[str(product_id)] = price
        return prices

    @staticmethod
    async def get_option_label_map(db: AsyncSession, product_ids: List[UUID]) -> Dict[str, str]:
        """``{product_id: option_label}`` for the products sold in shades / colours
        (migration 123): checkout refuses their lines without one of the shades."""
        from app.services import product_options

        return await product_options.labels(db, product_ids)

    @staticmethod
    async def get_regular_price_map(
        db: AsyncSession,
        product_ids: List[UUID],
        branch_id: Optional[UUID],
    ) -> Dict[str, Decimal]:
        """Regular catalogue price before product/branch markdowns."""
        if not product_ids:
            return {}
        rows = (
            await db.execute(
                select(
                    Product.product_id,
                    Product.price,
                    Product.is_active,
                    BranchInventory.inventory_id,
                    BranchInventory.branch_price,
                    BranchInventory.is_active,
                )
                .outerjoin(
                    BranchInventory,
                    and_(
                        BranchInventory.product_id == Product.product_id,
                        BranchInventory.branch_id == branch_id,
                    ),
                )
                .where(Product.product_id.in_(product_ids))
            )
        ).all()
        result: Dict[str, Decimal] = {}
        for product_id, global_price, product_active, inventory_id, branch_price, branch_active in rows:
            if product_active is False or (inventory_id is not None and branch_active is False):
                continue
            result[str(product_id)] = Decimal(
                str(branch_price if branch_price is not None else (global_price or 0))
            )
        return result

    @staticmethod
    async def get_variant_price_map(
        db: AsyncSession,
        variant_ids: List[UUID],
    ) -> Dict[str, Tuple[str, Decimal]]:
        """``{variant_id: (product_id, price)}`` for active variants."""
        if not variant_ids:
            return {}
        rows = (
            await db.execute(
                select(ProductVariant.variant_id, ProductVariant.product_id, ProductVariant.price)
                .where(
                    ProductVariant.variant_id.in_(variant_ids),
                    ProductVariant.is_active.is_not(False),
                )
            )
        ).all()
        return {str(v): (str(p), Decimal(str(price or 0))) for v, p, price in rows}

    @staticmethod
    async def get_weight_map(
        db: AsyncSession,
        product_ids: List[UUID],
    ) -> Dict[str, Decimal]:
        """
        Kg-normalized weight per product, for the courier's weight-based rate
        quote (see docs/SRIBEESEXPRESS_ECOMMERCE_API.md section 6).

        Resolved fresh from the database at quote/checkout time, never from the
        Redis cart, for the same reason ``get_cashback_map`` is — a cart can sit
        for days and must not ship with a stale weight.

        A missing/NULL ``weight`` resolves to 0 -- the courier contract itself
        owns "don't treat 0 as free" (its own minimum-billable-weight rule), not
        us. ``weight_unit`` is unvalidated free text in this schema; an
        unrecognized unit is treated as already-kilograms rather than raising,
        since a bad unit must never block checkout.
        """
        if not product_ids:
            return {}

        unit_to_kg = {
            "kg": Decimal("1"),
            "g": Decimal("0.001"),
            "lb": Decimal("0.453592"),
            "l": Decimal("1"),
            "ml": Decimal("0.001"),
        }

        query = select(Product.product_id, Product.weight, Product.weight_unit).where(
            Product.product_id.in_(product_ids)
        )
        rows = (await db.execute(query)).all()

        resolved: Dict[str, Decimal] = {}
        for product_id, weight, weight_unit in rows:
            if weight is None:
                resolved[str(product_id)] = Decimal("0")
                continue
            unit_key = (weight_unit or "kg").strip().lower()
            factor = unit_to_kg.get(unit_key)
            if factor is None:
                logger.warning(
                    f"Product {product_id}: unrecognized weight_unit "
                    f"'{weight_unit}', treating as already-kg"
                )
                factor = Decimal("1")
            resolved[str(product_id)] = Decimal(str(weight)) * factor

        for pid in product_ids:
            resolved.setdefault(str(pid), Decimal("0"))

        return resolved

    @staticmethod
    async def get_display_size_map(db: AsyncSession, product_ids: List[UUID]) -> dict:
        rows = (await db.execute(select(
            Product.product_id, Product.display_size, Product.display_size_unit
        ).where(Product.product_id.in_(product_ids)))).all()
        return {str(pid): (value, unit) for pid, value, unit in rows}

    # ================================================================
    # Quick Sale feed  (branch-aware)
    # ================================================================

    @staticmethod
    async def get_quick_sale_products(
        db: AsyncSession,
        branch_id: UUID,
        limit: Optional[int] = 20,
    ) -> List[Dict[str, Any]]:
        """
        Fetch Quick-Sale products for the given branch.

        Joins ``products`` with ``branch_inventory``, applying COALESCE
        fallback for price/discount, and filtering by effective on-sale
        status.  Results are sorted by effective discount DESC, then by
        product id so equal discounts keep one order between page loads.
        ``limit=None`` returns every offer (the paged Quick Sale feed).
        """
        # Effective discount: COALESCE(branch, global)
        eff_discount = func.coalesce(
            BranchInventory.discount_percentage,
            Product.discount_percentage,
            literal(0),
        ).label("effective_discount")

        # Effective price: COALESCE(branch_price, product.price)
        eff_price = func.coalesce(
            BranchInventory.branch_price,
            Product.price,
        ).label("effective_price")

        query = (
            select(Product, BranchInventory, eff_discount, eff_price)
            .join(
                BranchInventory,
                and_(
                    BranchInventory.product_id == Product.product_id,
                    BranchInventory.branch_id == branch_id,
                ),
            )
            .options(
                selectinload(Product.category),
                selectinload(Product.subcategory),
                selectinload(Product.images),
            )
            .where(
                Product.is_active.is_(True),
                BranchInventory.is_active.is_(True),
                BranchInventory.is_on_sale.is_(True),
                # Owner, 2026-12-03: an item that is out of stock is not a
                # deal anyone can take -- it leaves the Quick Sale shelf
                # until it is restocked (same rule as every branch listing).
                BranchInventory.stock_quantity > 0,
            )
            .order_by(eff_discount.desc(), Product.product_id)
        )
        if limit is not None:
            query = query.limit(limit)

        result = await db.execute(query)
        rows = result.unique().all()

        items: List[Dict[str, Any]] = []
        for product, inv, _discount_val, _price_val in rows:
            eff_data = ProductService.compute_effective_data(product, inv)
            items.append({
                "product": product,
                "effective": eff_data,
            })
        return items

    # ================================================================
    # Branch Inventory CRUD  (used by Marketing Manager API)
    # ================================================================

    @staticmethod
    async def update_branch_inventory(
        db: AsyncSession,
        product_id: UUID,
        branch_id: UUID,
        **fields,
    ) -> BranchInventory:
        """
        Create-or-update the BranchInventory row for a product in a branch.

        Setting a field to ``None`` clears the override (falls back to global).
        """
        from app.core.exceptions import ProductNotFoundError

        product = await ProductService.get_by_id(db, product_id, include_inactive=True)
        if product is None:
            raise ProductNotFoundError(str(product_id))

        inv = await ProductService.get_or_create_branch_inventory(db, product_id, branch_id)
        inv = await ProductService._guard_batch_stock_edit(db, inv, fields)

        for key, value in fields.items():
            if hasattr(inv, key):
                setattr(inv, key, value)

        await db.commit()
        await db.refresh(inv)

        logger.info(
            f"Branch inventory updated: product={product_id} branch={branch_id} "
            f"fields={list(fields.keys())}"
        )
        return inv

    # ================================================================
    # Branch Inventory — admin stock ledger (list / update by inventory_id)
    # ================================================================

    @staticmethod
    async def list_inventory(
        db: AsyncSession,
        branch_id: Optional[UUID] = None,
        limit: int = 20,
        offset: int = 0,
        search: Optional[str] = None,
        category_id: Optional[UUID] = None,
        subcategory_id: Optional[UUID] = None,
        price_review_level: Optional[str] = None,
        stock_state: Optional[str] = None,
        low_stock_only: bool = False,
        sourcing_group: Optional[str] = None,
    ) -> Tuple[List[Tuple[BranchInventory, Product, "Branch"]], int]:
        """
        List branch_inventory rows joined with their product and branch.

        ``branch_id`` scopes to a single branch (branch managers); pass None for
        the all-branches view (super admins). Ordered by product name.
        """
        query = (
            select(BranchInventory, Product, Branch)
            .join(Product, BranchInventory.product_id == Product.product_id)
            .join(Branch, BranchInventory.branch_id == Branch.branch_id)
        )

        if branch_id is not None:
            query = query.where(BranchInventory.branch_id == branch_id)

        if search:
            pattern = f"%{search.strip()}%"
            query = query.where(
                or_(
                    Product.name.ilike(pattern),
                    Product.name_si.ilike(pattern),
                    Product.sku.ilike(pattern),
                    Product.description.ilike(pattern),
                )
            )

        if category_id:
            query = query.where(Product.category_id == category_id)

        if subcategory_id:
            query = query.where(Product.subcategory_id == subcategory_id)

        if price_review_level:
            query = query.where(Product.price_review_level == price_review_level)

        if stock_state == "low" or low_stock_only:
            query = query.where(
                BranchInventory.stock_quantity <= BranchInventory.low_stock_threshold
            )
        elif stock_state == "out":
            query = query.where(BranchInventory.stock_quantity <= 0)
        elif stock_state == "in":
            query = query.where(
                BranchInventory.stock_quantity > BranchInventory.low_stock_threshold
            )

        if sourcing_group:
            query = query.where(_sourcing_group_filter(sourcing_group))

        count_q = select(func.count()).select_from(query.subquery())
        total = (await db.execute(count_q)).scalar() or 0

        query = (
            query.options(selectinload(Product.images))
            .order_by(Product.name, BranchInventory.inventory_id)
            .limit(limit)
            .offset(offset)
        )
        rows = (await db.execute(query)).all()
        return [tuple(r) for r in rows], total

    @staticmethod
    async def get_inventory_by_id(
        db: AsyncSession,
        inventory_id: UUID,
    ) -> Optional[Tuple[BranchInventory, Product, "Branch"]]:
        """Fetch a single inventory row with its product and branch."""
        result = await db.execute(
            select(BranchInventory, Product, Branch)
            .join(Product, BranchInventory.product_id == Product.product_id)
            .join(Branch, BranchInventory.branch_id == Branch.branch_id)
            .options(selectinload(Product.images))
            .where(BranchInventory.inventory_id == inventory_id)
        )
        row = result.first()
        return tuple(row) if row else None

    @staticmethod
    async def update_inventory_row(
        db: AsyncSession,
        inv: BranchInventory,
        **fields,
    ) -> BranchInventory:
        """
        Apply the provided override fields to an existing inventory row.

        Callers pass ``model_dump(exclude_unset=True)``, so a key being present
        means the admin intended to set it — including to ``None``. That
        matters: ``branch_price=None`` is how a Branch Manager *clears* a local
        override and falls the product back to the global price, so None must
        be written through rather than skipped.
        """
        inv = await ProductService._guard_batch_stock_edit(db, inv, fields)
        old_branch_price = inv.branch_price
        for key, value in fields.items():
            if hasattr(inv, key):
                setattr(inv, key, value)
        if "branch_price" in fields:
            await ProductService._follow_branch_price(
                db, inv.product_id, inv.branch_id, old_branch_price, inv.branch_price
            )
        await db.commit()
        await db.refresh(inv)
        logger.info(
            f"Inventory row {inv.inventory_id} updated: fields={list(fields.keys())}"
        )
        return inv

    @staticmethod
    async def _guard_batch_stock_edit(db, inventory, fields):
        if "stock_quantity" not in fields:
            return inventory
        from app.core.exceptions import ValidationError
        from app.services import inventory_batches

        inventory = await db.get(
            BranchInventory, inventory.inventory_id, with_for_update=True, populate_existing=True,
        )
        if await inventory_batches.has_batches(db, inventory.inventory_id):
            if fields["stock_quantity"] != inventory.stock_quantity:
                raise ValidationError("Add stock using Stock batches.")
            fields.pop("stock_quantity")
        return inventory

    @staticmethod
    async def _follow_branch_price(
        db: AsyncSession, product_id: UUID, branch_id: UUID, old, new
    ) -> None:
        """
        A branch's price moved from *old* to *new* (None = the global price).
        For a sold-by-weight product that is its price per kg, so the weights
        the branch priced itself follow it. Caller commits.
        """
        row = (
            await db.execute(
                select(Product.price, Product.sold_by_weight).where(
                    Product.product_id == product_id
                )
            )
        ).first()
        if row is None or not row.sold_by_weight:
            return
        await weight_options.follow_branch_price(
            db,
            product_id,
            branch_id,
            old if old is not None else row.price,
            new if new is not None else row.price,
        )

    @staticmethod
    async def upsert_branch_override(
        db: AsyncSession,
        product_id: UUID,
        branch_id: UUID,
        **fields,
    ) -> Tuple[BranchInventory, bool]:
        """
        Create or update the branch override for a (product, branch) pair.

        This is how a Branch Manager pulls a product out of the Global Catalog
        and into their branch: the first call inserts the ``branch_inventory``
        row (making the product visible to customers in that branch), and later
        calls update it. Returns ``(row, created)``.

        Idempotent by (product_id, branch_id), which the unique constraint from
        migration 019 guarantees.
        """
        existing = await db.execute(
            select(BranchInventory).where(
                and_(
                    BranchInventory.product_id == product_id,
                    BranchInventory.branch_id == branch_id,
                )
            )
        )
        inv = existing.scalar_one_or_none()

        if inv is not None:
            return await ProductService.update_inventory_row(db, inv, **fields), False

        inv = BranchInventory(product_id=product_id, branch_id=branch_id, **fields)
        db.add(inv)
        if fields.get("branch_price") is not None:
            await ProductService._follow_branch_price(
                db, product_id, branch_id, None, fields["branch_price"]
            )
        await db.commit()
        await db.refresh(inv)
        logger.info(
            f"Branch override created: product={product_id} branch={branch_id}"
        )
        return inv, True

    @staticmethod
    async def list_unstocked_products(
        db: AsyncSession,
        branch_id: UUID,
        limit: int = 20,
        offset: int = 0,
        search: Optional[str] = None,
    ) -> Tuple[List[Product], int]:
        """
        Global-catalog products that *branch_id* does not carry yet.

        Backs the "Add product to my branch" picker: a Branch Manager can only
        override what they don't already have a row for, so anything already in
        branch_inventory is excluded.
        """
        carried = (
            select(BranchInventory.product_id)
            .where(BranchInventory.branch_id == branch_id)
        )

        query = (
            select(Product)
            .options(selectinload(Product.category), selectinload(Product.images))
            .where(
                Product.is_active.is_(True),
                Product.product_id.not_in(carried),
            )
        )

        if search:
            pattern = f"%{search}%"
            query = query.where(
                or_(Product.name.ilike(pattern), Product.sku.ilike(pattern))
            )

        total = (
            await db.execute(select(func.count()).select_from(query.subquery()))
        ).scalar() or 0

        query = query.order_by(Product.name).limit(limit).offset(offset)
        products = (await db.execute(query)).scalars().all()
        return list(products), total
