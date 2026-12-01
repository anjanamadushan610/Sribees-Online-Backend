"""
The Super Admin emergency override must not leave an order's stock or money
disagreeing with its status.

It bypasses the state machine on purpose, but a status alone cannot make a
refund happen, put stock back on a revived order, or turn an unpaid order into
one that earns cashback. These are the moves it refuses, and the one it
repairs (a false "delivered" stops the reward clocks it started).
"""
from __future__ import annotations

from sqlalchemy import select, update


def _override(api, boss, order_id, status, reason="Emergency correction requested by ops."):
    return api.post(
        f"/api/v1/admin/orders/{order_id}/status/override",
        json={"status": status, "reason": reason},
        headers=boss.headers,
    )


async def _make_prepaid_unpaid(db, order_id):
    """Turn a placed COD order into a card order whose payment never arrived."""
    from app.models.order import Order

    await db.execute(
        update(Order)
        .where(Order.order_id == order_id)
        .values(payment_method="MARX_OTHER", payment_status="pending")
    )
    await db.commit()


async def _status(db, order_id) -> str:
    from app.models.order import Order

    db.expire_all()
    return (await db.execute(select(Order.status).where(Order.order_id == order_id))).scalar_one()


async def test_ready_for_pickup_refusal_reaches_the_admin_with_its_reason(
    api, db, world, make_customer, make_product, place_order, make_admin
):
    customer = await make_customer()
    order = await place_order(customer, await make_product(), 1)
    await _make_prepaid_unpaid(db, order["order_id"])
    boss = await make_admin("super_admin", api=api)

    r = await _override(api, boss, order["order_id"], "ready_for_pickup")
    assert r.status_code == 400, r.text
    assert "not been paid" in r.json()["detail"]
    assert await _status(db, order["order_id"]) != "ready_for_pickup"


async def test_a_cancelled_order_cannot_be_brought_back(
    api, db, world, make_customer, make_product, place_order, make_admin
):
    customer = await make_customer()
    order = await place_order(customer, await make_product(), 1)
    boss = await make_admin("super_admin", api=api)

    r = await _override(api, boss, order["order_id"], "cancelled")
    assert r.status_code == 200, r.text
    for target in ("confirmed", "packing", "delivered"):
        r = await _override(api, boss, order["order_id"], target)
        assert r.status_code == 400, (target, r.text)
        assert "cannot be brought back" in r.json()["detail"]
    assert await _status(db, order["order_id"]) == "cancelled"


async def test_refund_statuses_go_through_the_return_flow(
    api, db, world, make_customer, make_product, place_order, make_admin
):
    customer = await make_customer()
    order = await place_order(customer, await make_product(), 1)
    boss = await make_admin("super_admin", api=api)

    for target in ("refunded", "return_approved"):
        r = await _override(api, boss, order["order_id"], target)
        assert r.status_code == 400, (target, r.text)
        assert "Approve return" in r.json()["detail"]
    assert await _status(db, order["order_id"]) not in {"refunded", "return_approved"}


async def test_an_unpaid_prepaid_order_cannot_be_marked_delivered(
    api, db, world, make_customer, make_product, place_order, make_admin
):
    from app.models.loyalty import OrderReward

    customer = await make_customer()
    order = await place_order(customer, await make_product(), 1)
    await _make_prepaid_unpaid(db, order["order_id"])
    boss = await make_admin("super_admin", api=api)

    r = await _override(api, boss, order["order_id"], "delivered")
    assert r.status_code == 400, r.text
    assert "not been paid" in r.json()["detail"]
    assert await _status(db, order["order_id"]) != "delivered"
    scheduled = (
        await db.execute(
            select(OrderReward).where(
                OrderReward.order_id == order["order_id"], OrderReward.vests_at.isnot(None)
            )
        )
    ).scalars().all()
    assert scheduled == []


async def test_a_cod_order_can_still_be_marked_delivered(
    api, db, world, make_customer, make_product, place_order, make_admin
):
    customer = await make_customer()
    order = await place_order(customer, await make_product(), 1)
    boss = await make_admin("super_admin", api=api)

    r = await _override(api, boss, order["order_id"], "delivered")
    assert r.status_code == 200, r.text
    assert await _status(db, order["order_id"]) == "delivered"


async def test_leaving_delivered_stops_and_redelivery_restarts_the_reward_clocks(
    api, db, world, make_customer, make_product, place_order, make_admin
):
    from app.models.loyalty import OrderReward
    from app.models.referral import ReferralCommission

    alice, bob = await make_customer(), await make_customer()
    r = await api.get("/api/v1/referrals/me", headers=alice.headers)
    assert r.status_code == 200, r.text
    me = r.json().get("data", r.json())
    code = me.get("referral_code") or me.get("referralCode") or me.get("code")
    r = await api.post("/api/v1/referrals/redeem", json={"referral_code": code}, headers=bob.headers)
    assert r.status_code == 200, r.text

    boss = await make_admin("super_admin", api=api)
    pid = await make_product(price="1000.00")
    r = await api.put(
        f"/api/v1/admin/referral-commission/products/{pid}",
        json={"percentage": 2.0},
        headers=boss.headers,
    )
    assert r.status_code == 200, r.text
    order = await place_order(bob, pid, 2)
    oid = order["order_id"]

    async def clocks():
        db.expire_all()
        reward = (
            await db.execute(select(OrderReward).where(OrderReward.order_id == oid))
        ).scalar_one()
        commission = (
            await db.execute(select(ReferralCommission).where(ReferralCommission.order_id == oid))
        ).scalar_one()
        return reward, commission

    assert (await _override(api, boss, oid, "delivered")).status_code == 200
    reward, commission = await clocks()
    assert reward.vests_at is not None and commission.claimable_at is not None

    # The courier never handed it over: "delivered" was wrong.
    assert (await _override(api, boss, oid, "delivery_failed")).status_code == 200
    reward, commission = await clocks()
    assert reward.status == "pending" and reward.vests_at is None
    assert commission.status == "pending" and commission.claimable_at is None

    # Delivered for real the next day: both clocks start again.
    assert (await _override(api, boss, oid, "delivered")).status_code == 200
    reward, commission = await clocks()
    assert reward.vests_at is not None and commission.claimable_at is not None
