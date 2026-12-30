"""Telegram controls for the same queue as the cabinet."""

from datetime import datetime, timedelta, timezone
from html import escape

from aiogram import types
from aiogram.fsm.context import FSMContext
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.cabinet.schemas.broadcasts import ScheduleCreate, ScheduledMessage, ScheduleEdit
from app.database.models import BroadcastHistory, User
from app.handlers.admin.messages import get_target_display_name, safe_edit_or_send_text
from app.localization.texts import get_texts
from app.services import broadcast_schedule
from app.states import AdminStates
from app.utils.decorators import admin_required, error_handler


MSK = timezone(timedelta(hours=3))
FORMAT = '%d.%m.%Y %H:%M'


def _button(text, data):
    return types.InlineKeyboardButton(text=text, callback_data=f'bplan:{data}')


def _keyboard(*rows):
    return types.InlineKeyboardMarkup(inline_keyboard=list(rows))


def _time(row):
    return row.scheduled_at.astimezone(MSK).strftime(FORMAT)


def _title(row):
    return (row.email_subject or row.message_text or '').replace('\n', ' ')[:40]


def _draft(data):
    media = None
    if data.get('has_media'):
        media = {'type': data['media_type'], 'file_id': data['media_file_id']}
    return ScheduledMessage(
        channel='telegram',
        target=data['broadcast_target'],
        message_text=data['broadcast_message'],
        selected_buttons=data['selected_buttons'],
        media=media,
    )


@admin_required
@error_handler
async def manage_schedule(callback: types.CallbackQuery, db_user: User, state: FSMContext, db: AsyncSession):
    t = get_texts(db_user.language).t
    _, action, key, *rest = callback.data.split(':')
    back = [_button(t('PLAN_LIST'), 'list:0')]
    if action == 'list':
        await state.clear()
        offset = int(key)
        rows = (
            await db.scalars(
                select(BroadcastHistory)
                .where(BroadcastHistory.status == 'scheduled')
                .order_by(BroadcastHistory.scheduled_at, BroadcastHistory.id)
                .offset(offset)
                .limit(7)
            )
        ).all()
        buttons = [[_button(f'{_time(row)} · {row.channel} · {_title(row)}', f'view:{row.id}')] for row in rows[:6]]
        nav = []
        if offset:
            nav.append(_button('‹', f'list:{max(0, offset - 6)}'))
        if len(rows) > 6:
            nav.append(_button('›', f'list:{offset + 6}'))
        if nav:
            buttons.append(nav)
        buttons.append([types.InlineKeyboardButton(text=t('BACK'), callback_data='admin_messages')])
        text = f'<b>{t("PLAN_LIST")}</b> · MSK' if rows else t('PLAN_EMPTY')
        await safe_edit_or_send_text(callback, text, _keyboard(*buttons))
    elif action == 'new':
        data = await state.get_data()
        if key != data.get('broadcast_draft_id') or not data.get('broadcast_message'):
            await callback.answer(t('PLAN_CHANGED'), show_alert=True)
            return
        await state.set_state(AdminStates.scheduling_broadcast)
        await state.update_data(plan_action='new', plan_id=key)
        await safe_edit_or_send_text(callback, t('PLAN_TIME'), _keyboard(back))
    else:
        row = await db.get(BroadcastHistory, int(key))
        if not row or row.status != 'scheduled' or (rest and int(rest[0]) != row.schedule_version):
            await callback.answer(t('PLAN_CHANGED'), show_alert=True)
            return
        ref = f'{row.id}:{row.schedule_version}'
        if action == 'view':
            await state.clear()
            target = get_target_display_name(row.target_type, db_user.language)
            if row.audience:
                target = ', '.join(f'{c["field"]} {c["operator"]} {c["value"]}' for c in row.audience['conditions'])
            body = row.email_html_content if row.channel == 'email' else row.message_text
            text = (
                f'<b>#{row.id} · {row.channel}</b> · {row.category}\n🗓 {_time(row)} MSK\n'
                f'👥 {escape(target[:250])}\n\n{escape((row.email_subject or "")[:150])}\n{escape(body[:2200])}'
            )
            buttons = [[_button(t('PLAN_MOVE'), f'time:{ref}'), _button(t('PLAN_EDIT'), f'body:{ref}')]]
            if row.channel == 'email':
                buttons.append([_button(t('PLAN_SUBJECT'), f'subject:{ref}')])
            buttons.extend([[_button(t('PLAN_CANCEL'), f'ask:{ref}')], back])
            await safe_edit_or_send_text(callback, text, _keyboard(*buttons))
        elif action == 'ask' and rest:
            await safe_edit_or_send_text(
                callback,
                f'{t("PLAN_CONFIRM")} #{row.id} · {_time(row)} MSK',
                _keyboard([_button(t('PLAN_CANCEL'), f'cancel:{ref}')], [_button(t('BACK'), f'view:{row.id}')]),
            )
        elif action == 'cancel' and rest:
            try:
                await broadcast_schedule.cancel(db, row.id, row.schedule_version)
            except HTTPException:
                await callback.answer(t('PLAN_CHANGED'), show_alert=True)
                return
            await state.clear()
            await safe_edit_or_send_text(callback, t('PLAN_CANCELLED'), _keyboard(back))
        elif action in {'time', 'body', 'subject'} and rest:
            await state.clear()
            await state.set_state(AdminStates.scheduling_broadcast)
            await state.update_data(plan_action=action, plan_id=row.id, plan_version=row.schedule_version)
            prompt = {'time': 'PLAN_TIME', 'body': 'PLAN_BODY', 'subject': 'PLAN_NEW_SUBJECT'}[action]
            await safe_edit_or_send_text(
                callback, f'#{row.id} · {t(prompt)}', _keyboard([_button(t('BACK'), f'view:{row.id}')])
            )
    await callback.answer()


@admin_required
@error_handler
async def schedule_input(message: types.Message, db_user: User, state: FSMContext, db: AsyncSession):
    t = get_texts(db_user.language).t
    data = await state.get_data()
    action = data.get('plan_action')
    value = message.text.strip()
    if action in ('new', 'time'):
        try:
            when = datetime.strptime(value, FORMAT).replace(tzinfo=MSK)
            if when <= datetime.now(MSK):
                raise ValueError
        except ValueError:
            await message.answer(t('PLAN_TIME'))
            return
    try:
        if action == 'new':
            request = ScheduleCreate(request_id=data['plan_id'], scheduled_at=when, messages=[_draft(data)])
            (row,) = await broadcast_schedule.create(db, db_user, request)
        else:
            row = await db.get(BroadcastHistory, data['plan_id'])
            if not row or row.status != 'scheduled' or row.schedule_version != data['plan_version']:
                raise HTTPException(409)
            payload = broadcast_schedule.restore_message(row).model_dump()
            if action == 'subject' and row.channel == 'email':
                payload['email_subject'] = value
            elif action == 'body':
                payload['email_html_content' if row.channel == 'email' else 'message_text'] = value
                if payload['media']:
                    payload['media']['caption'] = None
            request = ScheduleEdit(
                version=row.schedule_version,
                scheduled_at=when if action == 'time' else row.scheduled_at,
                message=payload,
            )
            row = await broadcast_schedule.edit(db, db_user, row.id, request)
    except (HTTPException, ValidationError) as exc:
        conflict = isinstance(exc, HTTPException) and exc.status_code == 409
        await message.answer(
            t('PLAN_CHANGED' if conflict else 'PLAN_INVALID'),
            reply_markup=_keyboard([_button(t('PLAN_LIST'), 'list:0')]),
        )
        return
    await state.clear()
    await message.answer(
        f'✅ {t("PLAN_SAVED")} #{row.id}\n🗓 {_time(row)} MSK',
        reply_markup=_keyboard([_button(t('PLAN_LIST'), 'list:0')]),
    )
