"""Short-lived, caller/profile-scoped Check and Apply state shared by both setup clients."""
from dataclasses import dataclass
from threading import Lock
from time import monotonic
from uuid import uuid4

from .contracts import ConfigV2
from .onboarding import SetupError
from .setup_v2 import check
from .transport import ConnectorError


@dataclass(frozen=True)
class Checked:
    id: str
    config: ConfigV2
    client: object
    revision: str
    expires: float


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
        config = check(client, draft, binding, progress)
        with self._lock:
            if len(self._checks) >= 128:
                self._checks.pop(next(iter(self._checks)))
            checked = Checked(uuid4().hex, config, client, revision, self.clock() + 600)
            self._checks[scope] = checked
            return checked

    def apply(self, profile, caller, verification, operation, consent):
        if consent is not True:
            return 'rejected'
        scope = (profile, caller)
        result_key = (*scope, operation)
        with self._lock:
            if result_key in self._results:
                return self._results[result_key]
            checked = self._checks.get(scope)
            if checked is None or checked.id != verification:
                return 'rejected'
            del self._checks[scope]
            if len(self._results) >= 128:
                self._results.pop(next(iter(self._results)))
            self._results[result_key] = 'unknown'
        result = self._commit(checked, operation)
        with self._lock:
            self._results[result_key] = result
        return result

    def _commit(self, checked, operation):
        try:
            if self.clock() >= checked.expires or self.revision() != checked.revision:
                return 'rejected'
            if checked.client.identity() != checked.config.target.binding:
                return 'rejected'
        except ConnectorError:
            return 'rejected'
        try:
            return self.persist(checked.revision, checked.config, operation)
        except Exception:
            return 'unknown'

    def result(self, profile, caller, operation):
        with self._lock:
            return self._results.get((profile, caller, operation), 'unknown')

    def discard(self, profile, caller):
        with self._lock:
            self._checks.pop((profile, caller), None)
