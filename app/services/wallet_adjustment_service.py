"""
Manual wallet adjustments from the admin web (owner, 2026-12-03).

A super admin can add money to a customer's shopping wallet (a promo, goodwill,
or fixing a mistake) or take back money added by mistake. Before this existed
the only way was raw SQL, which skipped the ledger rules and never reached
Sribees Finance.

Rules (docs/plans/admin-wallet-adjustments.md):

* Every movement goes through ``WalletService.apply_transaction``: one wallet
  row lock, one ledger row, the running balance and the Finance outbox event,
  all in the caller's DB transaction.
* The reason is the category, so Finance books it to 6120 Marketing, never to
  order cashback (6100).
* At most ``wallet_adjustment_max`` rupees (app_settings, default 5000) per
  adjustment; a deduction never takes the balance below zero.
* A category and a note are required; the admin and time are kept.
* An ``Idempotency-Key`` makes a double click credit once.
* The customer sees a fixed title per category in their language; the admin's
  note stays internal.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Optional
from uuid import UUID

from loguru import logger
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.app_settings import AppSetting
from app.models.user import User
from app.models.wallet import WalletAdjustment, WalletTransaction, WalletTransactionType
from app.services.wallet_service import WalletService

MAX_KEY = "wallet_adjustment_max"
DEFAULT_MAX = Decimal("5000")
CENT = Decimal("0.01")

# category -> direction and the title the customer sees, by language.
CATEGORIES: dict[str, dict] = {
    "promo_credit": {
        "type": WalletTransactionType.EARNED,
        "label": "Promo",
        "title": {
            "en": "SriBees Bonus Cashback",
            "si": "SriBees බෝනස් කෑෂ්බැක්",
            "ta": "SriBees போனஸ் கேஷ்பேக்",
        },
    },
    "goodwill_credit": {
        "type": WalletTransactionType.EARNED,
        "label": "Goodwill",
        "title": {
            "en": "SriBees Goodwill Credit",
            "si": "SriBees සද්භාව දීමනාව",
            "ta": "SriBees நல்லெண்ண வரவு",
        },
    },
    "correction_credit": {
        "type": WalletTransactionType.EARNED,
        "label": "Correction (add)",
        "title": {
            "en": "Wallet adjustment",
            "si": "Wallet ගැලපීම",
            "ta": "Wallet சரிசெய்தல்",
        },
    },
    "correction_debit": {
        "type": WalletTransactionType.SPENT,
        "label": "Correction (deduct)",
        "title": {
            "en": "Wallet adjustment",
            "si": "Wallet ගැලපීම",
            "ta": "Wallet சரிசெய்தல்",
        },
    },
}


def localized_title(reason: Optional[str], lang: str) -> Optional[str]:
    """The customer-facing title for an adjustment row, or None for any other row."""
    category = CATEGORIES.get(reason or "")
    if category is None:
        return None
    return category["title"].get(lang) or category["title"]["en"]


class WalletAdjustmentError(Exception):
    """A refused adjustment. ``code`` is stable for the admin web; ``status`` is HTTP."""

    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


@dataclass
class AdjustmentResult:
    adjustment: WalletAdjustment
    transaction: WalletTransaction
    created: bool  # False when an earlier request with the same key is returned


async def max_amount(db: AsyncSession) -> Decimal:
    """The per-adjustment limit; a missing, inactive or unreadable setting means the default."""
    row = (
        await db.execute(
            select(AppSetting.value, AppSetting.is_active).where(AppSetting.key == MAX_KEY)
        )
    ).first()
    if row is None or not row.is_active:
        return DEFAULT_MAX
    try:
        value = Decimal(str(row.value).strip())
    except (InvalidOperation, ValueError):
        logger.warning(f"app_settings {MAX_KEY}={row.value!r} is not a number; using {DEFAULT_MAX}")
        return DEFAULT_MAX
    if not value.is_finite() or value <= 0:
        return DEFAULT_MAX
    return value


def _clean_amount(amount) -> Decimal:
    try:
        value = Decimal(str(amount))
    except (InvalidOperation, ValueError):
        raise WalletAdjustmentError("invalid_amount", "Amount must be a number")
    if not value.is_finite() or value <= 0:
        raise WalletAdjustmentError("invalid_amount", "Amount must be more than zero")
    if value != value.quantize(CENT, rounding=ROUND_HALF_UP):
        raise WalletAdjustmentError("invalid_amount", "Amount can have at most 2 decimal places")
    return value.quantize(CENT)


async def _existing(db: AsyncSession, key: str) -> Optional[AdjustmentResult]:
    adjustment = (
        await db.execute(select(WalletAdjustment).where(WalletAdjustment.idempotency_key == key))
    ).scalar_one_or_none()
    if adjustment is None:
        return None
    transaction = await db.get(WalletTransaction, adjustment.transaction_id)
    return AdjustmentResult(adjustment, transaction, created=False)


async def find_by_key(db: AsyncSession, key: str) -> Optional[AdjustmentResult]:
    """An earlier adjustment made with this idempotency key (used after a race)."""
    return await _existing(db, key)


async def adjust(
    db: AsyncSession,
    *,
    user_id: UUID,
    category: str,
    amount,
    note: str,
    admin_id: Optional[UUID],
    idempotency_key: Optional[str],
) -> AdjustmentResult:
    """Credit or debit the wallet. Does NOT commit: the caller owns the transaction.

    Raises ``WalletAdjustmentError`` when refused; nothing is written then.
    """
    spec = CATEGORIES.get(category)
    if spec is None:
        raise WalletAdjustmentError("invalid_category", "Unknown adjustment category")
    note = (note or "").strip()
    if len(note) < 3 or len(note) > 300:
        raise WalletAdjustmentError("invalid_note", "Write a note of 3 to 300 characters")
    value = _clean_amount(amount)

    if idempotency_key:
        earlier = await _existing(db, idempotency_key)
        if earlier is not None:
            same = (
                earlier.adjustment.user_id == user_id
                and earlier.adjustment.category == category
                and Decimal(earlier.adjustment.amount) == value
            )
            if not same:
                raise WalletAdjustmentError(
                    "idempotency_conflict",
                    "This request key was already used for a different adjustment",
                    status=409,
                )
            return earlier

    limit = await max_amount(db)
    if value > limit:
        raise WalletAdjustmentError(
            "over_limit", f"One adjustment can be at most Rs {limit:,.2f}"
        )

    customer = await db.get(User, user_id)
    if customer is None:
        raise WalletAdjustmentError("not_found", "Customer not found", status=404)
    if customer.deleted_at is not None or not customer.is_active:
        raise WalletAdjustmentError(
            "inactive_customer", "This account is closed or inactive", status=409
        )

    # Locks the wallet row: the balance check below and the movement in
    # apply_transaction see the same balance, whatever else is running.
    wallet = await WalletService.get_or_create_wallet(db, user_id)
    if spec["type"] == WalletTransactionType.SPENT:
        balance = Decimal(wallet.balance or 0)
        if value > balance:
            raise WalletAdjustmentError(
                "over_balance",
                f"The wallet has only Rs {balance:,.2f}; a deduction cannot take it below zero",
            )

    transaction = await WalletService.apply_transaction(
        db,
        user_id=user_id,
        tx_type=spec["type"],
        amount=value,
        title=spec["title"]["en"],
        notes=note,
        reason=category,
    )
    adjustment = WalletAdjustment(
        user_id=user_id,
        transaction_id=transaction.transaction_id,
        category=category,
        amount=value,
        note=note,
        admin_id=admin_id,
        idempotency_key=idempotency_key or None,
    )
    db.add(adjustment)
    await db.flush()
    return AdjustmentResult(adjustment, transaction, created=True)
