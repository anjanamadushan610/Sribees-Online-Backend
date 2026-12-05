"""Island-wide delivery: partner-courier areas (owner, 2026-12-02).

SribeesExpress says per postal city whether its riders or a partner courier
(Koombiyo) carry the last mile. A partner area takes no cash on delivery, none
of the products the branch keeps back (chilled by default), and no branch
free-delivery offer. An area the courier has not reported on behaves exactly
as before.
"""
import re
import uuid
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services import (
    courier_coverage_service,
    courier_sync_service,
    free_delivery_service,
)
from app.services import delivery_area_service as area_service
from app.services.delivery_area_service import (
    OWN_AREA,
    DeliveryArea,
    PartnerAreaRefusal,
)
from app.services.pricing_service import DELIVERY_QUOTED, DeliveryQuote

ROOT = Path(__file__).resolve().parents[1]
PARTNER = DeliveryArea(mode="partner", partner_name="Koombiyo", eta_min_days=2, eta_max_days=4)


# --------------------------------------------------------------- the area itself


def test_an_area_says_what_the_app_must_show():
    assert OWN_AREA.to_dict() == {
        "mode": "own", "partnerName": None, "etaMinDays": None, "etaMaxDays": None, "codAvailable": True,
    }
    assert PARTNER.to_dict() == {
        # Never a courier's name to a customer (owner 2026-12-05).
        "mode": "partner", "partnerName": "SRIBEES", "etaMinDays": 2, "etaMaxDays": 4, "codAvailable": False,
    }


@pytest.mark.parametrize(
    "row, expected",
    [
        # An Express build from before partner zones: nothing reported = 'own'.
        ({"id": 1, "name": "A", "district": "D"}, (None, None, None, None)),
        (
            {"delivery_mode": "partner", "partner_name": " Koombiyo ", "eta_min_days": 2, "eta_max_days": 4},
            ("partner", "Koombiyo", 2, 4),
        ),
        ({"delivery_mode": "own", "partner_name": "ignored", "eta_min_days": None}, ("own", None, None, None)),
        ({"delivery_mode": "teleport", "eta_min_days": -1, "eta_max_days": "4"}, (None, None, None, None)),
    ],
)
def test_the_sync_stores_only_what_express_really_said(row, expected):
    fields = courier_coverage_service._delivery_fields(row)
    assert (
        fields["delivery_mode"], fields["partner_name"], fields["eta_min_days"], fields["eta_max_days"]
    ) == expected


@pytest.mark.asyncio
async def test_a_partner_area_refuses_cash_on_delivery():
    with pytest.raises(PartnerAreaRefusal) as refused:
        await area_service.check_order(
            AsyncMock(), PARTNER, branch_id=uuid.uuid4(), payment_method="COD", product_ids=["x"]
        )
    assert refused.value.code == "cod_not_available"


@pytest.mark.asyncio
async def test_a_partner_area_refuses_lines_the_branch_keeps_back(monkeypatch):
    blocked = str(uuid.uuid4())
    monkeypatch.setattr(area_service, "not_shippable", AsyncMock(return_value=[blocked]))
    with pytest.raises(PartnerAreaRefusal) as refused:
        await area_service.check_order(
            AsyncMock(), PARTNER, branch_id=uuid.uuid4(), payment_method="MARX_BANK", product_ids=[blocked]
        )
    assert refused.value.code == "items_not_shippable"
    assert refused.value.product_ids == [blocked]


@pytest.mark.asyncio
async def test_an_own_area_is_untouched(monkeypatch):
    lookup = AsyncMock(return_value=["anything"])
    monkeypatch.setattr(area_service, "not_shippable", lookup)
    await area_service.check_order(
        AsyncMock(), OWN_AREA, branch_id=uuid.uuid4(), payment_method="COD", product_ids=["x"]
    )
    lookup.assert_not_called()


@pytest.mark.asyncio
async def test_a_prepaid_partner_order_with_shippable_lines_passes(monkeypatch):
    monkeypatch.setattr(area_service, "not_shippable", AsyncMock(return_value=[]))
    await area_service.check_order(
        AsyncMock(), PARTNER, branch_id=uuid.uuid4(), payment_method="MARX_BANK", product_ids=["x"]
    )


@pytest.mark.parametrize("code", ["cod_not_available", "items_not_shippable", "item_not_shippable"])
def test_every_refusal_reads_in_three_languages(code):
    texts = {lang: area_service.refusal_text(code, lang) for lang in ("en", "si", "ta")}
    assert len(set(texts.values())) == 3
    assert area_service.refusal_text(code, "fr") == texts["en"]


# ------------------------------------------------------------ free delivery scope


def _offer_db(min_order="30000"):
    from datetime import datetime, timezone

    db = AsyncMock()
    db.get.return_value = SimpleNamespace(
        enabled=True, months=2, min_order=Decimal(min_order), enabled_at=datetime.now(timezone.utc)
    )
    db.scalar.return_value = None
    return db


@pytest.mark.asyncio
async def test_the_branch_offer_covers_only_our_own_riders_areas():
    big = Decimal("30000")
    assert await free_delivery_service.covering_source(_offer_db(), uuid.uuid4(), uuid.uuid4(), big) == "branch"
    assert (
        await free_delivery_service.covering_source(
            _offer_db(), uuid.uuid4(), uuid.uuid4(), big, partner_area=True
        )
        is None
    )
    quote = DeliveryQuote(status=DELIVERY_QUOTED, fee=Decimal("825.00"), quote_id="q")
    assert (
        await free_delivery_service.apply_to_quote(
            _offer_db(), uuid.uuid4(), uuid.uuid4(), big, quote, partner_area=True
        )
        is None
    )


@pytest.mark.asyncio
async def test_a_chosen_customers_grant_still_covers_a_partner_area():
    db = _offer_db()
    db.scalar.return_value = SimpleNamespace(grant_id=uuid.uuid4())
    assert (
        await free_delivery_service.covering_source(db, uuid.uuid4(), uuid.uuid4(), Decimal("1"), partner_area=True)
        == "customer"
    )


# ------------------------------------------------------ partner tracking webhook


class _FakeOrder(SimpleNamespace):
    """An order whose every unset field reads as None, as a fresh row's would."""

    def __getattr__(self, name):
        return None


@pytest.mark.asyncio
async def test_the_webhook_records_the_partner_tracking():
    order = _FakeOrder()
    payload = {
        "status": "in_transit",
        "partner": {
            "courier": "Koombiyo",
            "tracking_no": " KB123 ",
            "tracking_url": "https://track.example/KB123",
        },
    }
    changed = await courier_sync_service.apply_shipment_payload(AsyncMock(), order, payload, commit=False)
    assert changed
    assert (order.partner_courier, order.partner_tracking_no) == ("Koombiyo", "KB123")
    assert order.partner_tracking_url == "https://track.example/KB123"


@pytest.mark.asyncio
async def test_a_non_https_tracking_link_is_never_shown():
    order = _FakeOrder()
    payload = {"partner": {"courier": "Koombiyo", "tracking_no": "KB1", "tracking_url": "javascript:alert(1)"}}
    await courier_sync_service.apply_shipment_payload(AsyncMock(), order, payload, commit=False)
    assert order.partner_tracking_no == "KB1"
    assert order.partner_tracking_url is None


# ---------------------------------------------------------------- the database


@pytest.mark.asyncio
async def test_area_lookup_reads_the_directory(db_schema):
    from sqlalchemy import delete
    from sqlalchemy.ext.asyncio import (
        AsyncSession,
        async_sessionmaker,
        create_async_engine,
    )
    from sqlalchemy.pool import NullPool

    from app.config.settings import settings
    from app.models.branch import PostalCityDirectory

    engine = create_async_engine(settings.async_database_url, poolclass=NullPool)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    tag = uuid.uuid4().hex[:6]
    far, near, silent = f"ZZ Jaffna {tag}", f"ZZ Matugama {tag}", f"ZZ Old {tag}"
    async with Session() as db:
        db.add_all([
            PostalCityDirectory(postal_city=far, district="Jaffna", province="Northern",
                                delivery_mode="partner", partner_name="Koombiyo", eta_min_days=2, eta_max_days=4),
            PostalCityDirectory(postal_city=near, district="Kalutara", province="Western", delivery_mode="own"),
            PostalCityDirectory(postal_city=silent, district="Kandy", province="Central"),
        ])
        await db.commit()
    try:
        async with Session() as db:
            assert await area_service.area_for(db, far.upper(), "jaffna") == PARTNER
            assert await area_service.area_for(db, far, None) == PARTNER
            assert await area_service.area_for(db, near, "Kalutara") == OWN_AREA
            assert await area_service.area_for(db, silent, "Kandy") == OWN_AREA
            assert await area_service.area_for(db, far, "Kandy") == OWN_AREA  # wrong district: no match
            assert await area_service.area_for(db, None) == OWN_AREA
    finally:
        async with Session() as db:
            await db.execute(delete(PostalCityDirectory).where(PostalCityDirectory.postal_city.in_([far, near, silent])))
            await db.commit()
        await engine.dispose()


# ------------------------------------------------------ migration + go-live script


def test_migration_134_is_safe_to_replay():
    sql = (ROOT / "migrations" / "134_island_delivery.sql").read_text(encoding="utf-8")
    statements = [s.strip() for s in re.sub(r"--[^\n]*", "", sql).split(";") if s.strip()]
    assert statements and all(s.startswith("ALTER TABLE") for s in statements)
    assert sql.count("ADD COLUMN IF NOT EXISTS") == 9
    assert "UPDATE" not in sql.upper().replace("UPDATED", "")


def test_the_go_live_script_names_no_branch_and_opens_only_priced_areas():
    sql = (ROOT / "scripts" / "island_rollout.sql").read_text(encoding="utf-8")
    assert "b2ab53fb" not in sql and "Matugama" not in sql
    assert ":'branch_code'" in sql
    launch = re.search(r"UPDATE post_office_directory SET is_launched = true\s+WHERE ([^;]+);", sql).group(1)
    assert "courier_postal_city_id IS NOT NULL" in launch
    mapping = re.search(r"INSERT INTO post_office_branch_mapping.*?;", sql, re.S).group(0)
    assert "courier_postal_city_id IS NOT NULL" in mapping and "NOT EXISTS" in mapping
    assert "months = :'offer_months'::int" in sql  # absolute
    # Run once: a second run would undo admins' later choices.
    assert "ops.island_rollout_2026_12" in sql and r"\quit" in sql
