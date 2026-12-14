"""Atlassian TWG CLI 1.4.5 / machine-readable v2 search adapter."""
from __future__ import annotations

import os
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

    lock = threading.Lock()
    event = threading.Event()
    outputs = [bytearray(), bytearray()]
    completed = 0
    failure = None

    def pump(index, stream):
        nonlocal completed, failure
        try:
            with stream:
                while chunk := stream.read(8192):
                    with lock:
                        if len(outputs[0]) + len(outputs[1]) + len(chunk) > MAX_OUTPUT:
                            failure = 'twg_output_limit'
                            event.set()
                            return
                        outputs[index].extend(chunk)
        except OSError:
            with lock:
                failure = failure or 'twg_pipe_error'
                event.set()
        finally:
            with lock:
                completed += 1
                if completed == 2:
                    event.set()

    try:
        for index, stream in enumerate((process.stdout, process.stderr)):
            threading.Thread(target=pump, args=(index, stream), daemon=True).start()
        if not event.wait(remaining(deadline)):
            raise SearchFailure('timeout')
        with lock:
            if failure:
                raise SearchFailure(failure)
        try:
            code = process.wait(timeout=remaining(deadline))
        except subprocess.TimeoutExpired:
            raise SearchFailure('timeout') from None
        return CommandResult(code, bytes(outputs[0]), bytes(outputs[1]))
    finally:
        if process.poll() is None:
            process.kill()
            try:
                process.wait(timeout=0.2)
            except subprocess.TimeoutExpired:
                pass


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


def page_id(item, target):
    if not isinstance(item, dict) or item.get('type') != 'page':
        raise SearchFailure('twg_scope_mismatch')
    value = item.get('url')
    if not isinstance(value, str) or not 0 < len(value) < 4096 or not value.isprintable() or '\\' in value:
        raise SearchFailure('twg_invalid_response')
    try:
        url = urlsplit(value)
        if f'{url.scheme}://{url.netloc}' != target.site:
            raise SearchFailure('twg_scope_mismatch')
        result = re.fullmatch(r'/wiki/spaces/[^/]+/pages/([1-9][0-9]{0,31})(?:/[^/]*)?/?', url.path)
        if result:
            page = result[1]
        else:
            query = parse_qs(url.query, keep_blank_values=True, max_num_fields=16).get('pageId')
            if url.path != '/wiki/pages/viewpage.action' or not query or len(query) != 1 or not DIGITS.fullmatch(query[0]):
                raise ValueError
            page = query[0]
    except ValueError:
        raise SearchFailure('twg_invalid_response') from None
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


class TwgSearch:
    def __init__(self, *, run=run_command, find=shutil.which, profile='default'):
        if not isinstance(profile, str) or not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}', profile):
            raise ValueError('Invalid TWG login profile name')
        self.run, self.find, self.profile = run, find, profile

    def __call__(self, reader, query, limit, deadline):
        path = self.find('twg')
        if not path:
            raise SearchFailure('twg_not_installed')
        # Windows may launch .bat/.cmd via a shell even with shell=False.
        if os.name == 'nt' and Path(path).suffix.casefold() != '.exe':
            raise SearchFailure('twg_unsupported_launcher')
        path = os.path.abspath(path) if not Path(path).is_absolute() else path

        def invoke(argv, default, max_seconds):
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

        version = invoke([path, '--version'], 'twg_version_failed', 3).stdout.strip()
        if version.decode('ascii', errors='replace') not in SUPPORTED_VERSIONS:
            raise SearchFailure('twg_unsupported_version')
        common = [path, '--site', reader.target.cloud_id, '--profile', self.profile,
                  '--output', 'json', '--api-version', 'v2']
        identity_response = invoke(common + ['whoami'], 'twg_auth_probe_failed', 5)
        identity = parse_answer(identity_response).get('data')
        account = identity.get('accountId') if isinstance(identity, dict) else None
        if not isinstance(account, str) or not re.fullmatch(r'[a-zA-Z0-9:_-]{1,256}', account):
            raise SearchFailure('twg_invalid_response')

        answer = invoke(common + ['rovo', 'search', '--app', 'confluence', '--type', 'page',
                                   '--space', reader.scope.space_id, '--limit', str(TOP_K), '--', query],
                        'twg_search_failed', 12)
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
        ids = dict.fromkeys(page_id(item, reader.target) for item in items)
        hits = [reader.page(pid) for pid in ids]
        return finish(hits, limit=limit, incomplete=len(items) == TOP_K or info.get('truncated', False))
