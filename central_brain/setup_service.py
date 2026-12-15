"""Short-lived, caller/profile-scoped Check and Apply state shared by both setup clients."""
from dataclasses import dataclass
from copy import deepcopy
from threading import Lock
from time import monotonic
from uuid import uuid4

from .contracts import ConfigV2
from .onboarding import SetupError
from .service_transport import ServiceConfluence
from .setup_v2 import check
from .transport import ConnectorError


@dataclass(frozen=True)
class Checked:
    id: str
    config: ConfigV2
    client: object
    revision: str
    expires: float
    values: dict
    credential_revision: object


def _credential_revision(client):
    return client.credential_revision() if isinstance(client, ServiceConfluence) else None


class Setup:
    def __init__(self, revision, persist, *, clock=monotonic):
        self.revision, self.persist, self.clock = revision, persist, clock
        self._lock = Lock()
        self._checks = {}
        self._results = {}

    def verify(self, profile, caller, client, binding, draft, revision, progress=lambda *args: None):
        scope = (profile, caller)
        self.discard(*scope)
        if self.revision() != revision:
            raise SetupError('Settings changed; restart setup')
        credential_revision = _credential_revision(client)
        config = check(client, draft, binding, progress)
        if self.revision() != revision or credential_revision != _credential_revision(client):
            raise SetupError('Settings changed; restart setup')
        with self._lock:
            if len(self._checks) >= 128:
                self._checks.pop(next(iter(self._checks)))
            checked = Checked(uuid4().hex, config, client, revision, self.clock() + 600, deepcopy(draft), credential_revision)
            self._checks[scope] = checked
            return checked

    def apply(self, profile, caller, verification, operation, consent, *, matches=lambda values: True):
        if consent is not True:
            return 'rejected'
        scope = (profile, caller)
        result_key = (*scope, operation)
        with self._lock:
            if result_key in self._results:
                return self._result_at(result_key)
            checked = self._checks.get(scope)
            if checked is None or checked.id != verification:
                return 'rejected'
            del self._checks[scope]
            if not matches(checked.values):
                return 'rejected'
            if len(self._results) >= 128:
                self._results.pop(next(iter(self._results)))
            self._results[result_key] = ('unknown', checked.revision)
        result = self._commit(checked, operation)
        version = checked.revision
        if result == 'saved':
            try:
                version = self.revision()
            except OSError:
                result = 'unknown'
        with self._lock:
            self._results[result_key] = (result, version)
        return result

    def _commit(self, checked, operation):
        try:
            if self.clock() >= checked.expires or self.revision() != checked.revision:
                return 'rejected'
            if checked.client.identity() != checked.config.target.binding:
                return 'rejected'
            if checked.credential_revision != _credential_revision(checked.client):
                return 'rejected'
        except (ConnectorError, OSError):
            return 'rejected'
        try:
            return self.persist(checked.revision, checked.config, operation)
        except Exception:
            return 'unknown'

    def result(self, profile, caller, operation):
        with self._lock:
            return self._result_at((profile, caller, operation))

    def _result_at(self, key):
        result, revision = self._results.get(key, ('unknown', None))
        try:
            return result if revision == self.revision() else 'unknown'
        except OSError:
            return 'unknown'

    def discard(self, profile, caller):
        with self._lock:
            self._checks.pop((profile, caller), None)
