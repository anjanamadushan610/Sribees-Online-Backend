"""
The batches and base price of the Super Admin branch product report (owner, 2026-12-05).

Two sources, never counted twice:

* ``supply_batch_reports``: every stock batch Sribees Supply recorded for the branch, with its
  expiry date, what Supply still records on hand and Supply's base price (what one unit cost
  us). Supply sends them by its own batch id (migration 138).
* ``inventory_batches``: Online's own batches (FIFO selling, migration 127).

A Supply batch and an Online batch are the same batch when Online made its batch from that
Supply receipt line (``supply_stock_receipts.batch_id``), or when the Online batch carries the
Supply batch number as its lot code. Matching is by these ids and the branch's own product
row only, never by product name. A linked batch is shown once: Supply's expiry and base price,
Online's remaining units (Online is where it is sold).

The product row's base price is the one of the batch Online sells next, when that batch is
known for certain (see ``selling_base_price``); otherwise None ("Not recorded").
"""
from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
from typing import Optional
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.product import (
    BranchInventory,
    InventoryBatch,
    SupplyBatchReport,
    SupplyStockReceipt,
)


def _num(v) -> Optional[float]:
    return float(v) if v is not None else None


def _qty(v) -> float | int:
    d = Decimal(str(v or 0))
    return int(d) if d == d.to_integral_value() else float(d)


def merge(inv: BranchInventory, online: list[InventoryBatch], supply: list[SupplyBatchReport],
          made_from: dict[UUID, UUID]) -> tuple[list[dict], Optional[Decimal]]:
    """One product row's batch list and its base price. `made_from` maps an Online batch id
    to the Supply receipt line it was made from."""
    by_line = {s.receipt_line_id: s for s in supply if s.receipt_line_id is not None}
    by_no = {s.batch_no: s for s in supply}
    link: dict[UUID, InventoryBatch] = {}  # supply batch id -> Online batch
    for b in online:
        s = by_line.get(made_from.get(b.batch_id)) or (by_no.get(b.lot_code) if b.lot_code else None)
        if s is not None and s.supply_batch_id not in link:
            link[s.supply_batch_id] = b
    linked_online = {b.batch_id for b in link.values()}

    rows: list[dict] = []
    for s in sorted(supply, key=lambda s: (s.received_date is None, s.received_date, s.batch_no)):
        b = link.get(s.supply_batch_id)
        rows.append({
            "batch_id": str(b.batch_id if b is not None else s.supply_batch_id),
            "supply_batch_id": str(s.supply_batch_id),
            "label": s.batch_no,
            "expires_on": (s.expires_on or (b.expires_on if b is not None else None)),
            # Online is where the units are sold; an unlinked Supply batch only has Supply's count
            "remaining": b.remaining if b is not None else _qty(s.supply_remaining),
            "quantity_received": b.quantity_received if b is not None else _qty(s.quantity_received),
            "received_date": s.received_date.isoformat() if s.received_date else None,
            "unit": s.unit,
            "status": s.status,
            "base_price": _num(s.base_price),
            "source": "supply_online" if b is not None else "supply",
        })
    for b in online:
        if b.batch_id in linked_online:
            continue
        rows.append({
            "batch_id": str(b.batch_id), "supply_batch_id": None,
            "label": b.lot_code or f"Batch {b.sequence}", "expires_on": b.expires_on,
            "remaining": b.remaining, "quantity_received": b.quantity_received,
            "received_date": b.received_at.date().isoformat() if b.received_at else None,
            "unit": "each", "status": "available",
            "base_price": None,  # not a Supply purchase: no recorded base price
            "source": "online",
        })
    for r in rows:
        if r["expires_on"] is not None and not isinstance(r["expires_on"], str):
            r["expires_on"] = r["expires_on"].isoformat()
    return rows, selling_base_price(inv, online, supply, link)


def selling_base_price(inv: BranchInventory, online: list[InventoryBatch],
                       supply: list[SupplyBatchReport],
                       link: dict[UUID, InventoryBatch]) -> Optional[Decimal]:
    """The base price of what Online sells next, only when that is certain.

    Online sells stock without a batch first, then its batches in receipt order
    (inventory_batches.allocate). So:
    * nothing without a batch -> the first Online batch with units left; known only when it
      was made from a Supply batch.
    * stock without a batch -> it came from Supply batches Online holds no batch for. Known
      only when every such batch still holding stock has the same base price, and they hold
      at least as much as that stock (more stock means some came from elsewhere).
    """
    stock = int(inv.stock_quantity or 0)
    in_batches = sum(int(b.remaining or 0) for b in online)
    loose = max(0, stock - in_batches)
    by_online = {b.batch_id: s for s, b in ((s, link.get(s.supply_batch_id)) for s in supply) if b}
    if loose == 0:
        first = next((b for b in online if (b.remaining or 0) > 0), None)
        s = by_online.get(first.batch_id) if first is not None else None
        return s.base_price if s is not None else None
    linked = {s.supply_batch_id for s in by_online.values()}
    open_ = [s for s in supply if s.supply_batch_id not in linked and s.status == "available"
             and (s.supply_remaining or 0) > 0]
    prices = {s.base_price for s in open_}
    if not open_ or None in prices or len(prices) != 1:
        return None
    if sum(Decimal(str(s.supply_remaining)) for s in open_) < loose:
        return None
    return prices.pop()


async def for_branch(db: AsyncSession, branch_id: UUID, inventories: dict[UUID, BranchInventory],
                     stock_modes: dict[UUID, str]) -> dict[UUID, tuple[list[dict], Optional[Decimal]]]:
    """{inventory_id: (batches, base price)} for the given product rows of one branch."""
    if not inventories:
        return {}
    inv_ids = [inv.inventory_id for inv in inventories.values()]
    online: dict[UUID, list[InventoryBatch]] = defaultdict(list)
    for b in await db.scalars(select(InventoryBatch).where(InventoryBatch.inventory_id.in_(inv_ids))
                              .order_by(InventoryBatch.inventory_id, InventoryBatch.sequence)):
        online[b.inventory_id].append(b)
    supply: dict[UUID, list[SupplyBatchReport]] = defaultdict(list)
    for s in await db.scalars(select(SupplyBatchReport).where(
            SupplyBatchReport.branch_id == branch_id,
            SupplyBatchReport.product_id.in_(list(inventories)))):
        supply[s.product_id].append(s)
    batch_ids = [b.batch_id for bs in online.values() for b in bs]
    made_from = {}
    if batch_ids:
        made_from = {bid: line for line, bid in (await db.execute(
            select(SupplyStockReceipt.line_id, SupplyStockReceipt.batch_id)
            .where(SupplyStockReceipt.batch_id.in_(batch_ids)))).all()}
    out = {}
    for product_id, inv in inventories.items():
        rows, price = merge(inv, online[inv.inventory_id], supply[product_id], made_from)
        if stock_modes.get(product_id, "unit") != "unit" and rows:
            # stock kept by weight or per pack size is not sold batch by batch: the next
            # batch cannot be told, so the base price is known only when every batch agrees
            prices = {r["base_price"] for r in rows if r["status"] == "available"}
            price = Decimal(str(prices.pop())) if len(prices) == 1 and None not in prices else None
        out[inv.inventory_id] = (rows, price)
    return out
