"""
Invite coupons (owner, 2026-12-03; docs/plans/invite-coupon.md).

One admin-made coupon for every customer who joined with an invite code (a
customer's or a Partner's). Nobody else sees or redeems it. A code entered
after the customer had already ordered does not count. While a first-order
coupon is still open to the customer, the invite coupon waits for the second
order, so the customer gets both.
"""
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import update

from app.models.coupon import Coupon
from app.models.user import User
from app.services.coupon_service import INVITE_NO, INVITE_OK, INVITE_WAIT, CouponService

from .test_coupon_evaluate import _at_branch


def _code(prefix: str) -> str:
    return f"ZZ{prefix}{uuid.uuid4().hex[:6].upper()}"


async def _coupon(db, code, **over) -> Coupon:
    now = datetime.now(timezone.utc)
    row = Coupon(
        coupon_id=uuid.uuid4(),
        code=code,
        discount_type="fixed",
        discount_value=Decimal("100"),
        min_order_value=Decimal("500"),
        valid_from=now - timedelta(days=1),
        valid_until=now + timedelta(days=10),
        is_active=True,
        is_public=True,
        per_user_limit=1,
        budget_cap=Decimal("10000"),
    )
    for key, value in over.items():
        setattr(row, key, value)
    db.add(row)
    await db.commit()
    return row


_PAUSED: list = []


async def _no_other_first_order_coupons(db, keep=()):
    """Other tests leave first-order coupons behind in this database; any of
    them would (correctly) make an invite coupon wait. Paused for this test
    only -- the autouse fixture below switches them back on."""
    paused = (
        await db.execute(
            update(Coupon)
            .where(
                Coupon.first_order_only.is_(True),
                Coupon.is_active.is_(True),
                Coupon.code.notin_(list(keep) or [""]),
            )
            .values(is_active=False)
            .returning(Coupon.coupon_id)
        )
    ).scalars().all()
    _PAUSED.extend(paused)
    await db.commit()


@pytest.fixture(autouse=True)
async def _restore_paused(db):
    yield
    if _PAUSED:
        await db.execute(update(Coupon).where(Coupon.coupon_id.in_(list(_PAUSED))).values(is_active=True))
        await db.commit()
        _PAUSED.clear()


def _order_body(customer) -> dict:
    return {
        "delivery_address_id": str(customer.address_id),
        "contact_phone": customer.phone,
        "alternate_phone": "+94719999999",
        "payment_method": "COD",
    }


async def _invite(db, customer, referrer, *, at=None):
    user = await db.get(User, customer.user_id)
    user.referred_by_user_id = referrer.user_id
    user.referred_at = at or datetime.now(timezone.utc)
    await db.commit()


async def _cards(api, customer):
    r = await api.post("/api/v1/coupons/evaluate", json={}, headers=customer.headers)
    assert r.status_code == 200, r.text
    return {c["code"]: c for c in r.json()["data"]["coupons"]}


async def _apply(api, customer, product, code, lang="en"):
    r = await api.post(
        "/api/v1/cart/items",
        json={"product_id": str(product), "quantity": 1, "price": "1.00", "name": "ZZ item"},
        headers=customer.headers,
    )
    assert r.status_code == 200, r.text
    return await api.post(
        "/api/v1/cart/coupon",
        json={"code": code},
        headers={**customer.headers, "Accept-Language": lang},
    )


@pytest.mark.asyncio
async def test_only_invited_customers_see_and_use_it(
    api, db, app_redis, world, make_customer, make_product, fake_courier
):
    code = _code("INV")
    await _no_other_first_order_coupons(db)
    await _coupon(db, code, target_customer_type="invited")
    product = await make_product(price="1000.00")
    referrer = await make_customer()
    invited = await make_customer()
    stranger = await make_customer()
    await _invite(db, invited, referrer)
    for c in (invited, stranger):
        await _at_branch(app_redis, world, c)

    assert code not in await _cards(api, stranger), "hidden from a customer with no invite code"
    r = await api.get("/api/v1/coupons/available", headers=stranger.headers)
    assert code not in {c["code"] for c in r.json()["data"]["coupons"]}
    r = await api.post("/api/v1/coupons/collect", json={"code": code}, headers=stranger.headers)
    assert r.status_code == 400 and "invite code" in r.text, r.text
    r = await api.post("/api/v1/coupons/collect-many", json={"codes": [code]}, headers=stranger.headers)
    assert r.json()["data"]["collected"] == []
    r = await _apply(api, stranger, product, code)
    assert r.status_code == 400 and "invite code" in r.text, r.text
    r = await api.get("/api/v1/coupons/available", headers=invited.headers)
    assert code in {c["code"] for c in r.json()["data"]["coupons"]}

    card = (await _cards(api, invited))[code]
    assert card["section"] == "collect" and card["reason"] is None
    assert "For friends who joined with an invite code" in card["terms"]
    r = await _apply(api, invited, product, code)
    assert r.status_code == 200, r.text
    r = await api.post(
        "/api/v1/orders",
        json=_order_body(invited),
        headers=invited.headers,
    )
    assert r.status_code == 201, r.text
    assert r.json()["data"]["coupon_code"] == code


@pytest.mark.asyncio
async def test_codes_typed_in_the_app_count_a_customers_and_a_partners(api, db, make_customer):
    """Through the real endpoint the app calls after sign-up."""
    from app.models.partner import Partner

    await _no_other_first_order_coupons(db)
    referrer = await make_customer()
    (await db.get(User, referrer.user_id)).referral_code = uuid.uuid4().hex[:8].upper()
    partner = Partner(email=f"{uuid.uuid4().hex}@example.test", full_name="ZZ Invite Partner",
                      password_hash="unused", role="partner", is_active=True,
                      referral_code=uuid.uuid4().hex[:10].upper())
    db.add(partner)
    await db.commit()
    by_customer, by_partner = await make_customer(), await make_customer()
    for who, code in ((by_customer, (await db.get(User, referrer.user_id)).referral_code),
                      (by_partner, partner.referral_code)):
        r = await api.post("/api/v1/referrals/redeem", json={"referral_code": code}, headers=who.headers)
        assert r.status_code == 200, r.text
        assert await CouponService.invite_state(db, who.user_id) == INVITE_OK


@pytest.mark.asyncio
async def test_a_code_entered_after_ordering_does_not_count(
    api, db, make_customer, make_product, place_order
):
    await _no_other_first_order_coupons(db)
    product = await make_product(price="1000.00")
    referrer = await make_customer()
    old_customer = await make_customer()
    await place_order(old_customer, product)
    await _invite(db, old_customer, referrer)  # code entered now, after that order
    assert await CouponService.invite_state(db, old_customer.user_id) == INVITE_NO

    # Joined with a code, then ordered: the invite coupon is theirs.
    newcomer = await make_customer()
    await _invite(db, newcomer, referrer, at=datetime.now(timezone.utc) - timedelta(minutes=5))
    await place_order(newcomer, product)
    assert await CouponService.invite_state(db, newcomer.user_id) == INVITE_OK

    nobody = await make_customer()
    assert await CouponService.invite_state(db, nobody.user_id) == INVITE_NO


@pytest.mark.asyncio
async def test_it_waits_for_the_second_order_while_a_first_order_coupon_is_open(
    api, db, app_redis, world, make_customer, make_product, fake_courier
):
    invite_code, first_code = _code("INV"), _code("NEW")
    await _no_other_first_order_coupons(db, keep=[first_code])
    await _coupon(db, invite_code, target_customer_type="invited")
    await _coupon(db, first_code, first_order_only=True)
    product = await make_product(price="1000.00")
    referrer = await make_customer()
    invited = await make_customer()
    await _invite(db, invited, referrer)
    await _at_branch(app_redis, world, invited)

    assert await CouponService.invite_state(db, invited.user_id, world.branch_id) == INVITE_WAIT
    r = await api.post(
        "/api/v1/coupons/evaluate", json={}, headers={**invited.headers, "Accept-Language": "si"}
    )
    card = {c["code"]: c for c in r.json()["data"]["coupons"]}[invite_code]
    assert card["reason"] == "ඔබේ දෙවෙනි ඇණවුමට වෙන් කර ඇත.", "shown, locked, with why"
    r = await _apply(api, invited, product, invite_code)
    assert r.status_code == 400 and "second order" in r.text, r.text

    # First order with the first-order coupon ...
    r = await _apply(api, invited, product, first_code)
    assert r.status_code == 200, r.text
    r = await api.post(
        "/api/v1/orders",
        json=_order_body(invited),
        headers=invited.headers,
    )
    assert r.status_code == 201, r.text

    # ... and the invite coupon opens for the second.
    assert await CouponService.invite_state(db, invited.user_id, world.branch_id) == INVITE_OK
    r = await _apply(api, invited, product, invite_code)
    assert r.status_code == 200, r.text


@pytest.mark.asyncio
async def test_a_first_order_coupon_for_someone_else_does_not_hold_it_back(db, make_customer):
    other = await make_customer()
    first_code = _code("NEW")
    await _no_other_first_order_coupons(db, keep=[first_code])
    await _coupon(db, first_code, first_order_only=True, is_public=False, target_user_id=other.user_id)
    referrer = await make_customer()
    invited = await make_customer()
    await _invite(db, invited, referrer)
    assert await CouponService.invite_state(db, invited.user_id) == INVITE_OK
    assert await CouponService.invite_state(db, other.user_id) == INVITE_NO


@pytest.mark.asyncio
async def test_admin_rules_for_an_invite_coupon(api, make_admin):
    boss = await make_admin("super_admin", api=api)
    now = datetime.now(timezone.utc)
    body = {
        "code": _code("ADM"),
        "discount_type": "fixed",
        "discount_value": "100",
        "min_order_value": "500",
        "valid_from": now.isoformat(),
        "valid_until": (now + timedelta(days=7)).isoformat(),
        "target_customer_type": "invited",
        "per_user_limit": 1,
    }
    url = "/api/v1/admin/coupons"
    r = await api.post(url, json=body, headers=boss.headers)
    assert r.status_code == 400 and "budget" in r.text, r.text
    r = await api.post(url, json={**body, "budget_cap": "5000", "first_order_only": True},
                       headers=boss.headers)
    assert r.status_code == 400 and "First order only" in r.text, r.text
    r = await api.post(url, json={**body, "budget_cap": "5000", "is_public": False},
                       headers=boss.headers)
    assert r.status_code == 400 and "Public" in r.text, r.text

    r = await api.post(url, json={**body, "budget_cap": "5000"}, headers=boss.headers)
    assert r.status_code == 201, r.text
    made = r.json()["data"]
    assert made["target_customer_type"] == "invited"

    # Editing it into a first-order coupon is refused the same way.
    r = await api.put(f"{url}/{made['coupon_id']}", json={"first_order_only": True},
                      headers=boss.headers)
    assert r.status_code == 400, r.text


@pytest.mark.asyncio
async def test_the_push_goes_to_invitees_who_can_use_it_now(
    db, make_customer, monkeypatch, app_engine_reset
):
    from sqlalchemy import select

    from app.models.notification import Notification
    from app.services import coupon_announce_worker as worker
    from app.services.fcm_service import FCMService

    async def no_push(cls, **_kw):
        return {"success_count": 0, "invalid_tokens": []}

    monkeypatch.setattr(FCMService, "send_to_tokens", classmethod(no_push))

    code = _code("PSH")
    await _no_other_first_order_coupons(db)
    await _coupon(db, code, target_customer_type="invited", notify_customers=True)
    referrer = await make_customer()
    invited = await make_customer()
    stranger = await make_customer()
    await _invite(db, invited, referrer)

    async def notes(user_id):
        rows = await db.execute(
            select(Notification).where(
                Notification.user_id == user_id,
                Notification.data["coupon_code"].astext == code,
            )
        )
        return list(rows.scalars())

    now = datetime.now(timezone.utc)
    await worker.announce(db, now)
    assert len(await notes(invited.user_id)) == 1
    assert await notes(stranger.user_id) == []

    # Swept for the coupon's whole life: a later invitee gets theirs, once.
    later = await make_customer()
    await _invite(db, later, referrer)
    await worker.announce(db, now)
    assert len(await notes(later.user_id)) == 1
    assert len(await notes(invited.user_id)) == 1


@pytest.mark.asyncio
async def test_checkout_refuses_it_if_a_first_order_coupon_opens_meanwhile(
    api, db, app_redis, world, make_customer, make_product, fake_courier
):
    """Applied while it was usable; a first-order coupon then starts. Order
    create re-checks and refuses, so the customer keeps the first-order one."""
    invite_code, first_code = _code("INV"), _code("NEW")
    await _no_other_first_order_coupons(db)
    await _coupon(db, invite_code, target_customer_type="invited")
    product = await make_product(price="1000.00")
    referrer, invited = await make_customer(), await make_customer()
    await _invite(db, invited, referrer)
    await _at_branch(app_redis, world, invited)
    r = await _apply(api, invited, product, invite_code)
    assert r.status_code == 200, r.text

    await _coupon(db, first_code, first_order_only=True, is_public=False)  # a private WELCOME-style code
    r = await api.post("/api/v1/orders", json=_order_body(invited), headers=invited.headers)
    assert r.status_code == 400 and "second order" in r.text, r.text


@pytest.mark.asyncio
async def test_whitelist_and_level_zero_first_order_coupons_hold_it_back(db, make_customer):
    from app.models.coupon import CouponWhitelistEntry
    from app.models.loyalty import LoyaltyTier

    referrer, invited = await make_customer(), await make_customer()
    await _invite(db, invited, referrer)

    listed = _code("WL")
    await _no_other_first_order_coupons(db, keep=[listed])
    row = await _coupon(db, listed, first_order_only=True, is_public=False, target_customer_type="specific")
    db.add(CouponWhitelistEntry(coupon_id=row.coupon_id, phone=None, user_id=invited.user_id))
    await db.commit()
    assert await CouponService.invite_state(db, invited.user_id) == INVITE_WAIT
    row.is_active = False
    await db.commit()
    assert await CouponService.invite_state(db, invited.user_id) == INVITE_OK

    from sqlalchemy import select

    # Levels are unique by points; the starting level (0 points) is seeded.
    tier = (await db.execute(select(LoyaltyTier).where(LoyaltyTier.min_points == 0))).scalar_one_or_none()
    if tier is None:
        tier = LoyaltyTier(name=f"ZZ{uuid.uuid4().hex[:6]}", min_points=0, is_active=True)
        db.add(tier)
        await db.flush()
    level = await _coupon(db, _code("LV"), first_order_only=True, min_tier_id=tier.tier_id,
                          target_customer_type="tier")
    assert await CouponService.invite_state(db, invited.user_id) == INVITE_WAIT
    level.is_active = False  # leave no open first-order coupon behind for other tests
    await db.commit()


@pytest.mark.asyncio
async def test_admin_edits_cannot_break_an_invite_coupon(api, make_admin):
    boss = await make_admin("super_admin", api=api)
    now = datetime.now(timezone.utc)
    url = "/api/v1/admin/coupons"
    r = await api.post(url, json={
        "code": _code("ED"), "discount_type": "fixed", "discount_value": "100",
        "min_order_value": "500", "valid_from": now.isoformat(),
        "valid_until": (now + timedelta(days=7)).isoformat(), "usage_limit": 50,
    }, headers=boss.headers)
    assert r.status_code == 201, r.text
    cid = r.json()["data"]["coupon_id"]

    r = await api.put(f"{url}/{cid}", json={"target_customer_type": "invited"}, headers=boss.headers)
    assert r.status_code == 400 and "budget" in r.text, "switching to invite needs a budget"
    r = await api.put(f"{url}/{cid}", json={"target_customer_type": "invited", "budget_cap": "3000"},
                      headers=boss.headers)
    assert r.status_code == 200, r.text
    r = await api.put(f"{url}/{cid}", json={"budget_cap": None}, headers=boss.headers)
    assert r.status_code == 400, "the budget cannot be cleared later"
    r = await api.put(f"{url}/{cid}", json={"is_public": False}, headers=boss.headers)
    assert r.status_code == 400, "nor made private"
    r = await api.put(f"{url}/{cid}", json={"min_tier_id": str(uuid.uuid4())}, headers=boss.headers)
    assert r.status_code == 400 and "loyalty level" in r.text, "nor turned into a level coupon"


@pytest.mark.asyncio
async def test_a_waiting_invitee_gets_the_push_after_their_first_order(
    db, make_customer, make_product, place_order, monkeypatch
):
    from sqlalchemy import select

    from app.models.notification import Notification
    from app.services import coupon_announce_worker as worker
    from app.services.fcm_service import FCMService

    async def no_push(cls, **_kw):
        return {"success_count": 0, "invalid_tokens": []}

    monkeypatch.setattr(FCMService, "send_to_tokens", classmethod(no_push))
    code, first_code = _code("PW"), _code("NEW")
    await _no_other_first_order_coupons(db, keep=[first_code])
    await _coupon(db, code, target_customer_type="invited", notify_customers=True)
    await _coupon(db, first_code, first_order_only=True)
    product = await make_product(price="1000.00")
    referrer, invited = await make_customer(), await make_customer()
    await _invite(db, invited, referrer)

    async def notes():
        rows = await db.execute(select(Notification).where(
            Notification.user_id == invited.user_id,
            Notification.data["coupon_code"].astext == code,
        ))
        return list(rows.scalars())

    now = datetime.now(timezone.utc)
    await worker.announce(db, now)
    assert await notes() == [], "waiting: not told about a coupon they cannot use yet"
    await place_order(invited, product)
    await worker.announce(db, now)
    assert len(await notes()) == 1


@pytest.mark.asyncio
async def test_a_branch_invite_coupon_is_pushed_only_to_that_branchs_invitees(
    db, world, make_customer, make_product, place_order, monkeypatch
):
    from sqlalchemy import select

    from app.models.notification import Notification
    from app.services import coupon_announce_worker as worker
    from app.services.fcm_service import FCMService

    async def no_push(cls, **_kw):
        return {"success_count": 0, "invalid_tokens": []}

    monkeypatch.setattr(FCMService, "send_to_tokens", classmethod(no_push))
    code = _code("BR")
    await _no_other_first_order_coupons(db)
    await _coupon(db, code, target_customer_type="invited", notify_customers=True,
                  branch_id=world.branch_id)
    product = await make_product(price="1000.00")
    referrer = await make_customer()
    served, unknown = await make_customer(), await make_customer()
    for c in (served, unknown):
        await _invite(db, c, referrer, at=datetime.now(timezone.utc) - timedelta(minutes=5))
    await place_order(served, product)

    await worker.announce(db, datetime.now(timezone.utc))
    for who, expected in ((served, 1), (unknown, 0)):
        rows = await db.execute(select(Notification).where(
            Notification.user_id == who.user_id,
            Notification.data["coupon_code"].astext == code,
        ))
        assert len(list(rows.scalars())) == expected
