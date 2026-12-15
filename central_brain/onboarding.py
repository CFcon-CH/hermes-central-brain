"""Validation shared by the connector setup and observation flows."""
import re
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

DIGITS = re.compile(r'[1-9][0-9]{0,31}')
NODES = ('Atlassian', 'Development/General', 'Development/DC Apps', 'Development/Forge Apps', 'Kherep', 'Operations')


class SetupError(ValueError):
    """A sanitized error that contains no remote bodies or credentials."""


def obj(value) -> dict:
    if not isinstance(value, dict):
        raise SetupError('Invalid Confluence response object')
    return value


def records(data: dict, key: str = 'results') -> list[dict]:
    results = data.get(key)
    if not isinstance(results, list):
        raise SetupError('Invalid Confluence response list')
    return [obj(record) for record in results]


def cursor_link(link):
    """Parse a bounded continuation; callers still check their allowed origins and paths."""
    if not isinstance(link, str) or len(link) > 8192 or not link.isprintable():
        raise ValueError
    parsed = urlsplit(link)
    origin = f'{parsed.scheme}://{parsed.netloc}' if parsed.scheme or parsed.netloc else ''
    value, = parse_qs(parsed.query, keep_blank_values=True, max_num_fields=32).get('cursor', [])
    if parsed.fragment or not 0 < len(value) <= 4096 or not value.isprintable():
        raise ValueError
    return origin, parsed.path, value


def numeric_id(value) -> str:
    if type(value) is int:
        value = str(value)
    if not isinstance(value, str) or not DIGITS.fullmatch(value):
        raise SetupError('Invalid space or page ID')
    return value


def valid_uuid(value) -> str:
    if isinstance(value, str):
        try:
            parsed = UUID(value)
            if str(parsed) == value and parsed.int:
                return value
        except ValueError:
            pass
    raise SetupError('Invalid canonical UUID')


def cql_string(value: str) -> str:
    return '"' + value.replace('\\', '\\\\').replace('"', '\\"') + '"'


def node_map(nodes) -> dict[str, str]:
    if not isinstance(nodes, dict) or any(name not in NODES for name in nodes):
        raise SetupError('Invalid Central Brain node name')
    return {name: numeric_id(nodes[name]) for name in NODES if name in nodes}
