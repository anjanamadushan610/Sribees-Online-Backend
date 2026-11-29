"""Money and ownership invariants. Real Postgres tests roll back all fixtures."""
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.api.v1.linked_partner_wallet import AmountBody, WithdrawalBody, rollout_enabled
from app.models.partner import Partner
from app.models.partner_wallet import PartnerWallet, PartnerWalletEntry
from app.models.user import User
from app.models.wallet import Wallet
from app.services.partner_wallet_service import PartnerWalletService as Service
from app.services.partner_wallet_service import money
from app.services.referral_service import ReferralError, ReferralService
from tests.conftest import requires_db


@pytest.mark.asyncio
async def test_admin_upgrade_requires_super_admin_and_explicit_consent(monkeypatch):
    from unittest.mock import AsyncMock

    import httpx
    from fastapi import FastAPI

    from app.api.v1.linked_partner_wallet import router
    from app.config.database import get_db
    from app.config.redis import get_redis
    from app.core.dependencies import get_current_admin
    from app.models.admin import AdminRole

    app = FastAPI()
    app.include_router(router)
    db = AsyncMock()
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_redis] = lambda: AsyncMock()
    role = AdminRole.CUSTOMER_SUPPORT
    app.dependency_overrides[get_current_admin] = lambda: SimpleNamespace(role=role, admin_id=uuid4())
    monkeypatch.setenv('LINKED_PARTNER_WALLET_ENABLED', 'true')
    monkeypatch.setenv('PARTNER_WALLET_FINANCE_READY', 'true')
    upgrade = AsyncMock()
    monkeypatch.setattr(Service, 'admin_upgrade', upgrade)
    payload = {'note': 'Test ticket, identity verified',
               'customer_consent_confirmed': True}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        response = await client.post(f'/admin/partners/customers/{uuid4()}/upgrade', json=payload)
        assert response.status_code == 403
        role = AdminRole.SUPER_ADMIN
        payload['customer_consent_confirmed'] = False
        response = await client.post(f'/admin/partners/customers/{uuid4()}/upgrade', json=payload)
        assert response.status_code == 422
    upgrade.assert_not_awaited()
    db.commit.assert_not_awaited()


@requires_db
@pytest.mark.asyncio
async def test_admin_upgrade_preserves_referrals_and_initializes_wallet(money_db):
    import secrets

    from app.core.security import verify_password
    from app.models.partner_wallet import PartnerApplication

    db, user = money_db
    friend = User(email=f'{uuid4().hex}@example.test', full_name='Referral test', referred_by_user_id=user.user_id)
    db.add(friend)
    await db.flush()
    password = secrets.token_urlsafe(20)
    admin_id = uuid4()
    partner = await Service.admin_upgrade(db, user.user_id, admin_id, password, note='Support test request')
    await db.refresh(friend)
    application = await db.scalar(select(PartnerApplication).where(PartnerApplication.user_id == user.user_id))
    assert partner.user_id == user.user_id
    assert partner.role == 'partner'
    assert partner.parent_partner_id is None
    assert partner.referral_code == user.referral_code
    assert friend.referred_by_user_id is None
    assert friend.referred_by_partner_id == partner.partner_id
    assert verify_password(password, partner.password_hash)
    assert application.status == 'approved' and application.decision_by == admin_id
    assert 'customer consent confirmed' in application.decision_note
    assert application.password_hash is None
    assert await db.scalar(select(PartnerWallet.balance).where(PartnerWallet.partner_id == partner.partner_id)) == 0
    assert await db.scalar(select(Wallet.balance).where(Wallet.user_id == user.user_id)) == 100
    with pytest.raises(HTTPException) as duplicate:
        await Service.admin_upgrade(db, user.user_id, admin_id, password, note='Retry')
    assert duplicate.value.status_code == 409


@requires_db
@pytest.mark.asyncio
async def test_admin_upgrade_approves_pending_request_with_explicit_portal_password(money_db):
    import secrets

    from app.core.security import verify_password

    db, user = money_db
    application = await Service.apply(db, user.user_id, secrets.token_urlsafe(20))
    password = secrets.token_urlsafe(20)
    partner = await Service.admin_upgrade(db, user.user_id, uuid4(), password, note='Verified request')
    assert application.status == 'approved'
    assert verify_password(password, partner.password_hash)


@requires_db
@pytest.mark.asyncio
async def test_failed_admin_upgrade_rolls_back_new_code_and_application(money_db):
    import secrets

    from app.models.partner_wallet import PartnerApplication

    db, user = money_db
    user.referral_code = None
    await db.flush()
    with pytest.raises(HTTPException):
        async with db.begin_nested():
            await Service.admin_upgrade(db, user.user_id, uuid4(), secrets.token_urlsafe(20),
                                        master_id=uuid4(), note='Invalid master test')
    await db.refresh(user)
    assert user.referral_code is None
    assert await db.scalar(select(PartnerApplication).where(PartnerApplication.user_id == user.user_id)) is None
    assert await Service.linked(db, user.user_id, active=False) is None


def test_invalid_money_and_reverse_payload_are_rejected():
    for invalid in ['0', '-1', 'NaN', 'Infinity', '1.001', '1000000000']:
        with pytest.raises(HTTPException):
            money(invalid)
    assert money('10.50') == Decimal('10.50')
    with pytest.raises(ValidationError):
        AmountBody(request_id=uuid4(), amount='10', direction='sribees_to_partner')


def test_rollout_is_closed_by_default(monkeypatch):
    monkeypatch.delenv('LINKED_PARTNER_WALLET_ENABLED', raising=False)
    with pytest.raises(HTTPException) as error:
        rollout_enabled()
    assert error.value.status_code == 404


@pytest.fixture
async def money_db(db_schema):
    from app.config.settings import settings
    engine = create_async_engine(settings.async_database_url, poolclass=NullPool)
    async with engine.connect() as connection:
        outer = await connection.begin()
        async with AsyncSession(bind=connection, expire_on_commit=False, join_transaction_mode='create_savepoint') as db:
            suffix = uuid4().hex[:8]
            user = User(email=f'{suffix}@example.test', full_name='Kamal Test', referral_code=f'T{suffix}',
                        is_active=True, is_verified=True, is_blocked=False)
            db.add(user)
            await db.flush()
            db.add(Wallet(user_id=user.user_id, balance=Decimal('100.00')))
            await db.flush()
            yield db, user
        await outer.rollback()
    await engine.dispose()


async def linked_partner(db, user):
    partner = Partner(user_id=user.user_id, role='partner', email=user.email, full_name=user.full_name,
                      password_hash='unused-test-hash', referral_code=user.referral_code, is_active=True)
    db.add(partner)
    await db.flush()
    db.add(PartnerWallet(partner_id=partner.partner_id, balance=Decimal('100.00')))
    await db.flush()
    return partner


@requires_db
@pytest.mark.asyncio
async def test_only_approved_upgrade_preserves_code_customers_and_old_credit(money_db):
    db, user = money_db
    friend = User(email=f'{uuid4().hex}@example.test', full_name='Friend', referred_by_user_id=user.user_id)
    db.add(friend)
    await db.flush()
    code = user.referral_code
    application = await Service.apply(db, user.user_id, 'test-application-password')
    assert await Service.linked(db, user.user_id) is None
    partner = await Service.decide_application(db, application.application_id, uuid4(), True)
    await db.refresh(friend)
    assert partner.user_id == user.user_id
    assert partner.role == 'partner'  # no assigned master does NOT grant recruitment
    assert partner.referral_code == code == user.referral_code
    assert friend.referred_by_partner_id == partner.partner_id
    assert friend.referred_by_user_id is None
    assert await db.scalar(select(Wallet.balance).where(Wallet.user_id == user.user_id)) == Decimal('100.00')
    with pytest.raises(HTTPException):
        await Service.decide_application(db, application.application_id, uuid4(), True)
    with pytest.raises(ReferralError):
        await ReferralService.bind_referrer(db, user, code, commit=False)


@requires_db
@pytest.mark.asyncio
async def test_one_way_transfer_is_atomic_idempotent_and_cannot_overspend(money_db):
    db, user = money_db
    partner = await linked_partner(db, user)
    request_id = uuid4()
    await Service.transfer_to_shopping(db, partner, Decimal('30.00'), request_id)
    await Service.transfer_to_shopping(db, partner, Decimal('30.00'), request_id)
    assert await db.scalar(select(Wallet.balance).where(Wallet.user_id == user.user_id)) == Decimal('130.00')
    assert await db.scalar(select(PartnerWallet.balance).where(PartnerWallet.partner_id == partner.partner_id)) == Decimal('70.00')
    with pytest.raises(HTTPException):
        await Service.transfer_to_shopping(db, partner, Decimal('31.00'), request_id)
    with pytest.raises(HTTPException):
        await Service.transfer_to_shopping(db, partner, Decimal('71.00'), uuid4())


@requires_db
@pytest.mark.asyncio
async def test_withdrawal_reserves_money_and_rejection_releases_once(money_db):
    db, user = money_db
    partner = await linked_partner(db, user)
    body = WithdrawalBody(request_id=uuid4(), amount='90.00', bank_name='Test Bank', branch_name='Test',
                          account_name='Kamal Test', account_number='123456')
    withdrawal = await Service.withdraw(db, partner, body)
    assert (await Service.withdraw(db, partner, body)).withdrawal_id == withdrawal.withdrawal_id
    with pytest.raises(HTTPException):
        await Service.transfer_to_shopping(db, partner, Decimal('11.00'), uuid4())
    await Service.decide_withdrawal(db, withdrawal.withdrawal_id, uuid4(), False, None, 'Rejected test')
    assert await db.scalar(select(PartnerWallet.balance).where(PartnerWallet.partner_id == partner.partner_id)) == Decimal('100.00')
    with pytest.raises(HTTPException):
        await Service.decide_withdrawal(db, withdrawal.withdrawal_id, uuid4(), False, None, 'Retry')


@requires_db
@pytest.mark.asyncio
async def test_paid_withdrawal_does_not_debit_twice_and_requires_bank_reference(money_db):
    db, user = money_db
    partner = await linked_partner(db, user)
    row = await Service.withdraw(db, partner, WithdrawalBody(request_id=uuid4(), amount='20.00',
        bank_name='Test', branch_name='Test', account_name='Test', account_number='123456'))
    with pytest.raises(HTTPException):
        await Service.decide_withdrawal(db, row.withdrawal_id, uuid4(), True, '', None)
    await Service.decide_withdrawal(db, row.withdrawal_id, uuid4(), True, 'test-bank-reference', None)
    assert await db.scalar(select(PartnerWallet.balance).where(PartnerWallet.partner_id == partner.partner_id)) == Decimal('80.00')
    assert row.status == 'paid'


@requires_db
@pytest.mark.asyncio
async def test_partner_clawback_never_debits_shopping_credit(money_db):
    db, user = money_db
    partner = await linked_partner(db, user)
    wallet = await Service.wallet_lock(db, partner.partner_id)
    commission = SimpleNamespace(commission_id=uuid4(), beneficiary_partner_id=partner.partner_id, amount=Decimal('25.00'))
    await Service.entry(db, wallet, f'commission:{commission.commission_id}', 'commission', Decimal('30.00'))
    await Service.adjust_commission(db, commission, Decimal('5.00'))
    await Service.adjust_commission(db, commission, Decimal('5.00'))
    assert wallet.balance == Decimal('125.00')
    assert await db.scalar(select(Wallet.balance).where(Wallet.user_id == user.user_id)) == Decimal('100.00')
    entries = (await db.execute(select(PartnerWalletEntry).where(PartnerWalletEntry.partner_id == partner.partner_id))).scalars().all()
    assert len(entries) == 2


@requires_db
@pytest.mark.asyncio
async def test_failed_shopping_credit_rolls_back_partner_debit(money_db, monkeypatch):
    from app.services.wallet_service import WalletService
    db, user = money_db
    partner = await linked_partner(db, user)

    async def fail_credit(*args, **kwargs):
        raise RuntimeError('Simulated shopping ledger failure')

    monkeypatch.setattr(WalletService, 'apply_transaction', fail_credit)
    with pytest.raises(RuntimeError):
        async with db.begin_nested():
            await Service.transfer_to_shopping(db, partner, Decimal('30.00'), uuid4())
    assert await db.scalar(select(PartnerWallet.balance).where(PartnerWallet.partner_id == partner.partner_id)) == Decimal('100.00')
    assert await db.scalar(select(Wallet.balance).where(Wallet.user_id == user.user_id)) == Decimal('100.00')


@requires_db
@pytest.mark.asyncio
async def test_upgrade_moves_unpaid_commissions_but_never_paid_shopping_credit(money_db):
    from datetime import datetime, timedelta, timezone

    from app.models.order import Order
    from app.models.referral import ReferralCommission
    db, user = money_db
    commissions = []
    for status in ['pending', 'claimable', 'paid']:
        order = Order(user_id=user.user_id, order_number=f'TEST-{uuid4().hex}', subtotal=1000, total_amount=1000, status='delivered')
        db.add(order)
        await db.flush()
        row = ReferralCommission(order_id=order.order_id, beneficiary_user_id=user.user_id,
            source_user_id=user.user_id, level=1, rate_percentage=3, order_subtotal=1000, amount=30,
            status=status, claimable_at=datetime.now(timezone.utc) + timedelta(days=1 if status == 'pending' else -1))
        db.add(row)
        commissions.append(row)
    await db.flush()
    application = await Service.apply(db, user.user_id, 'test-password-for-application')
    partner = await Service.decide_application(db, application.application_id, uuid4(), True)
    for row in commissions:
        await db.refresh(row)
    assert commissions[0].beneficiary_partner_id == partner.partner_id
    assert commissions[0].status == 'pending'
    assert commissions[1].beneficiary_partner_id == partner.partner_id
    assert commissions[1].status == 'paid'
    assert commissions[2].beneficiary_user_id == user.user_id
    assert await db.scalar(select(PartnerWallet.balance).where(PartnerWallet.partner_id == partner.partner_id)) == Decimal('30.00')
    assert await db.scalar(select(Wallet.balance).where(Wallet.user_id == user.user_id)) == Decimal('100.00')
    assert await Service.credit_available(db, partner.partner_id) == 0


@requires_db
@pytest.mark.asyncio
async def test_two_concurrent_transfers_cannot_spend_same_balance(db_schema, monkeypatch):
    import asyncio

    from sqlalchemy import delete
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.config.settings import settings
    from app.models.wallet import WalletTransaction
    engine = create_async_engine(settings.async_database_url, poolclass=NullPool)
    if 'test' not in (engine.url.database or '').lower():
        await engine.dispose()
        pytest.skip('Concurrent committed fixtures run only on an explicitly named test database')
    monkeypatch.setattr(settings, 'finance_outbox_enabled', False)
    session = async_sessionmaker(engine, expire_on_commit=False)
    user_id, partner_id = uuid4(), uuid4()
    try:
        async with session() as db:
            db.add(User(user_id=user_id, full_name='Concurrent Test', email=f'{user_id}@example.test', is_active=True))
            await db.flush()
            db.add(Partner(partner_id=partner_id, user_id=user_id, role='partner', email=f'{user_id}@example.test', full_name='Test', password_hash='unused'))
            await db.flush()
            db.add(PartnerWallet(partner_id=partner_id, balance=100))
            db.add(Wallet(user_id=user_id, balance=100))
            await db.commit()

        async def transfer():
            async with session() as db:
                try:
                    partner = await db.get(Partner, partner_id)
                    await Service.transfer_to_shopping(db, partner, Decimal('70.00'), uuid4())
                    await db.commit()
                    return True
                except HTTPException:
                    await db.rollback()
                    return False

        assert sorted(await asyncio.gather(transfer(), transfer())) == [False, True]
        async with session() as db:
            assert await db.scalar(select(PartnerWallet.balance).where(PartnerWallet.partner_id == partner_id)) == Decimal('30.00')
            assert await db.scalar(select(Wallet.balance).where(Wallet.user_id == user_id)) == Decimal('170.00')
    finally:
        async with session() as db:
            await db.execute(delete(PartnerWalletEntry).where(PartnerWalletEntry.partner_id == partner_id))
            await db.execute(delete(WalletTransaction).where(WalletTransaction.user_id == user_id))
            await db.execute(delete(PartnerWallet).where(PartnerWallet.partner_id == partner_id))
            await db.execute(delete(Partner).where(Partner.partner_id == partner_id))
            await db.execute(delete(Wallet).where(Wallet.user_id == user_id))
            await db.execute(delete(User).where(User.user_id == user_id))
            await db.commit()
        await engine.dispose()


@pytest.mark.asyncio
async def test_normal_partner_without_a_master_still_cannot_recruit():
    from app.api.v1.partner import recruit_partner
    from app.schemas.partner import PartnerCreateRequest
    body = PartnerCreateRequest(email='new@example.com', password='test-password', full_name='Test Recruit')
    with pytest.raises(HTTPException) as error:
        await recruit_partner(body, db=None, partner=SimpleNamespace(role='partner', parent_partner_id=None))
    assert error.value.status_code == 403


@pytest.mark.asyncio
async def test_master_cannot_bypass_super_admin_approval_when_rollout_enabled(monkeypatch):
    from app.api.v1.partner import recruit_partner
    from app.schemas.partner import PartnerCreateRequest
    monkeypatch.setenv('LINKED_PARTNER_WALLET_ENABLED', 'true')
    body = PartnerCreateRequest(email='new@example.com', password='test-password', full_name='Test Recruit')
    with pytest.raises(HTTPException) as error:
        await recruit_partner(body, db=None, partner=SimpleNamespace(role='master_partner', parent_partner_id=None))
    assert error.value.status_code == 409


@requires_db
@pytest.mark.asyncio
async def test_old_order_replay_after_upgrade_cannot_generate_a_second_cash_commission(money_db, monkeypatch):
    from unittest.mock import AsyncMock

    from app.models.order import Order
    from app.models.referral import ReferralCommission
    db, user = money_db
    friend = User(email=f'{uuid4().hex}@example.test', full_name='Old Customer', referred_by_user_id=user.user_id)
    db.add(friend)
    await db.flush()
    order = Order(user_id=friend.user_id, order_number=f'TEST-{uuid4().hex}', subtotal=1000, total_amount=1000, status='delivered')
    db.add(order)
    await db.flush()
    db.add(ReferralCommission(order_id=order.order_id, source_user_id=friend.user_id, beneficiary_user_id=user.user_id,
        level=1, rate_percentage=3, order_subtotal=1000, amount=30, status='paid'))
    await db.flush()
    application = await Service.apply(db, user.user_id, 'test-password-for-application')
    await Service.decide_application(db, application.application_id, uuid4(), True)
    sale_lines = AsyncMock(side_effect=AssertionError('An old order must not be re-priced or re-accrued'))
    monkeypatch.setattr(ReferralService, '_sale_lines', sale_lines)
    assert await ReferralService.accrue_for_order(db, order) == []
    sale_lines.assert_not_called()
    assert await db.scalar(select(Wallet.balance).where(Wallet.user_id == user.user_id)) == Decimal('100.00')


@requires_db
@pytest.mark.asyncio
async def test_open_return_cannot_be_cashed_out_and_rejection_releases_it_once(money_db):
    from datetime import datetime, timedelta, timezone

    from app.models.order import Order
    from app.models.referral import ReferralCommission
    db, user = money_db
    partner = await linked_partner(db, user)
    order = Order(user_id=user.user_id, order_number=f'TEST-{uuid4().hex}', subtotal=1000,
                  total_amount=1000, status='return_requested')
    db.add(order)
    await db.flush()
    db.add(ReferralCommission(order_id=order.order_id, beneficiary_partner_id=partner.partner_id,
        source_user_id=user.user_id, level=1, rate_percentage=3, order_subtotal=1000, amount=30,
        status='claimable', claimable_at=datetime.now(timezone.utc) - timedelta(days=1)))
    await db.flush()
    assert await Service.credit_available(db, partner.partner_id) == 0
    assert (await Service.snapshot(db, partner))['pendingCommission'] == '30.00'
    order.status = 'return_rejected'
    await db.flush()
    assert await Service.credit_available(db, partner.partner_id) == 1
    assert await Service.credit_available(db, partner.partner_id) == 0
    assert await db.scalar(select(PartnerWallet.balance).where(PartnerWallet.partner_id == partner.partner_id)) == Decimal('130.00')


@requires_db
@pytest.mark.asyncio
async def test_finance_transfer_has_both_sides_and_stable_identity(money_db, monkeypatch):
    from app.config.settings import settings
    from app.models.finance_outbox import FinanceOutbox

    monkeypatch.setattr(settings, 'finance_outbox_enabled', True)
    db, user = money_db
    partner = await linked_partner(db, user)
    request_id = uuid4()
    await Service.transfer_to_shopping(db, partner, Decimal('30.00'), request_id)
    await db.flush()
    events = list((await db.scalars(select(FinanceOutbox))).all())
    shopping = [e.payload for e in events if e.event_type == 'wallet.movement'
                and e.payload.get('partner_transfer_id') == str(request_id)]
    assert len(shopping) == 1
    assert shopping[0]['partner_id'] == str(partner.partner_id)
    assert shopping[0]['amount'] == '30.00'
    partner_side = [e.payload for e in events if e.event_type == 'partner.wallet.movement'
                    and e.payload.get('reference') == f'shopping:{request_id}']
    assert len(partner_side) == 1
    assert partner_side[0]['amount'] == '-30.00'
    await Service.transfer_to_shopping(db, partner, Decimal('30.00'), request_id)
    await db.flush()
    assert len(list((await db.scalars(select(FinanceOutbox))).all())) == len(events)


@requires_db
@pytest.mark.asyncio
async def test_export_real_partner_lifecycle_for_finance_consumer(money_db, monkeypatch, capsys):
    """Export synthetic, rolled-back producer events for the other service's CI."""
    import json
    from datetime import datetime, timedelta, timezone
    from pathlib import Path

    from app.config.settings import settings
    from app.models.finance_outbox import FinanceOutbox
    from app.models.order import Order
    from app.models.referral import ReferralCommission

    monkeypatch.setattr(settings, 'finance_outbox_enabled', True)
    db, user = money_db
    partner = await linked_partner(db, user)
    wallet = await Service.wallet_lock(db, partner.partner_id)
    wallet.balance = Decimal('0.00')
    order = Order(user_id=user.user_id, order_number=f'CONTRACT-{uuid4().hex}',
                  subtotal=1000, total_amount=1000, status='delivered')
    db.add(order)
    await db.flush()
    commission = ReferralCommission(order_id=order.order_id, beneficiary_partner_id=partner.partner_id,
        source_user_id=user.user_id, level=1, rate_percentage=10, order_subtotal=1000,
        amount=100, status='claimable', claimable_at=datetime.now(timezone.utc) - timedelta(days=1))
    db.add(commission)
    await db.flush()
    assert await Service.credit_available(db, partner.partner_id) == 1
    transfer_id = uuid4()
    await Service.transfer_to_shopping(db, partner, Decimal('30.00'), transfer_id)
    rejected = await Service.withdraw(db, partner, WithdrawalBody(request_id=uuid4(), amount='20.00',
        bank_name='Synthetic Test Bank', branch_name='Test', account_name='Test', account_number='000000'))
    await Service.decide_withdrawal(db, rejected.withdrawal_id, uuid4(), False, None, 'Contract test')
    paid = await Service.withdraw(db, partner, WithdrawalBody(request_id=uuid4(), amount='10.00',
        bank_name='Synthetic Test Bank', branch_name='Test', account_name='Test', account_number='000000'))
    await Service.decide_withdrawal(db, paid.withdrawal_id, uuid4(), True, 'CONTRACT-PAID-10', None)
    commission.amount = Decimal('85.00')
    await Service.adjust_commission(db, commission, Decimal('15.00'))
    await db.flush()
    all_events = list((await db.scalars(select(FinanceOutbox).order_by(FinanceOutbox.seq))).all())
    events = [e for e in all_events if (
        e.event_type.startswith('partner.') and e.aggregate_id == partner.partner_id
        or e.event_type == 'commission.changed' and e.payload.get('commission_id') == str(commission.commission_id)
        or e.event_type == 'wallet.movement' and e.payload.get('partner_transfer_id') == str(transfer_id))]
    assert len(events) == 11
    assert all(e.payload['settlement_mode'] == 'partner_wallet'
               for e in events if e.event_type == 'commission.changed')
    assert wallet.balance == Decimal('45.00')
    assert await db.scalar(select(Wallet.balance).where(Wallet.user_id == user.user_id)) == Decimal('130.00')
    bundle = {'description': 'Synthetic Online producer events; no real customers, bank details or secrets',
        'partner_id': str(partner.partner_id), 'withdrawal_id': str(paid.withdrawal_id),
        'events': [{'seq': e.seq, 'event_id': str(e.event_id), 'type': e.event_type,
            'aggregate_id': str(e.aggregate_id) if e.aggregate_id else None,
            'occurred_at': e.occurred_at.isoformat(), 'payload': e.payload} for e in events],
        'expected': {'available': '45.00', 'reserved': '0.00', 'shopping_credit': '30.00',
                     'commission_expense': '85.00', 'bank_clearing': '10.00', 'transfer_clearing': '0.00'}}
    target = Path('reports/online-partner-contract.json')
    target.parent.mkdir(exist_ok=True)
    target.write_text(json.dumps(bundle, indent=2) + '\n')
    # Only this synthetic fixture: permit cross-service verification when artifact quota is full.
    with capsys.disabled():
        print('ONLINE_PARTNER_CONTRACT=' + json.dumps(bundle, separators=(',', ':')))


@requires_db
@pytest.mark.asyncio
async def test_promoted_master_keeps_customer_wallet_and_can_receive_a_new_partner(money_db):
    import secrets

    from sqlalchemy import func

    from app.services.audit_service import AuditLog
    from app.services.partner_service import PartnerService

    PartnerWalletService = Service
    db, user = money_db
    parent = Partner(email=f'{uuid4().hex}@example.test', full_name='Master A', role='master_partner', password_hash=secrets.token_urlsafe(32), is_active=True)
    db.add(parent)
    await db.flush()
    promoted = Partner(user_id=user.user_id, email=user.email, full_name=user.full_name, role='partner', parent_partner_id=parent.partner_id, referral_code=user.referral_code, password_hash=secrets.token_urlsafe(32), is_active=True)
    db.add(promoted)
    await db.flush()
    wallet = PartnerWallet(partner_id=promoted.partner_id, balance=Decimal('123.45'))
    customer = User(email=f'{uuid4().hex}@example.test', full_name='Existing customer', referred_by_partner_id=promoted.partner_id)
    db.add_all([wallet, customer])
    await db.flush()
    original_hash = promoted.password_hash
    original_code = promoted.referral_code
    admin_id = uuid4()
    await PartnerService.promote_to_master(db, promoted.partner_id, admin_id, 'Super Admin approved promotion')
    await PartnerService.promote_to_master(db, promoted.partner_id, admin_id, 'Retry approved promotion')
    await db.refresh(customer)
    await db.refresh(wallet)
    assert promoted.role == 'master_partner' and promoted.parent_partner_id == parent.partner_id
    assert promoted.referral_code == original_code and promoted.password_hash == original_hash
    assert customer.referred_by_partner_id == promoted.partner_id and wallet.balance == Decimal('123.45')
    count = await db.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.target_id == promoted.partner_id, AuditLog.action == 'partner.promote_to_master'))
    assert count == 1

    # A promoted Master may have an upline and still be assigned new Partners.
    new_user = User(email=f'{uuid4().hex}@example.test', full_name='New Partner C', referral_code=f'T{uuid4().hex[:8]}', is_active=True)
    db.add(new_user)
    await db.flush()
    application = await PartnerWalletService.apply(db, new_user.user_id, secrets.token_urlsafe(24))
    child = await PartnerWalletService.decide_application(db, application.application_id, admin_id, True, promoted.partner_id, 'Approved test Partner')
    assert child.role == 'partner' and child.parent_partner_id == promoted.partner_id


@requires_db
@pytest.mark.asyncio
async def test_browser_team_invitation_checks_contact_and_is_consumed_once(money_db):
    import hashlib
    import secrets
    from datetime import datetime, timedelta, timezone

    from app.api.v1.linked_partner_wallet import (
        AcceptTeamInvitationBody,
        TeamInvitationToken,
        accept_team_invitation,
        inspect_team_invitation,
        team_contact_stamp,
    )
    from app.models.partner_wallet import PartnerTeamInvitation

    db, user = money_db
    master = Partner(
        email=f'{uuid4().hex}@example.test', full_name='Test Master',
        role='master_partner', password_hash=secrets.token_urlsafe(32), is_active=True,
    )
    db.add(master)
    await db.flush()
    token = secrets.token_urlsafe(32)
    original_email = user.email
    invitation = PartnerTeamInvitation(
        master_id=master.partner_id, user_id=user.user_id, channel='email',
        token_hash=hashlib.sha256(token.encode()).hexdigest(),
        contact_stamp=team_contact_stamp(token, original_email),
        contact_hint='x***@example.test', delivery_state='sent',
        expires_at=datetime.now(timezone.utc) + timedelta(hours=24),
    )
    db.add(invitation)
    await db.flush()
    review = TeamInvitationToken(token=token)
    assert (await inspect_team_invitation(review, db=db))['data']['masterName'] == 'Test Master'

    user.email = f'{uuid4().hex}@example.test'
    await db.flush()
    with pytest.raises(HTTPException) as changed:
        await inspect_team_invitation(review, db=db)
    assert changed.value.status_code == 404
    user.email = original_email
    await db.flush()

    body = AcceptTeamInvitationBody(token=token, password=secrets.token_urlsafe(20))
    result = await accept_team_invitation(body, db=db)
    assert result['data']['masterPartnerId'] == str(master.partner_id)
    assert invitation.accepted_at is not None
    with pytest.raises(HTTPException) as reused:
        await accept_team_invitation(body, db=db)
    assert reused.value.status_code == 404


@pytest.mark.asyncio
async def test_portal_application_requires_an_unused_email_link(monkeypatch):
    import hashlib
    from unittest.mock import AsyncMock, Mock

    from app.api.v1.linked_partner_wallet import (
        PortalApplicationBody,
        portal_application_key,
        submit_portal_application,
    )

    user = SimpleNamespace(user_id=uuid4(), email="customer@example.com")
    email_hash = hashlib.sha256(user.email.encode()).hexdigest()
    token = "t" * 43
    stored = f"{user.user_id}:{email_hash}"
    redis = AsyncMock()
    redis.get.side_effect = [stored, stored, None]
    redis.exists.return_value = True
    redis.getdel.return_value = stored
    user_lock = AsyncMock(return_value=user)
    apply = AsyncMock(return_value=SimpleNamespace(status="pending"))
    monkeypatch.setattr(Service, "user_lock", user_lock)
    monkeypatch.setattr(Service, "apply", apply)
    db = AsyncMock()
    db.execute.return_value = Mock(scalar_one_or_none=Mock(return_value=None))
    body = PortalApplicationBody(token=token, password="portal-test-password")

    user.email = "changed@example.com"
    with pytest.raises(HTTPException) as changed:
        await submit_portal_application(body, db, redis)
    assert changed.value.status_code == 400
    user.email = "customer@example.com"
    result = await submit_portal_application(body, db, redis)
    assert result["data"] == {"status": "pending", "alreadyPending": False}
    redis.getdel.assert_awaited_once_with(portal_application_key(token))
    with pytest.raises(HTTPException) as replayed:
        await submit_portal_application(body, db, redis)
    assert replayed.value.status_code == 400
    apply.assert_awaited_once_with(db, user.user_id, "portal-test-password")
    db.commit.assert_awaited_once()


@requires_db
@pytest.mark.asyncio
async def test_portal_application_creates_a_pending_application_for_a_new_email(money_db):
    from unittest.mock import AsyncMock

    from app.api.v1.linked_partner_wallet import (
        PortalApplicationBody,
        submit_portal_application,
    )
    from app.core.security import verify_password
    from app.models.partner_wallet import PartnerApplication

    db, _ = money_db
    email = f"{uuid4().hex}@example.com"
    redis = AsyncMock()
    redis.get.return_value = f"new:{email}"
    redis.exists.return_value = True
    redis.getdel.return_value = f"new:{email}"
    body = PortalApplicationBody(token="t" * 43, full_name="New Applicant", password="test-partner-password")

    result = await submit_portal_application(body, db, redis)
    user = await db.scalar(select(User).where(User.email == email))
    assert user.full_name == "New Applicant"
    application = await db.scalar(select(PartnerApplication).where(PartnerApplication.user_id == user.user_id))
    assert result["data"]["status"] == application.status == "pending"
    assert await Service.linked(db, user.user_id, active=False) is None
    assert verify_password("test-partner-password", application.password_hash)
