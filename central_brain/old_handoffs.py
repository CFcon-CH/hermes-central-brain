"""The list of hand-offs that an older version left behind.

Their results were never stored, so nobody can tell here which of them are saved. They do not belong to this version: it
neither sends nor closes one. ``scripts/handoffs.py record`` writes the list once, before this version starts for the first
time, and only the catch-up enters results. The module reads it so that none of them goes out of sight.
"""
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

NAME = 'central-brain-old-handoffs.json'  # In the brain profile's folder.
RECORDED = ('board', 'card', 'key', 'status', 'text')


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
