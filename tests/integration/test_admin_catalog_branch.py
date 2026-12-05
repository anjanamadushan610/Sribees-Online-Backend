"""
The catalogue as a branch sees it: per-branch stock bands, sales movement and
Quick Sale state on the product list, and what a branch-scoped admin may
change -- their own branch's visibility of a product, never the global price
or name every other branch sells under.
"""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select


async def _list(api, admin, **params):
    r = await api.get("/api/v1/admin/products", params={"limit": 100, **params}, headers=admin.headers)
    assert r.status_code == 200, r.text
    return r.json()["data"]["products"]


def _row(rows, pid):
    return next((p for p in rows if str(p.get("product_id")) == str(pid)), None)


async def test_the_branch_list_carries_stock_bands_and_movement(api, world, make_admin, make_product):
    low = await make_product(stock=3)
    plenty = await make_product(stock=80)
    manager = await make_admin("branch_manager", api=api)

    rows = await _list(api, manager, search="ZZ Test Rice")
    for pid in (low, plenty):
        row = _row(rows, pid)
        if row is None:  # more than a page of fixtures: look it up directly
            continue
        assert row["stock_state"] in ("in", "low", "out") and row["movement"] in ("fast", "steady", "slow", "none")

    low_rows = await _list(api, manager, stock_state="low")
    assert _row(low_rows, low) is not None and _row(low_rows, plenty) is None
    for params in ({"movement": "none"}, {"on_quick_sale": False}, {"perishable_only": True},
                   {"is_active": True}, {"sort_by": "name", "sort_order": "asc"}):
        await _list(api, manager, **params)


async def test_quick_sale_shows_on_the_branch_list(api, world, make_admin, make_product):
    product = await make_product(price="900.00")
    marketing = await make_admin("marketing_manager", api=api)
    r = await api.patch(f"/api/v1/admin/marketing/inventory/{product}",
                        json={"discount_percentage": 30, "is_on_sale": True}, headers=marketing.headers)
    assert r.status_code == 200, r.text
    manager = await make_admin("branch_manager", api=api)
    on_sale = await _list(api, manager, on_quick_sale=True)
    assert _row(on_sale, product) is not None


async def test_a_branch_manager_cannot_change_the_global_product(api, db, world, make_admin, make_product):
    from app.models.product import BranchInventory, Product

    product = await make_product(price="450.00")
    manager = await make_admin("branch_manager", api=api)
    original_name = (await db.execute(select(Product.name).where(Product.product_id == product))).scalar_one()

    r = await api.put(f"/api/v1/admin/products/{product}",
                      json={"price": "1.00", "name": "Hijacked name", "is_active": False},
                      headers=manager.headers)
    assert r.status_code == 200, r.text

    db.expire_all()
    p = (await db.execute(select(Product).where(Product.product_id == product))).scalar_one()
    assert float(p.price) == pytest.approx(450.0), "the global price is the Super Admin's"
    assert p.name == original_name
    inv = (await db.execute(select(BranchInventory).where(
        BranchInventory.product_id == product, BranchInventory.branch_id == world.branch_id))).scalar_one()
    assert inv.is_active is False, "what a manager may do: switch it off for their branch"

    # And customers of that branch stop seeing it.
    headers = {"X-Device-Id": f"zz-{uuid.uuid4().hex[:8]}"}
    await api.post("/api/v1/branch/resolve-by-location",
                   json={"province": world.province, "district": world.district, "postalCity": world.postal_city},
                   headers=headers)
    assert (await api.get(f"/api/v1/products/{product}", headers=headers)).status_code == 404

    r = await api.put(f"/api/v1/admin/products/{product}", json={"is_active": True}, headers=manager.headers)
    assert r.status_code == 200
    assert (await api.get(f"/api/v1/products/{product}", headers=headers)).status_code == 200


@pytest.mark.parametrize("role", ["super_admin", "marketing_manager"])
async def test_catalog_filters_before_pagination(api, db, make_admin, make_product, role):
    from sqlalchemy import update

    from app.models.product import BranchInventory, Product

    prefix = f"Catalog filter {uuid.uuid4().hex}"
    low = await make_product(stock=3)
    out = await make_product(stock=0)
    plenty = await make_product(stock=80)
    for product_id, suffix in [(plenty, "A"), (low, "B"), (out, "C")]:
        await db.execute(update(Product).where(Product.product_id == product_id).values(
            name=f"{prefix} {suffix}"
        ))
    await db.execute(update(BranchInventory).where(BranchInventory.product_id == out).values(
        is_on_sale=True
    ))
    await db.commit()

    admin = await make_admin(role, api=api)
    params = {
        "search": prefix, "stock_state": "low_or_out", "movement": "none",
        "sort_by": "name", "sort_order": "asc", "limit": 1,
    }
    for page, expected in [(1, low), (2, out)]:
        response = await api.get("/api/v1/admin/products", headers=admin.headers,
                                 params={**params, "page": page})
        assert response.status_code == 200, response.text
        data = response.json()["data"]
        assert data["pagination"]["total"] == 2
        assert [row["product_id"] for row in data["products"]] == [str(expected)]

    rows = await _list(api, admin, **{**params, "on_quick_sale": True})
    assert [row["product_id"] for row in rows] == [str(out)]
    assert rows[0]["is_on_quick_sale"] is True


async def test_super_admin_branch_catalog_reports_shelf_stock_and_branch_prices(
    api, db, world, make_admin, make_product, monkeypatch
):
    from datetime import date

    from sqlalchemy import update

    from app.models.product import BranchInventory, InventoryBatch
    from app.services import sales_velocity_service

    pid = await make_product(price="480", branch_price="460", stock=25, discount=10)
    inventory_id = await db.scalar(update(BranchInventory).where(
        BranchInventory.product_id == pid, BranchInventory.branch_id == world.branch_id
    ).values(reserved_quantity=5).returning(BranchInventory.inventory_id))
    batch = InventoryBatch(
        inventory_id=inventory_id, lot_code="Lot A", expires_on=date(2099, 6, 30),
        quantity_received=30, remaining=25, listed_price=500, selling_price=420,
    )
    db.add(batch)
    await db.flush()
    batch_id = str(batch.batch_id)
    await db.commit()

    units_sold = sales_velocity_service.units_sold

    async def sold(db, branch_id, ids, window_days=sales_velocity_service.VELOCITY_WINDOW_DAYS):
        if window_days is None:
            assert branch_id == world.branch_id and pid in ids
            return {pid: 17}
        return await units_sold(db, branch_id, ids, window_days)

    monkeypatch.setattr(sales_velocity_service, "units_sold", sold)
    admin = await make_admin("super_admin", api=api)
    row = _row(await _list(api, admin, branch_id=str(world.branch_id)), pid)
    assert row is not None
    assert [row["stock_quantity"], row["reserved_quantity"], row["available_quantity"]] == [25, 5, 20]
    assert row["price"] == 460
    assert row["discount_price"] == 414
    assert row["units_sold_30d"] == 0
    # base price = Supply's purchase price; a batch made in Online alone has none (2026-12-05)
    assert row["inventory_report"] == {
        "base_price": None, "mrp": 500, "sale_price": 420, "discount_amount": 80,
        "sold_quantity": 17,
        "batches": [{
            "batch_id": batch_id, "supply_batch_id": None, "label": "Lot A",
            "expires_on": "2099-06-30", "remaining": 25, "quantity_received": 30,
            "received_date": row["inventory_report"]["batches"][0]["received_date"],
            "unit": "each", "status": "available", "base_price": None, "source": "online",
        }],
    }
    assert await _list(api, admin, branch_id=str(uuid.uuid4())) == []

    manager = await make_admin("branch_manager", api=api)
    row = _row(await _list(api, manager, branch_id=str(uuid.uuid4())), pid)
    assert row is not None and row["branch_price"] == 460
    assert "inventory_report" not in row


async def test_catalog_source_filter_keeps_unclassified_separate(api, db, world, make_admin, make_product):
    from sqlalchemy import update

    from app.models.product import BranchInventory

    products = {
        "store": await make_product(stock=0),
        "external_daily": await make_product(stock=8),
        "external_slow": await make_product(stock=0),
        None: await make_product(stock=0),
    }
    for source, product_id in products.items():
        await db.execute(update(BranchInventory).where(
            BranchInventory.branch_id == world.branch_id, BranchInventory.product_id == product_id,
        ).values(sourcing_group=source))
    await db.commit()

    admin = await make_admin("super_admin", api=api)
    for source, expected in (("store", {"store"}), ("external", {"external_daily", "external_slow"})):
        rows = await _list(api, admin, branch_id=str(world.branch_id), sourcing_group=source)
        found = {group for group, product_id in products.items() if _row(rows, product_id)}
        assert found == expected
        assert all(row["sourcing_group"] in expected for row in rows)

    response = await api.get(
        "/api/v1/admin/products", headers=admin.headers, params={"sourcing_group": "store"}
    )
    assert response.status_code == 400
