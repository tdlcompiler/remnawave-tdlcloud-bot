"""Shared HWID review. Scanning is read-only. Actions require a separate confirmation."""

import asyncio
import hashlib
import re
import secrets
import time
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

import structlog
from aiogram.exceptions import TelegramRetryAfter
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload

from app.config import settings
from app.database.database import AsyncSessionLocal
from app.database.models import (
    HwidGuardState,
    PromoCode,
    PromoCodeUse,
    ReferralEarning,
    Subscription,
    SubscriptionEvent,
    Transaction,
    User,
    UserRole,
)
from app.services import hwid_notice
from app.services.hwid_conflict_service import HwidConflictService
from app.services.rbac_bootstrap_service import is_protected_from_blocking


logger = structlog.get_logger(__name__)


class GuardError(ValueError):
    pass


class Policy(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)

    mode: Literal['manual', 'watch', 'block'] = 'manual'
    warn_before: bool = False
    threshold: int = Field(default=3, ge=2, le=50)
    interval: int = Field(default=60, ge=15, le=1440)
    warning_recipients: Literal['excess', 'first', 'all'] = 'all'
    recipients: Literal['excess', 'first', 'all', 'none'] = 'excess'
    channel: Literal['telegram', 'email', 'both', 'fallback'] = 'fallback'
    alerts: bool = True
    exempt: list[int] = Field(default_factory=list, max_length=500)
    subject: str = Field(default='Уведомление об использовании устройства', min_length=1, max_length=150)
    warning: str = Field(
        default='На одном устройстве обнаружено несколько аккаунтов. Пожалуйста, оставьте одну активную подписку. Если это ошибка, обратитесь в поддержку.',
        min_length=1,
        max_length=1500,
    )
    referral_warning: str = Field(
        default='На одном устройстве обнаружены аккаунты, связанные реферальными начислениями. Пожалуйста, не используйте дополнительные аккаунты для получения бонусов. Если это ошибка, обратитесь в поддержку.',
        min_length=1,
        max_length=1500,
    )
    blocked: str = Field(
        default='Ваш аккаунт заблокирован из-за использования нескольких аккаунтов на одном устройстве. Если это ошибка, обратитесь в поддержку.',
        min_length=1,
        max_length=1500,
    )

    @field_validator('subject')
    @classmethod
    def single_line(cls, v):
        if any(ord(c) < 32 for c in v):
            raise ValueError('Тема должна быть в одну строку')
        return v

    @field_validator('exempt')
    @classmethod
    def positive_ids(cls, v):
        if any(i <= 0 for i in v):
            raise ValueError('Нужны числовые ID аккаунтов')
        return sorted(set(v))


class Request(BaseModel):
    model_config = ConfigDict(extra='forbid')
    kind: Literal['save', 'warn', 'referral', 'block', 'reverse']
    version: int
    policy: Policy | None = None
    group: str = Field(default='', pattern=r'^(?:[a-f0-9]{16})?$')
    target: int = Field(default=0, ge=0, le=2147483647)
    legacy_filter: str = ''
    selection: list[Annotated[str, Field(pattern=r'^[a-f0-9]{16}$')]] | None = Field(default=None, max_length=10000)


class Review(BaseModel):
    group: str = Field(pattern=r'^[a-f0-9]{16}$')
    marker: str = Field(pattern=r'^[a-f0-9]{16}$')
    reviewed: bool


async def mark_review(db, actor, change):
    row = await state(db, True)
    reviews = dict(row.runtime.get('reviews', {}))
    if change.reviewed:
        reviews[change.group] = change.marker
    else:
        if reviews.get(change.group) != change.marker:
            raise GuardError('Группа изменилась. Обновите отчёт.')
        del reviews[change.group]
    row.runtime = {**row.runtime, 'reviews': reviews}
    row.version += 1
    result = 'Проверено' if change.reviewed else 'Возвращено в очередь'
    record(row, f'#{actor} · {result} · {change.group}')
    version = row.version
    await db.commit()
    return {'version': version, 'result': result}


async def state(db, lock=False):
    stmt = select(HwidGuardState).where(HwidGuardState.id == 1).execution_options(populate_existing=True)
    if lock:
        stmt = stmt.with_for_update()
    row = await db.scalar(stmt)
    if row is None:
        row = HwidGuardState(id=1)
        db.add(row)
        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
        row = await db.scalar(stmt)
    return row


def record(row, text):
    event = {'at': datetime.now(UTC).isoformat(), 'text': text}
    row.runtime = {**row.runtime, 'events': [event, *row.runtime.get('events', [])][:60]}
    logger.info('HWID review', event_text=text)


async def overview(db):
    row = await state(db)
    return {
        'version': row.version,
        'policy': Policy(**row.policy),
        'events': row.runtime.get('events', []),
        'last_scan': row.runtime.get('last_scan'),
    }


def group_id(hwid):
    return hashlib.sha256(hwid.encode()).hexdigest()[:16]


async def paid_users(db, ids):
    from app.database.crud.transaction import REAL_PAYMENT_METHODS
    from app.database.models import TransactionType

    return set(
        await db.scalars(
            select(Transaction.user_id)
            .where(
                Transaction.user_id.in_(ids),
                Transaction.type.in_([TransactionType.DEPOSIT.value, TransactionType.SUBSCRIPTION_PAYMENT.value]),
                Transaction.is_completed.is_(True),
                Transaction.amount_kopeks != 0,
                Transaction.payment_method.in_(REAL_PAYMENT_METHODS),
            )
            .distinct()
        )
    )


def protection(u, staff, policy):
    if u.id in policy.exempt:
        return 'Исключение'
    if u.id in staff or is_protected_from_blocking(u):
        return 'Администратор'
    if u.status != 'active':
        return 'Неактивен'
    if u.has_had_paid_subscription or any(not s.is_trial and s.status != 'pending' for s in u.subscriptions):
        return 'Есть история платной подписки'
    if not any(
        s.is_trial and s.status in ('active', 'trial') and s.end_date and s.end_date > datetime.now(UTC)
        for s in u.subscriptions
    ):
        return 'Нет активного триала'
    return ''


def subscription_info(subs, now):
    # Prefer a current subscription on this device. Otherwise show the latest end.
    if not subs:
        return {'label': 'Нет подписки', 'end': None}
    sub = max(
        subs,
        key=lambda s: (
            s.status in ('active', 'trial', 'limited') and bool(s.end_date and s.end_date > now),
            s.end_date or datetime.min.replace(tzinfo=UTC),
            s.id,
        ),
    )
    title = 'Триал' if sub.is_trial else 'Платная подписка'
    if sub.status == 'pending':
        return {'label': title + ' · ожидает активации', 'end': None}
    if sub.status == 'expired' or (sub.end_date and sub.end_date <= now):
        title += ' истёк' if sub.is_trial else ' истекла'
    elif sub.status == 'disabled':
        return {'label': title + ' · отключена' if not sub.is_trial else 'Триал отключён', 'end': None}
    elif sub.status == 'limited':
        title += ' · лимит исчерпан'
    elif sub.status in ('active', 'trial'):
        title += ' активен' if sub.is_trial else ' активна'
        if sub.end_date:
            title += ' до'
    return {'label': title, 'end': sub.end_date.isoformat() if sub.end_date else None}


async def trial_reviews(db, ids, *, lock=False):
    """Check all active trials of the account, even on a different device."""
    now = datetime.now(UTC)
    query = (
        select(Subscription)
        .where(
            Subscription.user_id.in_(ids),
            Subscription.is_trial.is_(True),
            Subscription.status.in_(('active', 'trial')),
            Subscription.end_date > now,
        )
        .order_by(Subscription.id)
    )
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    subs = (await db.scalars(query)).all()
    if not subs:
        return {}
    events = await db.scalars(
        select(SubscriptionEvent)
        .where(
            SubscriptionEvent.subscription_id.in_([s.id for s in subs]),
            SubscriptionEvent.event_type.in_(('activation', 'manual_trial_extension')),
        )
        .order_by(SubscriptionEvent.occurred_at, SubscriptionEvent.id)
    )
    activations, manual = {}, {}
    for event in events:
        key = (event.user_id, event.subscription_id)
        if event.event_type == 'manual_trial_extension':
            manual[key] = event
        elif event.message == 'Trial activation':
            activations[key] = event
            manual.pop(key, None)
    reviews = defaultdict(list)
    for sub in subs:
        key = (sub.user_id, sub.id)
        activation = activations.get(key)
        days = (activation.extra or {}).get('trial_duration_days') if activation else None
        if type(days) is not int or not 0 < days <= 3650:
            days = settings.TRIAL_DURATION_DAYS
        start = sub.start_date or sub.created_at
        if activation and (not start or activation.occurred_at < start):
            start = activation.occurred_at
        expected = start + timedelta(days=days) if start else None
        if key in manual:
            reason = 'Есть ручное продление'
        elif not expected:
            reason = 'Нет даты начала триала'
        elif sub.end_date > expected + timedelta(seconds=1):
            reason = 'Источник продления неизвестен'
        else:
            continue
        reviews[sub.user_id].append(
            dict(
                subscription_id=sub.id,
                reason=reason,
                expected=expected.isoformat() if expected else None,
                end=sub.end_date.isoformat(),
            )
        )
    return reviews


async def scan(db, policy, *, report=None, legacy_filter=''):
    if report is None:
        report = await HwidConflictService().scan_conflicts(db)
    conflicts = report.conflicts
    if legacy_filter:
        from app.handlers.admin.remnawave import HWID_CONFLICT_FILTERS, _filter_conflicts

        if legacy_filter not in HWID_CONFLICT_FILTERS:
            raise GuardError('Неизвестный фильтр')
        conflicts = _filter_conflicts(conflicts, legacy_filter)
    ids = {a.user_id for c in conflicts for a in c.accounts if a.user_id}
    if not ids:
        return []
    users = {
        u.id: u
        for u in await db.scalars(
            select(User)
            .where(User.id.in_(ids))
            .options(selectinload(User.subscriptions))
            .execution_options(populate_existing=True)
        )
    }
    staff = set(
        await db.scalars(select(UserRole.user_id).where(UserRole.user_id.in_(ids), UserRole.is_active.is_(True)))
    )
    paid = await paid_users(db, ids)
    codes = defaultdict(list)
    for uid, code in await db.execute(
        select(PromoCodeUse.user_id, PromoCode.code)
        .join(PromoCode, PromoCode.id == PromoCodeUse.promocode_id)
        .where(PromoCodeUse.user_id.in_(ids))
        .order_by(PromoCodeUse.id.desc())
    ):
        codes[uid].append(code)
    earnings = defaultdict(list)
    for e in await db.scalars(
        select(ReferralEarning)
        .where(
            ReferralEarning.user_id.in_(ids),
            ReferralEarning.reversed_at.is_(None),
            ReferralEarning.amount_kopeks > 0,
            ReferralEarning.reward_type == 'money',
        )
        .order_by(ReferralEarning.id)
    ):
        earnings[e.user_id].append(e)
    extensions = await trial_reviews(db, ids)
    reviews = (await state(db)).runtime.get('reviews', {})
    groups = []
    for c in conflicts:
        members = {a.user_id for a in c.accounts if a.user_id in users}
        if len(members) < 2:
            continue
        unknown = any(a.user_id not in members for a in c.accounts)
        ordered = sorted((users[i] for i in members), key=lambda u: (u.created_at, u.id))
        accounts = []
        rewards = []
        account_rank = 0
        now = datetime.now(UTC)
        paid_ends = []
        for rank, u in enumerate(ordered, 1):
            reason = protection(u, staff, policy)
            if u.id in paid:
                reason = reason or 'Есть оплаты'
            if u.id in extensions:
                reason = reason or 'Триал на ручной проверке'
            bindings = [a for a in c.accounts if a.user_id == u.id]
            sub_ids = {a.subscription_id for a in bindings}
            panels = {a.remnawave_id for a in bindings if a.remnawave_id}
            subs = [s for s in u.subscriptions if s.id in sub_ids or (s.remnawave_id or u.remnawave_id) in panels]
            counted = (
                u.id not in staff
                and u.id not in policy.exempt
                and not is_protected_from_blocking(u)
                and any(s.status != 'pending' for s in subs)
            )
            transition = None
            if counted:
                account_rank += 1
                if any(s.is_trial and s.status != 'pending' for s in subs):
                    previous = max((item for item in paid_ends if item[0] < u.created_at), default=None)
                    if previous:
                        transition = {'source': previous[1], 'ended': previous[0].isoformat()}
                # Only earlier accounts on this HWID can be the source of a transition.
                ends = [s.end_date for s in subs if not s.is_trial and s.status != 'pending' and s.end_date]
                if ends and max(ends) <= now:
                    paid_ends.append((max(ends), u.id))
            if not any(
                s.is_trial and s.status in ('active', 'trial') and s.end_date and s.end_date > now for s in subs
            ):
                reason = reason or 'Триал на другом устройстве'
            if unknown:
                reason = reason or 'Не все аккаунты распознаны'
            linked = u.referred_by_id in members and u.referred_by_id != u.id
            for e in earnings[u.id]:
                if (
                    e.referral_id in members
                    and e.referral_id != u.id
                    and e.reason in ('referral_first_topup', 'referral_commission_topup')
                ):
                    rewards.append(
                        dict(
                            id=e.id,
                            source=e.source_transaction_id,
                            amount=e.amount_kopeks,
                            owner=u.id,
                            friend=e.referral_id,
                        )
                    )
            match = True
            if legacy_filter:
                from app.handlers.admin.remnawave import _account_matches_filter

                match = any(a.user_id == u.id and _account_matches_filter(a, legacy_filter) for a in c.accounts)
            accounts.append(
                dict(
                    id=u.id,
                    rank=rank,
                    name=('@' + u.username if u.username else u.first_name or f'ID {u.id}')[:60],
                    created=u.created_at.isoformat(),
                    telegram=bool(u.telegram_id),
                    email=bool(u.email and u.email_verified),
                    status=u.status,
                    reason=reason,
                    account_rank=account_rank if counted else None,
                    subscription=subscription_info(subs, now),
                    transition=transition,
                    extensions=extensions.get(u.id, []),
                    eligible=counted and account_rank >= policy.threshold and not reason,
                    warn_due=policy.warn_before
                    and policy.mode == 'block'
                    and policy.threshold > 2
                    and counted
                    and account_rank == policy.threshold - 1
                    and not reason,
                    linked=linked,
                    inviter=u.referred_by_id,
                    codes=codes[u.id],
                    earned=sum(r['amount'] for r in rewards if r['owner'] == u.id),
                    contact=match
                    and u.status == 'active'
                    and u.id not in policy.exempt
                    and u.id not in staff
                    and not is_protected_from_blocking(u),
                )
            )
        by_code = defaultdict(set)
        for a in accounts:
            for code in a['codes']:
                by_code[code].add(a['id'])
        repeated = {code: sorted(ids) for code, ids in sorted(by_code.items()) if len(ids) > 1}
        trials = [a['id'] for a in accounts if a['eligible']]
        trial_subs = sorted(
            (s.id, s.end_date.isoformat())
            for uid in trials
            for s in users[uid].subscriptions
            if s.is_trial and s.end_date and any(x.subscription_id == s.id for x in c.accounts)
        )
        key = group_id(c.hwid)
        warnings = [a['id'] for a in accounts if a['warn_due']]
        transitions = [
            (a['id'], a['transition']['source'], a['transition']['ended']) for a in accounts if a['transition']
        ]
        manual = [(a['id'], a['extensions']) for a in accounts if a['extensions']]
        marker = group_id(
            repr((trials, trial_subs, rewards, repeated))
            + (repr(manual) if manual else '')
            + (repr(warnings) if warnings else '')
            + (repr(transitions) if transitions else '')
        )
        groups.append(
            dict(
                key=key,
                device='…' + c.hwid[-8:],
                accounts=accounts,
                rewards=rewards,
                unknown=unknown,
                linked=any(a['linked'] for a in accounts),
                amount=sum(r['amount'] for r in rewards),
                repeated=repeated,
                trials=trials,
                warnings=warnings,
                transitions=len(transitions),
                manual=len(manual),
                marker=marker,
                reviewed=reviews.get(key) == marker,
            )
        )
    return sorted(groups, key=lambda g: (-g['amount'], -len(g['trials']), -len(g['repeated']), g['key']))


def matches(g, category='queue'):
    if category == 'all':
        return True
    if g['reviewed']:
        return category == 'done'
    flags = {
        'manual': g.get('manual'),
        'switch': g.get('transitions'),
        'trial': g['trials'] or g.get('warnings'),
        'referral': g['rewards'],
        'promo': g['repeated'],
    }
    return any(flags.values()) if category == 'queue' else bool(flags.get(category))


def contacts(groups, p, blocked=None, *, referral=False):
    """First account = oldest registration. One notification per user across devices."""
    result = {}
    for g in groups:
        for a in g['accounts']:
            uid = a['id']
            if (not referral and a.get('extensions')) or not a['contact'] or p.recipients == 'none':
                continue
            if p.recipients == 'first' and (g['unknown'] or a['rank'] != 1):
                continue
            if p.recipients == 'excess' and (uid not in blocked if blocked is not None else not a['eligible']):
                continue
            tg = a['telegram'] and p.channel != 'email'
            email = a['email'] and (p.channel in ('both', 'email') or (p.channel == 'fallback' and not tg))
            if tg or email:
                result[uid] = (tg, email)
    return result


def early_warnings(groups, p, excluded):
    ids = {uid for g in groups for uid in g['warnings']} - excluded
    return contacts(groups, p.model_copy(update={'recipients': 'excess'}), ids)


async def send_telegram(bot, telegram_id, message):
    try:
        await bot.send_message(telegram_id, message, parse_mode='HTML', disable_web_page_preview=True)
    except TelegramRetryAfter as exc:
        await asyncio.sleep(float(exc.retry_after))
        await bot.send_message(telegram_id, message, parse_mode='HTML', disable_web_page_preview=True)


def action_reports(groups, blocked, delivered):
    names = {a['id']: a['name'] for g in groups for a in g['accounts']}
    header = '<b>Проверка HWID</b>'
    lines = [header]
    size = len(header)
    for uid in sorted(blocked | delivered.keys()):
        action = '🔒 Заблокирован' if uid in blocked else '⚠️ Предупреждён'
        name = names.get(uid, '')
        label = ' ' + name if re.fullmatch(r'@[a-zA-Z0-9_]{1,32}', name) else ''
        channels = ', '.join(delivered.get(uid, []))
        line = f'{action} · #{uid}{label}' + (f' · {channels}' if channels else '')
        if size + len(line) > 3500:
            yield '\n'.join(lines)
            lines = [header]
            size = len(header)
        lines.append(line)
        size += len(line) + 2
    if len(lines) > 1:
        yield '\n'.join(lines)


async def deliver(db, bot, p, targets, blocked, *, delivered=None):
    from app.cabinet.services.email_service import email_service

    sent = failed = 0
    for uid, (tg, email) in targets.items():
        u = await db.get(User, uid, populate_existing=True)
        if not u or (u.status != 'active' and uid not in blocked):
            continue
        message = hwid_notice.stored(p.blocked if uid in blocked else p.warning)
        if tg and u.telegram_id:
            try:
                await send_telegram(bot, u.telegram_id, message)
                if delivered is not None:
                    delivered.setdefault(uid, []).append('Telegram')
                sent += 1
                await asyncio.sleep(0.05)
            except Exception:
                failed += 1
                logger.warning('HWID Telegram notice failed', user_id=uid)
        if email and u.email and u.email_verified:
            try:
                ok = await asyncio.to_thread(
                    email_service.send_email,
                    to_email=u.email,
                    subject=p.subject,
                    body_html=hwid_notice.email_body(message),
                    body_text=hwid_notice.email_text(message),
                    queue_on_failure=False,
                )
                if ok and delivered is not None:
                    delivered.setdefault(uid, []).append('Email')
                sent += int(ok)
                failed += int(not ok)
            except Exception:
                failed += 1
                logger.warning('HWID email notice failed', user_id=uid)
    return f'Отправлено сообщений: {sent}, ошибок: {failed}'


async def plan(db, req):
    row = await state(db)
    handled = set(row.runtime.get('handled', []))
    warned = set(row.runtime.get('warned', []))
    if row.version != req.version:
        raise GuardError('Настройки изменились. Обновите страницу.')
    p = Policy(**row.policy)
    if (req.legacy_filter or req.selection is not None) and req.kind != 'warn':
        raise GuardError('Фильтр доступен только для предупреждений')
    if req.kind == 'save':
        if req.group or req.target:
            raise GuardError('Настройки действуют на все группы')
        if not req.policy:
            raise GuardError('Не указаны настройки')
        p = req.policy
        for label, source in [
            ('Предупреждение', p.warning),
            ('Рефералы', p.referral_warning),
            ('Блокировка', p.blocked),
        ]:
            try:
                hwid_notice.render(source)
            except ValueError as exc:
                raise GuardError(f'{label} · {exc}') from exc
        if p.mode != 'block':
            return p, [], {}, 'Сохранить настройки? Автоблокировка выключена.', []
    groups = await scan(db, p, legacy_filter=req.legacy_filter)
    groups = [g for g in groups if matches(g)]
    if req.selection is not None:
        selected = set(req.selection)
        groups = [g for g in groups if g['key'] in selected]
    if req.group:
        groups = [g for g in groups if g['key'] == req.group]
    if req.kind != 'save' and not groups:
        raise GuardError('Совпадение больше не найдено')
    if req.kind == 'reverse':
        reward = next((r for g in groups for r in g['rewards'] if r['id'] == req.target), None)
        if reward and (
            is_protected_from_blocking(await db.get(User, reward['owner']))
            or await db.scalar(
                select(UserRole.id).where(UserRole.user_id == reward['owner'], UserRole.is_active.is_(True))
            )
        ):
            raise GuardError('Нельзя отменить начисление администратору')
        if not req.group or not reward or not reward['source']:
            raise GuardError('Начисление недоступно')
        await check_reward(db, reward)
        return (
            p,
            groups,
            {},
            (
                f'Отменить комиссию {reward["amount"] / 100:.2f} ₽ у #{reward["owner"]} за #{reward["friend"]} по платежу #{reward["source"]}? '
                'Платёж не возвращается. Если баланса не хватит, возможна отмена заявки на вывод.'
            ),
            reward,
        )
    blocked = set()
    if req.kind in ('warn', 'referral'):
        if req.kind == 'referral':
            if not req.group or not req.target or not any(r['owner'] == req.target for r in groups[0]['rewards']):
                raise GuardError('Нет начислений в этой группе')
            p = p.model_copy(update={'warning': p.referral_warning})
        else:
            groups = [g for g in groups if g['trials']]
            for g in groups:
                for a in g['accounts']:
                    a['contact'] = a['contact'] and not a['reason']
        if req.target:
            if not req.group:
                raise GuardError('Выберите группу')
            targets = contacts(groups, p.model_copy(update={'recipients': 'all'}), referral=req.kind == 'referral')
            targets = {uid: v for uid, v in targets.items() if uid == req.target}
        else:
            targets = contacts(groups, p.model_copy(update={'recipients': p.warning_recipients}))
        if not targets:
            raise GuardError('Нет получателей. Проверьте фильтр, выбор аккаунтов и каналы.')
        kind = 'реферальные начисления' if req.kind == 'referral' else 'пробный период'
        text = f'Предупреждение · {kind} · #{req.target}' if req.target else f'Предупреждение · {kind}'
    else:
        blocked = {a['id'] for g in groups for a in g['accounts'] if a['eligible']}
        if req.kind == 'block':
            if not req.group or req.target not in blocked:
                raise GuardError('Аккаунт защищён или ниже порога')
            blocked = {req.target}
            text = f'Заблокировать аккаунт #{req.target} и отключить его пробную подписку?'
        else:
            blocked -= handled
            text = f'Включить автоблокировку с аккаунта №{p.threshold}? На ближайшей проверке под блокировку попадают {len(blocked)} аккаунтов.'
        early = early_warnings(groups, p, blocked | handled | warned) if req.kind == 'save' else {}
        if early:
            text += f'\nОтдельное предупреждение до порога · {len(early)} акк.'
        affected = [g for g in groups if any(a['id'] in blocked for a in g['accounts'])]
        targets = contacts(affected, p, blocked) | early
        affected_keys = {g['key'] for g in affected}
        groups = [g for g in groups if g['key'] in affected_keys or set(g['warnings']).intersection(early)]
    text += f'\nПолучателей: {len(targets)} · Telegram: {sum(t for t, _ in targets.values())} · Email: {sum(e for _, e in targets.values())}'
    if targets:
        if any(email for _, email in targets.values()):
            text += '\nТема: ' + p.subject
    return p, groups, targets, text, sorted(blocked)


async def check_reward(db, r):
    # Existing ledger reverses an entire payment. Never hit another beneficiary.
    source = await db.scalar(select(Transaction).where(Transaction.id == r['source']).with_for_update())
    rows = list(
        await db.scalars(
            select(ReferralEarning)
            .where(
                ReferralEarning.source_transaction_id == r['source'],
                ReferralEarning.reward_type == 'money',
                ReferralEarning.amount_kopeks > 0,
                ReferralEarning.reversed_at.is_(None),
            )
            .execution_options(populate_existing=True)
        )
    )
    if (
        not source
        or source.user_id != r['friend']
        or len(rows) != 1
        or rows[0].id != r['id']
        or rows[0].amount_kopeks != r['amount']
    ):
        raise GuardError('У платежа несколько начислений или сумма изменилась. Нужна отдельная проверка.')


# Short-lived, one-use previews. Restart or another process fails closed.
_pending = {}


def signature(plan_data):
    p, groups, targets, text, details = plan_data
    return (
        p.model_dump(),
        [(g['key'], g['marker'], [a['id'] for a in g['accounts']]) for g in groups],
        targets,
        text,
        details,
    )


async def preview(db, actor, req):
    data = await plan(db, req)
    now = time.monotonic()
    for key, (expires, *_) in list(_pending.items()):
        if expires <= now:
            _pending.pop(key, None)
    if len(_pending) >= 100:
        raise GuardError('Слишком много открытых подтверждений')
    token = secrets.token_hex(12)
    policy, _, targets, _, details = data
    blocked = set(details) if isinstance(details, list) else set()
    messages = {}
    if req.kind == 'save' or set(targets) - blocked:
        messages['Реферальные начисления' if req.kind == 'referral' else 'Предупреждение'] = hwid_notice.stored(
            policy.warning
        )
    if req.kind == 'save':
        messages['Реферальные начисления'] = hwid_notice.stored(policy.referral_warning)
    if req.kind == 'save' or set(targets) & blocked:
        messages['После блокировки'] = hwid_notice.stored(policy.blocked)
    _pending[token] = (now + 300, actor, req, signature(data))
    return {
        'token': token,
        'text': data[3],
        'messages': messages,
        'ids': list(data[2]),
        'blocks': data[4] if isinstance(data[4], list) else [],
    }


async def block_one(db, uid, actor, p, version):
    from app.services.user_service import UserService

    row = await state(db, True)
    if row.version != version:
        return False
    user = await db.scalar(
        select(User)
        .where(User.id == uid)
        .options(selectinload(User.subscriptions))
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    staff = set(await db.scalars(select(UserRole.user_id).where(UserRole.user_id == uid, UserRole.is_active.is_(True))))
    if not user or uid == actor or protection(user, staff, p) or await paid_users(db, [uid]):
        return False
    if await trial_reviews(db, [uid], lock=True):
        return False
    if not await UserService().block_user(db, uid, actor, reason='HWID: повторный пробный доступ'):
        await db.rollback()
        return False
    row = await state(db, True)
    row.runtime = {**row.runtime, 'handled': sorted(set(row.runtime.get('handled', [])) | {uid})}
    record(row, f'#{actor} · заблокирован #{uid}')
    await db.commit()
    return True


async def confirm(db, bot, actor, token):
    pending = _pending.get(token)
    if not pending or pending[1] != actor or pending[0] <= time.monotonic():
        raise GuardError('Подтверждение устарело. Откройте предпросмотр заново.')
    _, _, req, expected = _pending.pop(token)
    data = await plan(db, req)
    if signature(data) != expected:
        raise GuardError('Список или условия изменились. Повторите предпросмотр.')
    p, _, targets, _, details = data
    row = await state(db, True)
    if row.version != req.version:
        raise GuardError('Настройки изменились')
    if req.kind == 'save':
        row.policy = p.model_dump()
        row.version += 1
        row.runtime = {**row.runtime, 'actor': actor, 'next': 0}
        result = f'Настройки сохранены · {p.mode} · с №{p.threshold}'
    elif req.kind == 'reverse':
        from app.services.referral_commission_ledger import reverse_referral_commissions
        from app.services.referral_withdrawal_service import referral_withdrawal_service

        await check_reward(db, details)
        outcome = await reverse_referral_commissions(db, details['source'], reason='hwid_manual_review')
        if outcome.earnings_reversed != 1 or outcome.reversed_kopeks != details['amount']:
            await db.rollback()
            raise GuardError('Сумма изменилась. Списание отменено.')
        result = f'Платёж #{details["source"]} · у #{details["owner"]} отменено {outcome.reversed_kopeks / 100:.2f} ₽, списано {outcome.debited_kopeks / 100:.2f} ₽'
    else:
        blocked = set()
        if req.kind == 'block':
            if not await block_one(db, req.target, actor, p, req.version):
                raise GuardError('Блокировка не выполнена. Обновите отчёт.')
            blocked.add(req.target)
        else:
            await db.commit()
        prefix = f'Заблокирован #{req.target}. ' if blocked else f'Предупреждение · аккаунтов {len(targets)}. '
        result = prefix + await deliver(db, bot, p, targets, blocked)
        row = await state(db, True)
    record(row, f'#{actor} · {result}')
    await db.commit()
    if req.kind == 'reverse':
        await referral_withdrawal_service.notify_remembered_auto_rejections(db)
    return result


async def run_due(db, bot):
    row = await state(db, True)
    p = Policy(**row.policy)
    now = time.time()
    if p.mode == 'manual' or row.runtime.get('next', 0) > now:
        return
    version = row.version
    actor = row.runtime.get('actor')
    row.runtime = {**row.runtime, 'next': now + p.interval * 60}
    await db.commit()
    from app.services.permission_service import PermissionService

    admin = await db.get(User, actor) if actor else None
    if not admin or admin.status != 'active' or not (await PermissionService.check_permission(db, admin, '*:*'))[0]:
        row = await state(db, True)
        if row.version == version:
            row.policy = {**row.policy, 'mode': 'manual'}
            row.version += 1
            record(row, 'Автопроверка отключена: нет прав у владельца настройки')
            await db.commit()
        return
    try:
        groups = [g for g in await scan(db, p) if matches(g)]
    except Exception:
        await db.rollback()
        row = await state(db, True)
        record(row, 'Ошибка фоновой проверки HWID. Проверьте соединение с RemnaWave.')
        await db.commit()
        raise
    row = await state(db, True)
    if row.version != version:
        return
    candidates = {a['id'] for g in groups for a in g['accounts'] if a['eligible']} - set(row.runtime.get('handled', []))
    early = early_warnings(
        groups, p, candidates | set(row.runtime.get('handled', [])) | set(row.runtime.get('warned', []))
    )
    markers = {g['key'] + ':' + g['marker'] for g in groups}
    new = markers - set(row.runtime.get('seen', []))
    row.runtime = {**row.runtime, 'seen': sorted(markers), 'last_scan': datetime.now(UTC).isoformat()}
    await db.commit()
    blocked = set()
    if p.mode == 'block':
        for uid in sorted(candidates):
            if await block_one(db, uid, actor, p, version):
                blocked.add(uid)
    text = (
        f'Новых или изменённых групп · {len(new)}\n'
        f'Кандидатов на блокировку · {len(candidates)}. Заблокировано · {len(blocked)}'
    )
    delivered = {}
    if early:
        row = await state(db, True)
        if row.version != version:
            return
        already = set(row.runtime.get('warned', [])) | await paid_users(db, list(early))
        already.update(await trial_reviews(db, list(early)))
        early = {uid: v for uid, v in early.items() if uid not in already and uid != actor}
        # Claim before sending, so repeated scans cannot notify the same account twice.
        row.runtime = {**row.runtime, 'warned': sorted(set(row.runtime.get('warned', [])) | set(early))}
        await db.commit()
        summary = await deliver(db, bot, p, early, set(), delivered=delivered)
        text += f' · предупреждений: {len(delivered)} · {summary}'
    if blocked:
        affected = [g for g in groups if any(a['id'] in blocked for a in g['accounts'])]
        text += ' · ' + await deliver(
            db,
            bot,
            p,
            {uid: v for uid, v in contacts(affected, p, blocked).items() if uid not in early},
            blocked,
            delivered=delivered,
        )
    row = await state(db, True)
    record(row, text)
    await db.commit()
    if p.alerts and (blocked or delivered):
        from app.services.admin_notification_service import AdminNotificationService, NotificationCategory

        try:
            notifier = AdminNotificationService(bot)
            if notifier.resolve_recipient_role() == 'group':
                for report in action_reports(groups, blocked, delivered):
                    await notifier.send_admin_notification(report, category=NotificationCategory.TRIALS)
        except Exception:
            logger.warning('HWID channel notification failed')


async def run_guard(bot):
    while True:
        try:
            async with AsyncSessionLocal() as db:
                await run_due(db, bot)
        except Exception:
            logger.exception('HWID background scan failed')
        await asyncio.sleep(60)
