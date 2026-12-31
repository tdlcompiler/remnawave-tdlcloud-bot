from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio

from app.database.models import Base, PromoCode, PromoCodeUse, ReferralEarning, Subscription, Transaction, User
from app.services import hwid_guard as guard
from app.services.hwid_conflict_service import HwidConflict, HwidConflictAccount, HwidConflictScanResult
from app.services.permission_service import PermissionService
from app.services.user_service import UserService
from tests.fixtures.sqlite_memory import memory_session


pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def db(monkeypatch):
    async with memory_session(monkeypatch, list(Base.metadata.sorted_tables)) as session:
        now = datetime.now(UTC)
        for i in [1, 2, 3, 4, 5]:
            session.add(
                User(
                    id=i,
                    telegram_id=1000 + i if i != 3 else None,
                    email=f'a{i}@example.org',
                    email_verified=i != 2,
                    referred_by_id=1 if i == 3 else None,
                    created_at=now + timedelta(seconds=i),
                    balance_kopeks=10000 if i == 1 else 0,
                )
            )
            session.add(
                Subscription(
                    id=i,
                    user_id=i,
                    remnawave_short_id=f'test{i}',
                    is_trial=i != 4,
                    status='active',
                    end_date=now + timedelta(days=3),
                )
            )
        session.add(Transaction(id=10, user_id=3, type='deposit', amount_kopeks=12000, is_completed=True))
        session.add(
            ReferralEarning(
                id=11,
                referral_id=3,
                user_id=1,
                reason='referral_first_topup',
                amount_kopeks=7200,
                source_transaction_id=10,
            )
        )
        session.add(PromoCode(id=1, code='NY', type='subscription_days'))
        session.add(PromoCodeUse(user_id=3, promocode_id=1))
        await session.commit()
        accounts = [HwidConflictAccount(remnawave_id=i, user_id=i, subscription_id=i) for i in [3, 2, 2, 4, 1]]
        report = HwidConflictScanResult(5, 1, 4, 0, [HwidConflict('private-identifier-12345678', accounts)])

        async def mock_scan(self, db):
            await db.rollback()
            return report

        monkeypatch.setattr(guard.HwidConflictService, 'scan_conflicts', mock_scan)
        monkeypatch.setattr(guard, 'is_protected_from_blocking', lambda u: u.id == 5)
        monkeypatch.setattr(UserService, 'block_user', AsyncMock(return_value=True))
        monkeypatch.setattr(PermissionService, 'check_permission', AsyncMock(return_value=(True, 'ok')))
        yield session


async def test_report_and_safety(db):
    p = guard.Policy()
    groups = await guard.scan(db, p)
    (g,) = groups
    assert [a['id'] for a in g['accounts']] == [1, 2, 3, 4]
    assert [a['id'] for a in g['accounts'] if a['eligible']] == [3]
    assert g['accounts'][2]['codes'] == ['NY'] and g['linked'] and g['rewards'][0]['amount'] == 7200
    assert guard.contacts(groups, p) == {3: (False, True)}
    assert guard.contacts(groups, guard.Policy(recipients='first', channel='both')) == {1: (True, True)}
    assert guard.contacts(groups, guard.Policy(recipients='all', channel='email')) == {
        1: (False, True),
        3: (False, True),
        4: (False, True),
    }
    assert guard.contacts(groups, guard.Policy(recipients='none')) == {}
    assert not guard.contacts(await guard.scan(db, guard.Policy(exempt=[3])), p)
    assert 'private-identifier' not in str(g)
    await guard.run_due(db, AsyncMock())
    UserService.block_user.assert_not_awaited()


async def test_preview_binding_and_shared_warning(db, monkeypatch):
    from app.cabinet.services.email_service import email_service

    send = Mock(return_value=True)
    monkeypatch.setattr(email_service, 'send_email', send)
    bot = AsyncMock()
    p = guard.Policy(warning='Test <b>ok</b> &amp;', channel='both')
    req = guard.Request(kind='save', policy=p, version=0)
    first, stale = [await guard.preview(db, 5, req) for _ in range(2)]
    with pytest.raises(guard.GuardError):
        await guard.confirm(db, bot, 4, first['token'])
    await guard.confirm(db, bot, 5, first['token'])
    for item in (first, stale):
        with pytest.raises(guard.GuardError):
            await guard.confirm(db, bot, 5, item['token'])
    preview = await guard.preview(db, 5, guard.Request(kind='warn', version=1, legacy_filter='all'))
    assert p.warning in preview['messages'].values()
    bot.send_message.assert_not_awaited()
    await guard.confirm(db, bot, 5, preview['token'])
    assert bot.send_message.await_count == 2 and send.call_count == 2
    assert 'Test <b>ok</b> &amp;' in send.call_args.kwargs['body_html']
    assert bot.send_message.await_args.kwargs['parse_mode'] == 'HTML'
    assert bot.send_message.await_args.kwargs['disable_web_page_preview']
    assert bot.send_message.await_args.args[1] == p.warning
    with pytest.raises(guard.GuardError):
        await guard.confirm(db, bot, 5, preview['token'])


async def test_only_opt_in_blocks_and_does_not_repeat(db):
    bot = AsyncMock()
    for i, mode in enumerate(('watch', 'block')):
        p = guard.Policy(mode=mode, alerts=False, recipients='none')
        preview = await guard.preview(db, 5, guard.Request(kind='save', policy=p, version=i))
        UserService.block_user.assert_not_awaited()
        await guard.confirm(db, bot, 5, preview['token'])
        UserService.block_user.assert_not_awaited()
        await guard.run_due(db, bot)
    row = await guard.state(db)
    row.runtime = {**row.runtime, 'next': 0}
    await db.commit()
    await guard.run_due(db, bot)
    UserService.block_user.assert_awaited_once()
    assert UserService.block_user.await_args.args[1] == 3
    bot.send_message.assert_not_awaited()


async def test_changed_eligibility_cancels_confirmation(db):
    g = guard.group_id('private-identifier-12345678')
    req = guard.Request(kind='block', version=0, group=g, target=3)
    preview = await guard.preview(db, 5, req)
    (await db.get(User, 3)).has_had_paid_subscription = True
    await db.commit()
    with pytest.raises(guard.GuardError):
        await guard.confirm(db, AsyncMock(), 5, preview['token'])
    UserService.block_user.assert_not_awaited()


async def test_manual_ledger_reversal_only_once(db):
    req = guard.Request(kind='reverse', version=0, group=guard.group_id('private-identifier-12345678'), target=11)
    first, second = [await guard.preview(db, 5, req) for _ in range(2)]
    assert (await db.get(User, 1)).balance_kopeks == 10000
    await guard.confirm(db, AsyncMock(), 5, first['token'])
    assert (await db.get(User, 1)).balance_kopeks == 2800
    with pytest.raises(guard.GuardError):
        await guard.confirm(db, AsyncMock(), 5, second['token'])
    assert (await db.get(User, 1)).balance_kopeks == 2800


async def test_manual_warning_template_roundtrip_api_bot(db):
    from app.cabinet.routes import admin_hwid
    from app.handlers.admin.hwid_guard import controls, policy_input

    actor = await db.get(User, 5)
    msg, state, cb = AsyncMock(), AsyncMock(), AsyncMock()
    msg.text = '<b>Custom message</b>'
    state.get_data.return_value = {'hg_version': 0, 'hg_field': 'warning'}
    await policy_input.__wrapped__.__wrapped__(msg, actor, state, db)
    markup = msg.answer.await_args.kwargs['reply_markup']
    cb.data = markup.inline_keyboard[0][0].callback_data
    await controls.__wrapped__.__wrapped__(cb, actor, state, db)
    info = await admin_hwid.settings(actor, db)
    assert info['policy'].warning == msg.text and info['policy'].mode == 'manual'
    cb.data = 'admin_rw_hwid_conflicts_notify:all:1'
    await controls.__wrapped__.__wrapped__(cb, actor, state, db)
    assert 'Custom message' in cb.message.edit_text.await_args.args[0]
    cb.bot.send_message.assert_not_awaited()


async def test_never_block_paid_or_unknown(db):
    p = guard.Policy(threshold=2)
    (await db.get(Transaction, 10)).payment_method = 'yookassa'
    await db.commit()
    (group,) = await guard.scan(db, p)
    assert not group['accounts'][2]['eligible']
    report = await guard.HwidConflictService().scan_conflicts(db)
    report.conflicts[0].accounts.append(HwidConflictAccount(remnawave_id=99))
    (group,) = await guard.scan(db, p, report=report)
    assert group['unknown'] and not any(a['eligible'] for a in group['accounts'])


async def test_watch_mode_only_logs_even_for_new_groups(db, monkeypatch):
    bot = AsyncMock()
    from app.config import settings
    from app.services.admin_notification_service import AdminNotificationService

    monkeypatch.setattr(settings, 'ADMIN_IDS', '99999')
    monkeypatch.setattr(settings, 'ADMIN_NOTIFICATIONS_CHAT_ID', '-10001234')
    monkeypatch.setattr(settings, 'ADMIN_NOTIFICATIONS_ENABLED', True)
    channel = AsyncMock(return_value=True)
    monkeypatch.setattr(AdminNotificationService, '_send_message', channel)
    p = guard.Policy(mode='watch', alerts=True)
    req = guard.Request(kind='save', version=0, policy=p)
    await guard.confirm(db, bot, 5, (await guard.preview(db, 5, req))['token'])
    await guard.run_due(db, bot)
    row = await guard.state(db)
    row.runtime = {**row.runtime, 'next': 0}
    await db.commit()
    await guard.run_due(db, bot)
    bot.send_message.assert_not_awaited()
    channel.assert_not_awaited()
    UserService.block_user.assert_not_awaited()


async def test_no_reversal_across_multiple_beneficiaries(db):
    db.add(
        ReferralEarning(
            referral_id=3, user_id=2, reason='referral_commission_topup', amount_kopeks=1100, source_transaction_id=10
        )
    )
    await db.commit()
    req = guard.Request(kind='reverse', version=0, group=guard.group_id('private-identifier-12345678'), target=11)
    with pytest.raises(guard.GuardError):
        await guard.preview(db, 5, req)
    assert (await db.get(User, 1)).balance_kopeks == 10000


@pytest.mark.parametrize(
    'bad',
    [
        '<b>oops',
        '<i><b>x</i></b>',
        '<a href="javascript:alert(1)">x</a>',
        '<img src=x>',
        '<b></b>',
        '<a href="https://a" onclick="x">x</a>',
    ],
)
@pytest.mark.parametrize('field', ['warning', 'blocked'])
async def test_invalid_markup_never_creates_confirmation(db, field, bad):
    policy = guard.Policy(**{field: bad})
    with pytest.raises(guard.GuardError):
        await guard.preview(db, 5, guard.Request(kind='save', policy=policy, version=0))


async def test_html_preview_and_email(db):
    notice = '<b>Важно</b> & 2 < 3\n<a href="https://law.tdlcloud.ru/terms">оферта</a>'
    policy = guard.Policy(warning=notice, blocked=notice, referral_warning=notice)
    result = await guard.preview(db, 5, guard.Request(kind='save', policy=policy, version=0))
    assert len(result['messages']) == 3
    for markup in result['messages'].values():
        assert '<b>Важно</b> &amp; 2 &lt; 3' in markup
        assert '<br><a href="https://law.tdlcloud.ru/terms">оферта</a>' in guard.hwid_notice.email_body(markup)

        assert guard.hwid_notice.email_text(markup) == 'Важно & 2 < 3\nоферта (https://law.tdlcloud.ru/terms)'


async def test_paid_links_only_and_shared_code(db):
    (await db.get(User, 3)).has_had_paid_subscription = True
    (await db.get(ReferralEarning, 11)).reversed_at = datetime.now(UTC)
    await db.commit()
    (g,) = await guard.scan(db, guard.Policy())
    assert g['linked'] and not guard.matches(g) and guard.matches(g, 'all')
    assert not g['repeated']
    db.add(PromoCodeUse(user_id=4, promocode_id=1))
    await db.commit()
    (g,) = await guard.scan(db, guard.Policy())
    assert guard.matches(g, 'promo') and g['repeated'] == {'NY': [3, 4]}
    with pytest.raises(guard.GuardError):
        await guard.preview(db, 5, guard.Request(kind='warn', version=0))


async def test_review_hides_until_new_signal(db):
    from app.handlers.admin.hwid_guard import detail, page_view

    (g,) = await guard.scan(db, guard.Policy())
    key = g['key']
    assert guard.matches(g, 'trial') and guard.matches(g, 'referral')
    for _, rows in [page_view([g], 0), detail(g, 0, 'referral', 992)]:
        assert all(len(b.callback_data.encode()) <= 64 for row in rows for b in row)
    change = guard.Review(group=key, marker=g['marker'], reviewed=True)
    await guard.mark_review(db, 5, change)
    (done,) = await guard.scan(db, guard.Policy())
    assert guard.matches(done, 'done') and not guard.matches(done)
    with pytest.raises(guard.GuardError):
        await guard.preview(db, 5, guard.Request(kind='warn', version=1))
    await guard.mark_review(db, 5, change.model_copy(update={'reviewed': False}))
    assert guard.matches((await guard.scan(db, guard.Policy()))[0])
    await guard.mark_review(db, 5, change)
    db.add(PromoCodeUse(user_id=2, promocode_id=1))
    await db.commit()
    (again,) = await guard.scan(db, guard.Policy())
    assert guard.matches(again) and not again['reviewed']


async def test_legacy_rewards_and_recipient_scope(db):
    (await db.get(ReferralEarning, 11)).source_transaction_id = None
    db.add(ReferralEarning(user_id=1, referral_id=5, amount_kopeks=3000, reason='referral_first_topup'))
    await db.commit()
    (g,) = await guard.scan(db, guard.Policy())
    assert g['amount'] == 7200 and g['accounts'][0]['earned'] == 7200
    key = g['key']
    with pytest.raises(guard.GuardError):
        await guard.preview(db, 5, guard.Request(kind='reverse', version=0, target=11, group=key))
    preview = await guard.preview(db, 5, guard.Request(kind='referral', version=0, target=1, group=key))
    assert preview['ids'] == [1] and guard.Policy().referral_warning in preview['messages'].values()
    for req in [
        guard.Request(kind='referral', version=0, target=2, group=key),
        guard.Request(kind='warn', version=0, selection=[]),
        guard.Request(kind='warn', version=0, group=key, target=4),
    ]:
        with pytest.raises(guard.GuardError):
            await guard.preview(db, 5, req)
    preview = await guard.preview(db, 5, guard.Request(kind='warn', version=0, selection=[key]))
    assert set(preview['ids']) == {1, 2, 3}


async def test_trial_preset_warns_second_once_blocks_third_only(db, monkeypatch):
    from app.cabinet.services.email_service import email_service
    from app.handlers.admin.hwid_guard import controls

    mail = Mock(return_value=True)
    monkeypatch.setattr(email_service, 'send_email', mail)
    cb = AsyncMock()
    cb.data = 'hg:preset'
    admin = await db.get(User, 5)
    await controls.__wrapped__.__wrapped__(cb, admin, AsyncMock(), db)
    markup = cb.message.edit_text.await_args.kwargs['reply_markup']
    UserService.block_user.assert_not_awaited()
    cb.data = markup.inline_keyboard[0][0].callback_data
    await db.refresh(admin)
    await controls.__wrapped__.__wrapped__(cb, admin, AsyncMock(), db)
    policy = (await guard.overview(db))['policy']
    assert policy.warn_before and policy.mode == 'block' and policy.channel == 'both'
    channel = mock_channel(monkeypatch)
    for _ in range(2):
        await guard.run_due(db, cb.bot)
        row = await guard.state(db)
        row.runtime = {**row.runtime, 'next': 0}
        await db.commit()
    channel.assert_awaited_once()
    assert channel.await_args.args[0].splitlines()[1:] == [
        '⚠️ Предупреждён · #2 · Telegram',
        '🔒 Заблокирован · #3 · Email',
    ]
    assert row.runtime['warned'] == [2]
    assert row.runtime['handled'] == [3]
    assert UserService.block_user.await_count == 1 and UserService.block_user.await_args.args[1] == 3
    assert cb.bot.send_message.await_count == 1 and cb.bot.send_message.await_args.args[0] == 1002
    assert mail.call_count == 1
    assert (await db.get(ReferralEarning, 11)).reversed_at is None


async def test_paying_account_counts_but_cannot_be_warned_or_blocked(db):
    (await db.get(Subscription, 1)).status = 'expired'
    db.add(
        Transaction(id=12, user_id=2, type='deposit', amount_kopeks=12000, is_completed=True, payment_method='yookassa')
    )
    await db.commit()
    p = guard.Policy(mode='block', warn_before=True)
    (g,) = await guard.scan(db, p)
    assert [a['account_rank'] for a in g['accounts']] == [1, 2, 3, 4]
    assert g['trials'] == [3] and g['warnings'] == []
    assert guard.matches(g, 'trial')
    assert not (await guard.scan(db, p.model_copy(update={'threshold': 2})))[0]['warnings']


def mock_channel(monkeypatch):
    from app.services.admin_notification_service import AdminNotificationService

    monkeypatch.setattr('app.config.settings.ADMIN_NOTIFICATIONS_CHAT_ID', '-10001234')
    monkeypatch.setattr('app.config.settings.ADMIN_NOTIFICATIONS_ENABLED', True)
    channel = AsyncMock(return_value=True)
    monkeypatch.setattr(AdminNotificationService, '_send_message', channel)
    return channel


@pytest.mark.parametrize('success', [True, False])
async def test_only_accepted_warnings_reach_channel(db, monkeypatch, success):
    from app.cabinet.services.email_service import email_service

    channel = mock_channel(monkeypatch)
    monkeypatch.setattr(email_service, 'send_email', Mock(return_value=success))
    user = await db.get(User, 3)
    user.username = 'trialuser'
    user.telegram_id = 1003
    await db.commit()
    bot = AsyncMock()
    if not success:
        bot.send_message.side_effect = RuntimeError('unreachable')
    p = guard.Policy(mode='block', threshold=4, channel='both', warn_before=True)
    req = guard.Request(kind='save', version=0, policy=p)
    await guard.confirm(db, bot, 5, (await guard.preview(db, 5, req))['token'])
    await guard.run_due(db, bot)
    if success:
        channel.assert_awaited_once()
        assert channel.await_args.args[0].splitlines()[1:] == ['⚠️ Предупреждён · #3 @trialuser · Telegram, Email']
    else:
        channel.assert_not_awaited()


async def test_block_report_without_delivery_and_split():
    ids = set(range(1, 501))
    reports = list(guard.action_reports([], ids, {}))
    assert len(reports) > 1 and all(len(r) < 4096 for r in reports)
    assert sum(r.count('🔒 Заблокирован') for r in reports) == len(ids)


@pytest.mark.parametrize('delta', [-1, 0, 1])
async def test_transition_requires_strictly_later_registration(db, delta):
    from app.handlers.admin.hwid_guard import detail

    end = datetime(2026, 12, 10, 21, 54, tzinfo=UTC)
    for i, seconds in [(1, -86400), (2, -3600), (3, delta)]:
        (await db.get(User, i)).created_at = end + timedelta(seconds=seconds)
    paid = await db.get(Subscription, 1)
    paid.is_trial = False
    paid.status = 'expired'
    paid.end_date = end
    expired = await db.get(Subscription, 2)
    expired.status = 'expired'
    expired.end_date = end
    await db.commit()
    (g,) = await guard.scan(db, guard.Policy(mode='block', warn_before=True))
    assert g['trials'] == [3] and not g['warnings']
    assert guard.matches(g, 'switch') == (delta > 0)
    assert g['accounts'][0]['subscription']['label'] == 'Платная подписка истекла'
    assert g['accounts'][1]['subscription']['label'] == 'Триал истёк'
    assert g['accounts'][2]['subscription']['label'] == 'Триал активен до'
    text, _ = detail(g, 0)
    assert '11.12.2026 00:54 МСК' in text and 'Аккаунт №3' in text
    assert ('Платная → триал · у #1' in text) == (delta > 0)
    if delta > 0:
        assert g['accounts'][2]['transition']['source'] == 1
        (g,) = await guard.scan(db, guard.Policy(threshold=5))
        assert not g['trials'] and guard.matches(g, 'switch')


async def test_device_scope_exempt_and_staff_do_not_change_rank(db):
    report = await guard.HwidConflictService().scan_conflicts(db)
    report.conflicts[0].accounts.append(HwidConflictAccount(remnawave_id=5, user_id=5, subscription_id=5))
    (await db.get(User, 5)).created_at = datetime(2020, 1, 1, tzinfo=UTC)
    db.add(
        Subscription(
            id=91,
            user_id=1,
            remnawave_id=91,
            is_trial=False,
            status='expired',
            end_date=datetime.now(UTC) - timedelta(days=1),
        )
    )
    await db.commit()
    (g,) = await guard.scan(db, guard.Policy(exempt=[2], mode='block', warn_before=True), report=report)
    assert [a['account_rank'] for a in g['accounts']] == [None, 1, None, 2, 3]
    assert g['trials'] == [] and g['warnings'] == [3]
    assert not g['transitions']
    assert g['accounts'][-1]['subscription']['label'] == 'Платная подписка активна до'
    assert not guard.subscription_info([], datetime.now(UTC))['end']


@pytest.mark.parametrize('manual', [True, False])
async def test_extended_trial_manual_review(db, manual):
    from app.database.crud.subscription import record_manual_trial_extension
    from app.handlers.admin.hwid_guard import detail

    p = guard.Policy(mode='block', threshold=3, warn_before=True, recipients='all')
    sub = await db.get(Subscription, 3)
    sub.end_date += timedelta(days=30)
    if manual:
        record_manual_trial_extension(db, sub, 'bot')
    await db.commit()
    (g,) = await guard.scan(db, p)
    assert guard.matches(g, 'manual') and not g['trials']
    assert 3 not in guard.contacts([g], p)
    assert 'Ручная проверка' in detail(g, 0)[0]
    assert ('Есть ручное продление' if manual else 'Источник продления неизвестен') in detail(g, 0)[0]
    assert not await guard.block_one(db, 3, 5, p, (await guard.state(db)).version)
    UserService.block_user.assert_not_awaited()
    await guard.mark_review(db, 5, guard.Review(group=g['key'], marker=g['marker'], reviewed=True))
    (done,) = await guard.scan(db, p)
    assert guard.matches(done, 'done') and not guard.matches(done, 'manual')
    sub = await db.get(Subscription, 3)
    sub.end_date += timedelta(days=1)
    await db.commit()
    (changed,) = await guard.scan(db, p)
    assert guard.matches(changed, 'manual')


async def test_activation_duration_and_late_extension(db):
    from app.database.models import SubscriptionEvent

    p = guard.Policy(mode='block', threshold=3, warn_before=True)
    sub = await db.get(Subscription, 3)
    sub.end_date = sub.start_date + timedelta(days=30)
    db.add(
        SubscriptionEvent(
            user_id=3,
            subscription_id=3,
            event_type='activation',
            occurred_at=sub.start_date,
            message='Trial activation',
            extra={'trial_duration_days': 30},
        )
    )
    await db.commit()
    (g,) = await guard.scan(db, p)
    assert g['trials'] == [3] and not g['manual']
    version = (await guard.state(db)).version
    sub = await db.get(Subscription, 3)
    sub.end_date += timedelta(days=1)
    await db.commit()
    assert not await guard.block_one(db, 3, 5, p, version)
    UserService.block_user.assert_not_awaited()
    (g,) = await guard.scan(db, p.model_copy(update={'threshold': 4}))
    assert not g['warnings'] and guard.matches(g, 'manual')
