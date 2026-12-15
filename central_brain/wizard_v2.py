"""Terminal client for the same connector setup service as Desktop."""
from uuid import uuid4

from .onboarding import NODES, SetupError
from .profile_setup import ALIAS_NOT_ACTIVE, report_connection_failure, service_accounts, setup_defaults
from .setup_v2 import discover_spaces
from .transport import ALIAS_REQUIRED, ConnectorError, ServiceBinding

ACCOUNTS_HELP = 'Check accounts with hermes connectors accounts confluence.'
CONNECT_HELP = 'Check profile-local service-account provisioning or explicitly choose legacy read-only.'


def _yes(ask, title):
    answer = ask(title + ' [y/N] ').strip().casefold()
    if answer not in ('', 'n', 'no', 'y', 'yes'):
        raise SetupError('Enter yes or no')
    return answer in ('y', 'yes')


def _model(ask, kind, default):
    return {key: ask(f'{kind} {key}: ') or default.get(key, '') for key in ('provider', 'model')}


def _select_connection(client_factory, ask, say, saved):
    mode = ask('Connection transport [service_account/connector, default service_account]: ').strip()
    if mode in ('', 'service_account'):
        available = ', '.join(service_accounts()) or 'none'
        identity = ask(f'Provisioned identity ({available}; no default): ').strip()
        site = ask('Canonical HTTPS Confluence site (blank retains saved site): ').strip()
        if not site and saved is not None:
            site = saved.target.site
        client = client_factory(identity=identity, site=site)
        return client, client.identity()
    if mode != 'connector':
        raise SetupError('Unknown connection transport')
    try:
        client = client_factory(legacy=True)
        return client, client.identity()
    except ConnectorError as error:
        reason = str(error)
        if reason not in (ALIAS_REQUIRED, ALIAS_NOT_ACTIVE):
            raise
        report_connection_failure(reason)
        say(f'Choose a Confluence account ({reason}). {ACCOUNTS_HELP}')
        alias = ask('Confluence account alias: ').strip()
        client = client_factory(legacy=True, alias=alias)
        return client, client.identity()


def terminal_setup(service, client_factory, profile, *, ask=input, say=print):
    caller = uuid4().hex
    try:
        revision = service.revision()
        saved, defaults = setup_defaults()
        client, binding = _select_connection(client_factory, ask, say, saved)
        say('Confluence read connection verified.')
        choices = discover_spaces(client, binding)
        if not choices:
            raise SetupError('No current Confluence spaces are accessible')
        for row in choices:
            say(f"{row['name']} ({row['key']}) · {row['id']}")
        selected = ask('Space ID (blank retains saved selection): ').strip()
        same_site = saved is not None and saved.target.site == binding.site
        if same_site and not selected:
            selected = defaults['space_id']
        choice = next((row for row in choices if row['id'] == selected), None)
        if choice is None:
            raise SetupError('Select an accessible space by ID')
        recall = _yes(ask, 'Enable Auto-Recall?')
        write = isinstance(binding, ServiceBinding) and _yes(ask, 'Enable Auto-Write?')
        draft = {'space_id': choice['id'], 'space_key': choice['key'], 'recall': recall, 'auto_write': write}
        if recall or write:
            draft['ranker'] = _model(ask, 'Recall model', defaults.get('ranker', {}))
        if write:
            draft['writer'] = _model(ask, 'Writer model', defaults.get('writer', {}))
            old_nodes = defaults['nodes'] if same_site and selected == defaults['space_id'] else {}
            draft['nodes'] = _nodes(ask, old_nodes)
        if ask('Type CHECK to verify this draft without writing to Confluence: ').strip() != 'CHECK':
            say('Setup cancelled; nothing saved.')
            return
        checked = service.verify(profile, caller, client, binding, draft, revision,
                                 progress=lambda stage, state: say(f'{stage}: {state}'))
        say(f"Checked space: {choice['name']} ({choice['key']}, {choice['id']})")
        say(f'Auto-Recall: {recall}; Auto-Write: {write}')
        say(f'Ranker: {checked.config.ranker}; Writer: {checked.config.writer}')
        say(f'Parents: {checked.config.target.nodes or "None"}')
        say('Read access checked. This did not verify write or model permissions.')
        if ask('Type APPLY to save and select Central Brain: ').strip() != 'APPLY':
            say('Setup cancelled; nothing saved.')
            return
        result = service.apply(profile, caller, checked.id, uuid4().hex, True)
        if result == 'saved':
            say('Saved. Restart any running gateway and start a new session.')
        elif result == 'rejected':
            say('Not saved. Restart setup and re-check the connection and destination.')
        else:
            say('Save could not be confirmed. Check Hermes memory status before retrying.')
    except (EOFError, KeyboardInterrupt):
        say('Setup cancelled; nothing saved.')
    except ConnectorError as error:
        reason = str(error)
        report_connection_failure(reason)
        say(f'Connection needs attention ({reason}). {CONNECT_HELP} {ACCOUNTS_HELP} Nothing saved.')
    except (SetupError, OSError):
        say('Setup could not verify the selected settings. Nothing saved.')
    finally:
        service.discard(profile, caller)


def _nodes(ask, old_nodes):
    mapped = {}
    for name in NODES:
        value = ask(f'{name} parent page ID (blank retains saved, - clears): ').strip()
        mapped[name] = '' if value == '-' else value or old_nodes.get(name, '')
    return mapped
