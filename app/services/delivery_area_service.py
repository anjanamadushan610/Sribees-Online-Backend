"""
Delivery area — who carries the last mile to an address, and what that changes.

SribeesExpress delivers some postal areas with its own riders and hands the
rest to a partner courier (Koombiyo) at its branch. It reports which is which
per postal city, and the coverage sync stores it on ``post_office_directory``
(``delivery_mode``, migration 134). Nothing here knows a district or a branch
by name: the courier's zone is the only source, so opening the next area is a
courier setting, not a code change.

A partner-carried area changes three things, all decided here and enforced by
the server (the apps only mirror them):

* **Payment** -- cash on delivery is refused: the partner's cash is not
  remitted to us yet.
* **Products** -- a line whose ``branch_inventory.ships_out_of_area`` is off
  (the Branch Manager's switch; chilled goods by default) is refused.
* **Promises** -- the branch's free-delivery offer does not apply, and the
  delivery time is the partner's working days instead of the branch's runs.

A postal city the courier has not reported on (``delivery_mode`` NULL) is
'own': exactly how every address behaved before partner areas existed.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Optional
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.branch import PostalCityDirectory

OWN, PARTNER = "own", "partner"


# What a customer reads where a courier's name used to be (owner 2026-12-05).
CUSTOMER_CARRIER_NAME = "SRIBEES"


@dataclass(frozen=True)
class DeliveryArea:
    mode: str = OWN
    partner_name: Optional[str] = None
    eta_min_days: Optional[int] = None
    eta_max_days: Optional[int] = None

    @property
    def is_partner(self) -> bool:
        return self.mode == PARTNER

    def to_dict(self) -> dict:
        return {
            "mode": self.mode,
            # Never a courier's name to a customer (owner 2026-12-05). Released
            # apps say "Delivered by {partnerName}", so they read our own name.
            "partnerName": CUSTOMER_CARRIER_NAME if self.is_partner else None,
            "etaMinDays": self.eta_min_days,
            "etaMaxDays": self.eta_max_days,
            "codAvailable": not self.is_partner,
        }


OWN_AREA = DeliveryArea()


class PartnerAreaRefusal(ValueError):
    """An order a partner-carried area cannot take; ``code`` is for the app."""

    def __init__(self, code: str, message: str, product_ids: Optional[list[str]] = None):
        super().__init__(message)
        self.code = code
        self.product_ids = product_ids or []


async def area_for(db: AsyncSession, postal_city: Optional[str], district: Optional[str] = None) -> DeliveryArea:
    """The delivery area of a postal city (by name, district as tiebreaker)."""
    if not postal_city or not postal_city.strip():
        return OWN_AREA
    stmt = select(PostalCityDirectory).where(
        func.lower(PostalCityDirectory.postal_city) == postal_city.strip().casefold()
    )
    if district and district.strip():
        stmt = stmt.where(func.lower(PostalCityDirectory.district) == district.strip().casefold())
    return _area((await db.execute(stmt.limit(1))).scalar_one_or_none())


def _area(entry: Optional[PostalCityDirectory]) -> DeliveryArea:
    if entry is None or entry.delivery_mode != PARTNER:
        return OWN_AREA
    return DeliveryArea(
        mode=PARTNER,
        partner_name=entry.partner_name,
        eta_min_days=entry.eta_min_days,
        eta_max_days=entry.eta_max_days,
    )


async def area_for_address(db: AsyncSession, address) -> DeliveryArea:
    """The area of the postal city this address is BOOKED with.

    Keyed on the courier's own id (what the booking sends), so a renamed
    directory row cannot make the area and the booking disagree; by name only
    for an address the directory has not matched yet.
    """
    if address is None:
        return OWN_AREA
    courier_id = getattr(address, "courier_postal_city_id", None)
    if courier_id is not None:
        entry = (
            await db.execute(
                select(PostalCityDirectory)
                .where(PostalCityDirectory.courier_postal_city_id == courier_id)
                .limit(1)
            )
        ).scalar_one_or_none()
        if entry is not None:
            return _area(entry)
    return await area_for(db, getattr(address, "postal_city", None), getattr(address, "district", None))


async def not_shippable(
    db: AsyncSession, branch_id: Optional[UUID], product_ids: Iterable
) -> list[str]:
    """Of ``product_ids``, those this branch does not send to partner areas."""
    from app.models.product import BranchInventory

    ids = {str(p) for p in product_ids if p}
    if branch_id is None or not ids:
        return []
    rows = (
        await db.execute(
            select(BranchInventory.product_id).where(
                BranchInventory.branch_id == branch_id,
                BranchInventory.product_id.in_([UUID(i) for i in ids]),
                BranchInventory.ships_out_of_area.is_(False),
            )
        )
    ).scalars().all()
    return sorted(str(r) for r in rows)


async def area_for_context(db: AsyncSession, context: Optional[dict]) -> DeliveryArea:
    """The area of a shopper's chosen delivery location (Redis branch context)."""
    if not context:
        return OWN_AREA
    return await area_for(db, context.get("postal_city") or context.get("post_office"), context.get("district"))


def is_cod(payment_method: Optional[str]) -> bool:
    return (payment_method or "").upper() == "COD"


async def check_order(
    db: AsyncSession,
    area: DeliveryArea,
    *,
    branch_id: Optional[UUID],
    payment_method: Optional[str],
    product_ids: Iterable,
) -> None:
    """Raise PartnerAreaRefusal when a partner area cannot take this order."""
    if not area.is_partner:
        return
    if is_cod(payment_method):
        raise PartnerAreaRefusal(
            "cod_not_available",
            "Cash on delivery is not available for this address. Please pay online.",
        )
    blocked = await not_shippable(db, branch_id, product_ids)
    if blocked:
        raise PartnerAreaRefusal(
            "items_not_shippable",
            "Some items in your cart cannot be delivered to this address. Remove them to continue.",
            blocked,
        )


_REFUSALS = {
    "cod_not_available": {
        "en": "Cash on delivery is not available for this address. Please pay online.",
        "si": "මෙම ලිපිනයට භාණ්ඩ ලැබෙන විට මුදල් ගෙවීම (COD) නොමැත. කරුණාකර online ගෙවන්න.",
        "ta": "இந்த முகவரிக்கு பொருள் கிடைக்கும்போது பணம் செலுத்தும் வசதி (COD) இல்லை. தயவுசெய்து ஆன்லைனில் செலுத்துங்கள்.",
    },
    "item_not_shippable": {
        "en": "This item cannot be delivered to your area.",
        "si": "මෙම භාණ්ඩය ඔබගේ ප්‍රදේශයට යැවිය නොහැක.",
        "ta": "இந்த பொருளை உங்கள் பகுதிக்கு அனுப்ப முடியாது.",
    },
    "items_not_shippable": {
        "en": "Some items in your cart cannot be delivered to this address. Remove them to continue.",
        "si": "ඔබගේ cart එකේ ඇති සමහර භාණ්ඩ මෙම ලිපිනයට යැවිය නොහැක. ඉදිරියට යාමට ඒවා ඉවත් කරන්න.",
        "ta": "உங்கள் கூடையில் உள்ள சில பொருட்களை இந்த முகவரிக்கு அனுப்ப முடியாது. தொடர அவற்றை நீக்கவும்.",
    },
}


def refusal_text(code: str, lang: Optional[str]) -> str:
    texts = _REFUSALS.get(code) or _REFUSALS["items_not_shippable"]
    return texts.get(lang or "en") or texts["en"]
