"""Hermes-owned profile configuration and read-only connection discovery."""
import hashlib
import json
import logging
from pathlib import Path
from dataclasses import dataclass, field, replace
from contextlib import contextmanager
import os
import threading
from uuid import uuid4

from .contracts import ConfigV2, LEGACY_CONNECTOR_REMOVED, legacy_connector
from .credential_file import CredentialFile
from .onboarding import SetupError
from .service_account import Session, https_request
from .service_transport import ServiceConfluence
from .transport import IDENTITIES, ConnectionNeedsAttention, validate_account, validate_site

NAME = 'central-brain'
GENERATION = 'central_brain_setup_generation'
VERIFIED = 'central_brain_verified_settings'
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


def profile_client(binding=None, *, identity=None, site=None, is_current=None, suspend=None):
    if binding is not None:
        identity, site = binding.identity, binding.site
    else:
        saved = setup_defaults()[0]
        if saved is not None:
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


def memory_config():
    from hermes_cli.config import load_config
    from hermes_cli.config_backend import ConfigBackendUnavailable
    try:
        memory = load_config().get('memory')
    except ConfigBackendUnavailable:
        raise SetupError('profile_config_unavailable') from None
    if not isinstance(memory, dict):
        raise SetupError('Central Brain is not configured')
    return memory


def memory_mirror_opt_in():
    """Only an explicit boolean from the active profile enables hub mirroring."""
    try:
        return memory_config().get('central_brain_mirror_opt_in') is True
    except (SetupError, OSError):
        return False


def configured():
    memory = memory_config()
    if memory.get('provider') != NAME:
        raise SetupError('Central Brain is not selected')
    settings = memory.get(NAME)
    if legacy_connector(settings):
        raise SetupError(LEGACY_CONNECTOR_REMOVED)
    generation = memory.get(GENERATION)
    if not isinstance(generation, str) or len(generation) != 32:
        raise SetupError('Run setup to activate Central Brain v2')
    config = stored_config(settings)
    if config.write_enabled and memory.get(VERIFIED) != write_confirmation(memory, config):
        raise SetupError('service_account_check_required')
    return config, generation


def write_confirmation(memory, config):
    """Detect accidental edits to a checked binding; trust the local profile owner."""
    try:
        profile = os.path.normcase(str(_home()))
        settings = config.to_dict()
        settings['features'].pop('auto_observe', None)  # A collection preference does not authorize writes.
        value = json.dumps([profile, memory.get(GENERATION), settings, memory.get('service_accounts')],
                           sort_keys=True, allow_nan=False, separators=(',', ':'))
    except (ValueError, TypeError):
        raise SetupError('credentials_invalid') from None
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def stored_config(settings):
    return ConfigV2.from_dict(settings)


def retired_site():
    """Recover only a validated site hint from retired settings; never activate them."""
    try:
        settings = memory_config().get(NAME)
    except SetupError:
        return None, ''
    if not legacy_connector(settings):
        return None, ''
    try:
        site = settings['target']['binding']['site']
        validate_site(site)
    except (KeyError, TypeError, ConnectionNeedsAttention):
        site = ''
    return LEGACY_CONNECTOR_REMOVED, site


def default_identity(provisioned, saved):
    identity = None if saved is None else saved.target.binding.identity
    if identity in provisioned:
        return identity
    return next(iter(provisioned)) if len(provisioned) == 1 else ''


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


@contextmanager
def config_edit_lock(home=None, *, timeout=None):
    """The lock everybody takes who changes the settings of a profile, the active one unless ``home`` names another."""
    from hermes_cli.config import _CONFIG_LOCK, _path_write_lock, get_config_path

    config = get_config_path() if home is None else home / 'config.yaml'
    # Use the same lock order and atomic config replacement as Hermes itself.
    if timeout is None:
        with _CONFIG_LOCK, _path_write_lock(config, 'config'):
            yield
        return

    # Keep the host's lock path and reentrancy holder, but bound each
    # acquisition in a turn. The native file lock floors positive waits at 1s.
    from hermes_cli.auth import _file_lock
    from hermes_cli.auth_store_paths import store_lock_path

    if not _CONFIG_LOCK.acquire(timeout=timeout):
        raise TimeoutError('config_lock_busy')
    try:
        path = store_lock_path(config, append_suffix=True)
        with _file_lock(path, _write_lock_holder(path), timeout, 'config_lock_busy'):
            yield
    finally:
        _CONFIG_LOCK.release()


def _write_lock_holder(lock_path):
    """Return the reentrancy holder Hermes' path_write_lock keeps for this lock file."""
    try:
        from hermes_cli.auth_store_paths import _resolved_key
        from hermes_cli.config_backend import _WRITE_LOCK_GUARD, _WRITE_LOCK_HOLDERS
    except ImportError:
        # A host without these internals still gets the same file lock, only without
        # shared reentrancy; a nested host hold then times out as config_lock_busy.
        return threading.local()
    key = _resolved_key(lock_path)
    with _WRITE_LOCK_GUARD:
        return _WRITE_LOCK_HOLDERS.setdefault(key, threading.local())


def persist(checked_revision, settings, _operation):
    from hermes_cli.config import load_config, save_config

    with config_edit_lock():
        if revision() != checked_revision:
            return 'rejected'
        config = load_config()
        memory = config.get('memory')
        if not isinstance(memory, dict):
            memory = config['memory'] = {}
        saved, _ = setup_defaults()
        if saved is not None:
            settings = replace(settings, features=replace(settings.features, auto_observe=saved.features.auto_observe))
        generation = uuid4().hex
        memory.update({NAME: settings.to_dict(), 'provider': NAME, GENERATION: generation})
        memory[VERIFIED] = write_confirmation(memory, settings)
        save_config(config)
        actual, current_generation = configured()
        return 'saved' if actual == settings and current_generation == generation else 'unknown'


def set_auto_observe(enabled):
    from hermes_cli.config import load_config, save_config

    with config_edit_lock():
        settings, _ = configured()
        config = load_config()
        updated = replace(settings, features=replace(settings.features, auto_observe=enabled))
        config['memory'][NAME] = updated.to_dict()
        save_config(config)
        actual, _ = configured()
        if actual != updated:
            raise SetupError('auto_observe_save_unconfirmed')
    return actual.features.auto_observe


def observing(home):
    """Whether a profile of this machine has Auto-Observe on, None if it does not use Central Brain or nobody can tell."""
    from hermes_cli.config import read_user_config_raw
    from hermes_cli.config_backend import ConfigBackendUnavailable

    try:  # Not load_config(): that one is for the active profile and prepares its folder.
        memory = read_user_config_raw(home / 'config.yaml')['memory']
        return stored_config(memory[NAME]).features.auto_observe if memory['provider'] == NAME else None
    except (Exception, ConfigBackendUnavailable):
        return None
