"""Telegram controls for HWID review and default notification texts."""

import html
from datetime import datetime, timedelta, timezone

from aiogram import types
from aiogram.fsm.context import FSMContext
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models import User
from app.services import hwid_guard as guard
from app.services.hwid_conflict_service import HwidConflictService
from app.states import AdminStates
from app.utils.decorators import admin_required, error_handler


SCOPE = {'all': 'Все', 'first': 'Старший аккаунт', 'excess': 'Кандидаты'}
OPTIONS = {
    'mode': {'manual': 'Вручную', 'watch': 'Наблюдать', 'block': 'Автоблокировка'},
    'channel': {'telegram': 'Telegram', 'email': 'Почта', 'both': 'Оба канала', 'fallback': 'Telegram или почта'},
    'warning_recipients': SCOPE,
    'recipients': {**SCOPE, 'excess': 'Заблокированные', 'none': 'Никто'},
    'warn_before': {'yes': 'Да', 'no': 'Нет'},
    'alerts': {'yes': 'Да', 'no': 'Нет'},
}
LABELS = {
    'mode': 'Режим',
    'channel': 'Каналы',
    'recipients': 'При блокировке',
    'warning_recipients': 'Предупреждения',
    'warn_before': 'Предупредить за один аккаунт до порога',
    'alerts': 'Действия в админ-канал',
    'threshold': 'С какого аккаунта (2–50)',
    'interval': 'Период, минут (15–1440)',
    'exempt': 'Исключения · ID через пробел или 0',
    'subject': 'Тема письма',
    'warning': 'Текст предупреждения',
    'blocked': 'Текст блокировки',
    'referral_warning': 'Предупреждение за рефералов',
}


def btn(label, action):
    return types.InlineKeyboardButton(text=label, callback_data='hg:' + action)


BACK = [btn('← Настройки', 'home')]


def keyboard(rows):
    return types.InlineKeyboardMarkup(inline_keyboard=rows)


def home(data):
    p = data['policy']
    lines = [
        '🛡 Проверка аккаунтов · HWID',
        '',
        f'С {p.threshold}-го аккаунта по дате регистрации. Учитываем платные подписки и триалы, включая истёкшие. Администраторов и исключения не считаем.',
        'Блокировка касается только активных триалов без оплат. Переход на триал сам по себе не приводит к блокировке.',
        'Наблюдение ведёт журнал. В канал отправляем только успешные предупреждения и блокировки.',
        '',
        f'Исключения: {", ".join(map(str, p.exempt))[:250] or "нет"}',
    ]
    rows = [[btn('🛡 Триалы · 2-й аккаунт предупредить, с 3-го блокировать', 'preset')]]
    for field, items in OPTIONS.items():
        key = getattr(p, field)
        if field in ('alerts', 'warn_before'):
            key = 'yes' if key else 'no'
        rows.append([btn(f'{LABELS[field]} · {items[key]}', f'select:{field}')])
    rows.extend(
        [
            [
                btn(f'С №{p.threshold}', 'input:threshold'),
                btn(f'{p.interval} мин', 'input:interval'),
                btn('Исключения', 'input:exempt'),
            ],
            [btn('✍️ Предупреждение', 'input:warning'), btn('🔒 Блокировка', 'input:blocked')],
            [btn('🔗 Предупреждение за рефералов', 'input:referral_warning')],
            [btn('Тема письма', 'input:subject'), btn('Журнал', 'log')],
            [btn('🔎 Проверить сейчас', 'scan'), btn('📨 Триалы · рассылка', 'warn')],
            [types.InlineKeyboardButton(text='← Конфликты HWID', callback_data='admin_rw_hwid_conflicts')],
        ]
    )
    return '\n'.join(lines), rows


CATEGORIES = {
    'queue': 'На проверку',
    'trial': 'Триалы',
    'manual': 'Продления',
    'switch': 'Платная → триал',
    'referral': 'Начисления',
    'promo': 'Промокоды',
    'done': 'Проверено',
    'all': 'Все',
}


def page_view(groups, offset, category='queue'):
    tabs = [
        btn(
            f'{"✓ " if name == category else ""}{label} · {sum(guard.matches(g, name) for g in groups)}',
            f'page:0:{name}',
        )
        for name, label in CATEGORIES.items()
    ]
    rows = [tabs[i : i + 2] for i in range(0, len(tabs), 2)]
    groups = [g for g in groups if guard.matches(g, category)]
    offset = min(offset, max(0, (len(groups) - 1) // 8 * 8))
    for g in groups[offset : offset + 8]:
        labels = []
        if g['reviewed']:
            labels.append('✓')
        if g['amount']:
            labels.append(f'{g["amount"] / 100:.2f} ₽')
        if g.get('manual'):
            labels.append(f'Ручная проверка ×{g["manual"]}')
        if g['trials']:
            labels.append(f'Триал ×{len(g["trials"])}')
        if g.get('transitions'):
            labels.append('Платная → триал')
        if g.get('warnings'):
            labels.append('Предупреждение')
        if g['repeated']:
            labels.append('Промокод')
        rows.append(
            [
                btn(
                    ' · '.join([g['device'], *labels]) if labels else f'{g["device"]} · {len(g["accounts"])} акк.',
                    f'case:{g["key"]}:0:{category}:{offset}',
                )
            ]
        )
    nav = []
    if offset:
        nav.append(btn('←', f'page:{offset - 8}:{category}'))
    if len(groups) > offset + 8:
        nav.append(btn('→', f'page:{offset + 8}:{category}'))
    if nav:
        rows.append(nav)
    rows.append(BACK)
    return (
        f'{CATEGORIES[category]} · {len(groups)} групп\nСначала крупные начисления внутри группы. Совпадение устройства само по себе не доказывает нарушение.',
        rows,
    )


def _msk(value):
    return datetime.fromisoformat(value).astimezone(timezone(timedelta(hours=3))).strftime('%d.%m.%Y %H:%M МСК')


def detail(g, offset, category='queue', page=0):
    key = g['key']
    lines = [
        f'Устройство {g["device"]} · {len(g["accounts"])} акк.',
        f'Начислено внутри группы: {g["amount"] / 100:.2f} ₽ · кандидатов: {len(g["trials"])}',
    ]
    for code, ids in g['repeated'].items():
        lines.append(f'{code} · {len(ids)} аккаунтов')
    lines = ['\n'.join(lines)[:650]]
    rows = []
    entries = g['accounts'] + g['rewards']
    for a in entries[offset : offset + 5]:
        uid = a['id']
        if 'owner' in a:
            payment = f'Платёж #{a["source"]}' if a['source'] else 'Без ID платежа · отмена недоступна'
            lines.append(f'\n{payment} · #{a["friend"]} → #{a["owner"]} · {a["amount"] / 100:.2f} ₽')
            if a['source'] and not g['reviewed']:
                rows.append([btn(f'Проверить отмену начисления №{uid}', f'reverse:{key}:{uid}')])
            continue
        reason = a['reason'] or (
            'Кандидат' if a['eligible'] else 'Предупреждение' if a.get('warn_due') else 'До порога'
        )
        position = f'Аккаунт №{a["account_rank"]}' if a['account_rank'] else 'Вне подсчёта'
        lines.append(f'\n{position} · #{uid} {a["name"]} · {_msk(a["created"])}')
        if a['status'] == 'blocked':
            lines.append('🔒 Аккаунт заблокирован')
        sub = a['subscription']
        lines.append(sub['label'] + (' ' + _msk(sub['end']) if sub['end'] else ''))
        lines.append('Без автоблокировки · ' + reason if a['reason'] else reason)
        for extension in a.get('extensions', []):
            lines.append('Ручная проверка · ' + extension['reason'])
            if extension['expected']:
                lines.append('По условиям до ' + _msk(extension['expected']))
            lines.append('Фактически до ' + _msk(extension['end']))
        if transition := a['transition']:
            lines.append(f'Платная → триал · у #{transition["source"]} подписка истекла {_msk(transition["ended"])}')
        if a['inviter']:
            lines.append(f'Пригласил #{a["inviter"]}' + (' 🔗 тот же HWID' if a['linked'] else ''))
        lines.append(f'Начислено {a["earned"] / 100:.2f} ₽ · Промокоды: {", ".join(a["codes"])[:100] or "—"}')
        buttons = []
        if g['reviewed']:
            continue
        if a['contact'] and a['earned']:
            buttons.append(btn(f'Рефералы #{uid}', f'referral:{key}:{uid}'))
        if a['contact'] and a['eligible']:
            buttons.append(btn(f'Триал #{uid}', f'warn:{key}:{uid}'))
        if a['eligible']:
            buttons.append(btn(f'Блокировать #{uid}', f'block:{key}:{uid}'))
        if buttons:
            rows.append(buttons)
    nav = []
    if offset:
        nav.append(btn('←', f'case:{key}:{offset - 5}:{category}:{page}'))
    if len(entries) > offset + 5:
        nav.append(btn('→', f'case:{key}:{offset + 5}:{category}:{page}'))
    if nav:
        rows.append(nav)
    if g['trials'] and not g['reviewed']:
        rows.append([btn('Предупредить о триале', f'warn:{key}:0')])
    if guard.matches(g) or g['reviewed']:
        rows.append(
            [
                btn(
                    'Вернуть на проверку' if g['reviewed'] else '✓ Проверено',
                    f'mark:{key}:{g["marker"]}:{int(not g["reviewed"])}:{category}:{page}',
                )
            ]
        )
    rows.extend([[btn('← К списку', f'page:{page}:{category}')], BACK])
    return '\n'.join(lines), rows


async def confirmation(db, actor, req):
    result = await guard.preview(db, actor, req)
    text = result['text']
    if result['blocks']:
        text += '\nID блокировки: ' + ', '.join(map(str, result['blocks']))[:200]
    if req.kind in ('warn', 'referral'):
        text += '\nID получателей: ' + ', '.join(map(str, result['ids']))[:360]
    rows = [[btn('Подтвердить', 'ok:' + result['token']), btn('Отмена', 'home')]]
    if req.kind in ('warn', 'referral'):
        rows.append([btn('✍️ Изменить текст', 'input:referral_warning' if req.kind == 'referral' else 'input:warning')])
    text = html.escape(text)
    if req.kind != 'save':
        for title, body in result['messages'].items():
            text += f'\n\n<b>{title}</b>\n{body}'
    return text, rows


@admin_required
@error_handler
async def controls(callback: types.CallbackQuery, db_user: User, state: FSMContext, db: AsyncSession):
    actor = db_user.id
    await callback.answer()
    await state.clear()
    mode = None
    legacy = callback.data.startswith('admin_rw_hwid_conflicts_notify:')
    _, action, *parts = callback.data.split(':')
    data = await guard.overview(db)
    p = data['policy']
    version = data['version']
    try:
        if legacy:
            from app.handlers.admin.remnawave import _get_hwid_filter_label

            req = guard.Request(kind='warn', version=version, legacy_filter=action)
            text, rows = await confirmation(db, actor, req)
            mode = 'HTML'
            text = f'Фильтр: {_get_hwid_filter_label(action)} · все страницы\n' + text
        elif action == 'ok':
            text = await guard.confirm(db, callback.bot, actor, parts[0])
            rows = [BACK]
        elif action == 'log':
            text = 'Журнал HWID · UTC\n' + '\n'.join(f'{e["at"][:16]} · {e["text"]}' for e in data['events'][:14])
            rows = [BACK]
        elif action == 'preset':
            updated = p.model_copy(
                update=dict(
                    mode='block', threshold=3, warn_before=True, recipients='excess', channel='both', alerts=True
                )
            )
            text, rows = await confirmation(db, actor, guard.Request(kind='save', version=version, policy=updated))
            text = (
                '2-й аккаунт · предупредить один раз. С 3-го · блокировать активный триал без оплат. Telegram и почта, уведомлять админов.\n'
                + text
            )
            mode = 'HTML'
        elif action == 'select':
            field = parts[0]
            text = LABELS[field] + '\nСохранение потребует подтверждения.'
            rows = [[btn(label, f'set:{field}:{key}:{version}')] for key, label in OPTIONS[field].items()] + [BACK]
        elif action == 'set':
            field, value, rev = parts
            if value not in OPTIONS[field]:
                raise guard.GuardError('Недопустимый вариант')
            updated = guard.Policy(
                **{**p.model_dump(), field: value == 'yes' if field in ('alerts', 'warn_before') else value}
            )
            text, rows = await confirmation(db, actor, guard.Request(kind='save', version=int(rev), policy=updated))
            text = LABELS[field] + ' · ' + OPTIONS[field][value] + '\n' + text
        elif action == 'input':
            field = parts[0]
            if field not in LABELS or field in OPTIONS:
                return
            await state.set_state(AdminStates.hwid_policy_input)
            await state.update_data(hg_field=field, hg_version=version)
            previous = ', '.join(map(str, p.exempt)) if field == 'exempt' else str(getattr(p, field))
            text = f'{LABELS[field]}\n\n{previous[:3200]}\n\nВведите новое значение обычным текстом.'
            if field in ('warning', 'referral_warning', 'blocked'):
                text = f'{LABELS[field]}\n\n{previous}\n\nВведите HTML или обычный текст. Доступны b, i, u, s, code, blockquote и <a href="https://example.com">ссылка</a>. Перед сохранением покажем результат.'
            rows = [BACK]
        elif action in ('page', 'scan', 'case', 'mark'):
            if action == 'mark':
                key, marker, flag, category, page = parts
                await guard.mark_review(db, actor, guard.Review(group=key, marker=marker, reviewed=flag == '1'))
                parts = [page, category]
            report = HwidConflictService.get_cached_report()
            if action == 'scan' or not report:
                report = await HwidConflictService().scan_conflicts(db)
                HwidConflictService.set_cached_report(report)
            groups = await guard.scan(db, p, report=report)
            if action == 'case':
                g = next((g for g in groups if g['key'] == parts[0]), None)
                if not g:
                    raise guard.GuardError('Для отчёта нужны минимум два разных распознанных аккаунта.')
                text, rows = detail(
                    g, int(parts[1]), parts[2] if len(parts) > 2 else 'queue', int(parts[3]) if len(parts) > 3 else 0
                )
            else:
                text, rows = page_view(groups, int(parts[0]) if parts else 0, parts[1] if len(parts) > 1 else 'queue')
        elif action in ('warn', 'referral', 'block', 'reverse'):
            req = guard.Request(
                kind=action, version=version, group=parts[0] if parts else '', target=int(parts[1]) if parts else 0
            )
            text, rows = await confirmation(db, actor, req)
            mode = 'HTML'
        else:
            text, rows = home(data)
    except guard.GuardError as exc:
        text, rows = str(exc), [BACK]
    await callback.message.edit_text(text, reply_markup=keyboard(rows), parse_mode=mode, disable_web_page_preview=True)


@admin_required
@error_handler
async def policy_input(message: types.Message, db_user: User, state: FSMContext, db: AsyncSession):
    actor = db_user.id
    inputs = await state.get_data()
    field = inputs['hg_field']
    data = await guard.overview(db)
    try:
        value = (message.text or '').strip()
        if field == 'exempt':
            value = [] if value == '0' else [int(x) for x in value.replace(',', ' ').split()]
        updated = guard.Policy(**{**data['policy'].model_dump(), field: value})
        text, rows = await confirmation(
            db, actor, guard.Request(kind='save', version=inputs['hg_version'], policy=updated)
        )
        if field in ('warning', 'referral_warning', 'blocked'):
            body = guard.hwid_notice.render(value)
            text = f'<b>Предпросмотр · {LABELS[field]}</b>\n\n{body}\n\n{text}'
        else:
            text = f'{LABELS[field]} · {html.escape(str(value)[:1500])}\n{text}'
    except guard.GuardError as exc:
        await message.answer(str(exc), parse_mode=None, reply_markup=keyboard([BACK]))
        return
    except (ValidationError, ValueError):
        await message.answer('Проверьте значение. Текст до 1500 символов, тема до 150.', reply_markup=keyboard([BACK]))
        return
    await state.clear()
    await message.answer(text, reply_markup=keyboard(rows), parse_mode='HTML', disable_web_page_preview=True)
