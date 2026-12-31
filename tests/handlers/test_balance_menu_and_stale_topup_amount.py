"""«Баланс» заменяет rich-меню; запомненная недостача не переживает пополнение; предел суммы — провайдера."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram import types

from app.config import settings
from app.handlers.balance import main as balance_main
from app.keyboards.inline import get_payment_methods_keyboard
from app.services import user_cart_service as cart_module


def _callback() -> SimpleNamespace:
    message = MagicMock(spec=types.Message)
    message.text = message.caption = message.photo = None
    message.edit_text, message.answer, message.delete = AsyncMock(), AsyncMock(), AsyncMock()
    return SimpleNamespace(message=message, answer=AsyncMock(), from_user=SimpleNamespace(language_code='ru'))


def _user(balance: int = 0) -> SimpleNamespace:
    return SimpleNamespace(id=7, language='ru', balance_kopeks=balance, restriction_topup=False)


@pytest.mark.asyncio
async def test_balance_replaces_the_rich_menu(monkeypatch):
    replaced = AsyncMock()
    monkeypatch.setattr(balance_main, 'edit_or_answer_photo', replaced)
    callback = _callback()

    await balance_main.show_balance_menu(callback, _user(12300), AsyncMock())

    replaced.assert_awaited_once()
    assert '123' in replaced.await_args.args[1]
    callback.message.answer.assert_not_awaited()


@pytest.mark.parametrize(
    ('cart', 'balance', 'expected'),
    [
        ({'missing_amount': 5000, 'total_price': 20000}, 15000, 5000),
        # Пополнил, а корзина осталась: недостача пересчитана или исчезла.
        ({'missing_amount': 5000, 'total_price': 20000}, 18000, 2000),
        ({'missing_amount': 5000, 'total_price': 20000}, 25000, 0),
        # В старой корзине цены нет — остаётся записанная сумма.
        ({'missing_amount': 5000}, 25000, 5000),
        ({}, 0, 0),
    ],
)
def test_shortage_follows_the_current_balance(cart, balance, expected):
    assert balance_main._cart_shortage(cart, balance) == expected


@pytest.mark.asyncio
async def test_opening_the_topup_menu_forgets_the_previous_quick_amount(monkeypatch):
    monkeypatch.setattr(
        cart_module.user_cart_service,
        'get_user_cart',
        AsyncMock(return_value={'saved_cart': True, 'missing_amount': 100, 'total_price': 20000}),
    )
    keyboard = MagicMock(return_value=None)
    monkeypatch.setattr(balance_main, 'get_payment_methods_keyboard', keyboard)
    state = AsyncMock()
    state.get_data.return_value = {'platega_pending_amount': 100, 'platega_method': 2, 'other': 1}

    await balance_main.show_payment_methods(_callback(), _user(30000), AsyncMock(), state)

    state.update_data.assert_awaited_once_with(platega_pending_amount=None)
    assert keyboard.call_args.args[0] == 0


def test_shortage_below_the_method_minimum_opens_the_ordinary_input(monkeypatch):
    monkeypatch.setattr(type(settings), 'is_yookassa_enabled', lambda self: True)
    monkeypatch.setattr(settings, 'YOOKASSA_SBP_ENABLED', True)
    monkeypatch.setattr(settings, 'YOOKASSA_MIN_AMOUNT_KOPEKS', 10000)

    def button(amount: int, **kwargs) -> bool:
        rows = get_payment_methods_keyboard(amount, 'ru', **kwargs).inline_keyboard
        data = {item.callback_data for row in rows for item in row}
        return f'topup_amount|yookassa_sbp|{amount}' in data

    assert not button(4000, respect_minimum=True)
    assert button(10000, respect_minimum=True)
    # Экран «не хватает средств» ведёт себя по-прежнему: подсказка просит ввести сумму больше.
    assert button(4000)


@pytest.mark.parametrize(
    ('method', 'expected'),
    [
        ('platega', 100_000_000),
        ('yookassa_sbp', 7_000_000),
        ('cryptobot', 10_000_000),
        ('stars', 5_000_000),
    ],
)
def test_manual_limit_is_the_one_shown_by_the_provider(monkeypatch, method, expected):
    monkeypatch.setattr(settings, 'PLATEGA_MAX_AMOUNT_KOPEKS', 100_000_000)
    monkeypatch.setattr(settings, 'YOOKASSA_MAX_AMOUNT_KOPEKS', 7_000_000)

    assert balance_main._manual_topup_limit(method) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('balance', 'cycle', 'expected'), [(-6366, 123, 26366), (5000, 123, 15000), (20000, 123, 0), (-6366, 124, 0)]
)
async def test_autopay_notification_refreshes_shortfall(monkeypatch, balance, cycle, expected):
    from datetime import UTC, datetime

    from app.database.crud import subscription as crud
    from app.services import autopay_period
    from app.services.pricing_engine import pricing_engine

    sub = SimpleNamespace(autopay_enabled=True, end_date=datetime.fromtimestamp(cycle, UTC))
    lookup = AsyncMock(return_value=sub)
    monkeypatch.setattr(crud, 'get_subscription_by_id_for_user', lookup)
    monkeypatch.setattr(autopay_period, 'resolve_subscription_autopay_period', lambda sub: 30)
    monkeypatch.setattr(
        pricing_engine, 'calculate_renewal_price', AsyncMock(return_value=SimpleNamespace(final_total=20000))
    )
    monkeypatch.setattr(type(settings), 'is_yookassa_enabled', lambda self: True)
    monkeypatch.setattr(settings, 'YOOKASSA_MIN_AMOUNT_KOPEKS', 100)
    callback = _callback()
    callback.data = 'autopay_topup:42:123'
    db = AsyncMock()
    state = AsyncMock()
    state.get_data.return_value = {}
    await balance_main.show_payment_methods(callback, _user(balance), db, state)
    lookup.assert_awaited_once_with(db, 42, 7)
    if expected:
        keyboard = callback.message.edit_text.await_args.kwargs['reply_markup']
        assert f'topup_amount|yookassa|{expected}' in [b.callback_data for row in keyboard.inline_keyboard for b in row]
    else:
        callback.message.edit_text.assert_not_awaited()
        assert callback.answer.await_args.kwargs['show_alert']
