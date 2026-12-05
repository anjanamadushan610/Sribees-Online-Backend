"""Delivery payment plans (owner 2026-12-05, docs/plans/delivery-services.md).

SribeesExpress quotes one delivery *range* across every service that can carry
the parcel (``fee_min`` .. ``fee_max``: the parcel's weight and one kilogram
more) and the payment plans on offer. The customer never sees or picks a
courier; staff pick it after packing and SribeesExpress reports its real fee.
"Full online" (goods and fee in one online payment) is gone.

The plans, and who pays what:

* **A ``goods_online_fee_at_door``** -- the goods (and our own fixed per-kg
  charges) are paid online; the courier's fee is paid to the courier at the
  door.
* **B ``fee_online_goods_cod``** -- the courier's fee is paid online at the top
  of the range (and our fixed charges with it); the goods are cash on delivery,
  less whatever the real fee turns out to be under what was paid (plus it if
  over). An overpayment beyond the goods comes back to the wallet.
* **C ``full_cod``** -- everything on delivery; our own riders only, at their
  own exact fee.

Rules that hold across plans:

* Our own fixed per-kg delivery charges (``Product.delivery_fee_per_kg``) are a
  delivery fee to the customer (owner MCQ: B) but we collect them, never the
  courier: they sit in the range shown and in the part paid to us.
* A free-delivery offer or referral waives the courier part. Such an order
  goes with our own riders only (owner MCQ 2026-12-05: A), so plan B (a fee
  paid online) is not offered with it.
* The wallet pays only what is paid to us now (A, B) -- or, for C, comes off
  the cash collected, as before.
* Cashback, referral and coupons are on goods only; nothing here touches them.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Dict, List, Optional

from app.services.courier_service import (
    PAYMENT_PLANS,
    PLAN_FEE_ONLINE,
    PLAN_FULL_COD,
    PLAN_GOODS_ONLINE,
)

ZERO = Decimal("0.00")

ONLINE_METHODS = frozenset({"WALLET", "MARX_OTHER", "MARX_AMEX", "MARX_BANK"})


def _money(value) -> Decimal:
    return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


class PlanRefused(ValueError):
    """A plan the address, offer or payment method does not allow. ``code`` picks the en/si/ta text."""

    def __init__(self, code: str) -> None:
        super().__init__(TEXTS[code]["en"])
        self.code = code


TEXTS: Dict[str, Dict[str, str]] = {
    "plan_not_available": {
        "en": "This payment option is not available for this address. Please choose another.",
        "si": "මෙම ලිපිනයට මෙම ගෙවීම් ක්‍රමය ලබා ගත නොහැක. කරුණාකර වෙනත් එකක් තෝරන්න.",
        "ta": "இந்த முகவரிக்கு இந்தக் கட்டண முறை கிடைக்காது. வேறொன்றைத் தேர்ந்தெடுக்கவும்.",
    },
    "plan_needs_online": {
        "en": "This payment option is paid online now. Choose card or wallet.",
        "si": "මෙම ක්‍රමයේදී දැන් online ගෙවිය යුතුය. කාඩ්පත හෝ wallet තෝරන්න.",
        "ta": "இந்த முறையில் இப்போது இணையத்தில் செலுத்த வேண்டும். அட்டை அல்லது wallet ஐத் தேர்ந்தெடுக்கவும்.",
    },
    "plan_needs_cod": {
        "en": "Cash on delivery is paid at the door. Choose cash on delivery.",
        "si": "මෙම ක්‍රමයේදී ගෙවීම බෙදාහරින විට මුදලින්ය. මුදලින් ගෙවීම තෝරන්න.",
        "ta": "இந்த முறையில் டெலிவரியின் போது பணமாகச் செலுத்த வேண்டும். பணமாகச் செலுத்துவதைத் தேர்ந்தெடுக்கவும்.",
    },
    "update_app": {
        "en": "Please update the SRIBEES app to place this order.",
        "si": "මෙම ඇණවුම කිරීමට SRIBEES app එක update කරන්න.",
        "ta": "இந்த ஆர்டரைச் செய்ய SRIBEES app ஐப் புதுப்பிக்கவும்.",
    },
}


def text(code: str, lang: Optional[str]) -> str:
    entry = TEXTS[code]
    return entry.get((lang or "en")[:2], entry["en"])


@dataclass
class PlanOption:
    """What one plan costs this cart."""

    plan: str
    pay_now: Decimal             # paid to us online, before the wallet
    at_door_min: Decimal         # paid at the door, lowest
    at_door_max: Decimal         # ... and highest
    shipping_amount: Decimal     # the delivery fee we bill (Order.shipping_amount)
    gross: Decimal               # everything we bill (Order total before the wallet)
    fee_paid_online: Decimal     # the courier part paid to us online (sent to SribeesExpress)
    goods_cod: Decimal           # goods' cash the courier collects, before the wallet (C) / fee adjustment (B)

    def as_dict(self, wallet: Decimal = ZERO) -> dict:
        wallet = min(max(wallet, ZERO), wallet_cap(self))
        now = self.pay_now - wallet if self.plan != PLAN_FULL_COD else ZERO
        door_wallet = wallet if self.plan == PLAN_FULL_COD else ZERO
        return {
            "plan": self.plan,
            "wallet_applied": float(wallet),
            "pay_now": float(now),
            "pay_at_door_min": float(max(self.at_door_min - door_wallet, ZERO)),
            "pay_at_door_max": float(max(self.at_door_max - door_wallet, ZERO)),
            # A: the delivery fee goes to the delivery service at the door.
            "fee_at_door": self.plan == PLAN_GOODS_ONLINE,
        }


@dataclass
class Offer:
    """The delivery range and the plans on offer for one cart and address."""

    fee_min: Decimal             # shown to the customer (fixed charges included)
    fee_max: Decimal
    courier_min: Decimal
    courier_max: Decimal
    own_fee: Decimal             # our own riders' exact fee (C; A on our riders)
    fixed_fee: Decimal
    waived: bool
    eta_min_days: Optional[int]
    eta_max_days: Optional[int]
    options: List[PlanOption]

    def option(self, plan: Optional[str]) -> PlanOption:
        found = next((o for o in self.options if o.plan == plan), None)
        if found is None:
            raise PlanRefused("plan_not_available")
        return found

    def as_dict(self, wallet: Decimal = ZERO) -> dict:
        return {
            "fee_min": float(self.fee_min),
            "fee_max": float(self.fee_max),
            "eta_min_days": self.eta_min_days,
            "eta_max_days": self.eta_max_days,
            "fee_waived": self.waived,
            "plans": [o.as_dict(wallet) for o in self.options],
        }


def build(
    rng: Optional[dict],
    *,
    goods: Decimal,
    fixed_fee: Decimal = ZERO,
    own_fee: Optional[Decimal] = None,
    waived: bool = False,
) -> Optional[Offer]:
    """The plans this cart can use, or None when SribeesExpress sent no range
    (the order is then placed the old way).

    ``goods`` is what the goods cost after the coupon, with tax. ``own_fee`` is
    our riders' exact price (the quote's ``amount_lkr``). ``waived``: a free
    delivery offer covers the courier part.
    """
    if not rng:
        return None
    plans = [p for p in rng.get("plans") or [] if p in PAYMENT_PLANS]
    own_fleet = bool(rng.get("own_fleet"))
    if waived:
        # Free delivery goes with our own riders only: no fee paid online, no partner.
        if not own_fleet:
            waived = False
        else:
            plans = [p for p in plans if p != PLAN_FEE_ONLINE]
    if not own_fleet:
        plans = [p for p in plans if p != PLAN_FULL_COD]
    goods, fixed_fee = _money(goods), _money(fixed_fee)
    cmin, cmax = _money(rng["fee_min"]), _money(rng["fee_max"])
    own = _money(own_fee if own_fee is not None else cmin)
    if waived:
        cmin = cmax = own = ZERO

    options: List[PlanOption] = []
    for plan in plans:
        if plan == PLAN_GOODS_ONLINE:
            options.append(PlanOption(
                plan, pay_now=goods + fixed_fee, at_door_min=cmin, at_door_max=cmax,
                shipping_amount=fixed_fee, gross=goods + fixed_fee,
                fee_paid_online=ZERO, goods_cod=ZERO,
            ))
        elif plan == PLAN_FEE_ONLINE:
            options.append(PlanOption(
                plan, pay_now=fixed_fee + cmax,
                at_door_min=max(goods - (cmax - cmin), ZERO), at_door_max=goods,
                shipping_amount=fixed_fee + cmax, gross=goods + fixed_fee + cmax,
                fee_paid_online=cmax, goods_cod=goods,
            ))
        else:
            options.append(PlanOption(
                plan, pay_now=ZERO, at_door_min=goods + fixed_fee + own, at_door_max=goods + fixed_fee + own,
                shipping_amount=fixed_fee + own, gross=goods + fixed_fee + own,
                fee_paid_online=ZERO, goods_cod=goods + fixed_fee,
            ))
    return Offer(
        fee_min=fixed_fee + cmin,
        fee_max=fixed_fee + cmax,
        courier_min=cmin,
        courier_max=cmax,
        own_fee=own,
        fixed_fee=fixed_fee,
        waived=waived,
        eta_min_days=rng.get("eta_min_days"),
        eta_max_days=rng.get("eta_max_days"),
        options=options,
    )


def check_method(plan: str, payment_method: str) -> None:
    """A and B are paid online now (card or wallet); C is cash on delivery."""
    method = (payment_method or "").upper()
    if plan == PLAN_FULL_COD:
        if method != "COD":
            raise PlanRefused("plan_needs_cod")
    elif method not in ONLINE_METHODS:
        raise PlanRefused("plan_needs_online")


def resolve_plan(requested: Optional[str], payment_method: str, *, required: bool) -> Optional[str]:
    """The plan a checkout uses. None = the old way (an app that sends no plan,
    while ``settings.delivery_plans_required`` is off)."""
    if requested:
        if requested not in PAYMENT_PLANS:
            raise PlanRefused("plan_not_available")
        return requested
    if not required:
        return None
    if (payment_method or "").upper() == "COD":
        return PLAN_FULL_COD
    raise PlanRefused("update_app")


def wallet_cap(option: PlanOption) -> Decimal:
    """The most the wallet may pay: what is paid to us now (A, B), or the goods'
    cash (C) -- our riders' fee stays at the door, so a C order the wallet
    covers in full is booked as A (goods paid, fee at the door)."""
    return option.goods_cod if option.plan == PLAN_FULL_COD else option.pay_now


def cancellation_fee(order) -> Decimal:
    """Owner MCQ 2026-12-05 (A): a cancel after booking keeps the lowest price of
    the range shown (``delivery_fee_min``); for plan B the rest of the fee paid
    online goes back with the refund -- less what SribeesExpress's
    ``customer_refund`` already gave back to the wallet (never twice)."""
    return _money(order.delivery_fee_min or 0) + _money(getattr(order, "delivery_refund_credited", None) or 0)


def final_cod_customer_refund_delta(order, refund: Decimal) -> Decimal:
    """How much of SribeesExpress's reported plan-B ``customer_refund`` is still
    to credit: the total reported less what was already credited. Webhooks
    repeat, and a re-handover can change the fee, so only the change moves."""
    return _money(refund) - _money(order.delivery_refund_credited or 0)


def order_view(order) -> Optional[dict]:
    """The plan block of a customer's order: what was paid now, what is paid at
    the door (a range until the courier's real fee is known, then one amount)."""
    plan = getattr(order, "payment_plan", None)
    if not plan:
        return None

    def money(value) -> Optional[float]:
        return float(value) if value is not None else None

    final = order.cod_amount_final
    return {
        "plan": plan,
        "fee_min": money(order.delivery_fee_min),
        "fee_max": money(order.delivery_fee_max),
        "fee_waived": bool(order.delivery_fee_waived),
        "fee_paid_online": money(order.delivery_fee_paid_online),
        "fee_actual": money(order.delivery_fee_actual),
        "goods_cod": money(order.goods_cod_amount),
        # Known once SribeesExpress picks the service and its fee (own riders: at booking).
        "pay_at_door": money(final),
        "pay_at_door_final": final is not None,
        # A: the delivery fee is paid to the delivery service at the door.
        "fee_at_door": plan == PLAN_GOODS_ONLINE,
        "refund_credited": money(order.delivery_refund_credited or 0),
    }


def customer_carrier_name(order) -> Optional[str]:
    """Who a customer is told carries a parcel handed to a courier: never the
    courier's own name (owner 2026-12-05), always ours."""
    from app.services.delivery_area_service import CUSTOMER_CARRIER_NAME

    return CUSTOMER_CARRIER_NAME if getattr(order, "partner_tracking_no", None) else None


def cash_at_door(order) -> Decimal:
    """The cash the rider or courier collects for this order: the order total
    for an old COD order; for a plan, SribeesExpress's final figure once known,
    else the goods' cash (B, C). Plan A's fee goes to the courier, not to us,
    unless our riders carry it (then SribeesExpress reports it as final)."""
    plan = getattr(order, "payment_plan", None)
    if not plan:
        is_cod = (getattr(order, "payment_method", "") or "").upper() == "COD"
        return _money(order.total_amount or 0) if is_cod else ZERO
    if getattr(order, "cod_amount_final", None) is not None:
        return _money(order.cod_amount_final)
    if plan in (PLAN_FEE_ONLINE, PLAN_FULL_COD):
        return _money(getattr(order, "goods_cod_amount", None) or 0)
    return ZERO


def paid_online(order) -> Decimal:
    """What a plan order took online (after the wallet): its total for A and B
    (the total of a plan order is what is paid now), nothing for C."""
    plan = getattr(order, "payment_plan", None)
    if plan == PLAN_FULL_COD:
        return ZERO
    return _money(order.total_amount or 0)
