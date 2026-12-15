"""Hermes-owned profile configuration and read-only connection discovery."""
import hashlib
import json
from uuid import uuid4

from .contracts import ConfigV2, RECALL_TIMEOUT_SECONDS
from .onboarding import SetupError
from .transport import Confluence, ConnectionNeedsAttention

NAME = 'central-brain'
GENERATION = 'central_brain_setup_generation'


def active_client():
    from tools.connectors import connectors_available
    from tools.connectors.tool import manage_connections

    try:
        result = json.loads(manage_connections({'action': 'status', 'kind': 'hosted', 'query': 'confluence'},
                                               connectors_available=connectors_available))
        rows = [row for row in result['connectors'] if row.get('connector') == 'confluence']
        if not rows or len(rows) == 1 and rows[0].get('connected') is False:
            raise ConnectionNeedsAttention('connection_missing')
        row, = rows
        if row.get('connected') is not True or row.get('enabled') is not True:
            raise ValueError
        accounts = row['accounts']
        if not isinstance(accounts, list):
            raise ValueError
        active = [item for item in accounts if item.get('active') is True]
        if len(active) > 1:
            raise ValueError
        return Confluence(alias=active[0].get('alias') if active else None)
    except ConnectionNeedsAttention:
        raise
    except Exception:
        raise ConnectionNeedsAttention('connection_status_unavailable') from None


def memory_config():
    from hermes_cli.config import load_config
    memory = load_config().get('memory')
    if not isinstance(memory, dict):
        raise SetupError('Central Brain is not configured')
    return memory


def configured():
    memory = memory_config()
    if memory.get('provider') != NAME:
        raise SetupError('Central Brain is not selected')
    generation = memory.get(GENERATION)
    if not isinstance(generation, str) or len(generation) != 32:
        raise SetupError('Run setup to activate Central Brain v2')
    return stored_config(memory.get(NAME)), generation


def stored_config(settings):
    # Older v2 setup persisted its 15-second default. Normalize only the
    # previously valid range, in memory; never rewrite an active profile on read.
    budget = settings.get('recall_timeout_seconds') if isinstance(settings, dict) else None
    if type(budget) is int and RECALL_TIMEOUT_SECONDS < budget <= 15:
        settings = settings | {'recall_timeout_seconds': RECALL_TIMEOUT_SECONDS}
    return ConfigV2.from_dict(settings)


def revision():
    from hermes_cli.config import get_config_path
    try:
        raw = get_config_path().read_bytes()
    except FileNotFoundError:
        return 'missing'
    return hashlib.sha256(raw).hexdigest()


def persist(checked_revision, settings, _operation):
    from hermes_cli.config import _CONFIG_LOCK, _path_write_lock, get_config_path, load_config, save_config

    # Use the same lock order and atomic config replacement as Hermes itself.
    with _CONFIG_LOCK, _path_write_lock(get_config_path(), 'config'):
        if revision() != checked_revision:
            return 'rejected'
        config = load_config()
        memory = config.get('memory')
        if not isinstance(memory, dict):
            memory = config['memory'] = {}
        generation = uuid4().hex
        memory.update({NAME: settings.to_dict(), 'provider': NAME, GENERATION: generation})
        save_config(config)
        actual, current_generation = configured()
        return 'saved' if actual == settings and current_generation == generation else 'unknown'
