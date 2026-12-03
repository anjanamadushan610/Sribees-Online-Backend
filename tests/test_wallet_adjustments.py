"""Admin wallet adjustments (owner, 2026-12-03): docs/plans/admin-wallet-adjustments.md."""

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from app.config.settings import settings
from app.models.app_settings import AppSetting
from app.models.finance_outbox import FinanceOutbox
from app.models.wallet import Wallet, WalletAdjustment, WalletTransaction
from app.services import notification_i18n as i18n
from app.services import wallet_adjustment_service as svc
from app.services.finance_outbox import WalletReason
from tests.conftest import requires_db
from tests.test_linked_partner_wallet import money_db  # noqa: F401

# --- no database ------------------------------------------------------------


def test_every_category_is_a_known_finance_reason_with_three_titles():
    assert set(svc.CATEGORIES) == set(WalletReason.ADMIN_ADJUSTMENTS)
    assert WalletReason.ADMIN_ADJUSTMENTS <= WalletReason.ALL
    for spec in svc.CATEGORIES.values():
        assert set(spec["title"]) == {"en", "si", "ta"}
        assert all(spec["title"].values())


def test_titles_follow_the_readers_language_and_leave_other_rows_alone():
    assert svc.localized_title("promo_credit", "si") == "SriBees බෝනස් කෑෂ්බැක්"
    assert svc.localized_title("promo_credit", "xx") == "SriBees Bonus Cashback"
    assert svc.localized_title("cashback_credit", "si") is None
    assert svc.localized_title(None, "en") is None


def test_push_template_has_all_languages():
    texts = i18n.render_all("wallet.adjustment_credit", {"amount": i18n.money(1500)}, None)
    assert set(texts) == {"en", "si", "ta"}
    assert all("Rs. 1,500.00" in message for _title, message in texts.values())


@pytest.mark.parametrize("value", ["0", "-5", "NaN", "Infinity", "1.005", "abc"])
def test_bad_amounts_are_refused(value):
    with pytest.raises(svc.WalletAdjustmentError) as error:
        svc._clean_amount(value)
    assert error.value.code == "invalid_amount"


@pytest.mark.asyncio
async def test_only_a_super_admin_can_adjust(monkeypatch):
    import httpx
    from fastapi import FastAPI

    from app.api.v1.admin_customer_wallet import router
    from app.config.database import get_db
    from app.core.dependencies import get_current_admin
    from app.models.admin import AdminRole

    app = FastAPI()
    app.include_router(router, prefix="/admin/customers")
    db = AsyncMock()
    app.dependency_overrides[get_db] = lambda: db
    role = AdminRole.BRANCH_MANAGER
    app.dependency_overrides[get_current_admin] = lambda: SimpleNamespace(
        role=role, admin_id=uuid4(), email="a@example.test"
    )
    adjust = AsyncMock()
    monkeypatch.setattr(svc, "adjust", adjust)
    body = {"category": "promo_credit", "amount": "100.00", "note": "YouTube video"}
    url = f"/admin/customers/{uuid4()}/wallet/adjustments"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        response = await c.post(url, json=body, headers={"Idempotency-Key": "k" * 16})
        assert response.status_code == 403
        role = AdminRole.SUPER_ADMIN
        # The key is required, so a retried click can never credit twice.
        response = await c.post(url, json=body)
        assert response.status_code == 422
        response = await c.post(url, json={**body, "note": "x"}, headers={"Idempotency-Key": "k" * 16})
        assert response.status_code == 422
    adjust.assert_not_awaited()
    db.commit.assert_not_awaited()


# --- real database ----------------------------------------------------------


async def ledger_matches(db, user_id) -> bool:
    wallet = (await db.execute(select(Wallet).where(Wallet.user_id == user_id))).scalar_one()
    rows = (await db.execute(select(WalletTransaction).where(WalletTransaction.user_id == user_id))).scalars()
    total = sum((-t.amount if t.type == "spent" else t.amount) for t in rows)
    # money_db seeds Rs 100 with no ledger row
    return Decimal(wallet.balance) == Decimal("100.00") + total


@requires_db
@pytest.mark.asyncio
async def test_credit_then_deduct_keeps_ledger_and_stages_finance(money_db, monkeypatch):  # noqa: F811
    db, user = money_db
    monkeypatch.setattr(settings, "finance_outbox_enabled", True)
    admin_id = None

    added = await svc.adjust(db, user_id=user.user_id, category="promo_credit", amount="1500",
                             note="YouTube cashback video", admin_id=admin_id, idempotency_key="key-credit-1")
    assert added.created and added.transaction.type == "earned"
    assert added.transaction.reason == "promo_credit"
    assert added.transaction.title == "SriBees Bonus Cashback"
    assert Decimal(added.transaction.balance_after) == Decimal("1600.00")
    assert await ledger_matches(db, user.user_id)

    taken = await svc.adjust(db, user_id=user.user_id, category="correction_debit", amount="600",
                             note="Added too much", admin_id=admin_id, idempotency_key="key-debit-1")
    assert taken.transaction.type == "spent"
    assert Decimal(taken.transaction.balance_after) == Decimal("1000.00")
    assert await ledger_matches(db, user.user_id)

    events = (await db.execute(
        select(FinanceOutbox).where(FinanceOutbox.event_type == "wallet.movement")
        .where(FinanceOutbox.payload["user_id"].astext == str(user.user_id))
    )).scalars().all()
    assert sorted(e.payload["reason"] for e in events) == ["correction_debit", "promo_credit"]
    assert all(e.payload["order_id"] is None for e in events)


@requires_db
@pytest.mark.asyncio
async def test_same_key_credits_once_and_a_different_body_is_refused(money_db):  # noqa: F811
    db, user = money_db
    kwargs = {"user_id": user.user_id, "category": "goodwill_credit", "amount": "250.00",
                  "note": "Late delivery", "admin_id": None, "idempotency_key": "key-twice-1"}
    first = await svc.adjust(db, **kwargs)
    again = await svc.adjust(db, **kwargs)
    assert again.created is False
    assert again.adjustment.adjustment_id == first.adjustment.adjustment_id
    count = await db.scalar(select(func.count()).select_from(WalletAdjustment)
                            .where(WalletAdjustment.user_id == user.user_id))
    assert count == 1
    with pytest.raises(svc.WalletAdjustmentError) as error:
        await svc.adjust(db, **{**kwargs, "amount": "300.00"})
    assert error.value.code == "idempotency_conflict"
    wallet = (await db.execute(select(Wallet).where(Wallet.user_id == user.user_id))).scalar_one()
    assert Decimal(wallet.balance) == Decimal("350.00")


@requires_db
@pytest.mark.asyncio
async def test_refusals_write_nothing(money_db):  # noqa: F811
    db, user = money_db

    async def refused(code, **overrides):
        kwargs = {"user_id": user.user_id, "category": "promo_credit", "amount": "100",
                      "note": "Test note", "admin_id": None, "idempotency_key": None}
        with pytest.raises(svc.WalletAdjustmentError) as error:
            await svc.adjust(db, **{**kwargs, **overrides})
        assert error.value.code == code

    # The seeded wallet holds Rs 100: a deduction may not take it below zero.
    await refused("over_balance", category="correction_debit", amount="100.01")
    await refused("over_limit", amount="5000.01")
    await refused("invalid_note", note="  ")
    await refused("invalid_category", category="cashback_credit")
    await refused("not_found", user_id=uuid4())

    # The limit is a setting: lowering it refuses what was fine before.
    setting = (await db.execute(select(AppSetting).where(AppSetting.key == svc.MAX_KEY))).scalar_one_or_none()
    if setting is None:
        db.add(AppSetting(key=svc.MAX_KEY, value="50", is_active=True))
    else:
        setting.value, setting.is_active = "50", True
    await db.flush()
    await refused("over_limit", amount="50.01")

    user.is_active = False
    await db.flush()
    await refused("inactive_customer", amount="10")

    count = await db.scalar(select(func.count()).select_from(WalletTransaction)
                            .where(WalletTransaction.user_id == user.user_id))
    assert count == 0
    wallet = (await db.execute(select(Wallet).where(Wallet.user_id == user.user_id))).scalar_one()
    assert Decimal(wallet.balance) == Decimal("100.00")
