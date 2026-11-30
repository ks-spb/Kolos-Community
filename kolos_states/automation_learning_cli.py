"""Resolve one batch of diagnostic cases from an automation's read-only evidence."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile

from .automation_learning import Case, DEFAULT_DB, Library, USAGE_KEYS, ZERO
from .ipc import MAX_BYTES


_FEATURES = ('shell_tool', 'apps', 'plugins', 'hooks', 'memories', 'multi_agent_v2')
_ITEMS = {'agent_message', 'reasoning', 'plan'}


def _case(data):
    def text(value):
        return isinstance(value, str) and bool(value.strip())

    def facts(value):
        return isinstance(value, dict) and bool(value) and all(text(k) and text(v) for k, v in value.items())

    fields = {'capability', 'version', 'facts', 'admissible', 'expected', 'counterexample', 'source'}
    if not isinstance(data, dict) or set(data) != fields:
        raise ValueError('Invalid case fields')
    actions = data['admissible']
    if (not text(data['capability']) or not text(data['source']) or not facts(data['facts'])
            or not facts(data['counterexample']) or type(data['version']) is not int or not 0 < data['version'] < 2**63
            or not isinstance(actions, list) or not all(text(item) for item in actions)
            or len(set(actions)) != len(actions)
            or (data['expected'] is not None and data['expected'] not in actions)
            or all(data['counterexample'].get(key) == value for key, value in data['facts'].items())):
        raise ValueError('Invalid case contract')
    return Case(**{**data, 'admissible': tuple(actions)})


def _teacher_events(stdout, failure=None):
    usage, replies, completions = dict.fromkeys(USAGE_KEYS), [], 0
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            failure = failure or 'invalid_codex_event'
            continue
        if not isinstance(event, dict):
            failure = failure or 'invalid_codex_event'
            continue
        kind = event.get('type')
        if kind in ('item.started', 'item.updated', 'item.completed'):
            item = event.get('item', {})
            if not isinstance(item, dict) or item.get('type') not in _ITEMS:
                failure = failure or 'unexpected_codex_tool'
            elif kind == 'item.completed' and item['type'] == 'agent_message':
                replies.append(item.get('text'))
        elif kind == 'turn.completed':
            completions += 1
            raw = event.get('usage')
            if (isinstance(raw, dict) and all(type(raw.get(k)) is int and raw[k] >= 0 for k in USAGE_KEYS)
                    and raw['cached_input_tokens'] <= raw['input_tokens']):
                usage = {key: raw[key] for key in USAGE_KEYS}
        elif kind in ('turn.failed', 'error'):
            failure = failure or 'codex_failed'

    reply = replies[-1] if replies else None
    if completions != 1:
        usage = dict.fromkeys(USAGE_KEYS)
    if completions != 1 or not isinstance(reply, str) or None in usage.values():
        failure = failure or 'codex_result_unavailable'
    return dict(model_calls=1 if completions == 1 else None, usage=usage,
                reply=reply if failure is None else None, error=failure)


def _codex(prompt, executable, model):
    command = [str(executable), 'exec', '--json', '--ephemeral', '--ignore-user-config',
               '--skip-git-repo-check', '--sandbox', 'read-only', '-c', 'approval_policy="never"',
               '-c', 'web_search="disabled"', '-c', 'mcp_servers={}']
    for name in _FEATURES:
        command.extend(('--disable', name))
    if model:
        command.extend(('--model', model))
    command.append('-')
    try:
        with tempfile.TemporaryDirectory(prefix='kolos-codex-') as scratch:
            result = subprocess.run(command, cwd=scratch, capture_output=True, encoding='utf-8',
                                    errors='replace', input=prompt, timeout=120,
                                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except subprocess.TimeoutExpired as error:
        output = (error.stdout or b'').decode('utf-8', errors='replace')
        return _teacher_events(output, 'codex_timeout')
    except OSError:
        return dict(model_calls=0, usage=ZERO.copy(), reply=None, error='codex_launch_failed')
    return _teacher_events(result.stdout, 'codex_failed' if result.returncode else None)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, default=DEFAULT_DB)
    parser.add_argument('--codex', action='store_true', help='Ask the signed-in Codex CLI when a case needs review')
    parser.add_argument('--model', help='Optional Codex model override')
    args = parser.parse_args()
    sys.stdin.reconfigure(encoding='utf-8-sig')
    sys.stdout.reconfigure(encoding='utf-8')
    try:
        raw = sys.stdin.read(MAX_BYTES + 1)
        if len(raw.encode('utf-8')) > MAX_BYTES:
            raise ValueError('Input exceeds the IPC size limit')
        request = json.loads(raw)
        if (not isinstance(request, dict) or set(request) != {'automation', 'slot', 'cases'}
                or not all(isinstance(request[key], str) and request[key].strip() for key in ('automation', 'slot'))
                or not isinstance(request['cases'], list)):
            raise ValueError('Expected automation, slot and cases')
        cases = [_case(row) for row in request['cases']]
        teacher = None
        if args.codex:
            def teacher(prompt):
                executable = shutil.which('codex.exe' if sys.platform == 'win32' else 'codex')
                if executable is None:
                    return dict(model_calls=0, usage=ZERO.copy(), reply=None, error='codex_not_found')
                return _codex(prompt, executable, args.model)
        lessons = Library(args.db).resolve_many(cases, request['automation'], request['slot'], teacher)
        print(json.dumps({'status': 'checked', 'lessons': lessons, 'may_execute': False}, ensure_ascii=False))
    except (ValueError, OSError, sqlite3.Error) as error:
        print(json.dumps({'status': 'blocked', 'reason': str(error), 'may_execute': False}, ensure_ascii=False))
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
