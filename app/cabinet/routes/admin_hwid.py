"""Superadmin-only HWID controls shared with Telegram."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.cabinet.dependencies import get_cabinet_db, require_permission
from app.database.models import User
from app.services import hwid_guard as guard


router = APIRouter(prefix='/admin/remnawave/hwid', tags=['HWID'])
Admin = Annotated[User, Depends(require_permission('*:*'))]
DB = Annotated[AsyncSession, Depends(get_cabinet_db)]


@router.get('')
async def settings(admin: Admin, db: DB):
    return await guard.overview(db)


@router.post('/scan')
async def scan(admin: Admin, db: DB):
    current = await guard.overview(db)
    return {**current, 'groups': await guard.scan(db, current['policy'])}


@router.post('/preview')
async def preview(body: guard.Request, admin: Admin, db: DB):
    try:
        return await guard.preview(db, admin.id, body)
    except guard.GuardError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post('/confirm/{token}')
async def confirm(token: str, request: Request, admin: Admin, db: DB):
    try:
        bot = getattr(request.app.state, 'bot', None)
        if not bot:
            raise HTTPException(503, 'Бот недоступен')
        return {'result': await guard.confirm(db, bot, admin.id, token)}
    except guard.GuardError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post('/review')
async def review(body: guard.Review, admin: Admin, db: DB):
    try:
        return await guard.mark_review(db, admin.id, body)
    except guard.GuardError as exc:
        raise HTTPException(409, str(exc)) from exc
