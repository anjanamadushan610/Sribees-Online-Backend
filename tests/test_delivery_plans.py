"""Delivery payment plans (owner 2026-12-05, docs/plans/delivery-services.md).

The customer sees one delivery range across every courier that can carry the
parcel and picks who pays what, when:

* A goods online, the courier's fee at the door;
* B the courier's fee online at the top of the range, the goods cash on delivery;
* C everything cash on delivery -- our own riders only.

Pinned here, DB-free: the plan matrix and the amounts each plan charges, the
wallet and card parts adding up to what is paid now, the booking SribeesExpress
receives, the final cash and the plan-B refund from its delivery block, the
cancel fee, and that no courier name reaches a customer.
"""
import json
import pathlib
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.services import courier_sync_service, delivery_plans, delivery_quote_service
from app.services.courier_service import CourierService, _quote_from
from app.services.delivery_area_service import PARTNER, DeliveryArea
from app.services.pricing_service import DELIVERY_QUOTED, DeliveryQuote

A, B, C = delivery_plans.PLAN_GOODS_ONLINE, delivery_plans.PLAN_FEE_ONLINE, delivery_plans.PLAN_FULL_COD
COURIER = "Hidden Courier Ltd"

KALUTARA = {"fee_min": Decimal("350"), "fee_max": Decimal("1075"), "plans": [A, B, C], "own_fleet": True,
            "eta_min_days": 1, "eta_max_days": 4}
OUTSIDE = {"fee_min": Decimal("450"), "fee_max": Decimal("700"), "plans": [A, B], "own_fleet": False,
           "eta_min_days": 2, "eta_max_days": 4}


def D(value) -> Decimal:
    return Decimal(str(value)).quantize(Decimal("0.01"))


# --- the plan matrix -----------------------------------------------------------------


def test_inside_our_area_all_three_plans_with_their_amounts():
    offer = delivery_plans.build(KALUTARA, goods=Decimal("2000"), own_fee=Decimal("350"))
    assert [o.plan for o in offer.options] == [A, B, C]
    assert (offer.fee_min, offer.fee_max) == (D(350), D(1075))

    a = offer.option(A)
    assert (a.pay_now, a.at_door_min, a.at_door_max) == (D(2000), D(350), D(1075))
    assert a.shipping_amount == D(0) and a.gross == D(2000)

    b = offer.option(B)
    assert b.pay_now == D(1075) and b.fee_paid_online == D(1075)
    assert (b.at_door_min, b.at_door_max) == (D(1275), D(2000)), "goods less up to the range's width"
    assert b.gross == D(3075)

    c = offer.option(C)
    assert c.pay_now == D(0) and c.at_door_min == c.at_door_max == D(2350), "goods + our riders' exact fee"
    assert c.goods_cod == D(2000)


def test_outside_our_area_full_cod_is_never_offered():
    offer = delivery_plans.build(OUTSIDE, goods=Decimal("2000"))
    assert [o.plan for o in offer.options] == [A, B]
    with pytest.raises(delivery_plans.PlanRefused) as refused:
        offer.option(C)
    assert refused.value.code == "plan_not_available"
    # Even if a SribeesExpress answer listed it, no own fleet means no full COD.
    offer = delivery_plans.build({**OUTSIDE, "plans": [A, B, C]}, goods=Decimal("2000"))
    assert C not in [o.plan for o in offer.options]


def test_a_plan_the_services_cannot_carry_is_refused():
    offer = delivery_plans.build({**OUTSIDE, "plans": [A]}, goods=Decimal("2000"))
    with pytest.raises(delivery_plans.PlanRefused):
        offer.option(B)


def test_free_delivery_waives_the_courier_part_and_drops_the_fee_online_plan():
    offer = delivery_plans.build(KALUTARA, goods=Decimal("2000"), own_fee=Decimal("350"), waived=True)
    assert offer.waived and (offer.fee_min, offer.fee_max) == (D(0), D(0))
    assert [o.plan for o in offer.options] == [A, C], "no fee to pay online"
    assert offer.option(A).at_door_max == D(0)
    assert offer.option(C).at_door_max == D(2000)
    # A waiver needs our own riders: outside our area it does not apply.
    assert not delivery_plans.build(OUTSIDE, goods=Decimal("2000"), waived=True).waived


def test_our_fixed_per_kg_charges_are_a_delivery_fee_we_collect():
    """Owner MCQ 2026-12-05 (B): shown as delivery, paid to us -- never to the courier."""
    offer = delivery_plans.build(OUTSIDE, goods=Decimal("2000"), fixed_fee=Decimal("120"))
    assert (offer.fee_min, offer.fee_max) == (D(570), D(820))
    a, b = offer.option(A), offer.option(B)
    assert a.pay_now == D(2120) and a.shipping_amount == D(120)
    assert b.pay_now == D(820) and b.fee_paid_online == D(700), "only the courier part goes to SribeesExpress"


def test_no_range_means_the_old_single_fee():
    assert delivery_plans.build(None, goods=Decimal("2000")) is None


# --- payment method, plan resolution -------------------------------------------------


@pytest.mark.parametrize(
    "plan,method,ok",
    [(A, "MARX_OTHER", True), (A, "WALLET", True), (A, "COD", False),
     (B, "MARX_BANK", True), (B, "COD", False), (C, "COD", True), (C, "MARX_OTHER", False)],
)
def test_each_plan_takes_its_own_kind_of_payment(plan, method, ok):
    if ok:
        delivery_plans.check_method(plan, method)
    else:
        with pytest.raises(delivery_plans.PlanRefused):
            delivery_plans.check_method(plan, method)


def test_an_app_that_sends_no_plan():
    # While released apps are still in use: the old way.
    assert delivery_plans.resolve_plan(None, "MARX_OTHER", required=False) is None
    # After the forced update: COD is full COD, an online method must update.
    assert delivery_plans.resolve_plan(None, "COD", required=True) == C
    with pytest.raises(delivery_plans.PlanRefused) as refused:
        delivery_plans.resolve_plan(None, "MARX_OTHER", required=True)
    assert refused.value.code == "update_app"
    for lang in ("en", "si", "ta"):
        assert delivery_plans.text("update_app", lang)


# --- wallet + card = what is paid now ------------------------------------------------


@pytest.mark.parametrize("wallet", ["0", "300", "1075", "5000"])
def test_wallet_and_card_add_up_to_what_is_paid_now(wallet):
    offer = delivery_plans.build(KALUTARA, goods=Decimal("2000"), own_fee=Decimal("350"))
    for option in offer.options:
        card = option.as_dict(Decimal(wallet))
        if option.plan == C:
            assert card["pay_now"] == 0
            continue
        assert Decimal(str(card["wallet_applied"])) + Decimal(str(card["pay_now"])) == option.pay_now
        assert Decimal(str(card["wallet_applied"])) <= option.pay_now


def test_full_cod_wallet_comes_off_the_goods_cash_only():
    c = delivery_plans.build(KALUTARA, goods=Decimal("2000"), own_fee=Decimal("350")).option(C)
    assert delivery_plans.wallet_cap(c) == D(2000), "our riders' fee stays at the door"
    card = c.as_dict(Decimal("5000"))
    assert card["pay_at_door_max"] == 350.0


# --- the quote SribeesExpress sends --------------------------------------------------


def test_the_quote_range_is_read_and_a_broken_one_ignored():
    quote = _quote_from({
        "serviceable": True, "quote_id": "qt_1", "amount_lkr": "350.00",
        "delivery": {"fee_min": "350.00", "fee_max": "1075.00", "plans": [A, B, C, "x"], "own_fleet": True},
    })
    assert quote.delivery["fee_max"] == Decimal("1075.00") and quote.delivery["plans"] == [A, B, C]
    broken = _quote_from({"serviceable": True, "amount_lkr": "350", "delivery": {"fee_min": "900", "fee_max": "100"}})
    assert broken.delivery is None
    assert _quote_from({"serviceable": True, "amount_lkr": "350"}).delivery is None


# --- the booking ---------------------------------------------------------------------


async def _booked(monkeypatch, **order_fields):
    from app.services import courier_credentials
    from tests.test_order_dispatch import _ADDRESS, _FakeDB, _order

    sent: list = []

    async def _book_shipment(**kwargs):
        sent.append(kwargs)
        return {"shipment_id": "SXP1", "status": "booked", "handover": {"required": False}}

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def _for_branch(db, branch_id):
        yield None

    async def _outlet_for(db, branch_id):
        return None

    monkeypatch.setattr(CourierService, "book_shipment", staticmethod(_book_shipment))
    monkeypatch.setattr(courier_credentials, "for_branch", _for_branch)
    monkeypatch.setattr(delivery_quote_service, "outlet_for", _outlet_for)
    from app.services.order_service import OrderService

    order = _order(**{"delivery_fee_waived": False, **order_fields})
    assert await OrderService._book_courier_shipment(_FakeDB(_ADDRESS), order) is None
    return sent[0]


@pytest.mark.asyncio
async def test_a_plan_b_booking_sends_the_plan_not_a_cod_amount(monkeypatch):
    booking = await _booked(
        monkeypatch, payment_method="MARX_OTHER", payment_plan=B, delivery_verification_code="4821",
        goods_cod_amount=Decimal("2000.00"), delivery_fee_paid_online=Decimal("1075.00"),
    )
    assert booking["payment_plan"] == B
    assert booking["goods_cod_amount"] == Decimal("2000.00")
    assert booking["fee_paid_online"] == Decimal("1075.00")
    assert booking["handover_code"] is None, "a code only where the goods are paid in full"


@pytest.mark.asyncio
async def test_a_full_cod_order_the_wallet_paid_is_booked_as_goods_paid(monkeypatch):
    booking = await _booked(
        monkeypatch, payment_plan=C, goods_cod_amount=Decimal("0.00"), delivery_fee_paid_online=None,
    )
    assert booking["payment_plan"] == A and booking["goods_cod_amount"] == Decimal("0")


def test_the_courier_payload_with_a_plan_carries_no_payment_method():
    import asyncio

    seen = {}

    async def _request(method, path, json=None, **kw):
        seen.update(json)
        return {}

    from unittest.mock import patch

    with patch.object(CourierService, "_request", staticmethod(_request)):
        asyncio.run(CourierService.book_shipment(
            merchant_order_ref="X", quote_id="qt", payment_method="prepaid", recipient_name="A",
            recipient_phone="077", payment_plan=A, fee_waived=True,
        ))
    assert "payment_method" not in seen and "cod_amount" not in seen
    assert seen["payment_plan"] == A and seen["fee_waived"] is True


# --- SribeesExpress's delivery block -------------------------------------------------


class _LockDB:
    def __init__(self, credited):
        self.credited = credited

    async def scalar(self, stmt):
        return self.credited


@pytest.mark.asyncio
async def test_the_final_cash_is_stored_and_a_refund_credited_once(monkeypatch):
    from app.services.notification_service import NotificationService
    from app.services.wallet_service import WalletService

    credits: list = []
    pushes: list = []

    async def _apply(db, **kw):
        credits.append(kw)

    async def _notify(db, user_id, **kw):
        pushes.append(kw["template"])

    monkeypatch.setattr(WalletService, "apply_transaction", staticmethod(_apply))
    monkeypatch.setattr(NotificationService, "notify", staticmethod(_notify))
    order = SimpleNamespace(
        order_id=uuid4(), order_number="FC-1", user_id=uuid4(), payment_plan=B,
        delivery_fee_actual=None, cod_amount_final=None, delivery_refund_credited=Decimal("0.00"),
    )
    block = {"payment_plan": B, "actual_fee": "450.00", "cod_amount": "0.00", "customer_refund": "125.00",
             "final": True}
    assert await courier_sync_service.apply_delivery_block(_LockDB(Decimal("0.00")), order, block)
    assert order.delivery_fee_actual == D(450) and order.cod_amount_final == D(0)
    assert [c["amount"] for c in credits] == [D(125)]
    assert credits[0]["reason"] == "delivery_fee_refund"
    assert "order.delivery_refund" in pushes

    # The same block again (webhooks repeat): nothing more moves.
    await courier_sync_service.apply_delivery_block(_LockDB(order.delivery_refund_credited), order, block)
    assert len(credits) == 1


@pytest.mark.asyncio
async def test_a_final_cash_change_tells_the_customer(monkeypatch):
    from app.services.notification_service import NotificationService

    pushes: list = []

    async def _notify(db, user_id, **kw):
        pushes.append((kw["template"], kw["params"]["amount"]))

    monkeypatch.setattr(NotificationService, "notify", staticmethod(_notify))
    order = SimpleNamespace(
        order_id=uuid4(), order_number="FC-2", user_id=uuid4(), payment_plan=B,
        delivery_fee_actual=None, cod_amount_final=None, delivery_refund_credited=Decimal("0.00"),
        delivery_fee_min=Decimal("450"), delivery_fee_max=Decimal("1075"), delivery_fee_waived=False,
        delivery_fee_paid_online=Decimal("1075"), goods_cod_amount=Decimal("2000"),
    )
    await courier_sync_service.apply_delivery_block(
        _LockDB(Decimal("0")), order, {"actual_fee": "900", "cod_amount": "1825", "final": True}
    )
    assert pushes == [("order.cod_final", "1,825.00")]
    assert delivery_plans.order_view(order)["pay_at_door"] == 1825.0


def test_an_old_order_ignores_the_block():
    order = SimpleNamespace(payment_plan=None)
    import asyncio

    assert asyncio.run(courier_sync_service.apply_delivery_block(None, order, {"cod_amount": "1"})) is False
    assert delivery_plans.order_view(order) is None


# --- cancel fee ----------------------------------------------------------------------


def test_a_cancel_after_booking_keeps_the_lowest_price_of_the_range(monkeypatch):
    from app.services.order_service import OrderService

    monkeypatch.setattr(OrderService, "customer_cancel_state", staticmethod(lambda o: OrderService.CANCEL_WITH_FEE))
    order = SimpleNamespace(payment_plan=B, delivery_fee_min=Decimal("350.00"), shipping_amount=Decimal("1075.00"))
    assert OrderService.cancellation_courier_fee(order) == D(350)
    old = SimpleNamespace(payment_plan=None, shipping_amount=Decimal("555.00"))
    assert OrderService.cancellation_courier_fee(old) == Decimal("555.00")


# --- no courier name to a customer ---------------------------------------------------


def test_no_courier_name_in_any_customer_json():
    area = DeliveryArea(mode=PARTNER, partner_name=COURIER, eta_min_days=2, eta_max_days=4)
    quote = DeliveryQuote(
        status=DELIVERY_QUOTED, fee=Decimal("450"),
        range={**OUTSIDE, "courier_name": COURIER}, courier_fee=Decimal("450"),
    )
    destination = SimpleNamespace(area=area, address=None, postal_city=None)
    payload = delivery_quote_service.delivery_payload(quote, destination)
    offer = delivery_plans.build(quote.range, goods=Decimal("2000"))
    order = SimpleNamespace(
        payment_plan=B, delivery_fee_min=1, delivery_fee_max=2, delivery_fee_waived=False,
        delivery_fee_paid_online=2, delivery_fee_actual=1, goods_cod_amount=3, cod_amount_final=2,
        delivery_refund_credited=0, partner_courier=COURIER,
    )
    for blob in (payload, area.to_dict(), offer.as_dict(), delivery_plans.order_view(order),
                 {"partner_courier": delivery_plans.customer_carrier_name(order)}):
        assert COURIER not in json.dumps(blob, default=str)

    # And the customer order routes never read the stored courier name.
    root = pathlib.Path(__file__).resolve().parents[1] / "app" / "api" / "v1"
    for name in ("orders.py", "cart.py", "delivery.py"):
        assert "order.partner_courier" not in (root / name).read_text(encoding="utf-8"), name


# --- review 2026-12-05: what a plan order's numbers mean downstream --------------------


def test_a_plan_orders_cash_at_the_door():
    b = SimpleNamespace(payment_plan=B, payment_method="MARX_OTHER", total_amount=Decimal("400"),
                        goods_cod_amount=Decimal("5000"), cod_amount_final=None)
    assert delivery_plans.cash_at_door(b) == D(5000), "goods until the courier's fee is known"
    b.cod_amount_final = Decimal("4750")
    assert delivery_plans.cash_at_door(b) == D(4750)
    assert delivery_plans.paid_online(b) == D(400), "a plan order's total is what it took online"
    a = SimpleNamespace(payment_plan=A, payment_method="MARX_OTHER", total_amount=Decimal("5000"),
                        goods_cod_amount=None, cod_amount_final=None)
    assert delivery_plans.cash_at_door(a) == D(0), "the fee goes to the courier"
    old = SimpleNamespace(payment_plan=None, payment_method="COD", total_amount=Decimal("1200"))
    assert delivery_plans.cash_at_door(old) == D(1200)


def test_a_plan_b_cancel_keeps_the_lowest_price_and_never_refunds_twice(monkeypatch):
    """goods 5000, range 450-700, wallet 300, card 400: the order took 700 online."""
    from app.services.order_service import OrderService

    monkeypatch.setattr(OrderService, "customer_cancel_state", staticmethod(lambda o: OrderService.CANCEL_WITH_FEE))
    order = SimpleNamespace(
        payment_plan=B, payment_method="MARX_OTHER", payment_status="paid",
        total_amount=Decimal("400"), wallet_deduction=Decimal("300"),
        delivery_fee_min=Decimal("450"), delivery_refund_credited=Decimal("0"),
        shipping_amount=Decimal("700"), gateway_status=None,
    )
    assert OrderService.cancellation_courier_fee(order) == D(450)
    # SribeesExpress already gave 150 back to the wallet: the cancel keeps it.
    order.delivery_refund_credited = Decimal("150")
    assert OrderService.cancellation_courier_fee(order) == D(600)


def test_only_plan_a_carries_a_handover_code():
    from app.services.delivery_verification_service import is_code_eligible

    for plan, expected in ((A, True), (B, False), (None, True)):
        order = SimpleNamespace(payment_method="MARX_OTHER", delivery_mode="own", payment_plan=plan)
        assert is_code_eligible(order) is expected, plan
