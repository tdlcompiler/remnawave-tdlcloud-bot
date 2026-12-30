from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.cabinet.routes import admin_broadcasts as api
from app.cabinet.schemas.broadcasts import ScheduleCreate, ScheduledMessage, ScheduleEdit
from app.database.models import BroadcastHistory, PromoGroup, Tariff, User
from app.handlers.admin.scheduled_messages import _draft, schedule_input
from app.services import broadcast_schedule as queue
from tests.fixtures.sqlite_memory import memory_session


TABLES = [t.__table__ for t in (User, PromoGroup, Tariff, BroadcastHistory)]
pytestmark = pytest.mark.asyncio


def payload():
    return ScheduleCreate(
        request_id=uuid4(),
        scheduled_at=datetime.now(UTC) + timedelta(days=1),
        messages=[
            ScheduledMessage(
                channel='telegram',
                category='promo',
                message_text='<b>Hello</b>',
                audience={'conditions': [{'field': 'basic', 'value': 'all'}]},
                media={'type': 'photo', 'file_id': 'example_telegram_file_id'},
                custom_buttons=[{'label': 'Test', 'action_type': 'url', 'action_value': 'https://example.org'}],
            ),
            ScheduledMessage(channel='email', target='all_email', email_subject='Subject', email_html_content='Body'),
        ],
    )


async def seed(db, monkeypatch):
    monkeypatch.setattr(api.broadcast_service, 'start_broadcast', AsyncMock())
    monkeypatch.setattr(api.email_broadcast_service, 'start_broadcast', AsyncMock())
    monkeypatch.setattr(queue.PermissionService, 'check_permission', AsyncMock(return_value=(True, 'ok')))
    admin = User(id=1, telegram_id=1251, language='ru', username='Admin')
    db.add(admin)
    await db.commit()
    return admin


async def test_delivery_after_restart_only_once(monkeypatch):
    async with memory_session(monkeypatch, TABLES) as db:
        admin = await seed(db, monkeypatch)
        telegram, email = await api.schedule_broadcasts(payload(), admin, db)
        assert not await queue.dispatch_one(db)
        api.broadcast_service.start_broadcast.assert_not_awaited()
        listing = await api.list_broadcasts(admin, db, 20, 0, scheduled=True)
        assert listing.total == 2 and telegram.schedule_version == 1
        await api.cancel_schedule(email.id, 1, admin, db)
        row = await db.get(BroadcastHistory, telegram.id)
        row.scheduled_at = datetime.now(UTC) - timedelta(seconds=5)
        await db.commit()
        async with AsyncSession(db.bind, expire_on_commit=False) as restarted:
            assert await queue.dispatch_one(restarted)
            assert not await queue.dispatch_one(restarted)
            with pytest.raises(HTTPException) as conflict:
                await queue.cancel(restarted, telegram.id, 1)
            assert conflict.value.status_code == 409
        api.broadcast_service.start_broadcast.assert_awaited_once()
        config = api.broadcast_service.start_broadcast.await_args.args[1]
        assert config.category == 'promo' and config.media.caption == '<b>Hello</b>'
        assert config.selected_buttons == ['home'] and config.custom_buttons[0]['label'] == 'Test'
        assert config.audience.conditions[0].value == 'all'
        api.email_broadcast_service.start_broadcast.assert_not_awaited()


async def test_bot_to_cabinet_edit_and_stale_cancel(monkeypatch):
    async with memory_session(monkeypatch, TABLES) as db:
        admin = await seed(db, monkeypatch)
        request = payload()
        request.messages = [_draft({'broadcast_target': 'active', 'broadcast_message': 'One', 'selected_buttons': []})]
        (row,) = await queue.create(db, admin, request)
        change = queue.restore_message(row)
        change.message_text = 'Two'
        updated = await api.edit_schedule(
            row.id,
            ScheduleEdit(version=1, scheduled_at=request.scheduled_at + timedelta(days=1), message=change),
            admin,
            db,
        )
        assert updated.schedule_version == 2 and updated.message_text == 'Two' and updated.target_type == 'active'
        with pytest.raises(HTTPException) as stale:
            await queue.cancel(db, row.id, 1)
        assert stale.value.status_code == 409
        assert (await queue.cancel(db, row.id, 2)).status == 'cancelled'


async def test_cabinet_to_bot_edit_and_email_dispatch(monkeypatch):
    async with memory_session(monkeypatch, TABLES) as db:
        admin = await seed(db, monkeypatch)
        tg, email = await api.schedule_broadcasts(payload(), admin, db)
        state, message = AsyncMock(), AsyncMock()
        state.get_data.return_value = dict(plan_id=email.id, plan_version=1, plan_action='body')
        message.text = '<b>Revised</b>'
        await schedule_input.__wrapped__.__wrapped__(message, admin, state, db)
        row = await db.get(BroadcastHistory, email.id)
        assert row.email_html_content == message.text
        row.scheduled_at = datetime.now(UTC) - timedelta(seconds=5)
        await db.commit()
        assert await queue.dispatch_one(db)
        assert api.email_broadcast_service.start_broadcast.await_args.args[1].email_html_content == message.text
        assert (await db.get(BroadcastHistory, tg.id)).status == 'scheduled'


async def test_invalid_requests_are_atomic_and_retries_do_not_duplicate(monkeypatch):
    async with memory_session(monkeypatch, TABLES) as db:
        admin = await seed(db, monkeypatch)
        with pytest.raises(ValidationError):
            ScheduleCreate(request_id=uuid4(), scheduled_at='2027-01-01T10:00', messages=payload().messages)
        past = payload()
        past.scheduled_at = datetime.now(UTC) - timedelta(days=1)
        with pytest.raises(HTTPException):
            await queue.create(db, admin, past)
        invalid = payload()
        invalid.messages[1].email_subject = ' '
        with pytest.raises(HTTPException):
            await queue.create(db, admin, invalid)
        assert not await db.scalar(select(func.count(BroadcastHistory.id)))
        request = payload()
        await queue.create(db, admin, request)
        with pytest.raises(HTTPException) as duplicate:
            await queue.create(db, admin, request)
        assert duplicate.value.status_code == 409
        assert await db.scalar(select(func.count(BroadcastHistory.id))) == 2


async def test_revoked_permission_blocks_dispatch(monkeypatch):
    async with memory_session(monkeypatch, TABLES) as db:
        admin = await seed(db, monkeypatch)
        tg, _ = await queue.create(db, admin, payload())
        tg.scheduled_at = datetime.now(UTC) - timedelta(seconds=1)
        await db.commit()
        queue.PermissionService.check_permission.return_value = (False, 'revoked')
        assert await queue.dispatch_one(db)
        assert tg.status == 'failed'
        api.broadcast_service.start_broadcast.assert_not_awaited()


async def test_bot_schedule_midnight_and_preserve_attachment(monkeypatch):
    async with memory_session(monkeypatch, TABLES) as db:
        admin = await seed(db, monkeypatch)
        state, message = AsyncMock(), AsyncMock()
        state.get_data.return_value = dict(
            plan_action='new',
            plan_id=uuid4().hex,
            broadcast_target='all',
            broadcast_message='Hello',
            selected_buttons=['home'],
            has_media=True,
            media_type='photo',
            media_file_id='photo_id_for_test',
        )
        message.text = '01.01.2000 00:00'
        await schedule_input.__wrapped__.__wrapped__(message, admin, state, db)
        assert not await db.scalar(select(func.count(BroadcastHistory.id)))
        year = datetime.now(UTC).year + 1
        message.text = f'01.01.{year} 00:00'
        await schedule_input.__wrapped__.__wrapped__(message, admin, state, db)
        listing = await api.list_broadcasts(admin, db, 20, 0, scheduled=True)
        assert listing.total == 1
        row = await db.scalar(select(BroadcastHistory))
        assert row.scheduled_at == datetime(year - 1, 12, 31, 21, tzinfo=UTC)
        assert row.media_file_id == 'photo_id_for_test'
        state.clear.assert_awaited_once()
        api.broadcast_service.start_broadcast.assert_not_awaited()
