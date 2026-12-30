import asyncio
import time
from collections import Counter
from threading import Lock
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.cabinet.routes.admin_broadcasts import _serialize_broadcast
from app.cabinet.services.email_service import TemporarySMTPRefusal
from app.database.models import BroadcastHistory, User
from app.handlers.admin.messages import _email_retry_summary
from app.services import broadcast_service as mod
from tests.fixtures.sqlite_memory import memory_session


pytestmark = pytest.mark.asyncio
CFG = mod.EmailBroadcastConfig('all_email', 'subject', '<p>body</p>')


def recipient(n):
    return mod._EmailRecipient(f'user{n}@example.com', 'User', n)


async def test_retry_counts_claim_and_no_duplicates(monkeypatch):
    async with memory_session(monkeypatch, [User.__table__, BroadcastHistory.__table__]) as db:
        monkeypatch.setattr(mod, 'AsyncSessionLocal', async_sessionmaker(db.bind, expire_on_commit=False))
        monkeypatch.setattr(mod, '_EMAIL_RETRY_DELAYS', (0, 0, 0))
        b = BroadcastHistory(channel='email', target_type='all_email', status='queued', email_subject='subject')
        db.add(b)
        await db.commit()
        calls = Counter()

        def fake(to_email, **kw):
            assert not kw['queue_on_failure'] and kw['raise_on_temporary']
            calls[to_email] += 1
            if (to_email.startswith('user2') and calls[to_email] < 3) or to_email.startswith('user3'):
                raise TemporarySMTPRefusal(451)
            return not to_email.startswith('user4')

        svc = mod.EmailBroadcastService()
        svc.set_email_service(Mock(send_email=fake))
        svc._fetch_email_recipients = AsyncMock(
            return_value=[recipient(i) for i in [1, 2, 3, 4, 1]] + [mod._EmailRecipient('USER1@example.com', 'dup', 5)]
        )
        for _ in range(2):
            await svc._run_broadcast(b.id, CFG, asyncio.Event())
        await db.refresh(b)
        assert calls == {recipient(i).email: n for i, n in enumerate([1, 3, 4, 1], 1)}
        assert (b.status, b.total_count, b.sent_count, b.failed_count) == ('partial', 4, 2, 2)
        assert b.email_retry_stats == dict(attempts=5, recovered=1, pending=0, exhausted=1, skipped=0, next_at=0)
        assert 'Повторов: 5' in _email_retry_summary(b)
        assert _serialize_broadcast(b).email_retry_stats == b.email_retry_stats


async def test_refresh_excludes_optouts_changed_email_and_new_users(monkeypatch):
    monkeypatch.setattr(mod, '_EMAIL_RETRY_DELAYS', (0,))
    svc = mod.EmailBroadcastService()
    svc.set_email_service(Mock(send_email=Mock(side_effect=TemporarySMTPRefusal(451))))
    svc._safe_status_update = AsyncMock()
    svc._fetch_email_recipients = AsyncMock(
        return_value=[recipient(3), mod._EmailRecipient('new@example.com', 'user', 1)]
    )
    p = mod._EmailProgress()
    await svc._send_emails(1, [recipient(1), recipient(2)], CFG, asyncio.Event(), p)
    assert (p.skipped, p.pending, p.attempts, p.failed) == (2, 0, 0, 0)
    assert svc._email_service.send_email.call_count == 2


async def test_stop_interrupts_backoff():
    svc = mod.EmailBroadcastService()
    svc.set_email_service(Mock(send_email=Mock(side_effect=TemporarySMTPRefusal(451))))
    cancel = asyncio.Event()

    async def record(*args, retry_stats, **kwargs):
        if retry_stats['next_at']:
            assert retry_stats['pending'] == 1
            cancel.set()

    svc._safe_status_update = record
    await asyncio.wait_for(svc._send_emails(1, [recipient(1)], CFG, cancel, mod._EmailProgress()), 2)
    assert cancel.is_set() and svc._email_service.send_email.call_count == 1


async def test_four_slots_shared_across_broadcasts():
    lock = Lock()
    active = peak = 0

    def send(**kw):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(active, peak)
        time.sleep(0.04)
        with lock:
            active -= 1
        return True

    svc = mod.EmailBroadcastService()
    svc.set_email_service(Mock(send_email=send))
    svc._safe_status_update = AsyncMock()
    await asyncio.gather(
        *(
            svc._send_emails(i, [recipient(j) for j in range(10)], CFG, asyncio.Event(), mod._EmailProgress())
            for i in [1, 2]
        )
    )
    assert peak == 4


async def test_busy_server_only_retries_the_134_declined_addresses(monkeypatch):
    monkeypatch.setattr(mod, '_EMAIL_BATCH_PAUSE', 0)
    monkeypatch.setattr(mod, '_EMAIL_RETRY_DELAYS', (0, 0, 0))
    recipients = [recipient(i) for i in range(589)]
    busy = {r.email for r in recipients[:134]}
    calls = Counter()

    def smtp(to_email, **kwargs):
        calls[to_email] += 1
        if to_email in busy and calls[to_email] == 1:
            raise TemporarySMTPRefusal(451)
        return True

    svc = mod.EmailBroadcastService()
    svc.set_email_service(Mock(send_email=smtp))
    svc._safe_status_update = AsyncMock()
    svc._fetch_email_recipients = AsyncMock(return_value=recipients)
    p = mod._EmailProgress()
    await svc._send_emails(22, recipients, CFG, asyncio.Event(), p)
    assert (p.sent, p.failed, p.attempts, p.recovered, p.pending) == (589, 0, 134, 134, 0)
    assert calls == {r.email: 2 if r.email in busy else 1 for r in recipients}
