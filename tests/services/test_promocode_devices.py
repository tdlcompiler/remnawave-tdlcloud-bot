from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.database.models import Base, PromoCode, PromoCodeType, PromoCodeUse, PromoDeviceClaim, Subscription, User
from app.services import promo_devices
from app.services.promocode_service import PromoCodeService
from tests.fixtures.sqlite_memory import memory_session


pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def setup(monkeypatch):
    async with memory_session(monkeypatch, list(Base.metadata.sorted_tables)) as db:
        db.add_all([User(id=1, remnawave_id=101), User(id=2, remnawave_id=102), User(id=3)])
        db.add(Subscription(id=1, user_id=1, remnawave_id=103, end_date=datetime.now(UTC)))
        for i in [1, 2, 3]:
            db.add(
                PromoCode(
                    id=i,
                    code=f'GIFT{i}',
                    type=PromoCodeType.BALANCE.value,
                    balance_bonus_kopeks=100,
                    one_per_hwid=i != 3,
                    max_uses=10,
                )
            )
        await db.commit()
        api = AsyncMock()

        async def devices(panel):
            return {'devices': [{'hwid': {101: ' Private-A ', 102: 'private-b', 103: 'PRIVATE-B'}[panel]}], 'total': 1}

        api.get_user_devices_all.side_effect = devices
        ctx = AsyncMock()
        ctx.__aenter__.return_value = api
        monkeypatch.setattr(promo_devices.RemnaWaveService, 'get_api_client', Mock(return_value=ctx))
        service = PromoCodeService()
        service._apply_promocode_effects = AsyncMock(return_value='ok')
        yield db, api, service


async def test_any_shared_device_rejected_across_accounts_per_code(setup):
    db, api, svc = setup
    assert (await svc.activate_promocode(db, 1, 'GIFT1'))['success']
    assert (await svc.activate_promocode(db, 2, 'GIFT1'))['error'] == 'device_used'
    assert (await db.get(PromoCode, 1)).current_uses == 1
    assert (await svc.activate_promocode(db, 2, 'GIFT2'))['success']
    keys = list(await db.scalars(select(PromoDeviceClaim.fingerprint)))
    assert len(set(keys)) == 3 and all(len(k) == 64 and 'private' not in k for k in keys)
    assert svc._apply_promocode_effects.await_count == 2


async def test_fail_closed_and_ordinary_codes_bypass_panel(setup):
    db, api, svc = setup
    assert (await svc.activate_promocode(db, 3, 'GIFT1'))['error'] == 'device_required'
    api.get_user_devices_all.side_effect = TimeoutError()
    assert (await svc.activate_promocode(db, 2, 'GIFT1'))['error'] == 'device_unavailable'
    assert (await db.get(PromoCode, 1)).current_uses == 0
    assert (await svc.activate_promocode(db, 2, 'GIFT3'))['success']
    assert api.get_user_devices_all.await_count == 1


async def test_failure_frees_device_reservations(setup):
    db, api, svc = setup
    svc._apply_promocode_effects.side_effect = ValueError('subscription_not_found')
    assert (await svc.activate_promocode(db, 1, 'GIFT1'))['error'] == 'subscription_not_found'
    assert await db.scalar(select(PromoDeviceClaim.use_id)) is None
    assert await db.scalar(select(PromoCodeUse.id)) is None
    svc._apply_promocode_effects.side_effect = None
    assert (await svc.activate_promocode(db, 2, 'GIFT1'))['success']
