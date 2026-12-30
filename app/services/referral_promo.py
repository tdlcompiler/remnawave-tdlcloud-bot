"""One scheduled promotion shared by the legacy reward, Telegram and cabinet."""

from datetime import UTC, datetime, timedelta, timezone

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.crud.transaction import REAL_PAYMENT_METHODS
from app.database.models import Transaction, TransactionType


class ReferralPromo(BaseModel):
    starts_at: datetime
    ends_at: datetime
    min_topup_kopeks: int
    base_bonus_kopeks: int
    inviter_bonus_kopeks: int
    first_commission_percent: int | None = None

    def active_at(self, instant: datetime) -> bool:
        return self.starts_at <= instant < self.ends_at

    def notice(self, texts) -> str:
        if not self.active_at(datetime.now(UTC)):
            return ''
        last_day = (self.ends_at - timedelta(seconds=1)).astimezone(timezone(timedelta(hours=3)))
        return texts.t('REFERRAL_PROMO_NOTICE').format(
            end=last_day.strftime('%d.%m %H:%M'),
            minimum=settings.format_price(self.min_topup_kopeks),
            bonus=settings.format_price(self.inviter_bonus_kopeks),
        )


def scheduled_promo() -> ReferralPromo | None:
    base = settings.REFERRAL_INVITER_BONUS_KOPEKS
    multiplier = settings.REFERRAL_PROMO_INVITER_MULTIPLIER
    if (
        not settings.REFERRAL_PROMO_ENABLED
        or not settings.is_referral_program_enabled()
        or settings.is_referral_levels_scheme()
        or base <= 0
        or multiplier <= 1
        or settings.REFERRAL_PROMO_MIN_TOPUP_KOPEKS <= 0
    ):
        return None
    try:
        start = datetime.fromisoformat(settings.REFERRAL_PROMO_START)
        end = datetime.fromisoformat(settings.REFERRAL_PROMO_END)
    except ValueError:
        return None
    if start.tzinfo is None or end.tzinfo is None or start >= end:
        return None
    return ReferralPromo(
        starts_at=start,
        ends_at=end,
        min_topup_kopeks=max(settings.REFERRAL_MINIMUM_TOPUP_KOPEKS, settings.REFERRAL_PROMO_MIN_TOPUP_KOPEKS),
        base_bonus_kopeks=base,
        inviter_bonus_kopeks=base * multiplier,
    )


async def first_payment_promo(
    db: AsyncSession, user_id: int, amount: int, source_id: int | None
) -> ReferralPromo | None:
    promo = scheduled_promo()
    if not promo or not source_id or amount < promo.min_topup_kopeks or datetime.now(UTC) < promo.starts_at:
        return None
    # A previous small deposit may not have set has_made_first_topup.
    # Check the first actual payment, even when its callback was delivered late.
    first = (
        await db.execute(
            select(Transaction.id, Transaction.completed_at, Transaction.amount_kopeks)
            .where(
                Transaction.user_id == user_id,
                Transaction.type.in_([TransactionType.DEPOSIT.value, TransactionType.SUBSCRIPTION_PAYMENT.value]),
                Transaction.payment_method.in_(REAL_PAYMENT_METHODS),
                Transaction.is_completed.is_(True),
                Transaction.amount_kopeks != 0,
            )
            .order_by(Transaction.completed_at.asc().nulls_first(), Transaction.id)
            .limit(1)
        )
    ).first()
    if not first or first.id != source_id or abs(first.amount_kopeks) != amount or not first.completed_at:
        return None
    instant = first.completed_at
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=UTC)
    return promo if promo.active_at(instant) else None
