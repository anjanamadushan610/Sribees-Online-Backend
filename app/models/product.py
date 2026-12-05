"""
Product SQLAlchemy Models
"""
import uuid

from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Identity,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import ARRAY, UUID
from sqlalchemy.orm import relationship

from app.config.database import Base

PRICE_REVIEW_LEVELS = ("daily", "weekly", "monthly", "long")


class Product(Base):
    """
    Global product catalog.

    Holds the master / "Global Admin" values for every product.  Branch-level
    overrides (price, discount, stock, on-sale flag) live in ``BranchInventory``.
    """

    __tablename__ = "products"

    product_id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # `name`/`description`/`short_description` hold the ENGLISH copy and double
    # as the fallback whenever the requested locale has no translation
    # (see app.utils.i18n).
    name = Column(String(255), nullable=False)
    brand = Column(String(100), nullable=True)
    sub_brand = Column(String(100), nullable=True)
    name_si = Column(String(255), nullable=True)
    name_ta = Column(String(255), nullable=True)
    slug = Column(String(255), unique=True, nullable=False)
    description = Column(Text, nullable=True)
    description_si = Column(Text, nullable=True)
    description_ta = Column(Text, nullable=True)
    short_description = Column(String(500), nullable=True)
    short_description_si = Column(String(500), nullable=True)
    short_description_ta = Column(String(500), nullable=True)
    search_keywords = Column(
        Text,
        nullable=True,
        comment=(
            "Alternate names for search only (Sinhala/Tamil/Singlish/common "
            "misspellings). Never shown to customers as product content."
        ),
    )
    # The customer search index, derived from name/name_si/name_ta/
    # search_keywords by app.services.search_text and kept current by the
    # mapper events in app.services.catalog_search_service. Never set by hand.
    search_tokens = Column(ARRAY(Text), nullable=True)
    search_name_tokens = Column(ARRAY(Text), nullable=True)
    search_phrases = Column(ARRAY(Text), nullable=True)
    search_index_version = Column(SmallInteger, nullable=True)
    search_indexed_at = Column(DateTime(timezone=True), nullable=True)
    sku = Column(String(100), unique=True, nullable=True)
    price = Column(Numeric(10, 2), nullable=False, comment="Global base price")
    compare_at_price = Column(Numeric(10, 2), nullable=True)
    cost_price = Column(Numeric(10, 2), nullable=True)
    category_id = Column(
        UUID(as_uuid=True),
        ForeignKey("categories.category_id"),
        nullable=True,
        index=True,
        comment="Top-level category",
    )
    subcategory_id = Column(
        UUID(as_uuid=True),
        ForeignKey("categories.category_id"),
        nullable=True,
        index=True,
        comment="Sub-category — its parent_category_id must equal category_id",
    )

    stock_quantity = Column(Integer, default=0, comment="Global default stock")
    # migration 100: unit / loose (branch stock in grams) / packed (stock per weight option)
    stock_mode = Column(String(8), nullable=False, default="unit", server_default="unit")
    low_stock_threshold = Column(Integer, default=10)
    # days before expiry this product shows as close to expiry; None = its category's (mig 129)
    expiry_alert_days = Column(SmallInteger, nullable=True)
    delivery_fee_per_kg = Column(Numeric(10, 2), nullable=True)
    weight = Column(Numeric(10, 3), nullable=True)
    weight_unit = Column(String(10), default="kg")
    # Customer-facing retail size, independent of courier weight above.
    display_size = Column(String(80), nullable=True)
    display_size_unit = Column(String(32), nullable=True)
    is_active = Column(Boolean, default=True)
    is_featured = Column(Boolean, default=False)
    is_perishable = Column(
        Boolean,
        default=False,
        nullable=False,
        server_default="false",
        comment="Short shelf life — the stock Quick Sale exists to clear before it spoils",
    )
    is_returnable = Column(
        Boolean,
        default=True,
        nullable=False,
        server_default="true",
        comment=(
            "Whether a customer may return this product after delivery. "
            "Copied onto each order item at checkout; see OrderItem.is_returnable."
        ),
    )
    sold_by_weight = Column(
        Boolean,
        nullable=False,
        default=False,
        server_default="false",
        comment=(
            "Loose goods the customer buys by weight (sugar, rice, dhal). Its "
            "weight options are ProductVariant rows with weight_grams set."
        ),
    )
    option_label = Column(
        String(20),
        nullable=True,
        comment=(
            "Shade / Colour ... NULL = plain product. Set = the customer picks one of "
            "its options (ProductVariant rows without weight_grams), migration 123."
        ),
    )
    price_review_level = Column(
        String(10),
        nullable=False,
        default="long",
        server_default="long",
        index=True,
        comment=(
            "How often the price is re-checked: daily, weekly, monthly or long "
            "(default). Groups the Sribees Price app's tabs."
        ),
    )

    # Global-level marketing defaults (fallback when no branch override exists)
    discount_percentage = Column(
        Float,
        nullable=True,
        default=None,
        comment="Global default discount percentage (0-100)",
    )
    discount_price = Column(
        Numeric(10, 2),
        nullable=True,
        default=None,
        comment="Global default sale price after discount",
    )
    is_on_sale = Column(
        Boolean,
        default=False,
        index=True,
        comment="Global default Quick Sale flag",
    )
    cashback_percentage = Column(
        Float,
        nullable=True,
        default=None,
        comment=(
            "Global default cashback % (0-100). NULL = use the platform "
            "cashback rate; a branch may override this per product."
        ),
    )
    referral_commission_percentage = Column(
        Numeric(5, 2),
        nullable=True,
        comment=(
            "Default level-1 referral commission % (0-100). NULL = no "
            "commission; a branch may override it. Set by a Super Admin."
        ),
    )

    view_count = Column(Integer, default=0)
    meta_title = Column(String(255), nullable=True)
    meta_description = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    # Relationships
    # `products` has TWO FKs into `categories` (category_id + subcategory_id), so
    # both relationships must name their foreign_keys explicitly — otherwise
    # SQLAlchemy raises AmbiguousForeignKeysError.
    category = relationship(
        "Category",
        foreign_keys=[category_id],
        back_populates="products",
    )
    subcategory = relationship("Category", foreign_keys=[subcategory_id])
    extra_categories = relationship("ProductExtraCategory", lazy="selectin", cascade="all, delete-orphan")
    images = relationship("ProductImage", back_populates="product", cascade="all, delete-orphan")
    variants = relationship("ProductVariant", back_populates="product", cascade="all, delete-orphan")
    reviews = relationship("Review", back_populates="product", cascade="all, delete-orphan")
    branch_inventory = relationship(
        "BranchInventory",
        back_populates="product",
        cascade="all, delete-orphan",
    )

    def __repr__(self):
        return f"<Product {self.name}>"


class BranchVariantInventory(Base):
    """Packs of one size on a branch's shelf, for a pre-packed product (migration 100)."""

    __tablename__ = "branch_variant_inventory"

    branch_id = Column(UUID(as_uuid=True), ForeignKey("branches.branch_id", ondelete="CASCADE"),
                       primary_key=True)
    variant_id = Column(UUID(as_uuid=True), ForeignKey("product_variants.variant_id", ondelete="CASCADE"),
                        primary_key=True)
    stock_quantity = Column(Integer, nullable=False, default=0, server_default="0")
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class BranchInventory(Base):
    """
    Branch-specific overrides for a global product.

    Each row says "branch X carries product Y with *these* overrides."
    Any nullable override field that is NULL means "fall back to the
    global value on the ``products`` table."
    """

    __tablename__ = "branch_inventory"

    inventory_id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    product_id = Column(
        UUID(as_uuid=True),
        ForeignKey("products.product_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    branch_id = Column(
        UUID(as_uuid=True),
        ForeignKey("branches.branch_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    branch_price = Column(
        Numeric(10, 2),
        nullable=True,
        comment="Override price for this branch (NULL → use product.price)",
    )
    stock_quantity = Column(
        Integer,
        default=0,
        comment="Branch-level stock on hand",
    )
    # migration 100: a loose product's grams; stock_quantity then shows packs of its
    # smallest weight option (app/services/stock_keeping.py keeps the two together)
    stock_grams = Column(Integer, nullable=False, default=0, server_default="0")
    sourcing_group = Column(String(20), nullable=True)
    reserved_quantity = Column(
        Integer,
        default=0,
        nullable=False,
        server_default="0",
        comment="Units reserved by pending orders (available = stock - reserved)",
    )
    low_stock_threshold = Column(
        Integer,
        default=10,
        nullable=False,
        server_default="10",
        comment="Branch-level low-stock alert threshold",
    )
    # migration 130: Sribees Supply orders up to this when stock falls below the threshold
    max_stock_level = Column(Integer, nullable=True,
                             comment="Most the branch holds; NULL = not reordered automatically")
    discount_percentage = Column(
        Float,
        nullable=True,
        comment="Branch override discount % (NULL → use product.discount_percentage)",
    )
    is_on_sale = Column(
        Boolean,
        default=False,
        comment="Branch override Quick Sale flag",
    )
    cashback_percentage = Column(
        Float,
        nullable=True,
        comment=(
            "Branch override cashback % (NULL -> products.cashback_percentage "
            "-> platform cashback rate)"
        ),
    )
    referral_commission_percentage = Column(
        Numeric(5, 2),
        nullable=True,
        comment=(
            "Branch override referral commission % (NULL -> "
            "products.referral_commission_percentage -> 0). Capped by "
            "app_settings.referral_branch_max_percent for Branch Managers."
        ),
    )
    ships_out_of_area = Column(
        Boolean,
        nullable=False,
        default=True,
        server_default="true",
        comment=(
            "False = not sold to an address a partner courier delivers to "
            "(post_office_directory.delivery_mode = 'partner'), e.g. chilled "
            "goods that would not survive 2-4 days. Branch Manager's switch (mig 134)."
        ),
    )
    is_active = Column(
        Boolean,
        default=False,
        comment=(
            "False = product hidden for this branch even if globally active. "
            "Defaults False: stocking a product only makes it visible once the "
            "Branch Manager explicitly activates it for their branch."
        ),
    )
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        UniqueConstraint("product_id", "branch_id", name="uq_branch_inventory_product_branch"),
        Index("idx_branch_inv_branch_sale", "branch_id", "is_on_sale"),
        Index("idx_branch_inv_branch_active", "branch_id", "is_active"),
        Index("idx_branch_inv_branch_sale_discount", "branch_id", "is_on_sale", "discount_percentage"),
    )

    # Relationships
    product = relationship("Product", back_populates="branch_inventory")
    branch = relationship("Branch", backref="branch_inventory")

    def __repr__(self):
        return f"<BranchInventory product={self.product_id} branch={self.branch_id}>"


class InventoryBatch(Base):
    """An immutable receipt with a mutable sellable balance."""

    __tablename__ = "inventory_batches"

    batch_id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    inventory_id = Column(UUID(as_uuid=True), ForeignKey("branch_inventory.inventory_id"), nullable=False)
    sequence = Column(BigInteger, Identity(), nullable=False, unique=True)
    received_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    lot_code = Column(String(80))
    expires_on = Column(Date)
    quantity_received = Column(Integer, nullable=False)
    remaining = Column(Integer, nullable=False)
    purchase_cost = Column(Numeric(10, 2))
    listed_price = Column(Numeric(10, 2), nullable=False)
    selling_price = Column(Numeric(10, 2), nullable=False)
    # the expiry sweep took this many units off stock when the batch expired (migration 129)
    expired_at = Column(DateTime(timezone=True))
    expired_units = Column(Integer)

    __table_args__ = (Index("ix_inventory_batches_fifo", "inventory_id", "sequence"),)


class SupplyStockReceipt(Base):
    """One goods-received line of Sribees Supply that was added to a branch's stock
    (migration 128). The line id is the key, so a line is never added twice."""

    __tablename__ = "supply_stock_receipts"

    line_id = Column(UUID(as_uuid=True), primary_key=True)
    receipt_no = Column(String(40), nullable=False)
    branch_id = Column(UUID(as_uuid=True), nullable=False)
    product_id = Column(UUID(as_uuid=True), nullable=False, index=True)
    variant_id = Column(UUID(as_uuid=True))
    units = Column(Integer, nullable=False)
    grams = Column(Integer)
    purchase_cost = Column(Numeric(10, 2))
    batch_id = Column(UUID(as_uuid=True))
    applied_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())


class SupplyBatchReport(Base):
    """A Sribees Supply stock batch, copied for the Super Admin branch report (migration 138).
    Report only: its quantities and prices move nothing."""

    __tablename__ = "supply_batch_reports"

    supply_batch_id = Column(UUID(as_uuid=True), primary_key=True)
    branch_id = Column(UUID(as_uuid=True), nullable=False)
    product_id = Column(UUID(as_uuid=True), nullable=False)
    variant_id = Column(UUID(as_uuid=True))
    receipt_line_id = Column(UUID(as_uuid=True))
    batch_no = Column(String(40), nullable=False)
    receipt_no = Column(String(40))
    received_date = Column(Date)
    expires_on = Column(Date)
    quantity_received = Column(Numeric(14, 3), nullable=False)
    supply_remaining = Column(Numeric(14, 3), nullable=False)
    unit = Column(String(10), nullable=False, default="each")
    base_price = Column(Numeric(12, 2))
    status = Column(String(12), nullable=False, default="available")
    synced_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (Index("ix_supply_batch_reports_branch_product", "branch_id", "product_id"),)


class ProductImage(Base):
    """Product images model."""

    __tablename__ = "product_images"

    image_id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    product_id = Column(UUID(as_uuid=True), ForeignKey("products.product_id", ondelete="CASCADE"), nullable=False)
    image_url = Column(String(500), nullable=False)
    alt_text = Column(String(255), nullable=True)
    is_primary = Column(Boolean, default=False)
    sort_order = Column(Integer, default=0)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    # Relationship
    product = relationship("Product", back_populates="images")

    def __repr__(self):
        return f"<ProductImage {self.image_id}>"


class ProductExtraCategory(Base):
    """
    A second shelf for a product.

    ``Product.category_id``/``subcategory_id`` stay the product's one home —
    the admin form, the product page and every report read those. A row here
    makes the product also list under another category or sub-category (and under that
    sub-category's parent), e.g. a 18g milk powder sachet filed under Dairy ›
    Milk Powder that also belongs on Beverages › Tea. Listing filters and
    category counts read both; nothing else needs to know.
    """

    __tablename__ = "product_extra_categories"

    product_id = Column(
        UUID(as_uuid=True),
        ForeignKey("products.product_id", ondelete="CASCADE"),
        primary_key=True,
    )
    subcategory_id = Column(
        UUID(as_uuid=True),
        ForeignKey("categories.category_id", ondelete="CASCADE"),
        primary_key=True,
    )
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        Index("idx_product_extra_categories_subcategory", "subcategory_id"),
    )

    def __repr__(self):
        return f"<ProductExtraCategory {self.product_id} -> {self.subcategory_id}>"


class ProductVariant(Base):
    """Product variants model (size, color, etc.)."""

    __tablename__ = "product_variants"

    variant_id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    product_id = Column(UUID(as_uuid=True), ForeignKey("products.product_id", ondelete="CASCADE"), nullable=False)
    name = Column(String(100), nullable=False)
    sku = Column(String(100), unique=True, nullable=True)
    # NULL (options only, migration 123) = the product's own price in the branch.
    price = Column(Numeric(10, 2), nullable=True)
    compare_at_price = Column(Numeric(10, 2), nullable=True)
    stock_quantity = Column(Integer, default=0)
    # An option's own photo (white-square cut-out); NULL = the product's photo.
    image_url = Column(String(500), nullable=True)
    is_active = Column(Boolean, default=True)
    sort_order = Column(Integer, default=0)
    # Set on the weight options of a sold-by-weight product (250 = 250 g).
    # Its price is the global price of that pack; a branch may override it in
    # BranchVariantPrice. A removed option is deactivated, never deleted --
    # past order lines still point at it.
    weight_grams = Column(Integer, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    # Relationship
    product = relationship("Product", back_populates="variants")
    variant_options = relationship("VariantOption", back_populates="variant", cascade="all, delete-orphan")

    def __repr__(self):
        return f"<ProductVariant {self.name}>"


class VariantType(Base):
    """Variant types (e.g., Size, Color)."""

    __tablename__ = "variant_types"

    variant_type_id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name = Column(String(50), nullable=False)
    display_name = Column(String(50), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    # Relationship
    options = relationship("VariantOption", back_populates="variant_type")

    def __repr__(self):
        return f"<VariantType {self.name}>"


class VariantOption(Base):
    """Variant options linking variants to types."""

    __tablename__ = "variant_options"

    option_id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    variant_id = Column(UUID(as_uuid=True), ForeignKey("product_variants.variant_id", ondelete="CASCADE"), nullable=False)
    variant_type_id = Column(UUID(as_uuid=True), ForeignKey("variant_types.variant_type_id"), nullable=False)
    value = Column(String(100), nullable=False)

    # Relationships
    variant = relationship("ProductVariant", back_populates="variant_options")
    variant_type = relationship("VariantType", back_populates="options")

    def __repr__(self):
        return f"<VariantOption {self.value}>"


class Review(Base):
    """Product reviews model."""

    __tablename__ = "reviews"

    review_id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    product_id = Column(UUID(as_uuid=True), ForeignKey("products.product_id", ondelete="CASCADE"), nullable=False)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.user_id", ondelete="CASCADE"), nullable=False)
    # The delivered order line item that justifies this review. Nullable —
    # SET NULL on delete rather than blocking it — so existing reviews
    # written before this column existed (no purchase link recorded) stay
    # valid rather than being retroactively invalidated.
    order_item_id = Column(UUID(as_uuid=True), ForeignKey("order_items.order_item_id", ondelete="SET NULL"), nullable=True)
    rating = Column(Integer, nullable=False)
    title = Column(String(255), nullable=True)
    comment = Column(Text, nullable=True)
    is_verified_purchase = Column(Boolean, default=False)
    is_approved = Column(Boolean, default=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    # Relationships
    product = relationship("Product", back_populates="reviews")
    user = relationship("User", back_populates="reviews")

    # Enforce one review per (product, user) at the database level.
    __table_args__ = (
        UniqueConstraint("product_id", "user_id", name="uq_product_user_review"),
    )

    def __repr__(self):
        return f"<Review {self.review_id}>"


class BranchVariantPrice(Base):
    """
    One branch's own price for one weight option (ProductVariant).

    The variant's price is the global one; this row overrides it in a single
    branch, the way BranchInventory.branch_price overrides Product.price.
    """

    __tablename__ = "branch_variant_prices"
    __table_args__ = (
        UniqueConstraint("branch_id", "variant_id", name="uq_branch_variant_price"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    branch_id = Column(
        UUID(as_uuid=True), ForeignKey("branches.branch_id", ondelete="CASCADE"), nullable=False
    )
    variant_id = Column(
        UUID(as_uuid=True),
        ForeignKey("product_variants.variant_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    price = Column(Numeric(10, 2), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
