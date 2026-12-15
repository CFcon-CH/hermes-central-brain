"""Profile-local, atomic exact-brief claims; no memory or model text is stored."""
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
import sqlite3

from .observation_writer import ObservationError, remaining


@dataclass(frozen=True)
class Claim:
    state: str
    page_id: str | None
    version: int | None
    event: str
    sequence: int | None
    prior_digest: str | None = None
    binding_digest: str | None = None


class FactJournal:
    def __init__(self, journal, scope):
        self.path = journal.path
        self.scope = (scope.site_id, scope.space_id)

    @contextmanager
    def _db(self, deadline):
        try:
            with closing(sqlite3.connect(self.path, timeout=min(2, remaining(deadline)))) as db, db:
                # Serialize the schema check with ALTER and the short claim transaction.
                db.execute('BEGIN IMMEDIATE')
                db.execute('CREATE TABLE IF NOT EXISTS fact_claim ('
                           'site TEXT NOT NULL, space TEXT NOT NULL, digest TEXT NOT NULL, state TEXT NOT NULL, '
                           'page_id TEXT, version INTEGER, event TEXT NOT NULL, sequence INTEGER, prior_digest TEXT, '
                           'binding_digest TEXT, PRIMARY KEY(site, space, digest))')
                columns = db.execute("SELECT name FROM pragma_table_info('fact_claim')")
                if ('binding_digest',) not in columns:
                    db.execute('ALTER TABLE fact_claim ADD COLUMN binding_digest TEXT')
                yield db
        except sqlite3.Error:
            raise ObservationError('publication_journal_unavailable') from None

    def lookup(self, digest, deadline):
        with self._db(deadline) as db:
            row = db.execute('SELECT state, page_id, version, event, sequence, prior_digest, binding_digest '
                             'FROM fact_claim WHERE site=? AND space=? AND digest=?', (*self.scope, digest)).fetchone()
        return Claim(*row) if row is not None else None

    def begin(self, digest, pending, deadline, *, previous=None):
        """Reserve before any remote mutation, including prior ownership for transitions."""
        with self._db(deadline) as db:
            if previous is not None:
                prior_digest, prior = previous
                same_digest = prior_digest == digest
                changed = db.execute('UPDATE fact_claim SET state=?, version=?, event=?, sequence=?, binding_digest=? '
                                     'WHERE site=? AND space=? '
                                     'AND digest=? AND state=? AND page_id=? AND version=?',
                                     (pending.state if same_digest else 'replacing',
                                      pending.version if same_digest else prior.version, pending.event,
                                      pending.sequence, pending.binding_digest, *self.scope, prior_digest, prior.state,
                                      prior.page_id, prior.version)).rowcount
                if changed != 1:
                    return False
                if same_digest:
                    return True
            changed = db.execute('INSERT OR IGNORE INTO fact_claim VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                                 (*self.scope, digest, pending.state, pending.page_id, pending.version,
                                  pending.event, pending.sequence, pending.prior_digest, pending.binding_digest)).rowcount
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