from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.config import settings
from app.services import referral_commission_ledger, referral_promo, referral_service
from tests.services import test_referral_rewards_baseline as baseline


@pytest.fixture
def promo(monkeypatch):
    data = baseline.wired.__wrapped__(monkeypatch)
    for name, value in {
        'REFERRAL_PROMO_ENABLED': True,
        'REFERRAL_PROMO_START': '2027-01-01T00:00:00+03:00',
        'REFERRAL_PROMO_END': '2027-01-11T00:00:00+03:00',
        'REFERRAL_PROMO_MIN_TOPUP_KOPEKS': 12000,
        'REFERRAL_PROMO_INVITER_MULTIPLIER': 2,
        'REFERRAL_MINIMUM_TOPUP_KOPEKS': 3000,
        'REFERRAL_FIRST_TOPUP_BONUS_KOPEKS': 3000,
        'REFERRAL_INVITER_BONUS_KOPEKS': 3000,
        'REFERRAL_COMMISSION_PERCENT': 10,
        'REFERRAL_MAX_COMMISSION_PAYMENTS': 2,
        'REFERRAL_REWARD_SCHEME': 'legacy',
    }.items():
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr(referral_commission_ledger, 'is_payment_disputed', AsyncMock(return_value=False))
    monkeypatch.setattr(referral_service, 'is_payment_fully_refunded', AsyncMock(return_value=False))
    # A callback delivered after the end must use the recorded payment time.
    clock = Mock(wraps=datetime)
    clock.now.return_value = datetime.fromisoformat('2027-01-12T00:00:00Z')
    monkeypatch.setattr(referral_promo, 'datetime', clock)
    return data


@pytest.mark.parametrize(
    ('paid_at', 'amount', 'first_id', 'bonus'),
    [
        ('2026-12-31T20:59:59Z', 12000, 5, 3000),
        ('2026-12-31T21:00:00Z', 12000, 5, 6000),
        ('2027-01-10T20:59:59Z', 12000, 5, 6000),
        ('2027-01-10T21:00:00Z', 12000, 5, 3000),
        ('2027-01-02T00:00:00Z', 11999, 5, 3000),
        ('2027-01-02T00:00:00Z', 24000, 5, 6000),
        ('2027-01-02T00:00:00Z', 12000, 4, 3000),
    ],
)
async def test_first_and_repeat(promo, paid_at, amount, first_id, bonus):
    db = AsyncMock()
    source = SimpleNamespace(id=first_id, amount_kopeks=amount, completed_at=datetime.fromisoformat(paid_at))
    db.execute.return_value = SimpleNamespace(rowcount=1, first=lambda: source)
    assert await referral_service.process_referral_topup(db, 2, amount, bot=object(), source_transaction_id=5)
    assert [c['amount'] for c in promo.balance_credits] == [3000, bonus + amount // 10]
    assert promo.earnings[0]['promo_extra_kopeks'] == bonus - 3000
    assert promo.earnings[0]['reason'] == 'referral_first_topup'
    if bonus == 6000:
        assert 'Новогодний бонус' in referral_service.send_referral_notification.await_args.args[2]
    assert await referral_service.process_referral_topup(db, 2, 12000, source_transaction_id=6)
    assert promo.earnings[-1]['amount_kopeks'] == 1200


async def test_concurrent_claim_lost(promo):
    db = AsyncMock()
    db.execute.return_value = SimpleNamespace(rowcount=0)
    assert await referral_service.process_referral_topup(db, 2, 12000, source_transaction_id=5)
    assert not promo.balance_credits


def test_disabled_and_invalid_schedule(promo, monkeypatch):
    monkeypatch.setattr(settings, 'REFERRAL_PROMO_ENABLED', False)
    assert referral_promo.scheduled_promo() is None
    monkeypatch.setattr(settings, 'REFERRAL_PROMO_ENABLED', True)
    monkeypatch.setattr(settings, 'REFERRAL_PROMO_END', '2027-01-11')
    assert referral_promo.scheduled_promo() is None
