"""The boards of a Hermes folder, and the list of hand-offs that an older version left behind.

Their results were never stored, so nobody can tell here which of them are saved. They do not belong to this version: it
neither sends nor closes one. ``scripts/handoffs.py record`` writes the list once, before this version starts for the first
time, and only the catch-up enters results. The module reads it so that none of them goes out of sight. Both find the cards
with ``boards`` and ``cards``. This file needs nothing else of the plugin, so a backup can hold it.

What is missing is not empty: a board, an archive or a profile that is not there, or that nobody can read, is named.
"""
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
from tempfile import NamedTemporaryFile
from typing import NamedTuple

NAME = 'central-brain-old-handoffs.json'  # In the brain profile's folder.
RECORDED = ('board', 'card', 'key', 'status', 'text')
KEYS = 'central-brain:auto-observe:v1:%'


class Card(NamedTuple):
    board: str
    id: str
    key: str
    status: str
    body: str
    until: int | None


def there(path):
    """False only for a file that does not exist. One that cannot be looked at is an error and never an empty one."""
    try:
        path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    return True


def entries(folder):
    """What is in a folder, nothing if there is none. An error if nobody may list it, where a glob would find nothing."""
    return sorted(folder.iterdir()) if there(folder) else []


def _is_left(folder):
    """Whether there is or was a board: neither a plain file nor an empty folder. In doubt it was one, so it is looked at."""
    try:
        return not folder.is_file() and (bool(entries(folder)) or not there(folder))
    except OSError:
        return True


def _only_a_note(folder):
    """Hermes leaves one in the place of an archived board."""
    try:
        note = json.loads((folder / 'board.json').read_text(encoding='utf-8-sig'))
        return isinstance(note, dict) and bool(note.get('archived')) and not there(folder / 'kanban.db')
    except (OSError, ValueError):
        return False


def boards(home):
    """The one answer to which boards a Hermes folder has: ``(in use, archived)``. The main board comes first.

    A board of which anything is left is named even if its file is gone, so looking at it fails instead of finding nothing.
    That goes for an archived one as well. If its whole folder is gone, the note at its old place still tells.
    """
    root = home / 'kanban' / 'boards'
    # Before the archive: a board that Hermes moves there meanwhile is then seen twice, not never.
    active = [folder for folder in filter(_is_left, entries(root))
              if folder.name not in ('default', '_archived') or there(folder / 'kanban.db')]  # The main board has its file elsewhere.
    notes = list(filter(_only_a_note, active))
    archived = list(filter(_is_left, entries(root / '_archived')))
    lost = [note for note in notes if not any(re.fullmatch(re.escape(note.name) + r'-\d+(-\d+)?', folder.name) for folder in archived)]
    return ([home / 'kanban.db', *(folder / 'kanban.db' for folder in active if folder not in notes)],
            [folder / 'kanban.db' for folder in archived + lost])


def name(board, home):
    """What to call a board in front of a person, without its path: that goes to a chat."""
    return 'default' if board == home / 'kanban.db' else board.parent.name if home in board.parents else board.name


def cards(board):
    """Every hand-off on a board, in whichever state. Only reads. An error if the board is gone or cannot be read."""
    with closing(sqlite3.connect(board.as_uri() + '?mode=ro', uri=True, timeout=10)) as db:
        db.text_factory = lambda raw: raw.decode('utf-8', 'replace')
        return [Card(str(board), *row) for row in db.execute(
            'SELECT id, idempotency_key, status, body, scheduled_until FROM tasks WHERE idempotency_key LIKE ? ORDER BY created_at, id', (KEYS,))]


def look(boards):
    """``(every hand-off on these boards, the boards that are gone or cannot be read)``."""
    found, unread = [], []
    for board in boards:
        try:
            found += cards(board)
        except (OSError, sqlite3.Error):
            unread.append(board)
    return found, unread


def _seal(cards):
    """Over everything but the results, so a card that got lost or was changed is noticed."""
    return sha256(json.dumps([[*(card[name] for name in RECORDED), len(card['results'])] for card in cards]).encode()).hexdigest()


def load(path):
    """Every recorded card, with one result per finding, None as long as there is none. ValueError if this is not the whole list."""
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        if data['seal'] == _seal(data['cards']):
            return data['cards']
    except (LookupError, TypeError, ValueError, RecursionError):
        pass
    raise ValueError('old_handoffs_damaged')


def save(path, cards):
    """Replaces the list in one step. The file holds finding texts, so only its owner may read it."""
    with NamedTemporaryFile('w', encoding='utf-8', dir=path.parent, prefix=NAME, delete=False) as stream:
        json.dump({'seal': _seal(cards), 'cards': cards}, stream, indent=1)
        stream.flush()
        os.fsync(stream.fileno())
    Path(stream.name).replace(path)


def without_result(card):
    """How many findings of a recorded card are still open. Whatever is no complete result counts as none."""
    def settled(result):
        match result:
            case {'result': 'written' | 'already_published', 'page_id': str(page_id)}:
                return page_id.isdecimal()
            case {'result': 'unreadable' | 'left_out'}:  # Shown to the owner, or taken out by the owner.
                return True
        return False

    return sum(not settled(result) for result in card['results'])
