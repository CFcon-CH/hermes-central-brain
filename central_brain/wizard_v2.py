"""Terminal client for the same connector setup service as Desktop."""
from uuid import uuid4

from .onboarding import NODES, SetupError
from .setup_v2 import discover_spaces
from .transport import ConnectorError


def _yes(ask, title):
    answer = ask(title + ' [y/N] ').strip().casefold()
    if answer not in ('', 'n', 'no', 'y', 'yes'):
        raise SetupError('Enter yes or no')
    return answer in ('y', 'yes')


def _model(ask, kind):
    return {'provider': ask(kind + ' provider: '), 'model': ask(kind + ' model: ')}


def terminal_setup(service, client_factory, profile, *, ask=input, say=print):
    caller = uuid4().hex
    try:
        revision = service.revision()
        client = client_factory()
        binding = client.identity()
        say('Connected to the active Hermes Confluence connection.')
        choices = discover_spaces(client, binding)
        if not choices:
            raise SetupError('No current Confluence spaces are accessible')
        for row in choices:
            say(f"{row['name']} ({row['key']}) · {row['id']}")
        selected = ask('Space ID (no default): ').strip()
        choice = next((row for row in choices if row['id'] == selected), None)
        if choice is None:
            raise SetupError('Select an accessible space by ID')
        recall = _yes(ask, 'Enable Auto-Recall?')
        write = _yes(ask, 'Enable Auto-Write?')
        draft = {'space_id': choice['id'], 'space_key': choice['key'], 'recall': recall, 'auto_write': write}
        if recall or write:
            draft['ranker'] = _model(ask, 'Recall model')
        if write:
            draft['writer'] = _model(ask, 'Writer model')
            draft['nodes'] = {name: ask(f'{name} parent page ID (blank to skip): ') for name in NODES}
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
    except ConnectorError:
        say('Connection needs attention in Hermes Settings > Connections. Nothing saved.')
    except (SetupError, OSError):
        say('Setup could not verify the selected settings. Nothing saved.')
    finally:
        service.discard(profile, caller)
