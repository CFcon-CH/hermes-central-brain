"""Profile-local, atomic exact-brief claims; no memory or model text is stored."""
from contextlib import contextmanager
from dataclasses import dataclass, replace

from .observation_writer import ObservationError


@dataclass(frozen=True)
class Claim:
    state: str
    page_id: str | None
    version: int | None
    event: str
    sequence: int | None
    prior_digest: str | None = None
    binding_digest: str | None = None
    placement_digest: str | None = None


class FactJournal:
    def __init__(self, journal, scope):
        self.journal = journal
        self.scope = (scope.site_id, scope.space_id)

    @contextmanager
    def _db(self, deadline):
        with self.journal.transaction(deadline) as db:
            # Serialize schema migration with the short claim transaction.
            db.execute('BEGIN IMMEDIATE')
            db.execute('CREATE TABLE IF NOT EXISTS fact_claim ('
                       'site TEXT NOT NULL, space TEXT NOT NULL, digest TEXT NOT NULL, state TEXT NOT NULL, '
                       'page_id TEXT, version INTEGER, event TEXT NOT NULL, sequence INTEGER, prior_digest TEXT, '
                       'binding_digest TEXT, placement_digest TEXT, PRIMARY KEY(site, space, digest))')
            columns = {name for name, in db.execute("SELECT name FROM pragma_table_info('fact_claim')")}
            if 'binding_digest' not in columns:
                db.execute('ALTER TABLE fact_claim ADD COLUMN binding_digest TEXT')
            if 'placement_digest' not in columns:
                db.execute('ALTER TABLE fact_claim ADD COLUMN placement_digest TEXT')
            db.execute('CREATE TABLE IF NOT EXISTS abandoned_fact_event ('
                       'site TEXT NOT NULL, space TEXT NOT NULL, event TEXT NOT NULL, PRIMARY KEY(site, space, event))')
            yield db

    def lookup(self, digest, deadline):
        with self._db(deadline) as db:
            return self._lookup(db, digest)

    def _lookup(self, db, digest):
        row = db.execute('SELECT state, page_id, version, event, sequence, prior_digest, binding_digest, placement_digest '
                         'FROM fact_claim WHERE site=? AND space=? AND digest=?', (*self.scope, digest)).fetchone()
        return Claim(*row) if row is not None else None

    def abandoned(self, event, deadline):
        with self._db(deadline) as db:
            return db.execute('SELECT 1 FROM abandoned_fact_event WHERE site=? AND space=? AND event=?',
                              (*self.scope, event)).fetchone() is not None

    def clear(self, digest, event, deadline):
        """Abandon one exact claim with Hermes stopped; do not interpret or mutate remote state."""
        with self._db(deadline) as db:
            claim = self._lookup(db, digest)
            if claim is None or claim.event != event or claim.state in ('superseded', 'withdrawn', 'replacing'):
                raise ObservationError('publication_claim_not_clearable')
            if claim.state == 'replacing-to' and claim.prior_digest is not None:
                changed = db.execute("DELETE FROM fact_claim WHERE site=? AND space=? AND digest=? AND state='replacing' "
                                     'AND page_id IS ? AND event=? AND binding_digest IS ?',
                                     (*self.scope, claim.prior_digest, claim.page_id, event, claim.binding_digest)).rowcount
                if changed != 1:
                    raise ObservationError('publication_claim_changed')
            db.execute('DELETE FROM fact_claim WHERE site=? AND space=? AND digest=?', (*self.scope, digest))
            db.execute('INSERT OR IGNORE INTO abandoned_fact_event VALUES (?, ?, ?)', (*self.scope, event))

    def begin(self, digest, pending, deadline, *, previous=None):
        """Reserve before any remote mutation, including prior ownership for transitions."""
        with self._db(deadline) as db:
            if previous is not None:
                prior_digest, prior = previous
                same_digest = prior_digest == digest
                changed = db.execute('UPDATE fact_claim SET state=?, version=?, event=?, sequence=?, binding_digest=?, '
                                     'placement_digest=?, prior_digest=NULL '
                                     'WHERE site=? AND space=? '
                                     'AND digest=? AND state=? AND page_id=? AND version=?',
                                     (pending.state if same_digest else 'replacing',
                                      pending.version if same_digest else prior.version, pending.event,
                                      pending.sequence, pending.binding_digest, pending.placement_digest,
                                      *self.scope, prior_digest, prior.state,
                                      prior.page_id, prior.version)).rowcount
                if changed != 1:
                    return False
                if same_digest:
                    return True
            changed = db.execute('INSERT OR IGNORE INTO fact_claim '
                                 '(site, space, digest, state, page_id, version, event, sequence, prior_digest, '
                                 'binding_digest, placement_digest) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                                 (*self.scope, digest, pending.state, pending.page_id, pending.version,
                                  pending.event, pending.sequence, pending.prior_digest, pending.binding_digest,
                                  pending.placement_digest)).rowcount
            if changed != 1:
                db.rollback()
            return changed == 1

    def finish(self, digest, pending, page_id, version, state, deadline):
        with self._db(deadline) as db:
            changed = db.execute('UPDATE fact_claim SET state=?, page_id=?, version=? '
                                 'WHERE site=? AND space=? AND digest=? AND state=? AND event=? AND binding_digest IS ?',
                                 (state, page_id, version, *self.scope, digest, pending.state, pending.event,
                                  pending.binding_digest)).rowcount
            if changed != 1:
                raise ObservationError('publication_claim_changed')
            if pending.prior_digest is not None:
                changed = db.execute("UPDATE fact_claim SET state='superseded' WHERE site=? AND space=? AND digest=? "
                                     "AND state='replacing' AND event=? AND binding_digest IS ?",
                                     (*self.scope, pending.prior_digest, pending.event, pending.binding_digest)).rowcount
                if changed != 1:
                    raise ObservationError('publication_claim_changed')

    def verified_create(self, digest, pending, page_id, version, deadline):
        """Remember a verified create before any other page is changed in race cleanup."""
        self.finish(digest, pending, page_id, version, 'adopting', deadline)
        return replace(pending, state='adopting', page_id=page_id, version=version)