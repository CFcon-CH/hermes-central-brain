"""Admit bounded, foreground Hermes memory events without doing I/O."""
from dataclasses import dataclass
from hashlib import sha256
import json
from uuid import NAMESPACE_URL, uuid5

from .observation_writer import SESSION, safe_brief


def brief_digest(brief):
    return sha256(brief.encode('utf-8')).hexdigest()


@dataclass(frozen=True)
class MemoryWrite:
    session_id: str
    turn_id: str
    brief: str
    previous: str | None
    withdraw: bool


def admit_memory_write(session, action, content, metadata, *, on_privacy_skip=None):
    if (not isinstance(session, str) or not SESSION.fullmatch(session) or not isinstance(metadata, dict)
            or metadata.get('session_id') != session or metadata.get('write_origin') != 'assistant_tool'
            or metadata.get('execution_context') != 'foreground' or metadata.get('tool_name', 'memory') != 'memory'):
        return None
    previous = None
    withdraw = action == 'remove'
    if action == 'add':
        if not safe_brief(content, on_privacy_skip=on_privacy_skip):
            return None
    elif action in ('replace', 'remove'):
        previous = metadata.get('previous_content')
        if not safe_brief(previous, on_privacy_skip=on_privacy_skip):
            return None
        if action == 'replace':
            if not isinstance(content, str) or not content or content == previous:
                return None  # A missing post-patch payload is not evidence of a privacy-filtered replacement.
            withdraw = not safe_brief(content, on_privacy_skip=on_privacy_skip)
    else:
        return None
    call_id = metadata.get('tool_call_id')
    if not isinstance(call_id, str) or len(call_id) > 512:
        call_id = None
    brief = previous if withdraw else content
    assert brief is not None  # Withdrawal requires a privacy-checked previous entry.
    fingerprints = [brief_digest(text) for text in (brief, previous) if text is not None]
    source = json.dumps(['assistant_tool', session, call_id, action, fingerprints])
    return MemoryWrite(session, str(uuid5(NAMESPACE_URL, 'central-brain:memory:' + source)), brief, previous, withdraw)