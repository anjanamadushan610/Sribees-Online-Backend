"""Linked Partner Wallet, customer upgrades, and partner withdrawals."""
import hashlib
import hmac
import html
import os
import secrets
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, EmailStr, Field, SecretStr, field_validator
from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.database import get_db
from app.config.redis import get_redis
from app.core.dependencies import (
    get_client_ip,
    get_current_partner,
    get_current_user,
    require_super_admin,
)
from app.models.partner import Partner
from app.models.partner_wallet import (
    PartnerApplication,
    PartnerTeamInvitation,
    PartnerWithdrawal,
)
from app.models.user import User
from app.services.partner_wallet_service import PartnerWalletService as Service
from app.services.partner_wallet_service import withdrawal_json


def rollout_enabled():
    from app.services.finance_outbox import enabled as finance_enabled
    if os.getenv('LINKED_PARTNER_WALLET_ENABLED', 'false').lower() != 'true':
        raise HTTPException(404, 'Partner Wallet is not available yet.')
    if finance_enabled() and os.getenv('PARTNER_WALLET_FINANCE_READY', 'false').lower() != 'true':
        raise HTTPException(409, 'Partner Wallet finance integration is awaiting approval.')


router = APIRouter(tags=['Partner Wallet'])


class Body(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)


class ApplicationBody(Body):
    password: SecretStr = Field(min_length=8, max_length=128)

    @field_validator('password')
    @classmethod
    def nonblank_password(cls, value):
        if not value.get_secret_value().strip():
            raise ValueError('Password cannot be blank.')
        return value


class TeamInvitationBody(Body):
    channel: Literal['email', 'sms']
    contact: str = Field(min_length=1, max_length=254)


class TeamInvitationToken(Body):
    token: str = Field(pattern=r'^[A-Za-z0-9_-]{43}$')


class AcceptTeamInvitationBody(ApplicationBody, TeamInvitationToken):
    pass


class PortalApplicationEmail(Body):
    email: EmailStr = Field(max_length=254)
    language: Literal['en', 'si'] = 'en'


class PortalApplicationBody(ApplicationBody, TeamInvitationToken):
    full_name: str | None = Field(None, min_length=1, max_length=100)


class ApplicationDecision(Body):
    decision: Literal['approve', 'reject']
    master_partner_id: UUID | None = None
    note: str | None = Field(None, max_length=500)


class AdminUpgradeBody(Body):
    invitation_channel: Literal['email', 'sms'] = 'email'
    master_partner_id: UUID | None = None
    customer_consent_confirmed: Literal[True]
    note: str = Field(min_length=1, max_length=400)


class MasterUpgradeBody(Body):
    customer_consent_confirmed: Literal[True]


class ResendInvitationBody(Body):
    invitation_channel: Literal['email', 'sms']


class AmountBody(Body):
    request_id: UUID
    amount: Decimal = Field(gt=0, max_digits=11, decimal_places=2, allow_inf_nan=False)


class WithdrawalBody(AmountBody):
    bank_name: str = Field(min_length=1, max_length=120)
    branch_name: str = Field(min_length=1, max_length=120)
    account_name: str = Field(min_length=1, max_length=150)
    account_number: str = Field(min_length=3, max_length=40)

    @field_validator('account_number')
    @classmethod
    def account_characters(cls, value):
        if sum(c.isdigit() for c in value) < 3 or not all(c.isdigit() or c in ' -' for c in value):
            raise ValueError('Enter a valid account number.')
        return value


class WithdrawalDecision(Body):
    decision: Literal['paid', 'reject']
    payment_reference: str | None = Field(None, max_length=160)
    note: str | None = Field(None, max_length=500)


def application_json(row):
    return {'id': str(row.application_id), 'userId': str(row.user_id), 'status': row.status,
        'note': row.decision_note, 'date': row.created_at.isoformat()}


def partner_json(partner):
    return {'id': str(partner.partner_id), 'role': partner.role, 'code': partner.referral_code,
        'active': partner.is_active, 'masterPartnerId': str(partner.parent_partner_id) if partner.parent_partner_id else None}


async def linked_or_404(db, user):
    partner = await Service.linked(db, user.user_id)
    if partner is None:
        raise HTTPException(404, 'This account is not linked to a Partner account.')
    return partner


@router.get('/wallet/partner')
async def customer_wallet(db: AsyncSession = Depends(get_db), user=Depends(get_current_user), ready=Depends(rollout_enabled)):
    partner = await Service.linked(db, user.user_id, active=False)
    app = (await db.execute(select(PartnerApplication).where(PartnerApplication.user_id == user.user_id))).scalar_one_or_none()
    data = {'partner': partner_json(partner) if partner else None, 'application': application_json(app) if app else None}
    if partner and partner.is_active:
        data['wallet'] = await Service.snapshot(db, partner)
    await db.commit()
    return {'success': True, 'data': data}


@router.post('/wallet/partner/apply')
async def apply(body: ApplicationBody, db: AsyncSession = Depends(get_db), user=Depends(get_current_user), ready=Depends(rollout_enabled)):
    row = await Service.apply(db, user.user_id, body.password.get_secret_value())
    await db.commit()
    return {'success': True, 'data': application_json(row)}


def portal_application_key(token: str) -> str:
    return f'partner:application:token:{hashlib.sha256(token.encode()).hexdigest()}'


async def send_application_email(email: str, url: str, language: str) -> None:
    from loguru import logger

    from app.services.email_sender import EmailSendError, send_email

    if language == 'si':
        subject = 'Sribees Partner අයදුම්පත තහවුරු කරන්න'
        action = 'අයදුම්පත සම්පූර්ණ කරන්න'
        expires = 'මෙම සබැඳිය මිනිත්තු 30ක් වලංගුයි.'
    else:
        subject = 'Verify your Sribees Partner application'
        action = 'Complete your application'
        expires = 'This link expires in 30 minutes.'

    try:
        await send_email(
            email, subject, f'{action}: {url}\n\n{expires}',
            f'<h1>{subject}</h1><p><a href="{html.escape(url, quote=True)}">{action}</a></p><p>{expires}</p>',
        )
    except EmailSendError:
        logger.warning('Could not send Partner application verification email.')


@router.post('/partner/auth/application/request')
async def request_portal_application(
    body: PortalApplicationEmail, request: Request, background: BackgroundTasks,
    db: AsyncSession = Depends(get_db), redis: Redis = Depends(get_redis),
    ready=Depends(rollout_enabled),
):
    from app.services.email_sender import is_configured
    from app.services.partner_invitation import portal_base

    base = portal_base()
    if not is_configured():
        raise HTTPException(503, 'Application verification email is unavailable.')
    email = body.email.lower()
    ip_hash = hashlib.sha256(get_client_ip(request).encode()).hexdigest()
    email_hash = hashlib.sha256(email.encode()).hexdigest()
    ip_key = f'partner:application:ip:{ip_hash}'
    await redis.set(ip_key, 0, nx=True, ex=3600)
    if await redis.incr(ip_key) > 10:
        raise HTTPException(429, 'Try again later.')
    response = {'success': True}
    if not await redis.set(f'partner:application:cooldown:{email_hash}', 1, nx=True, ex=60):
        return response
    email_key = f'partner:application:email:{email_hash}'
    await redis.set(email_key, 0, nx=True, ex=3600)
    if await redis.incr(email_key) > 5:
        return response
    users = (await db.execute(select(User).where(func.lower(User.email) == email).limit(2))).scalars().all()
    if len(users) > 1 or (users and (not users[0].is_active or users[0].is_blocked or users[0].deleted_at)):
        return response
    user = users[0] if users else None
    token = secrets.token_urlsafe(32)
    entry = f'{user.user_id}:{email_hash}' if user else f'new:{email}'
    await redis.set(portal_application_key(token), entry, ex=1800)
    query = ['lang=si'] if body.language == 'si' else []
    if user is None or not user.full_name:
        query.append('name=1')
    search = f'?{"&".join(query)}' if query else ''
    url = f'{base}/apply{search}#token={token}'
    background.add_task(send_application_email, email, url, body.language)
    return response


@router.post('/partner/auth/application/submit')
async def submit_portal_application(
    body: PortalApplicationBody, db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis), ready=Depends(rollout_enabled),
):
    key = portal_application_key(body.token)
    entry = await redis.get(key)
    if not entry:
        raise HTTPException(400, 'This application link is invalid or expired.')
    owner, contact = (entry.decode() if isinstance(entry, bytes) else entry).split(':', 1)
    if owner == 'new':
        if not body.full_name:
            raise HTTPException(422, 'Enter your full name.')
        # The verified email is the new identity. A concurrent signup must
        # obtain a fresh link so it binds to the resulting customer account.
        user_id = (await db.execute(
            insert(User).values(email=contact, full_name=body.full_name)
            .on_conflict_do_nothing(index_elements=['email']).returning(User.user_id)
        )).scalar_one_or_none()
        if user_id is None:
            raise HTTPException(400, 'This application link is invalid or expired.')
        user = await Service.user_lock(db, user_id)
    else:
        user = await Service.user_lock(db, UUID(owner))
        current = hashlib.sha256((user.email or '').lower().encode()).hexdigest()
        if not hmac.compare_digest(current, contact):
            raise HTTPException(400, 'This application link is invalid or expired.')
        if body.full_name and not user.full_name:
            user.full_name = body.full_name
            await db.flush()
    if not await redis.exists(key):
        raise HTTPException(400, 'This application link is invalid or expired.')
    already_pending = (await db.execute(select(PartnerApplication.application_id).where(
        PartnerApplication.user_id == user.user_id, PartnerApplication.status == 'pending',
    ))).scalar_one_or_none() is not None
    row = await Service.apply(db, user.user_id, body.password.get_secret_value())
    if not await redis.getdel(key):
        raise HTTPException(400, 'This application link is invalid or expired.')
    await db.commit()
    return {'success': True, 'data': {'status': row.status, 'alreadyPending': already_pending}}


@router.post('/wallet/partner/transfer-to-sribees')
async def customer_transfer(body: AmountBody, db: AsyncSession = Depends(get_db), user=Depends(get_current_user), ready=Depends(rollout_enabled)):
    partner = await linked_or_404(db, user)
    await Service.transfer_to_shopping(db, partner, body.amount, body.request_id)
    await db.commit()
    return {'success': True, 'message': 'Transferred to Sribees Wallet.'}


@router.post('/wallet/partner/withdrawals')
async def customer_withdraw(body: WithdrawalBody, db: AsyncSession = Depends(get_db), user=Depends(get_current_user), ready=Depends(rollout_enabled)):
    partner = await linked_or_404(db, user)
    await Service.user_lock(db, user.user_id)
    row = await Service.withdraw(db, partner, body)
    await db.commit()
    return {'success': True, 'data': withdrawal_json(row)}


async def portal_linked(db, partner):
    if not partner.user_id:
        raise HTTPException(409, 'This legacy Partner account must be linked by support before using Partner Wallet.')
    await Service.user_lock(db, partner.user_id)


@router.post('/partner/customers/{user_id}/upgrade')
async def master_upgrade_customer(user_id: UUID, body: MasterUpgradeBody, db: AsyncSession = Depends(get_db),
                                  redis: Redis = Depends(get_redis),
                                  partner=Depends(get_current_partner), ready=Depends(rollout_enabled)):
    """Promote a Master Partner's own referred customer without admin approval."""
    from app.services.partner_invitation import (
        portal_base,
        send_dual_invitation,
    )

    if partner.role != 'master_partner':
        raise HTTPException(403, 'Only Master Partners can make a direct customer a Partner.')
    if body.customer_consent_confirmed is not True:
        raise HTTPException(400, 'Confirm that the customer agreed to become a Partner.')

    user = await Service.user_lock(db, user_id)
    if user.referred_by_partner_id != partner.partner_id:
        raise HTTPException(404, 'Customer not found in your direct customer list.')
    # Validate the shared link destination before creating the account.
    portal_base()
    cooldown_key = f'partner:invitation:wait:{partner.partner_id}:{user_id}'
    if not await redis.set(cooldown_key, '1', ex=60, nx=True):
        raise HTTPException(429, 'Please wait one minute before trying again.')

    try:
        upgraded = await Service.master_upgrade(
            db, user_id, partner.partner_id, secrets.token_urlsafe(48)
        )
        # The random initial credential is never shared; the setup links
        # let the customer choose their own password.
        await db.commit()
    except Exception:
        await db.rollback()
        await redis.delete(cooldown_key)
        raise

    delivery = await send_dual_invitation(upgraded, user, redis)
    sent = any(delivery.values())
    return {'success': True, 'data': partner_json(upgraded), 'invitation_sent': sent,
            'invitation_channel': 'email_and_sms', 'invitation_delivery': delivery}


@router.post('/partner/customers/{user_id}/invitation')
async def resend_customer_invitation(user_id: UUID, body: ResendInvitationBody, db: AsyncSession = Depends(get_db),
                                     redis: Redis = Depends(get_redis),
                                     partner=Depends(get_current_partner), ready=Depends(rollout_enabled)):
    """Send setup links to an existing Partner in this Master's direct team."""
    from app.services.partner_invitation import portal_base, send_invitation_channel

    if partner.role != 'master_partner':
        raise HTTPException(403, 'Only Master Partners can resend Partner invitations.')
    user = await Service.user_lock(db, user_id)
    if user.referred_by_partner_id != partner.partner_id:
        raise HTTPException(404, 'Customer not found in your direct customer list.')
    linked = await Service.linked(db, user_id, active=False)
    if linked is None or linked.parent_partner_id != partner.partner_id:
        raise HTTPException(404, 'Partner not found in your direct team.')
    if not linked.is_active:
        raise HTTPException(409, 'This Partner account is inactive. Contact support.')
    if linked.password_changed_at is not None or linked.last_login is not None:
        raise HTTPException(409, 'Password setup is complete. The customer can use Forgot Password in the Partner Portal.')
    portal_base()
    cooldown_key = f'partner:invitation:wait:{partner.partner_id}:{user_id}'
    if not await redis.set(cooldown_key, '1', ex=60, nx=True):
        raise HTTPException(429, 'Please wait one minute before sending another invitation.')
    # Release the verification lock before contacting external providers.
    await db.commit()
    sent = await send_invitation_channel(linked, user, redis, body.invitation_channel)
    delivery = {'sms': False, 'email': False}
    delivery[body.invitation_channel] = sent
    return {'success': True, 'data': partner_json(linked), 'invitation_sent': sent,
            'invitation_channel': body.invitation_channel, 'invitation_delivery': delivery}


@router.get('/partner/wallet')
async def portal_wallet(db: AsyncSession = Depends(get_db), partner=Depends(get_current_partner), ready=Depends(rollout_enabled)):
    await portal_linked(db, partner)
    data = await Service.snapshot(db, partner)
    await db.commit()
    return {'success': True, 'data': data}


@router.post('/partner/wallet/transfer-to-sribees')
async def portal_transfer(body: AmountBody, db: AsyncSession = Depends(get_db), partner=Depends(get_current_partner), ready=Depends(rollout_enabled)):
    await portal_linked(db, partner)
    await Service.transfer_to_shopping(db, partner, body.amount, body.request_id)
    await db.commit()
    return {'success': True, 'message': 'Transferred to Sribees Wallet.'}


@router.post('/partner/wallet/withdrawals')
async def portal_withdraw(body: WithdrawalBody, db: AsyncSession = Depends(get_db), partner=Depends(get_current_partner), ready=Depends(rollout_enabled)):
    await portal_linked(db, partner)
    row = await Service.withdraw(db, partner, body)
    await db.commit()
    return {'success': True, 'data': withdrawal_json(row)}


@router.get('/admin/partners/applications')
async def applications(db: AsyncSession = Depends(get_db), admin=Depends(require_super_admin), ready=Depends(rollout_enabled)):
    rows = (await db.execute(select(PartnerApplication, User.full_name, User.email, User.phone)
        .join(User, User.user_id == PartnerApplication.user_id).order_by(PartnerApplication.created_at.desc()).limit(500))).all()
    return {'success': True, 'data': [dict(application_json(r), name=n, email=e, phone=p) for r, n, e, p in rows]}


@router.post('/admin/partners/customers/{user_id}/upgrade')
async def upgrade_customer(user_id: UUID, body: AdminUpgradeBody, db: AsyncSession = Depends(get_db),
                           redis: Redis = Depends(get_redis),
                           admin=Depends(require_super_admin), ready=Depends(rollout_enabled)):
    from app.models.partner import Partner
    from app.services import email_sender
    from app.services.partner_invitation import (
        portal_base,
        send_invitation,
        send_sms_invitation,
        sms_gateway,
        verified_sms_phone,
    )
    from app.services.sms_gateway import SmsSendError

    if body.invitation_channel == 'email' and not email_sender.is_configured():
        raise HTTPException(503, 'Partner invitation email is not configured. No upgrade was performed.')
    # Lock the customer first, matching the existing wallet/referral lock order.
    user = await Service.user_lock(db, user_id)
    if body.invitation_channel == 'sms':
        verified_sms_phone(user)
        sms_gateway()
    partner = (await db.execute(select(Partner).where(Partner.user_id == user_id))).scalar_one_or_none()
    if partner is None:
        partner = await Service.admin_upgrade(db, user_id, admin.admin_id, secrets.token_urlsafe(48),
                                             body.master_partner_id, body.note)
    elif not partner.is_active or partner.email.lower() != (user.email or '').strip().lower():
        raise HTTPException(409, 'The linked Partner email or account status needs review. Contact support.')
    portal_base()  # Validate configuration before committing the upgrade.
    cooldown_key = f'partner:invitation:wait:{partner.partner_id}'
    if not await redis.set(cooldown_key, '1', ex=60, nx=True):
        raise HTTPException(429, 'Please wait one minute before resending the invitation.')
    await db.commit()
    try:
        if body.invitation_channel == 'sms':
            await send_sms_invitation(partner, user, redis)
        else:
            await send_invitation(partner)
    except (email_sender.EmailSendError, SmsSendError):
        await redis.delete(cooldown_key)
        # The upgrade has committed. Return an explicit partial-success result
        # so retrying sends another invitation without duplicating the upgrade.
        return {'success': True, 'data': partner_json(partner), 'invitation_sent': False, 'invitation_channel': body.invitation_channel}
    return {'success': True, 'data': partner_json(partner), 'invitation_sent': True, 'invitation_channel': body.invitation_channel}


@router.post('/admin/partners/applications/{application_id}/decision')
async def decide_application(application_id: UUID, body: ApplicationDecision, db: AsyncSession = Depends(get_db), admin=Depends(require_super_admin), ready=Depends(rollout_enabled)):
    partner = await Service.decide_application(db, application_id, admin.admin_id, body.decision == 'approve', body.master_partner_id, body.note)
    await db.commit()
    return {'success': True, 'data': partner_json(partner) if partner else None}


@router.get('/admin/partners/withdrawals')
async def withdrawals(db: AsyncSession = Depends(get_db), admin=Depends(require_super_admin), ready=Depends(rollout_enabled)):
    rows = (await db.execute(select(PartnerWithdrawal).order_by(PartnerWithdrawal.created_at.desc()).limit(500))).scalars().all()
    return {'success': True, 'data': [withdrawal_json(r, admin=True) for r in rows]}


@router.post('/admin/partners/withdrawals/{withdrawal_id}/decision')
async def decide_withdrawal(withdrawal_id: UUID, body: WithdrawalDecision, background: BackgroundTasks, db: AsyncSession = Depends(get_db), admin=Depends(require_super_admin), ready=Depends(rollout_enabled)):
    row = await Service.decide_withdrawal(db, withdrawal_id, admin.admin_id, body.decision == 'paid', body.payment_reference, body.note)
    await db.commit()
    # After the response, on its own session: the decision stands whether or
    # not the push goes out, and a push failure can never reach the admin.
    from app.services.partner_push import notify_withdrawal_decided
    background.add_task(notify_withdrawal_decided, row.partner_id, row.status, row.amount)
    return {'success': True, 'data': withdrawal_json(row, admin=True)}


@router.get('/admin/partners/{partner_id}/wallet')
async def admin_partner_wallet(partner_id: UUID, db: AsyncSession = Depends(get_db), admin=Depends(require_super_admin), ready=Depends(rollout_enabled)):
    from app.models.partner import Partner
    partner = await db.get(Partner, partner_id)
    if partner is None or not partner.user_id:
        raise HTTPException(404, 'Linked Partner Wallet not found.')
    data = await Service.snapshot(db, partner)
    await db.commit()
    return {'success': True, 'data': data}


def require_inviting_master(partner):
    if partner.role != 'master_partner':
        raise HTTPException(403, 'Only Master Partners can invite customers.')


@router.get('/partner/team-invitations')
async def list_team_invitations(db: AsyncSession = Depends(get_db),
                                partner=Depends(get_current_partner), ready=Depends(rollout_enabled)):
    require_inviting_master(partner)
    rows = (await db.execute(select(PartnerTeamInvitation).where(
        PartnerTeamInvitation.master_id == partner.partner_id
    ).order_by(PartnerTeamInvitation.created_at.desc()).limit(50))).scalars()
    now = datetime.now(timezone.utc)
    data = []
    for row in rows:
        if row.accepted_at:
            status = 'Accepted'
        elif row.delivery_state == 'failed':
            status = 'Failed'
        elif row.expires_at <= now:
            status = 'Expired'
        elif row.delivery_state == 'sending':
            status = 'Sending'
        else:
            status = 'Pending'
        data.append({'id': str(row.invitation_id), 'channel': row.channel, 'status': status, 'contactHint': row.contact_hint,
                     'createdAt': row.created_at.isoformat(), 'expiresAt': row.expires_at.isoformat()})
    return {'success': True, 'data': data}


@router.post('/partner/team-invitations')
async def create_team_invitation(body: TeamInvitationBody, db: AsyncSession = Depends(get_db),
                                 redis: Redis = Depends(get_redis),
                                 partner=Depends(get_current_partner), ready=Depends(rollout_enabled)):
    from app.services import email_sender
    from app.services.partner_invitation import portal_base, sms_gateway
    from app.utils.identity import normalize_mobile

    require_inviting_master(partner)
    contact = body.contact.lower()
    if body.channel == 'sms':
        try:
            contact = normalize_mobile(contact)
        except ValueError:
            raise HTTPException(422, 'Enter a valid Sri Lankan mobile number.') from None
        match = (User.phone == contact) & User.is_phone_verified.is_(True)
    else:
        match = func.lower(User.email) == contact

    if not await redis.set(f'partner:team-invite:master:{partner.partner_id}', '1', nx=True, ex=30):
        raise HTTPException(429, 'Please wait 30 seconds before sending another invitation.')
    day = datetime.now(timezone.utc).date()
    daily_key = f'partner:team-invite:daily:{partner.partner_id}:{day}'
    async with redis.pipeline(transaction=True) as pipe:
        count, _ = await pipe.incr(daily_key).expire(daily_key, 86400).execute()
    if count > 30:
        raise HTTPException(429, 'Daily invitation limit reached.')
    users = (await db.execute(select(User).where(
        match, User.is_active.is_(True), User.is_blocked.is_not(True), User.deleted_at.is_(None)
    ).limit(2))).scalars().all()
    if len(users) != 1 or await Service.linked(db, users[0].user_id, active=False):
        raise HTTPException(409, 'No eligible Sribees account could be invited using that contact.')
    user = users[0]
    if user.user_id == partner.user_id or not user.email or not user.full_name:
        raise HTTPException(409, 'No eligible Sribees account could be invited using that contact.')

    base = portal_base()
    gateway = sms_gateway() if body.channel == 'sms' else None
    if body.channel == 'email' and not email_sender.is_configured():
        raise HTTPException(503, 'Partner invitation email is unavailable.')
    if not await redis.set(f'partner:team-invite:customer:{user.user_id}', '1', nx=True, ex=300):
        raise HTTPException(429, 'An invitation was recently requested. Try again in five minutes.')

    token = secrets.token_urlsafe(32)
    url = f'{base}/join-team#token={token}'
    contact_hint = f'••••{contact[-4:]}' if gateway is not None else email_sender.mask_email(contact)
    invitation = PartnerTeamInvitation(
        master_id=partner.partner_id, user_id=user.user_id,
        token_hash=hashlib.sha256(token.encode()).hexdigest(), channel=body.channel, contact_hint=contact_hint,
        contact_stamp=team_contact_stamp(token, contact),
        expires_at=datetime.now(timezone.utc) + timedelta(hours=24),
    )
    master_name = partner.full_name
    db.add(invitation)
    await db.commit()
    try:
        message = 'You have been invited to join a Sribees Master Partner team. The invitation is valid for 24 hours.'
        if gateway is not None:
            await gateway.send(contact, f'{message} {url}')
        else:
            await email_sender.send_email(
                contact, 'Join a Sribees Partner team',
                f'{master_name} invited you to join their Sribees Partner team.\n\n{url}\n\n{message}',
                f'<h1 style="color:#8B1447">Sribees Online</h1><p>{html.escape(master_name)} invited you to join their Partner team.</p>'
                f'<p><a href="{html.escape(url, quote=True)}">Review invitation</a></p><p>{message}</p>',
            )
    except Exception:
        invitation.delivery_state = 'failed'
        await db.commit()
        raise HTTPException(502, 'The invitation could not be sent. Try again later.') from None
    invitation.delivery_state = 'sent'
    await db.commit()
    return {'success': True, 'message': 'Invitation sent.'}


def team_contact_stamp(token, contact):
    return hmac.new(token.encode(), contact.encode(), hashlib.sha256).hexdigest()


async def pending_team_invitation(db, token, *, lock=False):
    query = select(PartnerTeamInvitation).where(
        PartnerTeamInvitation.token_hash == hashlib.sha256(token.encode()).hexdigest(),
        PartnerTeamInvitation.accepted_at.is_(None),
        PartnerTeamInvitation.expires_at > datetime.now(timezone.utc),
        PartnerTeamInvitation.delivery_state == 'sent',
    )
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    row = (await db.execute(query)).scalar_one_or_none()
    if row is None:
        raise HTTPException(404, 'This invitation is invalid, expired or already used.')
    return row


async def team_invitation_details(db, row, token, user):
    master = await db.get(Partner, row.master_id)
    if not master or not master.is_active or master.role != 'master_partner':
        raise HTTPException(404, 'This invitation is unavailable.')
    if not user or not user.is_active or user.is_blocked or user.deleted_at is not None:
        raise HTTPException(404, 'This invitation is unavailable.')
    if row.channel == 'email':
        contact = (user.email or '').strip().lower()
    else:
        from app.services.partner_invitation import verified_sms_phone
        contact = verified_sms_phone(user)
    if not hmac.compare_digest(row.contact_stamp, team_contact_stamp(token, contact)):
        raise HTTPException(404, 'The account contact has changed. Request a new invitation.')
    return master


@router.post('/partner/auth/team-invitation')
async def inspect_team_invitation(body: TeamInvitationToken, db: AsyncSession = Depends(get_db),
                                  ready=Depends(rollout_enabled)):
    row = await pending_team_invitation(db, body.token)
    master = await team_invitation_details(db, row, body.token, await db.get(User, row.user_id))
    return {'success': True, 'data': {'masterName': master.full_name}}


@router.post('/partner/auth/team-invitation/accept')
async def accept_team_invitation(body: AcceptTeamInvitationBody, db: AsyncSession = Depends(get_db),
                                 ready=Depends(rollout_enabled)):
    invitation = await pending_team_invitation(db, body.token)
    user = await Service.user_lock(db, invitation.user_id)
    row = await pending_team_invitation(db, body.token, lock=True)
    master = await team_invitation_details(db, row, body.token, user)
    partner = await Service.join_master_team(db, user.user_id, master.partner_id, body.password.get_secret_value())
    row.accepted_at = datetime.now(timezone.utc)
    result = partner_json(partner)
    await db.commit()
    return {'success': True, 'data': result}
