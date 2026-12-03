"""
Admin Customer Wallet API — see a customer's shopping wallet and adjust it.

    GET  /admin/customers/{user_id}/wallet              balance, pending cashback, history
    POST /admin/customers/{user_id}/wallet/adjustments  super admin: add or deduct money

Anyone who may open the customer (customers:read, same branch isolation as
the profile) can see the wallet. Only a super admin can change it (owner,
2026-12-03). Rules live in app/services/wallet_adjustment_service.py.

Prefix "/admin/customers" is applied by app/api/v1/router.py.
"""
from decimal import Decimal
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from loguru import logger
from pydantic import BaseModel, Field
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.database import get_db
from app.core.dependencies import (
    BranchScope,
    inject_branch_filter,
    require_permission,
    require_roles,
)
from app.models.admin import Admin
from app.models.order import Order
from app.models.user import User
from app.models.wallet import WalletAdjustment, WalletTransaction
from app.schemas.notification import NotificationTypeEnum
from app.services import wallet_adjustment_service as adjustments
from app.services.notification_i18n import money
from app.services.notification_service import NotificationService
from app.services.order_reward_service import OrderRewardService
from app.services.wallet_service import WalletService

router = APIRouter(tags=["Admin Customer Wallet"])


async def _visible_customer(db: AsyncSession, user_id: UUID, scope: BranchScope) -> User:
    """The customer, if this admin may see them (same rule as the profile drawer)."""
    customer = await db.get(User, user_id)
    if customer is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer not found")
    if not scope.is_unscoped:
        served_here = await db.scalar(
            select(func.count(Order.order_id)).where(
                Order.user_id == user_id, Order.branch_id == scope.branch_id
            )
        )
        if not served_here:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer not found")
    return customer


def _role(admin) -> str:
    return admin.role.value if hasattr(admin.role, "value") else str(admin.role)


@router.get("/{user_id}/wallet", response_model=dict)
async def get_customer_wallet(
    user_id: UUID,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    admin: Admin = Depends(require_permission("customers", "read")),
    scope: BranchScope = Depends(inject_branch_filter),
):
    """Balance, cashback still held, and the ledger newest first (manual rows say why and who)."""
    await _visible_customer(db, user_id, scope)

    balance = await WalletService.get_balance(db, user_id)
    pending = await OrderRewardService.pending_for_user(db, user_id)
    total = await db.scalar(
        select(func.count(WalletTransaction.transaction_id)).where(
            WalletTransaction.user_id == user_id
        )
    )
    rows = (
        await db.execute(
            select(WalletTransaction, WalletAdjustment, Admin.full_name)
            .outerjoin(
                WalletAdjustment,
                WalletAdjustment.transaction_id == WalletTransaction.transaction_id,
            )
            .outerjoin(Admin, Admin.admin_id == WalletAdjustment.admin_id)
            .where(WalletTransaction.user_id == user_id)
            .order_by(WalletTransaction.created_at.desc(), WalletTransaction.transaction_id)
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).all()

    items = []
    for tx, adj, admin_name in rows:
        items.append(
            {
                "transaction_id": str(tx.transaction_id),
                "type": tx.type,
                "reason": tx.reason,
                "title": tx.title,
                "amount": float(tx.amount),
                "balance_after": float(tx.balance_after) if tx.balance_after is not None else None,
                "order_id": str(tx.order_id) if tx.order_id else None,
                "order_number": tx.order_number,
                "created_at": tx.created_at.isoformat() if tx.created_at else None,
                "adjustment": (
                    {
                        "category": adj.category,
                        "note": adj.note,
                        "admin_name": admin_name,
                        "notified": adj.notified,
                    }
                    if adj is not None
                    else None
                ),
            }
        )

    return {
        "success": True,
        "data": {
            "balance": float(balance),
            "pending_cashback": float(OrderRewardService.pending_total(pending)),
            "pending_items": pending,
            "transactions": items,
            "total": total or 0,
            "page": page,
            "page_size": page_size,
            "can_adjust": _role(admin) == "super_admin",
            "max_adjustment": float(await adjustments.max_amount(db)),
            "categories": [
                {"key": key, "label": spec["label"], "direction":
                    "deduct" if spec["type"].value == "spent" else "add"}
                for key, spec in adjustments.CATEGORIES.items()
            ],
        },
    }


class WalletAdjustmentRequest(BaseModel):
    category: Literal["promo_credit", "goodwill_credit", "correction_credit", "correction_debit"]
    amount: Decimal = Field(..., gt=0, max_digits=10, decimal_places=2)
    note: str = Field(..., min_length=3, max_length=300)
    notify: bool = True


@router.post("/{user_id}/wallet/adjustments", response_model=dict,
             status_code=status.HTTP_201_CREATED)
async def adjust_customer_wallet(
    user_id: UUID,
    body: WalletAdjustmentRequest,
    idempotency_key: str = Header(..., alias="Idempotency-Key", min_length=8, max_length=100),
    db: AsyncSession = Depends(get_db),
    admin: Admin = Depends(require_roles("super_admin")),
):
    """Add money to, or take money back from, a customer's wallet.

    The money is committed before any push is sent. A failed push never undoes
    the money; ``push_sent`` says what happened. Deductions never push.
    """
    admin_id, admin_email = admin.admin_id, admin.email  # a rollback expires ORM rows
    try:
        result = await adjustments.adjust(
            db,
            user_id=user_id,
            category=body.category,
            amount=body.amount,
            note=body.note,
            admin_id=admin_id,
            idempotency_key=idempotency_key,
        )
        await db.commit()
    except adjustments.WalletAdjustmentError as exc:
        await db.rollback()
        raise HTTPException(status_code=exc.status, detail={"code": exc.code, "message": exc.message})
    except IntegrityError:
        # Two requests with one key raced; the other one won. Return its result.
        await db.rollback()
        result = await adjustments.find_by_key(db, idempotency_key)
        if result is None:
            raise
        if (
            result.adjustment.user_id != user_id
            or result.adjustment.category != body.category
            or Decimal(result.adjustment.amount) != body.amount
        ):
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail={
                "code": "idempotency_conflict",
                "message": "This request key was already used for a different adjustment"})
    adjustment, transaction = result.adjustment, result.transaction
    # Plain values now: a rollback after a failed push expires the ORM rows.
    out = {
        "adjustment_id": str(adjustment.adjustment_id),
        "transaction_id": str(transaction.transaction_id),
        "category": adjustment.category,
        "amount": float(adjustment.amount),
        "balance_after": float(transaction.balance_after),
        "repeated": not result.created,
    }
    adjustment_id = adjustment.adjustment_id
    push_sent = bool(adjustment.notified)
    is_credit = transaction.type != "spent"
    if result.created and body.notify and is_credit:
        try:
            notification = await NotificationService.notify(
                db,
                user_id,
                template="wallet.adjustment_credit",
                type=NotificationTypeEnum.PAYMENT,
                params={"amount": money(transaction.amount)},
                reference_type="wallet",
                reference_id=transaction.transaction_id,
                data={"type": "wallet_credit", "amount": str(transaction.amount)},
            )
            push_sent = notification is not None
            if push_sent:
                await db.execute(
                    update(WalletAdjustment)
                    .where(WalletAdjustment.adjustment_id == adjustment_id)
                    .values(notified=True)
                )
                await db.commit()
        except Exception as exc:  # noqa: BLE001 -- the money is already committed
            await db.rollback()
            logger.warning(f"wallet adjustment {adjustment_id}: push failed: {exc}")
            push_sent = False

    logger.info(
        f"[admin] wallet {out['category']} Rs {out['amount']} for {user_id} by "
        f"{admin_email} (adjustment {adjustment_id}, repeated={out['repeated']})"
    )
    return {"success": True, "data": {**out, "push_sent": push_sent}}
