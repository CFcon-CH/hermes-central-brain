"""Shared setup validation and site/space-bound Confluence reads."""
from functools import partial

from .contracts import ConfigV2, ConnectorTarget, FeatureFlags, ModelTarget
from .onboarding import NODES, SetupError, cql_string, cursor_link, node_map, numeric_id, obj, records
from .service_transport import ServiceConfluence
from .transport import ConnectionNeedsAttention, validate_account


def _text(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 255 or not value.isprintable():
        raise SetupError('Invalid Confluence text field')
    return value.strip()


def _model(value):
    if not isinstance(value, dict) or set(value) != {'provider', 'model'}:
        raise SetupError('Enter both provider and model')
    return ModelTarget(_text(value['provider']), _text(value['model']))


def model_targets(draft, flags):
    ranker = _model(draft.get('ranker')) if flags.recall or flags.auto_write else None
    writer = _model(draft.get('writer')) if flags.auto_write else None
    return ranker, writer


def draft_config(binding, draft):
    draft = obj(draft)
    fields = {'space_id', 'space_key', 'recall', 'auto_write'}
    if not fields <= draft.keys() <= fields | {'ranker', 'writer', 'nodes'}:
        raise SetupError('Incomplete or invalid setup draft')
    flags = FeatureFlags(draft['recall'], draft['auto_write'])
    raw_nodes = obj(draft.get('nodes', {})) if flags.auto_write else {}
    if set(raw_nodes) - set(NODES) or any(not isinstance(value, str) for value in raw_nodes.values()):
        raise SetupError('Invalid space node mapping')
    nodes = node_map({key: value.strip() for key, value in raw_nodes.items() if value.strip()})
    if not isinstance(draft['space_id'], str):
        raise SetupError('Select a space')
    target = ConnectorTarget(binding, numeric_id(draft['space_id']), _text(draft['space_key']), nodes)
    ranker, writer = model_targets(draft, flags)
    return ConfigV2(target, flags, ranker, writer)


def site_read(client, site, operation, **args):
    return client.read(operation, args, site=site)


def _space_info(row):
    if row.get('status') != 'current':
        raise SetupError('Confluence space is not current')
    return {'id': numeric_id(row.get('id')), 'key': _text(row.get('key')), 'name': _text(row.get('name'))}


def label_pairs(rows):
    return {(_text(row.get('prefix')), _text(row.get('name'))) for row in rows}


def page_labels(page):
    """Labels delivered by the page read itself, or None unless Confluence says the list is complete."""
    data = page.get('labels')
    if not isinstance(data, dict):
        return None
    meta, links = data.get('meta'), data.get('_links', {})
    if not isinstance(meta, dict) or meta.get('hasMore') is not False or not isinstance(links, dict) or 'next' in links:
        return None
    return label_pairs(records(data))


def cursor(link, site, path):
    if link is None:
        return None
    try:
        origin, link_path, value = cursor_link(link)
        if origin in ('', site) and link_path in (path, '/wiki' + path):
            return value
    except ValueError:
        pass
    raise SetupError('Invalid pagination cursor')


def listing(read, operation, path, site, **filters):
    seen = set()
    for _ in range(20):
        data = read(operation, **filters, limit=100)
        rows = records(data)
        token = cursor(obj(data.get('_links', {})).get('next'), site, path)
        if len(rows) > 100 or token is not None and (not rows or token in seen):
            raise SetupError('Inconsistent Confluence pagination')
        yield from rows
        if token is None:
            return
        filters = filters | {'cursor': token}
        seen.add(token)
    raise SetupError('Confluence pagination limit exceeded')


def discover_spaces(client, binding):
    if client.identity() != binding:
        raise ConnectionNeedsAttention('connection_binding_mismatch')
    read = partial(site_read, client, binding.site)
    choices = {}
    for row in listing(read, 'GET_SPACES', '/api/v2/spaces', binding.site, status='current'):
        info = _space_info(row)
        if info['id'] in choices:
            raise SetupError('Inconsistent space listing')
        choices[info['id']] = info
    return sorted(choices.values(), key=lambda row: (row['name'].casefold(), row['key'], row['id']))


class Destination:
    """All reads are scoped by site response and current space ID; no alternate transport."""

    def __init__(self, client, target, *, publication=False):
        self.target = target
        reader = client.publication_read if publication and isinstance(client, ServiceConfluence) else client.read
        self.read = lambda operation, **args: reader(operation, args, site=target.site)
        self.space = self.read('GET_SPACE_BY_ID', id=target.space_id)
        self.space_info = _space_info(self.space)
        if self.space_info['id'] != target.space_id or self.space_info['key'] != target.space_key:
            raise SetupError('Confluence space binding mismatch')

    def page(self, page_id, *, version=None, labels=False):
        selector = ({} if version is None else {'version': version}) | ({'labels': True} if labels else {})
        page = self.read('GET_PAGE_BY_ID', id=numeric_id(page_id), **selector)
        status = 'current' if version is None else 'historical'
        if (numeric_id(page.get('id')) != page_id or numeric_id(page.get('spaceId')) != self.target.space_id
                or page.get('status') != status):
            raise SetupError(f'Target is not a {status} page in the selected space')
        if version is not None:
            number = obj(page.get('version')).get('number')
            if type(number) is not int or number != version:
                raise SetupError('Unexpected historical page version')
        return page

    def titled(self, title):
        """Current page IDs with this title, read directly: a page that was just created is already visible here."""
        rows = records(self.read('GET_PAGES_BY_TITLE', space_id=self.target.space_id, title=title))
        for row in rows:
            if (numeric_id(row.get('spaceId')) != self.target.space_id or row.get('status') != 'current'
                    or _text(row.get('title')).casefold() != title.casefold()):
                raise SetupError('Title lookup returned a page outside the request')
        return [numeric_id(row.get('id')) for row in rows]

    def node(self, name, page_id, *, verify_author=False):
        seen = {numeric_id(self.space.get('homepageId'))}
        page = None
        for component in reversed(name.split('/')):
            first = page is None
            if page is not None:
                page_id = numeric_id(page.get('parentId'))
            if page_id in seen:
                raise SetupError('A mapped parent must not be the space homepage or have cyclic ancestry')
            seen.add(page_id)
            page = self.page(page_id)
            if _text(page.get('title')).casefold() != component.casefold():
                raise SetupError('Space node title does not match its node name')
            if first and verify_author:
                try:
                    validate_account(page.get('authorId'))
                    validate_account(obj(page.get('version')).get('authorId'))
                except ValueError:
                    raise ConnectionNeedsAttention('service_account_author_unverifiable') from None

    def search(self, condition='', *, limit=25, start=0, expand='content.space'):
        rows, _, next_link = self.search_page(condition, limit=limit, start=start, expand=expand)
        return rows, next_link is not None

    def search_page(self, condition, *, limit, start, expand='content.space', after=None):
        cql = f'type = page AND space = {cql_string(self.target.space_key)}' + condition
        # On a cursor request, start is only the local count of rows already read. Confluence
        # reports start=0 on every cursor page, so the reply can confirm it on the first page only.
        selector = {'start': start} if after is None else {'cursor': after}
        data = self.read('CQL_SEARCH', cql=cql, limit=limit, expand=expand, **selector)
        rows = records(data)
        total = data.get('totalSize')
        next_link = obj(data.get('_links', {})).get('next')
        more = next_link is not None
        if (type(total) is not int or total < start + len(rows) or data.get('size') != len(rows)
                or (after is None and data.get('start') != start) or len(rows) > limit
                or more != (total > start + len(rows)) or (more and (not rows or not isinstance(next_link, str)))):
            raise SetupError('Incomplete or inconsistent CQL results')
        for row in rows:
            content = obj(row.get('content'))
            space = obj(content.get('space'))
            if (numeric_id(space.get('id')) != self.target.space_id or space.get('key') != self.target.space_key
                    or content.get('type') != 'page' or content.get('status') != 'current'):
                raise SetupError('CQL returned a page outside the bound current space')
            numeric_id(content.get('id'))
        return rows, total, next_link

    def labels(self, page_id):
        path = '/api/v2/pages/' + numeric_id(page_id) + '/labels'
        return label_pairs(listing(self.read, 'GET_LABELS_FOR_PAGE', path, self.target.site, id=page_id))


def check(client, draft, expected=None, progress=lambda stage, state: None):
    # A Check is read-only. The result is consumed exclusively by explicit Apply.
    binding = client.identity()
    if expected is not None and binding != expected:
        raise ConnectionNeedsAttention('connection_binding_mismatch')
    progress('connection', 'passed')
    config = draft_config(binding, draft)
    service = client if isinstance(client, ServiceConfluence) else None
    needs_probes = service is not None and not service.check_scopes(config.features.auto_write)
    destination = Destination(client, config.target)
    progress('space', 'passed')
    destination.search(limit=1)
    progress('search', 'passed')
    for name, page_id in config.target.nodes.items():
        try:
            destination.node(name, page_id, verify_author=True)
        except ValueError:
            progress(name, 'failed')
            raise
        progress(name, 'passed')
    if not config.target.nodes:
        progress('nodes', 'skipped')
    if needs_probes and not config.target.nodes:
        destination.page(numeric_id(destination.space.get('homepageId')))
    if needs_probes and config.features.auto_write:
        client.check_label_scope()
        progress('service_account_write_scopes_unverified', 'notice')
    return config
