"""Interactive setup policy; Hermes supplies persistence and profile secrets."""
from .contracts import ConfigV1, FeatureFlags, ModelTarget
from .onboarding import NODES, SetupError, check_credentials

READER = ('CENTRAL_BRAIN_READER_EMAIL', 'CENTRAL_BRAIN_READER_TOKEN')
PUBLISHER = ('CENTRAL_BRAIN_PUBLISHER_EMAIL', 'CENTRAL_BRAIN_PUBLISHER_TOKEN')


def read_credentials(read_secret, keys):
    auth = (read_secret(keys[0]) or '', read_secret(keys[1]) or '')
    try:
        check_credentials(auth)
    except SetupError:
        raise SetupError(f'Set {keys[0]} and {keys[1]} in this profile first') from None
    return auth


def _model(ask, role):
    provider = ask(f'{role} Hermes provider ID (Enter: none): ').strip()
    return ModelTarget(provider, ask(f'{role} model ID: ').strip()) if provider else None


def _nodes(ask):
    """Map Kherep space nodes to page IDs; pages are filed under a mapped node, never at the space root."""
    answers = {name: ask(f'Page ID of space node {name} (Enter: not mapped): ').strip() for name in NODES}
    return {name: page for name, page in answers.items() if page}


def _choices(ask):
    site = ask('Canonical Confluence Cloud site URL: ').strip()
    mode = ask('Select by key or name [key]: ').strip().lower() or 'key'
    if mode not in ('key', 'name'):
        raise SetupError('Choose key or name')
    selector = ask(f'Space {mode} (required): ')
    backend = ask('Search backend: model or twg [model]: ').strip().lower() or 'model'
    recall = ask('Type ENABLE RECALL to opt in (Enter: off): ').strip() == 'ENABLE RECALL'
    ranker = _model(ask, 'Ranker')
    writer = _model(ask, 'Writer')
    auto_write = ask('Type ENABLE AUTO-WRITE to opt in (Enter: off): ').strip() == 'ENABLE AUTO-WRITE'
    nodes = _nodes(ask) if auto_write else {}
    if backend not in ('model', 'twg'):
        raise SetupError('Choose model or twg as the search backend')
    if (recall or auto_write) and backend == 'model' and ranker is None:
        raise SetupError('Model search requires an explicit ranker')
    if auto_write and (writer is None or not nodes):
        raise SetupError('Auto-Write requires an explicit writer model and at least one mapped space node')
    return site, mode, selector, backend, FeatureFlags(recall, auto_write), ranker, writer, nodes


def _summary(report, config):
    target, features = config.target, config.features
    report(f'Site: {target.site} ({target.cloud_id}); space: {target.space_key} ({target.space_id})')
    report('Space nodes: ' + (', '.join(f'{name} ({page})' for name, page in target.nodes.items()) or 'none'))
    report(f'Reader account: {target.reader_account_id}; publisher account: {target.publisher_account_id or "none"}')
    report(f'Recall: {features.recall} ({config.search_backend}, ranker {config.ranker}); '
           f'Auto-Write: {features.auto_write} (writer {config.writer}).')
    if features.auto_write:
        report('Publisher space permission observed; actual write scope and creation are not tested.')
    report('Enabled Recall runs on relevant primary turns. Auto-Write requires separately authorized writer model '
           'and marked evidence. See OBSERVATION-WRITER.md.')


def run_setup(*, ask, report, read_secret, verify_target, persist):
    try:
        report('Central Brain: read-only verification. No page or model calls are written or sent by setup.')
        site, mode, selector, backend, features, ranker, writer, nodes = _choices(ask)
        target = verify_target(site=site, selector=selector, by_name=mode == 'name', nodes=nodes,
                               reader=read_credentials(read_secret, READER),
                               publisher=read_credentials(read_secret, PUBLISHER) if features.auto_write else None,
                               probe_cql=backend == 'model' and (features.recall or features.auto_write))
        config = ConfigV1(target, backend, features, ranker, writer)
        _summary(report, config)
        if ask('Type APPLY to save and select Central Brain as this profile\'s external provider: ').strip() != 'APPLY':
            report('Setup cancelled; no configuration saved.')
            return False
        persist(config)
    except (EOFError, KeyboardInterrupt):
        report('Setup cancelled; no configuration saved.')
        return False
    except (SetupError, OSError) as exc:
        report('Setup aborted: ' + (str(exc) if isinstance(exc, SetupError) else 'profile I/O failed'))
        return False
    report('Configuration saved. Start a new session (restart any running gateway after changes).')
    return True
