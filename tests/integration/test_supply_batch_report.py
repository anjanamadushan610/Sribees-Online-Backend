"""
The Super Admin branch report shows Sribees Supply's batches (expiry, base price), each batch
once, and the base price of the batch sold next (owner, 2026-12-05).
"""
from __future__ import annotations

import hashlib
import secrets
import uuid
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.models.product import BranchInventory, InventoryBatch, SupplyStockReceipt
from tests.integration.test_admin_catalog_branch import _list, _row

TOKEN = secrets.token_urlsafe(32)
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture(autouse=True)
def _on(monkeypatch):
    from app.config.settings import settings

    monkeypatch.setattr(settings, "supply_service_token_sha256", hashlib.sha256(TOKEN.encode()).hexdigest())
    monkeypatch.setattr(settings, "supply_allowed_ips", "")


def batch(product, no, *, expires=None, received="2026-11-29", qty=10, left=10, price=None, **extra):
    return {"supply_batch_id": str(uuid.uuid4()), "product_id": str(product), "batch_no": no,
            "receipt_no": no.rsplit("-", 1)[0], "received_date": received,
            "expires_on": expires, "quantity_received": str(qty), "supply_remaining": str(left),
            "base_price": price, **extra}


async def send(api, branch, *batches):
    r = await api.put("/internal/supply/batch-report", headers=AUTH,
                      json={"branch_id": str(branch), "batches": list(batches)})
    assert r.status_code == 200, r.text
    return r.json()


async def report(api, make_admin, branch, pid):
    admin = await make_admin("super_admin", api=api)
    row = _row(await _list(api, admin, branch_id=str(branch)), pid)
    assert row is not None
    return row["inventory_report"]


async def test_the_route_is_locked_and_unknown_products_are_named(api, world, make_product):
    pid = await make_product(stock=3)
    body = {"branch_id": str(world.branch_id), "batches": [batch(pid, "RCV-1-1")]}
    assert (await api.put("/internal/supply/batch-report", json=body)).status_code == 401
    out = await send(api, world.branch_id, batch(pid, "RCV-1-1"), batch(uuid.uuid4(), "RCV-1-2"),
                     batch(pid, "RCV-1-3", variant_id=str(uuid.uuid4())))
    assert (out["stored"], out["unmatched"]) == (1, ["RCV-1-2", "RCV-1-3"])
    r = await api.put("/internal/supply/batch-report", headers=AUTH,
                      json={"branch_id": str(uuid.uuid4()), "batches": []})
    assert r.status_code == 404


async def test_two_supply_batches_with_their_own_expiry_and_price(api, world, make_admin, make_product):
    """Old Supply batches Online never made a batch for: both shown, with expiry and the
    Supply base price; the product row has one price only when both agree."""
    pid = await make_product(price="250.00", stock=30)
    older = batch(pid, "RCV-20-4", expires="2027-03-01", received="2026-11-20", qty=20, left=20,
                  price="184.14")
    newer = batch(pid, "RCV-21-7", expires="2027-09-15", received="2026-11-29", qty=12, left=12,
                  price="189.14")
    await send(api, world.branch_id, older, newer)
    rep = await report(api, make_admin, world.branch_id, pid)
    assert [(b["label"], b["expires_on"], b["remaining"], b["base_price"], b["source"])
            for b in rep["batches"]] == [
        ("RCV-20-4", "2027-03-01", 20, 184.14, "supply"),
        ("RCV-21-7", "2027-09-15", 12, 189.14, "supply")]
    assert rep["base_price"] is None  # two prices, no batch on Online: not certain
    assert (rep["mrp"], rep["sale_price"]) == (250, 250)  # unchanged meaning

    # sending again overwrites (no double), and the same price makes it certain
    await send(api, world.branch_id, {**older, "base_price": "189.14"})
    rep = await report(api, make_admin, world.branch_id, pid)
    assert len(rep["batches"]) == 2 and rep["base_price"] == 189.14


async def test_a_batch_in_both_places_is_shown_once(api, db, world, make_admin, make_product):
    """Linked by the receipt line Online made its batch from, or by the Supply batch number
    as lot code; Online's remaining units, Supply's expiry and price."""
    pid = await make_product(price="300.00", stock=0)
    inventory_id = await db.scalar(select(BranchInventory.inventory_id).where(
        BranchInventory.product_id == pid, BranchInventory.branch_id == world.branch_id))
    line = uuid.uuid4()
    by_line = InventoryBatch(inventory_id=inventory_id, lot_code="RCV-30", quantity_received=10,
                             remaining=4, listed_price=Decimal("300"), selling_price=Decimal("280"))
    by_no = InventoryBatch(inventory_id=inventory_id, lot_code="RCV-31-2", quantity_received=5,
                           remaining=5, listed_price=Decimal("300"), selling_price=Decimal("280"),
                           expires_on=date(2027, 1, 1))
    own = InventoryBatch(inventory_id=inventory_id, lot_code="Shelf", quantity_received=2,
                         remaining=2, listed_price=Decimal("300"), selling_price=Decimal("300"))
    db.add_all([by_line, by_no, own])
    await db.flush()
    db.add(SupplyStockReceipt(line_id=line, receipt_no="RCV-30", branch_id=world.branch_id,
                              product_id=pid, units=10, batch_id=by_line.batch_id))
    row = await db.get(BranchInventory, inventory_id)
    row.stock_quantity = 11
    await db.commit()
    await send(api, world.branch_id,
               batch(pid, "RCV-30-1", receipt_line_id=str(line), expires="2027-06-30", qty=10,
                     left=10, price="210.00"),
               batch(pid, "RCV-31-2", expires=None, qty=5, left=5, price="215.50"))
    rep = await report(api, make_admin, world.branch_id, pid)
    got = [(b["label"], b["expires_on"], b["remaining"], b["base_price"], b["source"])
           for b in rep["batches"]]
    assert got == [("RCV-30-1", "2027-06-30", 4, 210.0, "supply_online"),
                   ("RCV-31-2", "2027-01-01", 5, 215.5, "supply_online"),
                   ("Shelf", None, 2, None, "online")]
    assert rep["batches"][0]["batch_id"] == str(by_line.batch_id)
    # nothing outside a batch: Online sells its first batch next, made from RCV-30-1
    assert rep["base_price"] == 210.0


async def test_stock_without_a_batch_needs_enough_supply_stock(api, db, world, make_admin, make_product):
    pid = await make_product(price="120.00", stock=40)
    await send(api, world.branch_id, batch(pid, "RCV-40-1", qty=30, left=30, price="95.00"))
    rep = await report(api, make_admin, world.branch_id, pid)
    assert rep["base_price"] is None  # 40 in the shop, Supply holds 30: 10 came from elsewhere
    row = await db.scalar(select(BranchInventory).where(
        BranchInventory.product_id == pid, BranchInventory.branch_id == world.branch_id))
    row.stock_quantity = 25
    await db.commit()
    rep = await report(api, make_admin, world.branch_id, pid)
    assert rep["base_price"] == 95.0
    assert rep["batches"][0]["expires_on"] is None  # the admin shows "Not recorded"
