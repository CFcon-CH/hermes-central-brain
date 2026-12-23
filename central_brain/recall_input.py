"""Turn input checks and recall-only query reduction."""
import re
import unicodedata

from .contracts import RecallResult, RecallState
from .search_model import words

MAX_INPUT_CHARS = 4000
MAX_QUERY_CHARS = 320
# Kanban cards with their comments are far longer than a chat message. Up to here the whole text is checked.
MAX_WRITE_INPUT_CHARS = 400_000
MAX_WRITE_WORD_CHARS = 2000
_BRIEF = re.compile(r'^(?:arbeitsbrief|work(?:[- ]|\s+)brief)\s*:\s*', re.IGNORECASE)
_PRIVATE = re.compile(
    r'\[(?:private|privat|no[- _]?(?:recall|search|memory)|(?:redacted|filtered|masked)[^\]\n]{0,80})\]'
    r'|<(?:redacted|filtered|masked)[^>\n]{0,80}>'
    r'|(?:^|\s)/(?:private|no[-_]?(?:recall|search|memory))\b'
    r'|(?:^|[:\n])\s*(?:private|privat|confidential|vertraulich|no[- _]?(?:recall|search|memory))\s*:'
    r'|\b(?:do not|don[’\']t|never|no)\s+(?:(?:use|run|perform|send|external)\s+)*(?:search|recall|memory|confluence)\b'
    r'|\b(?:nicht\s+(?:extern\s+)?(?:suchen|abrufen|weitergeben)|keine?\s+(?:(?:externe|automatische)\s+)?(?:suche|erinnerung|confluence))\b'
    r'|\b(?:api[ _-]?key|secret|bearer|(?:access[ _-]?)?token|passwor[td]|authorization)\s*[:=]\s*\S'
    r'|\b(?:bearer\s+[\w./+-]{6,}|[\w.+-]+@[\w.-]+\.[a-z]{2,}|gh[pousr]_[a-z0-9]{12,}|sk-[a-z0-9_-]{12,})\b'
    r'|-----BEGIN [A-Z ]*PRIVATE KEY-----|\b(?:medical records?|patientendaten|bank account|iban)\b', re.IGNORECASE
)
_RUNTIME = re.compile(r'^\s*[\[<](?:out-of-band|hermes[-_ ]|continued|kanban task|background|system|cron|tool|central-brain)',
                      re.IGNORECASE)
_ACK = re.compile(r'(?:(?:ja|nein|ok|okay|danke|thx|thanks|weiter|go|mach|passt|gut|super|yes|no|cool|alles klar|top|perfekt)(?: |$))*')
_STOP = frozenset((
    'aber', 'als', 'am', 'an', 'auf', 'aus', 'bei', 'bin', 'bis', 'bitte', 'da', 'damit', 'dann', 'das', 'dass',
    'dem', 'den', 'der', 'des', 'die', 'dies', 'durch', 'ein', 'eine', 'einem', 'einen', 'einer', 'eines',
    'er', 'es', 'für', 'hat', 'haben', 'ich', 'im', 'in', 'ist', 'kann', 'kein', 'keine', 'mit', 'nach',
    'nicht', 'noch', 'nun', 'ob', 'oder', 'schon', 'seid', 'sein', 'sich', 'sie', 'sind', 'so', 'über', 'um',
    'und', 'uns', 'vom', 'von', 'vor', 'wann', 'warum', 'was', 'weil', 'welche', 'welchem', 'welchen', 'welcher',
    'welches', 'wem', 'wen', 'wenn', 'wer', 'weshalb', 'wie', 'wieder', 'wir', 'wieso', 'wo', 'zum', 'zur', 'zu',
    'a', 'and', 'are', 'as', 'at', 'be', 'been', 'being', 'but', 'by', 'can', 'could', 'did', 'do', 'does', 'for',
    'from', 'had', 'has', 'have', 'he', 'how', 'i', 'if', 'into', 'is', 'it', 'its', 'me', 'my', 'not', 'of',
    'on', 'or', 'our', 'please', 'she', 'should', 'than', 'that', 'the', 'their', 'them', 'then', 'there', 'these',
    'they', 'this', 'to', 'us', 'we', 'were', 'what', 'when', 'where', 'which', 'who', 'why', 'will', 'with',
    'would', 'you', 'your',
))

# Write admission keeps its existing trigger policy; broader recall is read-only.
_WRITE_SIGNAL = re.compile(r'\b(?:confluence|central[- ]brain|observations?|beobachtung(?:en)?|runbooks?|postmortems?)\b',
                           re.IGNORECASE)
_WRITE_ACTION = re.compile(r'\b(?:implement\w*|fix\w*|debug\w*|migrat\w*|prüf\w*|reparier\w*|review\w*|'
                           r'untersuch\w*|analys\w*|deploy\w*|verifizier\w*|release\w*|test\w*)\b', re.IGNORECASE)
_WRITE_TOPIC = re.compile(r'\b(?:gateway\w*|deploy\w*|regression\w*|migration\w*|incident\w*|repository|repos?|'
                          r'adapter\w*|auth\w*|services?|apis?|cache\w*|datenbank\w*|database\w*|pipeline\w*|'
                          r'release\w*|webhooks?|code|bug\w*|tests?|plugin\w*)\b', re.IGNORECASE)


def normalize_input(text):
    if not isinstance(text, str) or len(text) > MAX_INPUT_CHARS:
        return None
    return unicodedata.normalize('NFKC', text)


def _has_control(text):
    return any(unicodedata.category(c).startswith('C') and c not in '\r\n\t' for c in text)


def private_input(text):
    return text is None or _PRIVATE.search(text) is not None or _has_control(text)


def write_input(text):
    """``(text, None)`` for a complete local check, or ``(None, reason)``. Never returns a shortened text.

    The patterns can take quadratic time on long blank or unbroken runs. So a long text gets its blank runs
    collapsed, which only lets more patterns match, and an unbroken run beyond the bound is not checked at all.
    """
    if not isinstance(text, str):
        return None, 'privacy_skip'
    if len(text) <= MAX_INPUT_CHARS:
        return normalize_input(text), None
    if len(text) > MAX_WRITE_INPUT_CHARS:
        return None, 'input_unchecked'
    text = unicodedata.normalize('NFKC', text)
    if _has_control(text):
        return None, 'privacy_skip'  # Before collapsing: vertical tabs and the like count as blanks.
    text = re.sub(r'\s+', lambda run: '\n' if '\n' in run[0] else ' ', text)
    if len(text) > MAX_WRITE_INPUT_CHARS or any(len(word) > MAX_WRITE_WORD_CHARS for word in text.split()):
        return None, 'input_unchecked'
    return text, None


def _input_skip(text):
    if private_input(text):
        return 'private_input'
    if _RUNTIME.match(text) or text.startswith('Central Brain capture: '):
        return 'runtime'
    if text.lstrip().startswith('/'):
        return 'slash_command'
    return None


def _brief_text(text):
    flat = ' '.join(text.split())
    brief = _BRIEF.match(flat)
    return (flat[brief.end():], True) if brief else (flat, False)


def plan(text):
    """Plan recall from normalized input, applying privacy checks before query reduction."""
    reason = _input_skip(text)
    if reason:
        state = RecallState.PRIVACY_SKIP if reason == 'private_input' else RecallState.SKIPPED
        return '', RecallResult(state, reason=reason)
    content, _ = _brief_text(text)
    terms = words(content)
    query = '' if _ACK.fullmatch(' '.join(terms)) else ' '.join(term for term in terms if term not in _STOP)
    if not query:
        return '', RecallResult(RecallState.SKIPPED, reason='trivial')
    if len(query) > MAX_QUERY_CHARS:
        query = query[:MAX_QUERY_CHARS].rsplit(' ', 1)[0] if ' ' in query[:MAX_QUERY_CHARS] else query[:MAX_QUERY_CHARS]
    return query, None


def write_input_skip(text):
    reason = _input_skip(text)
    if reason:
        return reason
    query, brief = _brief_text(text)
    if not query or not (brief or _WRITE_SIGNAL.search(query) or (_WRITE_ACTION.search(query) and _WRITE_TOPIC.search(query))):
        return 'irrelevant'
    return None
