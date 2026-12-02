"""
Admin Inventory Schemas

A ``branch_inventory`` row is the Branch-Override side of the Global-Catalog
pattern. Nullable override fields (``branch_price``, ``discount_percentage``)
follow one rule throughout: **NULL means "fall back to the global product"**,
so clearing an override and never setting one are the same state.
"""
from decimal import Decimal
from typing import Literal, Optional
from uuid import UUID

from pydantic import BaseModel, Field, model_validator

SourcingGroup = Literal["store", "external_daily", "external_slow"]
SourcingFilter = Literal["store", "external", "external_daily", "external_slow", "unclassified"]


class InventoryUpdateRequest(BaseModel):
    """
    Partial update for an existing branch_inventory row.

    Only the fields present in the request body are changed. A present key with
    a ``null`` value is a meaningful instruction here (clear the override), so
    routes must pass ``model_dump(exclude_unset=True)`` — ``exclude_none``
    would silently drop the "revert to the global price" case.
    """

    branch_price: Optional[Decimal] = Field(
        None,
        ge=0,
        description="Local price for this branch. Send null to clear the override "
                    "and fall back to the global product price.",
    )
    sourcing_group: Optional[SourcingGroup] = None
    stock_quantity: Optional[int] = Field(None, ge=0, description="Units on hand")
    reserved_quantity: Optional[int] = Field(None, ge=0, description="Units reserved by orders")
    low_stock_threshold: Optional[int] = Field(None, ge=0, description="Low-stock alert threshold")
    max_stock_level: Optional[int] = Field(
        None, gt=0, le=1_000_000,
        description="Most the branch holds; Sribees Supply orders up to it. Null = no automatic order.",
    )
    discount_percentage: Optional[float] = Field(
        None,
        ge=0,
        le=100,
        description="Local discount %. Null clears the override.",
    )
    cashback_percentage: Optional[float] = Field(
        None,
        ge=0,
        le=100,
        description="Cashback % for this product in this branch. Null uses the platform rate.",
    )
    is_on_sale: Optional[bool] = Field(None, description="Quick Sale flag for this branch")
    is_active: Optional[bool] = Field(
        None,
        description="False hides the product in this branch even if globally active",
    )
    ships_out_of_area: Optional[bool] = Field(
        None,
        description="False = not sold to addresses a partner courier delivers to (e.g. chilled goods)",
    )

    @model_validator(mode="after")
    def _at_least_one(self) -> "InventoryUpdateRequest":
        if not self.model_fields_set:
            raise ValueError("Provide at least one field to update.")
        if "ships_out_of_area" in self.model_fields_set and self.ships_out_of_area is None:
            raise ValueError("ships_out_of_area must be true or false.")
        return self


class ShipsOutOfAreaBulkRequest(BaseModel):
    """Set the out-of-area switch on many rows of one branch at once."""

    inventory_ids: list[UUID] = Field(..., min_length=1, max_length=2000)
    ships_out_of_area: bool


class BranchOverrideCreate(BaseModel):
    """
    Stock a global-catalog product in a branch, with optional local overrides.

    Creating this row is what makes the product visible to customers in the
    branch — the public listing joins on branch_inventory, so a product with no
    row here does not exist for that branch's shoppers.
    """

    product_id: UUID
    branch_id: Optional[UUID] = Field(
        None,
        description="Super Admin only. Scoped admins always write to their own "
                    "branch; this field is ignored for them.",
    )
    # Required, not a fallback-to-global override: the Super Admin no longer
    # sets a real price/quantity/cashback on the global product, so the Branch
    # Manager stocking it here is the ONLY place these values get set.
    branch_price: Decimal = Field(
        ...,
        gt=0,
        description="Price this branch sells the product at.",
    )
    sourcing_group: Optional[SourcingGroup] = None
    stock_quantity: int = Field(..., ge=0)
    low_stock_threshold: int = Field(10, ge=0)
    max_stock_level: Optional[int] = Field(None, gt=0, le=1_000_000)
    discount_percentage: Optional[float] = Field(None, ge=0, le=100)
    cashback_percentage: Optional[float] = Field(
        None,
        ge=0,
        le=100,
        description="Cashback % for this product in this branch. Null uses the platform rate.",
    )
    is_on_sale: bool = False
    # Defaults hidden: a newly-stocked product only goes live once the Branch
    # Manager explicitly activates it (same rule as a newly-created branch).
    is_active: bool = False
