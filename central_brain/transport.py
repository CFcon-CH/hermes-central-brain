"""The one bounded JSON-over-HTTPS exchange shared by setup, search and publication."""
from __future__ import annotations

import base64
import json
import re
from dataclasses import dataclass
from urllib.request import HTTPRedirectHandler, Request, build_opener

Credentials = tuple[str, str]
_NEXT_LINK = re.compile(r'<([^>]+)>\s*;\s*rel\s*=\s*"?next"?(?=\s*(?:[,;]|$))')


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class ResponseTooLarge(ValueError):
    """The body exceeded the caller's limit; it was not parsed."""


@dataclass(frozen=True)
class Reply:
    status: int
    content_type: str
    body: bytes
    links: str  # All Link header values, comma-joined.

    @property
    def next_links(self) -> list[str]:
        return _NEXT_LINK.findall(self.links)


def exchange(method: str, url: str, auth: Credentials | None, payload=None, *,
             timeout: float, limit: int) -> Reply:
    """Send one request without redirects and read at most ``limit`` bytes.

    Transport and HTTP errors propagate unchanged so each caller maps them to its own stable codes.
    """
    headers = {'Accept': 'application/json'}
    if auth is not None:
        headers['Authorization'] = 'Basic ' + base64.b64encode(':'.join(auth).encode()).decode('ascii')
    data = None
    if payload is not None:
        headers['Content-Type'] = 'application/json'
        data = json.dumps(payload).encode('utf-8')
    request = Request(url, data=data, headers=headers, method=method)
    with build_opener(NoRedirect()).open(request, timeout=timeout) as response:
        body = response.read(limit + 1)
        reply = Reply(response.status, response.headers.get_content_type(), body,
                      ','.join(response.headers.get_all('Link', [])))
    if len(body) > limit:
        raise ResponseTooLarge('Response exceeded size limit')
    return reply
