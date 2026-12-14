"""Append-only Confluence publication, independent of retrieval credentials and adapters."""
from __future__ import annotations

import base64
import http.client
import json
import re
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, build_opener

from .contracts import ConfigV1, Finding, PublicationReceipt, Scope
from .observation_writer import ObservationError, candidate_ids, labels, remaining, safe_brief
from .onboarding import (Client, NoRedirect, SetupError, check_credentials, current_user,
                         numeric_id, obj, records, verify_parent, verify_space)


class RequestFailure(ObservationError):
    def __init__(self, code: str, status: int | None = None):
        super().__init__(code)
        self.status = status


def request_json(method, url, auth, payload, timeout):
    headers = {'Accept': 'application/json'}
    if auth is not None:
        headers['Authorization'] = 'Basic ' + base64.b64encode(':'.join(auth).encode()).decode('ascii')
    data = None
    if payload is not None:
        headers['Content-Type'] = 'application/json'
        data = json.dumps(payload).encode('utf-8')
    try:
        with build_opener(NoRedirect()).open(Request(url, data=data, headers=headers, method=method),
                                              timeout=min(8, timeout)) as response:
            raw = response.read(1_000_001)
            truncated = response.headers.get_all('Link', [])
        if len(raw) > 1_000_000:
            raise RequestFailure('confluence_response_too_large')
        result = json.loads(raw)
        if isinstance(result, dict) and any(re.search(r'\brel\s*=\s*"?next\b', link) for link in truncated):
            result['_pagination_header'] = True
        return result
    except HTTPError as exc:
        exc.close()
        raise RequestFailure(f'confluence_http_{exc.code}', exc.code) from None
    except (URLError, OSError, http.client.HTTPException):
        raise RequestFailure('confluence_unavailable') from None
    except (ValueError, RecursionError):
        raise RequestFailure('confluence_invalid_json') from None


def page_url(site, page_id):
    return f'{site}/wiki/pages/viewpage.action?pageId={numeric_id(page_id)}'


def _paragraph(text, **attrs):
    return {'type': 'paragraph', 'content': [{'type': 'text', 'text': text, **attrs}]}


def _document(site, finding):
    content = [_paragraph(finding.observation), _paragraph('Evidence: ' + finding.provenance)]
    for pid in finding.candidate_page_ids:
        content.append(_paragraph('Related page ' + pid, marks=[{'type': 'link', 'attrs': {'href': page_url(site, pid)}}]))
    return {'type': 'doc', 'version': 1, 'content': content}


def _complete_results(response):
    if response.get('_pagination_header') or obj(response.get('_links', {})).get('next'):
        raise ObservationError('incomplete_readback')
    return records(response)


class ObservationPublisher:
    def __init__(self, config: ConfigV1, scope: Scope, publisher, reader_token, transport=request_json,
                 *, reserve=None):
        self._config = config
        self._scope = scope
        self._auth = publisher
        self._reader_token = reader_token
        self._transport = transport
        self._reserve = reserve

    def publish(self, scope: Scope, finding: Finding, *, idempotency_key: str, deadline: float) -> PublicationReceipt:
        if self._config.features.auto_write is not True:
            raise ObservationError('auto_write_disabled')
        target = self._config.target
        if scope != self._scope or scope != Scope.bind(Path(scope.profile_home), target):
            raise ObservationError('scope_mismatch')
        if not target.publisher_account_id or not self._auth or not self._reader_token:
            raise ObservationError('publisher_credentials_missing')
        try:
            check_credentials(self._auth)
        except (SetupError, TypeError):
            raise ObservationError('publisher_credentials_invalid') from None
        if self._auth[1] == self._reader_token:
            raise ObservationError('publisher_token_not_separate')
        if not isinstance(idempotency_key, str) or not re.fullmatch('[0-9a-f]{64}', idempotency_key):
            raise ObservationError('invalid_idempotency_key')
        expected_labels = labels(finding.provenance)
        if (finding.title != 'Central Brain Observation' or not safe_brief(finding.observation)
                or not candidate_ids(finding.candidate_page_ids)
                or expected_labels != (finding.evidence_labels, finding.status_author_labels, finding.runtime_labels)):
            raise ObservationError('invalid_finding')
        try:
            return self._publish(target, scope, finding, idempotency_key, deadline, sum(expected_labels, ()))
        except ObservationError:
            raise
        except (SetupError, KeyError, TypeError, ValueError, RecursionError):
            raise ObservationError('confluence_binding_or_readback_invalid') from None

    def _publish(self, target, scope, finding, key, deadline, expected_labels):
        def call(method, url, auth=None, payload=None):
            response = self._transport(method, url, auth, payload, remaining(deadline))
            remaining(deadline)
            return response

        def get(url, auth):
            return obj(call('GET', url, auth))

        if get(target.site + '/_edge/tenant_info', None).get('cloudId') != target.cloud_id:
            raise ObservationError('site_mismatch')
        client = Client(get, target.cloud_id, self._auth)
        if current_user(client) != target.publisher_account_id:
            raise ObservationError('publisher_identity_mismatch')
        verify_space(client, target.space_id, target.space_key)
        if target.parent_id is not None:
            verify_parent(client, target.space_id, target.parent_id)
        for pid in finding.candidate_page_ids:
            verify_parent(client, target.space_id, pid)

        # The title contains only a stable replay locator, never user-provided or model-generated text.
        title = f'{finding.title} [{key}]'
        body = _document(target.site, finding)

        def page_exists():
            result = client.get('/api/v2/pages', **{'space-id': target.space_id, 'title': title,
                                                    'status': 'current', 'limit': 2})
            matches = _complete_results(result)
            if not matches:
                return None
            if (len(matches) != 1 or matches[0].get('title') != title
                    or numeric_id(matches[0].get('spaceId')) != target.space_id):
                raise ObservationError('publication_lookup_mismatch')
            return numeric_id(matches[0].get('id'))

        def verify_page(pid):
            page = client.get('/api/v2/pages/' + pid, **{'body-format': 'atlas_doc_format'})
            parent = page.get('parentId')
            parent = None if parent is None else numeric_id(parent)
            if (numeric_id(page.get('id')) != pid or numeric_id(page.get('spaceId')) != target.space_id
                    or parent != target.parent_id or page.get('status') != 'current' or page.get('title') != title
                    or page.get('authorId') != target.publisher_account_id):
                raise ObservationError('page_readback_mismatch')
            value = obj(obj(page.get('body')).get('atlas_doc_format')).get('value')
            if not isinstance(value, str) or json.loads(value) != body:
                raise ObservationError('body_readback_mismatch')

        def receipt(pid):
            verify_page(pid)
            actual = _complete_results(client.get(f'/api/v2/pages/{pid}/labels', limit=10))
            expected = sorted(('global', label) for label in expected_labels)
            if sorted((row.get('prefix'), row.get('name')) for row in actual) != expected:
                raise ObservationError('label_readback_mismatch')
            # Recheck the site binding before returning a user-link receipt.
            if get(target.site + '/_edge/tenant_info', None).get('cloudId') != target.cloud_id:
                raise ObservationError('site_mismatch')
            return PublicationReceipt(scope, pid, page_url(target.site, pid), key)

        pid = page_exists()
        if pid is not None:
            return receipt(pid)  # Never alter an existing page, including partial previous writes.
        operations = records(client.get(f'/api/v2/spaces/{target.space_id}/operations'), 'operations')
        if not any(op.get('operation') == 'create' and op.get('targetType') == 'page' for op in operations):
            raise ObservationError('publisher_create_forbidden')
        create = {'spaceId': target.space_id, 'status': 'current', 'title': title,
                  'body': {'representation': 'atlas_doc_format', 'value': json.dumps(body, ensure_ascii=False)}}
        query = ''
        if target.parent_id is None:
            query = '?' + urlencode({'root-level': 'true'})
        else:
            create['parentId'] = target.parent_id
        if self._reserve is not None and not self._reserve(key, deadline):
            pid = page_exists()
            if pid is not None:
                return receipt(pid)
            raise ObservationError('publication_reconciliation_required')
        try:
            created = obj(call('POST', client.root + '/api/v2/pages' + query, self._auth, create))
            pid = numeric_id(created.get('id'))
        except SetupError as exc:
            if isinstance(exc, RequestFailure) and exc.status in (401, 403):
                raise
            # Timeout, HTTP conflict, malformed result: only look up and verify, never retry creation here.
            pid = page_exists()
            if pid is None:
                raise ObservationError('publication_reconciliation_required') from None
            return receipt(pid)
        # Read back placement, author and exact normalized document before touching labels on the NEW page.
        verify_page(pid)
        call('POST', client.root + f'/rest/api/content/{pid}/label', self._auth,
             [{'prefix': 'global', 'name': name} for name in expected_labels])
        return receipt(pid)
