"""
The Quick Sale feed a page at a time (owner, 2026-12-04: it must keep working
once a branch has more than 100 offers).

The app asks for 20 offers, then the next 20 as the customer scrolls. Every
page must agree with the others: no offer twice, none skipped, one sort order
across pages, and headline numbers that cover every offer, not just the page.
"""
from __future__ import annotations

from sqlalchemy import update

from tests.integration.test_storefront import _choose_location, _device
from tests.integration.test_storefront_discovery import _category, _file

FEED = "/api/v1/products/home-feed"


async def _deals(db, world, make_product, count: int) -> list:
    """`count` offers: discounts 10%..(10+count-1)%, prices 100..(100+count-1)."""
    from app.models.product import BranchInventory

    ids = []
    for i in range(count):
        pid = await make_product(price=f"{100 + i}.00")
        await db.execute(
            update(BranchInventory)
            .where(BranchInventory.product_id == pid)
            .values(is_on_sale=True, discount_percentage=10 + i)
        )
        ids.append(pid)
    await db.commit()
    return ids


async def _all_pages(api, headers, **params) -> list:
    """Follow nextOffset to the end, as the app does while scrolling."""
    seen, offset = [], 0
    for _ in range(20):
        r = await api.get(FEED, params={**params, "offset": offset, "limit": 20}, headers=headers)
        assert r.status_code == 200, r.text
        data = r.json()["data"]
        assert len(data["products"]) <= 20
        seen += data["products"]
        if not data["hasMore"]:
            assert data["nextOffset"] is None
            return seen
        assert data["nextOffset"] == offset + len(data["products"])
        offset = data["nextOffset"]
    raise AssertionError("the feed never ended")


async def test_more_than_a_page_of_offers_arrives_in_pages(api, db, world, make_product):
    ids = await _deals(db, world, make_product, 45)
    headers = _device()
    await _choose_location(api, world, headers)

    r = await api.get(FEED, params={"limit": 20}, headers=headers)
    data = r.json()["data"]
    assert len(data["products"]) == 20 and data["hasMore"] and data["nextOffset"] == 20
    # The headline numbers cover all 45 offers, not the 20 sent.
    summary = data["summary"]
    assert summary["count"] == 45 and summary["matching"] == 45
    assert summary["maxPercent"] == 54  # the 54% offer
    assert summary["maxSave"] == 77.76  # 144.00 at 54% off saves the most

    for sort in ("discover", "discount", "price"):
        products = await _all_pages(api, headers, sort=sort)
        got = [p["product_id"] for p in products]
        assert sorted(got) == sorted(str(i) for i in ids), sort  # each exactly once
        pays = [p["discount_price"] or p["price"] for p in products]
        if sort == "price":
            assert pays == sorted(pays)
        else:
            percents = [p["discount_percentage"] for p in products]
            assert percents == sorted(percents, reverse=True), sort


async def test_a_category_narrows_the_pages_and_keeps_its_count(api, db, world, make_product):
    ids = await _deals(db, world, make_product, 30)
    drinks = await _category(db, world)
    for pid in ids[:24]:
        await _file(db, pid, drinks)
    headers = _device()
    await _choose_location(api, world, headers)

    r = await api.get(FEED, params={"limit": 20, "category_id": str(drinks)}, headers=headers)
    data = r.json()["data"]
    assert data["summary"]["count"] == 30 and data["summary"]["matching"] == 24
    assert [c["count"] for c in data["summary"]["categories"] if c["id"] == str(drinks)] == [24]
    products = await _all_pages(api, headers, category_id=str(drinks), sort="discount")
    assert sorted(p["product_id"] for p in products) == sorted(str(i) for i in ids[:24])


async def test_an_old_app_still_gets_its_hundred(api, db, world, make_product):
    """Apps before 1.2.21 ask for limit=100 and nothing else."""
    await _deals(db, world, make_product, 12)
    headers = _device()
    await _choose_location(api, world, headers)
    r = await api.get(FEED, params={"limit": 100}, headers=headers)
    data = r.json()["data"]
    assert len(data["products"]) == 12 and data["total"] == 12 and not data["hasMore"]
    percents = [p["discount_percentage"] for p in data["products"]]
    assert percents == sorted(percents, reverse=True)
