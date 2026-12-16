"""Terminal client for the same connector setup service as Desktop."""
from uuid import uuid4

from .onboarding import NODES, SetupError
from .profile_setup import default_identity, report_connection_failure, retired_site, service_accounts, setup_defaults
from .setup_v2 import discover_spaces
from .transport import ConnectorError

def _yes(ask, title):
    answer = ask(title + ' [y/N] ').strip().casefold()
    if answer not in ('', 'n', 'no', 'y', 'yes'):
        raise SetupError('Enter yes or no')
    return answer in ('y', 'yes')


def _model(ask, kind, default):
    return {key: ask(f'{kind} {key}: ') or default.get(key, '') for key in ('provider', 'model')}


def _select_connection(client_factory, ask, saved, site_hint):
    accounts = service_accounts()
    default = default_identity(accounts, saved)
    available = ', '.join(accounts) or 'none'
    identity = ask(f'Provisioned identity ({available}; default: {default or "none"}): ').strip() or default
    site = ask('Canonical HTTPS Confluence site (blank retains saved site): ').strip()
    client = client_factory(identity=identity, site=site or site_hint)
    return client, client.identity()


def terminal_setup(service, client_factory, profile, *, ask=input, say=print):
    caller = uuid4().hex
    try:
        revision = service.revision()
        saved, defaults = setup_defaults()
        reason, site_hint = retired_site()
        if reason:
            say('The legacy connector was removed. Choose a provisioned service account.')
        if saved is not None:
            site_hint = saved.target.site
        client, binding = _select_connection(client_factory, ask, saved, site_hint)
        say('Confluence read connection verified.')
        choices = discover_spaces(client, binding)
        if not choices:
            raise SetupError('No current Confluence spaces are accessible')
        numbered = {str(i): row for i, row in enumerate(choices, 1)}
        same_site = saved is not None and saved.target.site == binding.site
        preselected = ''
        for number, row in numbered.items():
            say(f"{number}. {row['name']} ({row['key']})")
            if same_site and (row['id'], row['key']) == (defaults['space_id'], defaults['space_key']):
                preselected = number
        selected = ask(f'Select space by number (default: {preselected or "none"}): ').strip() or preselected
        if selected not in numbered:
            raise SetupError('Select a listed space')
        choice = numbered[selected]
        recall = _yes(ask, 'Enable Auto-Recall?')
        write = _yes(ask, 'Enable Auto-Write?')
        draft = {'space_id': choice['id'], 'space_key': choice['key'], 'recall': recall, 'auto_write': write}
        if recall or write:
            draft['ranker'] = _model(ask, 'Recall model', defaults.get('ranker', {}))
        if write:
            draft['writer'] = _model(ask, 'Writer model', defaults.get('writer', {}))
            old_nodes = defaults['nodes'] if preselected and selected == preselected else {}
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
        say(f'Connection needs attention ({reason}). Check profile-local service-account provisioning. Nothing saved.')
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
