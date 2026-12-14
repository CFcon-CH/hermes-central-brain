"""Interactive setup policy; Hermes supplies persistence and profile secrets."""
from .contracts import ConfigV1, FeatureFlags, ModelTarget
from .onboarding import SetupError, check_credentials

READER = ('CENTRAL_BRAIN_READER_EMAIL', 'CENTRAL_BRAIN_READER_TOKEN')
PUBLISHER = ('CENTRAL_BRAIN_PUBLISHER_EMAIL', 'CENTRAL_BRAIN_PUBLISHER_TOKEN')


def read_credentials(read_secret, keys):
    auth = (read_secret(keys[0]) or '', read_secret(keys[1]) or '')
    try:
        check_credentials(auth)
    except SetupError:
        raise SetupError(f'Set {keys[0]} and {keys[1]} in this profile first') from None
    return auth


def run_setup(*, ask, report, read_secret, verify_target, persist):
    def model(role):
        provider = ask(f'{role} Hermes provider ID (Enter: none): ').strip()
        return ModelTarget(provider, ask(f'{role} model ID: ').strip()) if provider else None

    try:
        report('Central Brain: read-only verification. No page or model calls are written or sent by setup.')
        site = ask('Canonical Confluence Cloud site URL: ').strip()
        mode = ask('Select by key or name [key]: ').strip().lower() or 'key'
        if mode not in ('key', 'name'):
            raise SetupError('Choose key or name')
        selector = ask(f'Space {mode} (required): ')
        parent = ask('Optional target parent page ID (Enter: none): ').strip() or None
        backend = ask('Search backend: model or twg [model]: ').strip().lower() or 'model'
        recall = ask('Type ENABLE RECALL to opt in (Enter: off): ').strip() == 'ENABLE RECALL'
        ranker = model('Ranker')
        writer = model('Writer')
        auto_write = ask('Type ENABLE AUTO-WRITE to opt in (Enter: off): ').strip() == 'ENABLE AUTO-WRITE'
        if backend not in ('model', 'twg'):
            raise SetupError('Choose model or twg as the search backend')
        if recall and backend == 'model' and ranker is None:
            raise SetupError('Model recall requires an explicit ranker')
        if auto_write and writer is None:
            raise SetupError('Auto-Write requires an explicit writer model')
        target = verify_target(site=site, selector=selector, by_name=mode == 'name', parent_id=parent,
                               reader=read_credentials(read_secret, READER),
                               publisher=read_credentials(read_secret, PUBLISHER) if auto_write else None,
                               probe_cql=recall and backend == 'model')
        config = ConfigV1(target, backend, FeatureFlags(recall, auto_write), ranker, writer)
        report(f'Site: {target.site} ({target.cloud_id}); space: {target.space_key} ({target.space_id}); '
               f'parent: {target.parent_id or "none"}')
        report(f'Reader account: {target.reader_account_id}; publisher account: {target.publisher_account_id or "none"}')
        report(f'Recall: {recall} ({backend}, ranker {ranker}); Auto-Write: {auto_write} (writer {writer}).')
        if auto_write:
            report('Publisher space permission observed; actual write scope and creation are not tested.')
        report('Enabled Recall runs on relevant primary turns. Auto-Write requires separately authorized writer model and marked evidence. See OBSERVATION-WRITER.md.')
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
