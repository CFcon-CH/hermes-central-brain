"""Append-only Confluence publication, independent of retrieval credentials and adapters."""
from __future__ import annotations

import http.client
import json
import os
import re
import sys
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode

from .contracts import QUARANTINE_LABEL, ConfigV1, Finding, PublicationReceipt, Scope
from .observation_writer import (ObservationError, observation_labels, observation_title, remaining,
                                 valid_finding)
from .onboarding import (Client, SetupError, check_credentials, current_user, numeric_id, obj, records,
                         verify_node, verify_parent, verify_space)
from .transport import ResponseTooLarge, exchange


CONFIRMED_LABEL = 'evidence-confirmed'
# Fixed budgets after a create, each started when its phase starts: labelling with readback, then quarantine.
# A create is refused unless the caller's deadline still holds both, so a new page is never left unlabelled
# because search or the writer model used the time.
LABEL_BUDGET = 12.0
QUARANTINE_BUDGET = 12.0
POST_CREATE_RESERVE = LABEL_BUDGET + QUARANTINE_BUDGET
_READBACK_ERRORS = (SetupError, KeyError, TypeError, ValueError, RecursionError)


class RequestFailure(ObservationError):
    def __init__(self, code: str, status: int | None = None):
        super().__init__(code)
        self.status = status


class NotSent(ObservationError):
    """A guard refused the request before it reached Confluence."""


class QuarantineError(ObservationError):
    """A page created in this run is wrong; it is quarantined and a deletion request is due."""

    def __init__(self, code: str, page_id: str, verified: bool):
        state = 'verified' if verified else 'failed'
        super().__init__(f'{code}; page {page_id} quarantine {state}; deletion requested')
        self.code, self.page_id, self.verified = code, page_id, verified


def host_of(env=None, platform=None) -> str:
    """Kherep host profile: an explicit KHEREP_PROFILE wins, otherwise only Darwin is a Mac."""
    env = os.environ if env is None else env
    configured = (env.get('KHEREP_PROFILE') or '').strip()
    if configured in ('win', 'mac'):
        return configured
    return 'mac' if (sys.platform if platform is None else platform) == 'darwin' else 'win'


def runtime_label(env=None, platform=None) -> str:
    """Computed at write time; no caller or model supplies it."""
    return 'runtime-hermes-' + host_of(env, platform)


def request_json(method, url, auth, payload, timeout):
    try:
        reply = exchange(method, url, auth, payload, timeout=min(8, timeout), limit=1_000_000)
        result = {} if reply.status == 204 else json.loads(reply.body)
    except ResponseTooLarge:
        raise RequestFailure('confluence_response_too_large') from None
    except HTTPError as exc:
        exc.close()
        raise RequestFailure(f'confluence_http_{exc.code}', exc.code) from None
    except (URLError, OSError, http.client.HTTPException):
        raise RequestFailure('confluence_unavailable') from None
    except (ValueError, RecursionError):
        raise RequestFailure('confluence_invalid_json') from None
    if isinstance(result, dict) and reply.next_links:
        result['_pagination_header'] = True
    return result


def page_url(site, page_id):
    return f'{site}/wiki/pages/viewpage.action?pageId={numeric_id(page_id)}'


def _paragraph(text, **attrs):
    return {'type': 'paragraph', 'content': [{'type': 'text', 'text': text, **attrs}]}


def document(site: str, finding: Finding) -> dict:
    """Kherep body template: one Finding, Origin, Source and Timestamp paragraph, then bindings and links."""
    lines = [f'Finding: {finding.observation}',
             f'Origin: relayed from a Hermes assistant reply, extracted by writer model {finding.writer}; '
             'evidence status assigned by the Central Brain plugin',
             f'Source: Hermes session {finding.session_id}, turn {finding.turn_id}',
             f'Timestamp: {finding.observed_at}']
    lines += [f'Revision: {value}' for value in finding.revisions]
    content = [_paragraph(line) for line in lines]
    content += [_paragraph(f'Related: page {pid}', marks=[{'type': 'link', 'attrs': {'href': page_url(site, pid)}}])
                for pid in finding.related_page_ids]
    if not finding.related_page_ids:
        content.append(_paragraph('Related: none; the search before writing found no matching page.'))
    return {'type': 'doc', 'version': 1, 'content': content}


def paragraph_texts(doc) -> list[str]:
    return [''.join(obj(node).get('text', '') for node in records(block, 'content'))
            for block in records(obj(doc), 'content') if block.get('type') == 'paragraph']


def _complete_results(response):
    if response.get('_pagination_header') or obj(response.get('_links', {})).get('next'):
        raise ObservationError('incomplete_readback')
    return records(response)


def _body(page) -> object:
    value = obj(obj(page.get('body')).get('atlas_doc_format')).get('value')
    if not isinstance(value, str):
        raise ObservationError('body_readback_mismatch')
    return json.loads(value)


class ObservationPublisher:
    def __init__(self, config: ConfigV1, scope: Scope, publisher, reader_token, transport=request_json,
                 *, reserve=None):
        self.config = config
        self.scope = scope
        self.auth = publisher
        self._reader_token = reader_token
        self.transport = transport
        self.reserve = reserve

    def _admit(self, scope: Scope, finding: Finding, key: str) -> None:
        if self.config.features.auto_write is not True:
            raise ObservationError('auto_write_disabled')
        target = self.config.target
        if scope != self.scope or scope != Scope.bind(Path(scope.profile_home), target):
            raise ObservationError('scope_mismatch')
        if not target.publisher_account_id or not self.auth or not self._reader_token:
            raise ObservationError('publisher_credentials_missing')
        try:
            check_credentials(self.auth)
        except (SetupError, TypeError):
            raise ObservationError('publisher_credentials_invalid') from None
        if self.auth[1] == self._reader_token:
            raise ObservationError('publisher_token_not_separate')
        if not isinstance(key, str) or not re.fullmatch('[0-9a-f]{64}', key):
            raise ObservationError('invalid_idempotency_key')
        if not valid_finding(finding, target.nodes):
            raise ObservationError('invalid_finding')

    def publish(self, scope: Scope, finding: Finding, *, idempotency_key: str, deadline: float) -> PublicationReceipt:
        self._admit(scope, finding, idempotency_key)
        try:
            return _Publication(self, finding, idempotency_key, deadline).run()
        except ObservationError:
            raise
        except _READBACK_ERRORS:
            raise ObservationError('confluence_binding_or_readback_invalid') from None


class _Publication:
    """One append-only write: bind, look up, create once, label, read back, quarantine on a wrong page."""

    def __init__(self, owner: ObservationPublisher, finding: Finding, key: str, deadline: float):
        self.owner, self.finding, self.key, self.deadline = owner, finding, key, deadline
        self.target = owner.config.target
        self.title = observation_title(finding.observation)
        self.body = document(self.target.site, finding)
        self.labels = (*observation_labels(finding), runtime_label())
        self.parent = self.target.nodes[finding.node]
        self.client = Client(self.get, self.target.cloud_id, owner.auth)

    def call(self, method, url, payload=None, auth=None):
        response = self.owner.transport(method, url, auth, payload, remaining(self.deadline))
        remaining(self.deadline)
        return response

    def get(self, url, auth):
        return obj(self.call('GET', url, auth=auth))

    def run(self) -> PublicationReceipt:
        self._bind()
        existing = self._lookup()
        if existing is not None:
            return self._duplicate(existing)
        operations = records(self.client.get(f'/api/v2/spaces/{self.target.space_id}/operations'), 'operations')
        if not any(op.get('operation') == 'create' and op.get('targetType') == 'page' for op in operations):
            raise ObservationError('publisher_create_forbidden')
        self._create_timeout()
        if self.owner.reserve is not None and not self.owner.reserve(self.key, self.deadline):
            # An earlier attempt may have reached Confluence; its outcome stays unknown and is never retried.
            raise ObservationError('publication_reconciliation_required')
        pid = self._create()
        self.deadline = time.monotonic() + LABEL_BUDGET
        try:
            self._label_and_verify(pid)
        except _READBACK_ERRORS as error:
            self.deadline = time.monotonic() + QUARANTINE_BUDGET
            self._quarantine(pid, str(error) if isinstance(error, ObservationError) else 'page_readback_invalid')
        return self._receipt(pid)

    def _check_tenant(self) -> None:
        if self.get(self.target.site + '/_edge/tenant_info', None).get('cloudId') != self.target.cloud_id:
            raise ObservationError('site_mismatch')

    def _bind(self) -> None:
        self._check_tenant()
        if current_user(self.client) != self.target.publisher_account_id:
            raise ObservationError('publisher_identity_mismatch')
        space = verify_space(self.client, self.target.space_id, self.target.space_key)
        # The mapped node is the parent; a page is never created at the space root or under its home page.
        verify_node(self.client, space, self.finding.node, self.parent)
        for pid in self.finding.related_page_ids:
            verify_parent(self.client, self.target.space_id, pid)

    def _lookup(self) -> str | None:
        result = self.client.get('/api/v2/pages', **{'space-id': self.target.space_id, 'title': self.title,
                                                     'status': 'current', 'limit': 2})
        matches = _complete_results(result)
        if not matches:
            return None
        if (len(matches) != 1 or matches[0].get('title') != self.title
                or numeric_id(matches[0].get('spaceId')) != self.target.space_id):
            raise ObservationError('publication_lookup_mismatch')
        return numeric_id(matches[0].get('id'))

    def _page(self, pid: str) -> dict:
        page = self.client.get('/api/v2/pages/' + pid, **{'body-format': 'atlas_doc_format'})
        if (numeric_id(page.get('id')) != pid or numeric_id(page.get('spaceId')) != self.target.space_id
                or page.get('status') != 'current'):
            raise ObservationError('page_readback_mismatch')
        return page

    def _duplicate(self, pid: str) -> PublicationReceipt:
        # Same title: the same finding from any turn or runtime is a duplicate; anything else is a conflict.
        if 'Finding: ' + self.finding.observation not in paragraph_texts(_body(self._page(pid))):
            raise ObservationError('title_conflict')
        names = {name for _, name in self._label_rows(pid)}
        if QUARANTINE_LABEL in names:
            raise ObservationError('duplicate_pending_deletion')
        if 'type-observation' not in names:
            raise ObservationError('title_conflict')  # An unlabelled page is a draft, not knowledge.
        return self._receipt(pid, duplicate=True)

    def _create_timeout(self) -> float:
        """Time left for the create itself once labelling and quarantine are reserved; refuse if none."""
        seconds = remaining(self.deadline) - POST_CREATE_RESERVE
        if seconds <= 0:
            raise ObservationError('publication_budget_exhausted')
        return seconds

    def _create(self) -> str:
        create = {'spaceId': self.target.space_id, 'status': 'current', 'title': self.title, 'parentId': self.parent,
                  'body': {'representation': 'atlas_doc_format', 'value': json.dumps(self.body, ensure_ascii=False)}}
        timeout = self._create_timeout()
        try:
            # Never discard an answered create because the deadline passed: the page exists and gets labelled.
            return numeric_id(obj(self.owner.transport('POST', self.client.root + '/api/v2/pages', self.owner.auth,
                                                       create, timeout)).get('id'))
        except NotSent:
            raise
        except RequestFailure as error:
            if error.status is not None and 400 <= error.status < 500:
                raise  # Confluence answered; no page was created.
            raise ObservationError('publication_unknown') from None
        except SetupError:
            # Timeout or malformed answer: the ID is unknown, so there is no retry and no search recovery.
            raise ObservationError('publication_unknown') from None

    def _label_rows(self, pid: str) -> list[tuple[str, str]]:
        rows = _complete_results(self.client.get(f'/api/v2/pages/{pid}/labels', limit=25))
        return sorted((row.get('prefix'), row.get('name')) for row in rows)

    def _label_and_verify(self, pid: str) -> None:
        page = self._page(pid)
        parent = page.get('parentId')
        if (parent is None or numeric_id(parent) != self.parent or page.get('title') != self.title
                or page.get('authorId') != self.target.publisher_account_id):
            raise ObservationError('page_readback_mismatch')
        if _body(page) != self.body:
            raise ObservationError('body_readback_mismatch')
        self.call('POST', self.client.root + f'/rest/api/content/{pid}/label',
                  [{'prefix': 'global', 'name': name} for name in self.labels], self.owner.auth)
        if self._label_rows(pid) != sorted(('global', name) for name in self.labels):
            raise ObservationError('label_readback_mismatch')

    def _quarantine(self, pid: str, code: str):
        """Only a wrong page created in this run with a known ID: never delete, request deletion instead."""
        try:
            names = {name for _, name in self._label_rows(pid)}
            if CONFIRMED_LABEL in names:
                self.call('DELETE', self.client.root + f'/rest/api/content/{pid}/label?'
                          + urlencode({'name': CONFIRMED_LABEL}), auth=self.owner.auth)
            if QUARANTINE_LABEL not in names:
                self.call('POST', self.client.root + f'/rest/api/content/{pid}/label',
                          [{'prefix': 'global', 'name': QUARANTINE_LABEL}], self.owner.auth)
            after = {name for _, name in self._label_rows(pid)}
            verified = CONFIRMED_LABEL not in after and QUARANTINE_LABEL in after
        except _READBACK_ERRORS:
            verified = False
        raise QuarantineError(code, pid, verified)

    def _receipt(self, pid: str, duplicate: bool = False) -> PublicationReceipt:
        # Recheck the site binding before returning a user-link receipt.
        self._check_tenant()
        return PublicationReceipt(self.owner.scope, pid, page_url(self.target.site, pid), self.key, duplicate)
