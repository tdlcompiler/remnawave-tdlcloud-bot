"""One persistent queue for the Telegram and cabinet administrators."""

import asyncio
from datetime import UTC, datetime

import structlog
from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.cabinet.schemas.broadcasts import ScheduleCreate, ScheduledMessage, ScheduleEdit
from app.database.database import AsyncSessionLocal
from app.database.models import BroadcastHistory, User
from app.services.permission_service import PermissionService


logger = structlog.get_logger(__name__)
B = BroadcastHistory


def _future(value: datetime) -> datetime:
    if value <= datetime.now(UTC):
        raise HTTPException(422, 'Schedule must be in the future')
    return value.astimezone(UTC)


def _buttons(message: ScheduledMessage) -> dict:
    return {
        'selected_buttons': message.selected_buttons,
        'custom_buttons': [button.model_dump(mode='json') for button in message.custom_buttons],
    }


def restore_message(row: BroadcastHistory) -> ScheduledMessage:
    return ScheduledMessage(
        channel=row.channel,
        target=None if row.audience is not None else row.target_type,
        audience=row.audience,
        category=row.category,
        message_text=row.message_text,
        media={'type': row.media_type, 'file_id': row.media_file_id, 'caption': row.media_caption}
        if row.has_media
        else None,
        email_subject=row.email_subject,
        email_html_content=row.email_html_content,
        **row.schedule_buttons,
    )


async def create(db: AsyncSession, admin: User, request: ScheduleCreate) -> list[BroadcastHistory]:
    from app.cabinet.routes.admin_broadcasts import prepare_broadcast

    if len({m.channel for m in request.messages}) != len(request.messages):
        raise HTTPException(422, 'Duplicate channel')
    rows = []
    for message in request.messages:
        row = await prepare_broadcast(db, message, admin)
        row.status = 'scheduled'
        row.scheduled_at = _future(request.scheduled_at)
        row.schedule_buttons = _buttons(message)
        row.schedule_version = 1
        row.schedule_key = f'{admin.id}:{request.request_id}:{message.channel}'
        rows.append(row)
    db.add_all(rows)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(409, 'Check the schedule before retrying') from exc
    return rows


async def _change(db: AsyncSession, row_id: int, version: int, **values) -> BroadcastHistory:
    result = await db.execute(
        update(B)
        .where(B.id == row_id, B.status == 'scheduled', B.schedule_version == version)
        .values(**values, schedule_version=version + 1)
        .returning(B)
        .execution_options(populate_existing=True, synchronize_session=False)
    )
    row = result.scalar_one_or_none()
    if not row:
        raise HTTPException(409, 'Broadcast already changed or started')
    await db.commit()
    return row


async def edit(db: AsyncSession, admin: User, row_id: int, request: ScheduleEdit) -> BroadcastHistory:
    from app.cabinet.routes.admin_broadcasts import prepare_broadcast

    previous = await db.get(B, row_id)
    if not previous or previous.channel != request.message.channel:
        raise HTTPException(409, 'Broadcast unavailable or channel changed')
    prepared = await prepare_broadcast(db, request.message, admin)
    fields = (
        'target_type',
        'audience',
        'message_text',
        'category',
        'email_subject',
        'email_html_content',
        'has_media',
        'media_type',
        'media_file_id',
        'media_caption',
        'admin_id',
        'admin_name',
    )
    return await _change(
        db,
        row_id,
        request.version,
        scheduled_at=_future(request.scheduled_at),
        schedule_buttons=_buttons(request.message),
        **{field: getattr(prepared, field) for field in fields},
    )


async def cancel(db: AsyncSession, row_id: int, version: int) -> BroadcastHistory:
    return await _change(db, row_id, version, status='cancelled', completed_at=datetime.now(UTC))


async def dispatch_one(db: AsyncSession) -> bool:
    from app.cabinet.routes.admin_broadcasts import launch_broadcast, prepare_broadcast

    # Compare-and-set before calling either delivery service. Never replay a claimed
    # delivery on restart: Telegram cannot deduplicate a partially delivered batch.
    due = (B.status == 'scheduled', B.scheduled_at <= datetime.now(UTC))
    next_id = select(B.id).where(*due).order_by(B.scheduled_at, B.id).limit(1).scalar_subquery()
    result = await db.execute(
        update(B)
        .where(B.id == next_id, *due)
        .values(status='queued')
        .returning(B)
        .execution_options(populate_existing=True, synchronize_session=False)
    )
    row = result.scalar_one_or_none()
    if row is None:
        return False
    row_id = row.id
    try:
        admin = await db.get(User, row.admin_id) if row.admin_id else None
        if (
            not admin
            or admin.status != 'active'
            or not (await PermissionService.check_permission(db, admin, 'broadcasts:send'))[0]
        ):
            raise PermissionError('Sender no longer authorized')
        message = restore_message(row)
        await prepare_broadcast(db, message, admin)
    except (ValueError, PermissionError, HTTPException, TypeError) as exc:
        logger.warning('Scheduled broadcast rejected', broadcast_id=row_id, reason=type(exc).__name__)
        row.status = 'failed'
        row.completed_at = datetime.now(UTC)
        await db.commit()
        return True
    await db.commit()
    try:
        await launch_broadcast(row, message)
    except Exception:
        logger.exception('Scheduled broadcast launch failed', broadcast_id=row_id)
        await db.execute(
            update(B)
            .where(B.id == row_id, B.status == 'queued')
            .values(status='failed', completed_at=datetime.now(UTC))
        )
        await db.commit()
    return True


async def run_scheduler() -> None:
    while True:
        try:
            async with AsyncSessionLocal() as db:
                if await dispatch_one(db):
                    continue
        except Exception:
            logger.exception('Broadcast scheduler iteration failed')
        await asyncio.sleep(5)
