"""Small common HTML subset for Telegram and mail. Never forward raw markup."""

import html
import re
from urllib.parse import urlsplit


_TAG = re.compile(r"""<(/?)([a-z]+)(?:\s+href=(["'])([^"'<>]+)\3)?>""", re.IGNORECASE)
_ALLOWED = {'b', 'i', 'u', 's', 'a', 'blockquote', 'code'}
_ENTITIES = re.compile(r'&(?:amp|lt|gt|quot|apos|#39);')


def _escape(text: str) -> str:
    return html.escape(_ENTITIES.sub(lambda m: html.unescape(m[0]), text), quote=False)


def render(source: str) -> str:
    stack = []
    output = []
    pos = 0
    while pos < len(source):
        if source[pos] != '<' or not re.match(r'<[a-zA-Z/!?]', source[pos:]):
            end = source.find('<', pos + 1)
            if end < 0:
                end = len(source)
            output.append(_escape(source[pos:end]))
            pos = end
            continue
        match = _TAG.match(source, pos)
        if not match:
            raise ValueError(f'Некорректный HTML около символа {pos + 1}')
        closing, name, _, href = match.groups()
        name = name.lower()
        pos = match.end()
        if name not in _ALLOWED:
            raise ValueError(f'Тег <{name}> не поддерживается')
        if closing:
            if href or not stack or stack.pop() != name:
                raise ValueError(f'Проверьте порядок тегов около </{name}>')
            output.append(f'</{name}>')
            continue
        if name in stack or 'code' in stack or (stack and name in ('blockquote', 'code')):
            raise ValueError(f'Недопустимая вложенность для <{name}>')
        if name == 'a':
            url = html.unescape(href or '')
            try:
                parts = urlsplit(url)
                valid = (
                    parts.scheme in ('https', 'http')
                    and parts.hostname
                    and parts.username is None
                    and parts.port != 0
                    and not re.search(r'[\s\x00-\x1f\\<>"\x7f]', url)
                )
            except ValueError:
                valid = False
            if not valid:
                raise ValueError('Укажите ссылку в формате <a href="https://example.com">текст</a>')
            output.append(f'<a href="{html.escape(url)}">')
        elif href:
            raise ValueError('href допустим только у ссылки')
        else:
            output.append(f'<{name}>')
        stack.append(name)
    if stack:
        raise ValueError(f'Не закрыт тег <{stack[-1]}>')
    if not re.sub('<[^>]*>', '', source).strip():
        raise ValueError('Добавьте текст сообщения')
    return ''.join(output)


def stored(source: str) -> str:
    try:
        return render(source)
    except ValueError:
        # Legacy plain-text templates must remain readable even if they contain unmatched tags.
        return html.escape(source, quote=False)


def email_body(markup: str) -> str:
    body = markup.replace('\n', '<br>').replace(
        '<blockquote>', '<blockquote style="margin:12px 0;padding-left:12px;border-left:3px solid #6795ce">'
    )
    return f'<div style="font:16px/1.5 Arial,sans-serif;overflow-wrap:anywhere">{body}</div>'


def email_text(markup: str) -> str:
    """Preserve link destinations and original line breaks for plain-text readers."""
    linked = re.sub(r'<a href="([^"]+)">(.*?)</a>', r'\2 (\1)', markup, flags=re.DOTALL)
    return html.unescape(re.sub(r'<[^>]+>', '', linked))
