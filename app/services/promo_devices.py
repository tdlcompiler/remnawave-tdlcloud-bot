"""Use only server-side RemnaWave bindings, never a client-supplied HWID."""

import asyncio
import hashlib

from sqlalchemy import select

from app.database.models import Subscription, User
from app.services.remnawave_service import RemnaWaveService


async def device_keys(db, user_id: int, promo_id: int) -> set[str]:
    panels = set(await db.scalars(select(Subscription.remnawave_id).where(Subscription.user_id == user_id)))
    panels.add(await db.scalar(select(User.remnawave_id).where(User.id == user_id)))
    panels.discard(None)
    if not panels:
        return set()
    keys = set()
    async with asyncio.timeout(10), RemnaWaveService().get_api_client() as api:
        for panel in panels:
            response = await api.get_user_devices_all(panel)
            devices = response['devices']
            if response['total'] != len(devices):
                raise ValueError('Incomplete device list')
            for device in devices:
                raw = device.get('hwid') or device.get('deviceId')
                if not isinstance(raw, str) or not raw.strip():
                    raise ValueError('Invalid device')
                value = f'{promo_id}:{raw.strip().casefold()}'
                keys.add(hashlib.sha256(value.encode()).hexdigest())
    return keys
