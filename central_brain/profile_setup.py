"""Hermes-owned profile configuration and read-only connection discovery."""
import hashlib
import json
import logging
from pathlib import Path
from dataclasses import dataclass, field
import os
from uuid import uuid4

from .contracts import ConfigV2, RECALL_TIMEOUT_SECONDS
from .credential_file import CredentialFile
from .onboarding import SetupError
from .service_account import Session, https_request
from .service_transport import ServiceConfluence
from .transport import (ALIAS_REQUIRED, IDENTITIES, Binding, Confluence, ConnectionNeedsAttention,
                        ServiceBinding, validate_account)

NAME = 'central-brain'
GENERATION = 'central_brain_setup_generation'
VERIFIED = 'central_brain_verified_settings'
ALIAS_NOT_ACTIVE = 'connection_alias_not_active'
CONNECTION_MISSING = 'connection_missing'
ACCOUNT_PENDING = 'account_pending'
_logger = logging.getLogger('central_brain.connection')


@dataclass(frozen=True)
class Provisioned:
    file: CredentialFile = field(repr=False)
    account: str = field(repr=False)


def service_accounts():
    try:
        memory = memory_config()
    except SetupError:
        return {}
    try:
        entries = memory.get('service_accounts', {})
        if not isinstance(entries, dict) or set(entries) - set(IDENTITIES):
            raise ValueError
        accounts, files, result = set(), set(), {}
        for identity, value in entries.items():
            if set(value) != {'credentials_file', 'account_id'}:
                raise ValueError
            account = value['account_id']
            validate_account(account)
            file = CredentialFile(Path(value['credentials_file']))
            canonical = os.path.normcase(str(file.path))
            if account in accounts or canonical in files:
                raise ValueError
            accounts.add(account)
            files.add(canonical)
            result[identity] = Provisioned(file, account)
    except (TypeError, ValueError, OSError, KeyError):
        raise ConnectionNeedsAttention('credentials_invalid') from None
    return result


def _home():
    from hermes_constants import get_hermes_home
    return get_hermes_home().resolve()


def profile_client(binding=None, *, identity=None, site=None, legacy=False, alias=None, is_current=None, suspend=None):
    if isinstance(binding, Binding):
        return Confluence(alias=binding.alias)
    if legacy:
        return active_client(alias)
    if isinstance(binding, ServiceBinding):
        identity, site = binding.identity, binding.site
    else:
        saved = setup_defaults()[0]
        if saved is not None and isinstance(saved.target.binding, ServiceBinding):
            pinned = saved.target.binding
            if pinned.identity == identity and pinned.site == site:
                binding = pinned
    provisioning = service_accounts()
    if identity not in IDENTITIES or identity not in provisioning:
        raise ConnectionNeedsAttention('service_account_unprovisioned')
    entry = provisioning[identity]
    if binding is not None and binding.account_id != entry.account:
        raise ConnectionNeedsAttention('connection_binding_mismatch')
    home, config_revision = _home(), revision()

    def provisioned():
        return home == _home() and revision() == config_revision

    def active():
        return provisioned() and is_current is not None and is_current()

    return ServiceConfluence(identity, entry.account, site, Session(entry.file.read, entry.file.stat, https_request),
                             cloud=binding.cloud_id if binding is not None else None, request=https_request,
                             is_current=active, is_provisioned=provisioned, suspend=suspend,
                             credential_revision=entry.file.stat)


def report_connection_failure(reason):
    _logger.warning('Central Brain connection: %s', reason)


def _connection_accounts():
    try:
        from tools.connectors import connectors_available
        from tools.connectors.tool import manage_connections

        ready = connectors_available()
        raw = manage_connections({'action': 'status', 'kind': 'hosted', 'query': 'confluence'}) if ready else ''
    except Exception:  # noqa: BLE001 -- Hermes host exceptions are not safe to expose.
        raise ConnectionNeedsAttention('connection_status_lookup_failed') from None
    if not ready:
        raise ConnectionNeedsAttention('hosted_connectors_unavailable')

    try:
        result = json.loads(raw)
        if 'error' in result:
            raise ConnectionNeedsAttention('connector_gateway_status_error')
        rows = [row for row in result['connectors'] if row.get('connector') == 'confluence']
        if not rows:
            raise ConnectionNeedsAttention(CONNECTION_MISSING)
        row, = rows
        if row.get('enabled') is False:
            raise ConnectionNeedsAttention('connection_disabled')
        if row.get('connected') is False:
            reason = ACCOUNT_PENDING if row.get('connectionStatus') == 'pending' else CONNECTION_MISSING
            raise ConnectionNeedsAttention(reason)
        if row.get('connected') is not True or row.get('enabled') is not True:
            raise ValueError
        return _active_accounts(row.get('accounts'))
    except ConnectionNeedsAttention:
        raise
    except (AttributeError, KeyError, TypeError, ValueError):
        raise ConnectionNeedsAttention('connection_status_invalid') from None


def _active_accounts(accounts):
    if accounts is None:
        raise ConnectionNeedsAttention('connection_accounts_unavailable')
    if not isinstance(accounts, list):
        raise TypeError
    # Hermes' `active` boolean denotes its default, not all authorized accounts.
    active = [item for item in accounts if item.get('status') == 'active' and not item.get('retired')]
    if not active and accounts:
        reason = ACCOUNT_PENDING if any(item.get('status') == 'pending' for item in accounts) else CONNECTION_MISSING
        raise ConnectionNeedsAttention(reason)
    return active


def _saved_alias():
    try:
        binding = ConfigV2.from_dict(memory_config().get(NAME)).target.binding
        return binding.alias if isinstance(binding, Binding) else None
    except SetupError:
        return None


def active_client(alias=None):
    accounts = _connection_accounts()
    selected = _saved_alias() if alias is None else alias
    if selected is not None:
        if sum(item.get('alias') == selected for item in accounts) != 1:
            raise ConnectionNeedsAttention(ALIAS_NOT_ACTIVE)
        return Confluence(alias=selected)
    if len(accounts) > 1:
        raise ConnectionNeedsAttention(ALIAS_REQUIRED)
    # Hermes can report a connected account without a named selector.
    return Confluence(alias=accounts[0].get('alias') if accounts else None)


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
    config = stored_config(memory.get(NAME))
    if config.write_enabled and memory.get(VERIFIED) != write_confirmation(memory, config):
        raise SetupError('service_account_check_required')
    return config, generation


def write_confirmation(memory, config):
    """Detect accidental edits to a checked binding; trust the local profile owner."""
    try:
        profile = os.path.normcase(str(_home()))
        value = json.dumps([profile, memory.get(GENERATION), config.to_dict(), memory.get('service_accounts')],
                           sort_keys=True, allow_nan=False, separators=(',', ':'))
    except (ValueError, TypeError):
        raise SetupError('credentials_invalid') from None
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def stored_config(settings):
    # Older v2 setup persisted its 15-second default. Normalize only the
    # previously valid range, in memory; never rewrite an active profile on read.
    budget = settings.get('recall_timeout_seconds') if isinstance(settings, dict) else None
    if type(budget) is int and RECALL_TIMEOUT_SECONDS < budget <= 15 and settings.get('schema_version') == 2:
        settings = settings | {'recall_timeout_seconds': RECALL_TIMEOUT_SECONDS}
    return ConfigV2.from_dict(settings)


def setup_defaults():
    try:
        config = stored_config(memory_config().get(NAME))
    except SetupError:
        return None, {}
    target = config.target
    values = {'space_id': target.space_id, 'space_key': target.space_key, 'recall': config.features.recall,
              'auto_write': False, 'nodes': dict(target.nodes)}
    data = config.to_dict()
    for key in ('ranker', 'writer'):
        if key in data:
            values[key] = data[key]
    return config, values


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
        memory[VERIFIED] = write_confirmation(memory, settings)
        save_config(config)
        actual, current_generation = configured()
        return 'saved' if actual == settings and current_generation == generation else 'unknown'
