"""Atlassian TWG CLI 1.4.5 / machine-readable v2 search adapter."""
from __future__ import annotations

import os
from contextlib import suppress
from functools import partial
from pathlib import Path
import re
import shutil
import subprocess
import threading
from dataclasses import dataclass
from time import monotonic
from urllib.parse import parse_qs, urlsplit

from .onboarding import DIGITS
from .search import SearchFailure, finish, remaining, strict_json

SUPPORTED_VERSIONS = frozenset({'1.4.5'})
TOP_K = 25
MAX_OUTPUT = 256 * 1024  # Combined stdout + stderr, enforced while reading.
ESSENTIAL_ENV = frozenset({
    'PATH', 'SYSTEMROOT', 'WINDIR', 'HOME', 'USERPROFILE', 'APPDATA', 'LOCALAPPDATA',
    'HOMEDRIVE', 'HOMEPATH', 'TMPDIR', 'TMP', 'TEMP', 'LANG', 'LC_ALL', 'XDG_CONFIG_HOME',
    'XDG_DATA_HOME', 'XDG_CACHE_HOME', 'XDG_RUNTIME_DIR',
})


@dataclass(frozen=True)
class CommandResult:
    code: int
    stdout: bytes
    stderr: bytes


class _Collector:
    """Drain stdout and stderr concurrently under one combined output limit."""

    def __init__(self):
        self.lock = threading.Lock()
        self.event = threading.Event()
        self.outputs = (bytearray(), bytearray())
        self.completed = 0
        self.failure = None

    def pump(self, index, stream):
        try:
            with stream:
                self._drain(index, stream)
        except OSError:
            with self.lock:
                self.failure = self.failure or 'twg_pipe_error'
                self.event.set()
        finally:
            with self.lock:
                self.completed += 1
                if self.completed == 2:
                    self.event.set()

    def _drain(self, index, stream):
        while chunk := stream.read(8192):
            with self.lock:
                if len(self.outputs[0]) + len(self.outputs[1]) + len(chunk) > MAX_OUTPUT:
                    self.failure = 'twg_output_limit'
                    self.event.set()
                    return
                self.outputs[index].extend(chunk)


def _reap(process):
    if process.poll() is None:
        process.kill()
        with suppress(subprocess.TimeoutExpired):
            process.wait(timeout=0.2)


def run_command(argv, deadline):
    # Never inherit TWG_USER/TWG_TOKEN/TWG_SITE or Central Brain secrets from Hermes.
    env = {key: value for key, value in os.environ.items() if key.upper() in ESSENTIAL_ENV}
    remaining(deadline)
    try:
        process = subprocess.Popen(argv, shell=False, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
                                   cwd=str(Path(argv[0]).parent), bufsize=0)
    except OSError:
        raise SearchFailure('twg_launch_failed') from None
    collector = _Collector()
    try:
        for index, stream in enumerate((process.stdout, process.stderr)):
            threading.Thread(target=collector.pump, args=(index, stream), daemon=True).start()
        if not collector.event.wait(remaining(deadline)):
            raise SearchFailure('timeout')
        with collector.lock:
            if collector.failure:
                raise SearchFailure(collector.failure)
        try:
            code = process.wait(timeout=remaining(deadline))
        except subprocess.TimeoutExpired:
            raise SearchFailure('timeout') from None
        return CommandResult(code, bytes(collector.outputs[0]), bytes(collector.outputs[1]))
    finally:
        _reap(process)


def error_code(answer, default):
    # Match only defined status/code markers; never return raw CLI messages.
    text = (answer.stderr + b'\n' + answer.stdout).decode('utf-8', errors='replace').casefold()
    patterns = (
        ('twg_rate_limited', r'\bhttp\s*429\b|\b(?:rate_limited|too_many_requests)\b|"status(?:code)?"\s*:\s*429\b'),
        ('twg_forbidden', r'\bhttp\s*403\b|\bforbidden\b|"status(?:code)?"\s*:\s*403\b'),
        ('twg_auth_required', r'\bhttp\s*401\b|\b(?:unauthorized|auth_profile_missing|auth_required|not_authenticated)\b|'
                              r'\bnot logged in\b|\brun (?:`)?twg login\b|"status(?:code)?"\s*:\s*401\b'),
        ('timeout', r'\b(?:etimedout|timed out|timeout)\b'),
    )
    return next((code for code, pattern in patterns if re.search(pattern, text)), default)


def parse_answer(answer):
    try:
        data = strict_json(answer.stdout.decode('utf-8'))
        if not isinstance(data, dict) or ('ok' in data and data['ok'] is not True) or data.get('error') is not None:
            raise ValueError
        return data
    except (ValueError, RecursionError):
        raise SearchFailure('twg_invalid_response') from None


_PAGE_PATH = re.compile(r'/wiki/spaces/[^/]+/pages/([1-9][0-9]{0,31})(?:/[^/]*)?/?')


def _viewpage_id(url):
    query = parse_qs(url.query, keep_blank_values=True, max_num_fields=16).get('pageId')
    if url.path != '/wiki/pages/viewpage.action' or not query or len(query) != 1 or not DIGITS.fullmatch(query[0]):
        raise ValueError('Not a page URL')
    return query[0]


def url_page_id(value, site):
    if not isinstance(value, str) or not 0 < len(value) < 4096 or not value.isprintable() or '\\' in value:
        raise SearchFailure('twg_invalid_response')
    try:
        url = urlsplit(value)
        if f'{url.scheme}://{url.netloc}' != site:
            raise SearchFailure('twg_scope_mismatch')
        match = _PAGE_PATH.fullmatch(url.path)
        return match[1] if match else _viewpage_id(url)
    except ValueError:
        raise SearchFailure('twg_invalid_response') from None


def page_id(item, target):
    if not isinstance(item, dict) or item.get('type') != 'page':
        raise SearchFailure('twg_scope_mismatch')
    page = url_page_id(item.get('url'), target.site)
    identity = item.get('id')
    if type(identity) is int:
        identity = str(identity)
    if identity not in (page, f'ari:cloud:confluence:{target.cloud_id}:page/{page}'):
        raise SearchFailure('twg_scope_mismatch')
    for field, expected in [('cloudId', target.cloud_id), ('spaceId', target.space_id)]:
        if field in item and (type(item[field]) not in (str, int) or str(item[field]) != expected):
            raise SearchFailure('twg_scope_mismatch')
    return page


def has_gaps(data):
    gaps = False
    for field in ('warnings', 'failures', 'skipped', 'errors'):
        if field in data:
            if not isinstance(data[field], list):
                raise SearchFailure('twg_invalid_response')
            gaps |= bool(data[field])
    return gaps


def _account(answer):
    identity = parse_answer(answer).get('data')
    account = identity.get('accountId') if isinstance(identity, dict) else None
    if not isinstance(account, str) or not re.fullmatch(r'[a-zA-Z0-9:_-]{1,256}', account):
        raise SearchFailure('twg_invalid_response')
    return account


def search_items(answer):
    """Return complete result items and the reported truncation flag, or fail closed."""
    data = parse_answer(answer)
    wrapped = data.get('data', data)
    if not isinstance(wrapped, dict) or (wrapped is not data and ('items' in data or 'resultInfo' in data)):
        raise SearchFailure('twg_invalid_response')
    items, info = wrapped.get('items'), wrapped.get('resultInfo')
    if (not isinstance(items, list) or len(items) > TOP_K or not isinstance(info, dict)
            or type(info.get('partial')) is not bool or type(info.get('truncated', False)) is not bool):
        raise SearchFailure('twg_invalid_response')
    if answer.stderr.strip() or info['partial'] or any(has_gaps(x) for x in (data, wrapped, info)):
        raise SearchFailure(error_code(answer, 'twg_incomplete'))
    return items, info.get('truncated', False)


class TwgSearch:
    def __init__(self, *, run=run_command, find=shutil.which, profile='default'):
        if not isinstance(profile, str) or not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}', profile):
            raise ValueError('Invalid TWG login profile name')
        self.run, self.find, self.profile = run, find, profile

    def _launcher(self):
        path = self.find('twg')
        if not path:
            raise SearchFailure('twg_not_installed')
        # Windows may launch .bat/.cmd via a shell even with shell=False.
        if os.name == 'nt' and Path(path).suffix.casefold() != '.exe':
            raise SearchFailure('twg_unsupported_launcher')
        return path if Path(path).is_absolute() else os.path.abspath(path)

    def _invoke(self, argv, default, max_seconds, *, deadline):
        remaining(deadline)
        try:
            response = self.run(argv, min(deadline, monotonic() + max_seconds))
        except TimeoutError:
            raise SearchFailure('timeout') from None
        remaining(deadline)
        if len(response.stdout) + len(response.stderr) > MAX_OUTPUT:
            raise SearchFailure('twg_output_limit')
        if response.code != 0:
            if response.code == 3 and default == 'twg_search_failed':
                default = 'twg_incomplete'
            raise SearchFailure(error_code(response, default))
        return response

    def __call__(self, reader, query, limit, deadline):
        path = self._launcher()
        invoke = partial(self._invoke, deadline=deadline)
        version = invoke([path, '--version'], 'twg_version_failed', 3).stdout.strip()
        if version.decode('ascii', errors='replace') not in SUPPORTED_VERSIONS:
            raise SearchFailure('twg_unsupported_version')
        common = [path, '--site', reader.target.cloud_id, '--profile', self.profile,
                  '--output', 'json', '--api-version', 'v2']
        _account(invoke(common + ['whoami'], 'twg_auth_probe_failed', 5))
        answer = invoke(common + ['rovo', 'search', '--app', 'confluence', '--type', 'page',
                                   '--space', reader.scope.space_id, '--limit', str(TOP_K), '--', query],
                        'twg_search_failed', 12)
        items, truncated = search_items(answer)
        ids = dict.fromkeys(page_id(item, reader.target) for item in items)
        hits = [reader.page(pid) for pid in ids]
        return finish(hits, limit=limit, incomplete=len(items) == TOP_K or truncated)
