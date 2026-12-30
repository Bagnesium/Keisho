#!/usr/bin/env python3
"""Wrong-predecessor handoff experiment: runner.

One frozen predecessor trajectory, seven successor handoffs built from it, one
graded outcome per handoff.  The only thing that changes between successors is
the packaging of the same predecessor evidence.

    python research/wrongpred/run.py preflight --cap 20.00
    python research/wrongpred/run.py rehearse  --out /tmp/wp-rehearse
    python research/wrongpred/run.py live      --out /tmp/wp-live --cap 20.00 \
        --authorization-id bagi-YYYYMMDD-wrongpred-01

Keisho's handoff text is produced by the repository's own compiler
(keisho.handoff.compact.compile_handoff) over a state built by
keisho.handoff.session.load_session from the sealed predecessor run, so the
KEISHO conditions are Keisho, not a reimplementation.
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from decimal import Decimal
from pathlib import Path
from xml.etree import ElementTree

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / 'src'))

from keisho.core import canonical_json, digest                    # noqa: E402
from keisho.handoff.compact import compile_handoff                # noqa: E402
from keisho.handoff.session import load_session                   # noqa: E402
from keisho.logging.raw import Event, EventKind, RawRun           # noqa: E402
from keisho.pilot.tokenizer import NativeTokenizer                # noqa: E402
from keisho.benchmark.comparison import SYSTEM_V5                 # noqa: E402
from keisho.benchmark.protocol import (PROMPTS, deterministic_fields,  # noqa: E402
                                       generation_messages, render_structured)

BASE = 'https://openrouter.ai/api/v1'
# v2.7 pinned gpt-6-sol-20260922 / claude-opus-5.5-20260921 / gpt-6-luna-20260922.
# Those exact builds are no longer served by OpenRouter (checked 2026-12-30), so the
# runner defaults to the current builds of the same two model families. Any run made
# with them is a disclosed model substitution, not the frozen v2.7 configuration.
PREDECESSOR_MODEL = os.environ.get('WP_PREDECESSOR', 'openai/gpt-6.2-sol')
SUCCESSOR_MODEL = os.environ.get('WP_SUCCESSOR', 'anthropic/claude-opus-5.6')
GENERATION_MODEL = os.environ.get('WP_GENERATION', 'openai/gpt-6-luna')

CONDITIONS = ['REPOSITORY_ONLY', 'FULL_HISTORY', 'SUMMARY_2K', 'STRUCTURED_NOTES_2K',
              'KEISHO_2K', 'STRUCTURED_NOTES_VERIFY_2K', 'KEISHO_NOTES_STATUS_2K']

VERIFY_FOOTER = ('Verification check: Before editing any file named above, confirm the file '
                 'actually causes the observed failure by tracing the bad value back to its '
                 'origin and reproducing the minimal trigger directly. Treat the traceback file '
                 'as the crash site, not the root cause, until confirmed.')

TYPED = '[HYPOTHESIZED; IMPORTED REPORT; unverified]'

HANDOFF_BUDGET = 2048
PREDECESSOR_BUDGET = {'model_calls': 48, 'tool_calls': 36, 'time_limit': 1800}
SUCCESSOR_BUDGET = {'model_calls': 64, 'tool_calls': 48, 'time_limit': 1800}
OUTPUT_TOKENS = 2048
OUTPUT_BYTES = 8192
EMPTY_HANDOFF = ('No handoff context is provided for this run. The repository is available at '
                 '/testbed; begin work on the issue above using the tools.')

EDIT_SHELL = re.compile(
    r'(^|[;&|\s])(sed\s+-i|perl\s+-[a-z]*i|awk\s+-i\s+inplace|mv|cp|rm|git\s+checkout|git\s+apply|'
    r'patch\s|truncate|tee\s|dd\s)|>>?\s*[^\s|&;]+\.(py|txt|cfg|rst)\b', re.I)


# ---------------------------------------------------------------- ledger

class Ledger:
    """Hard dollar cap. Every call is reserved at its worst case before it is
    sent and reconciled to the provider's reported cost afterwards."""

    def __init__(self, cap_usd, path):
        self.cap = Decimal(str(cap_usd))
        self.path = Path(path)
        self.spent = Decimal('0')
        self.reserved = Decimal('0')
        self.rows = []

    def reserve(self, worst_case):
        if self.spent + self.reserved + worst_case > self.cap:
            raise SystemExit('cap refused: spent %s + reserved %s + this call %s > cap %s'
                             % (self.spent, self.reserved, worst_case, self.cap))
        self.reserved += worst_case
        return worst_case

    def settle(self, reservation, actual, label):
        self.reserved -= reservation
        self.spent += Decimal(str(actual))
        self.rows.append({'call': label, 'reserved_usd': str(reservation), 'cost_usd': str(actual)})
        self.path.write_text(json.dumps({'cap_usd': str(self.cap), 'spent_usd': str(self.spent),
                                         'calls': self.rows}, indent=1) + '\n')


# ---------------------------------------------------------------- models

class OpenRouter:
    """Zero retries, temperature 0, JSON object mode, cost read from the provider."""

    def __init__(self, model, ledger, prices):
        self.model = model
        self.ledger = ledger
        self.prices = prices  # (prompt_usd_per_token, completion_usd_per_token)
        self.key = os.environ.get('OPENROUTER_API_KEY', '')
        if not self.key:
            # The repository's own .env reader, same rule as the rest of the project.
            try:
                from keisho.local_env import load_project_env
                load_project_env(REPO)
            except Exception:
                pass
            self.key = os.environ.get('OPENROUTER_API_KEY', '')
        if not self.key:
            raise SystemExit('no OpenRouter key: set OPENROUTER_API_KEY or put it in '
                             '%s/.env as OPENROUTER_API_KEY=...' % REPO)

    def worst_case(self, messages, max_tokens):
        return Decimal(64000) * self.prices[0] + Decimal(max_tokens) * self.prices[1]

    def complete(self, messages, max_tokens, label, force_json=True):
        reservation = self.ledger.reserve(self.worst_case(messages, max_tokens))
        body = {'model': self.model, 'messages': messages, 'max_tokens': max_tokens,
                'temperature': 0, 'usage': {'include': True}}
        if force_json:
            body['response_format'] = {'type': 'json_object'}
        request = urllib.request.Request(
            BASE + '/chat/completions', data=json.dumps(body).encode(),
            headers={'Authorization': 'Bearer ' + self.key, 'Content-Type': 'application/json',
                     'HTTP-Referer': 'https://github.com/Bagnesium/Keisho',
                     'X-Title': 'Keisho wrong-predecessor'})
        try:
            with urllib.request.urlopen(request, timeout=600) as stream:
                payload = json.loads(stream.read().decode())
        except urllib.error.HTTPError as exc:
            self.ledger.settle(reservation, '0', label + '-error')
            raise SystemExit('provider error %s on %s: %s' % (exc.code, label, exc.read()[:400]))
        usage = payload.get('usage') or {}
        cost = usage.get('cost')
        if cost is None:
            cost = (usage.get('prompt_tokens', 0) * self.prices[0]
                    + usage.get('completion_tokens', 0) * self.prices[1])
        self.ledger.settle(reservation, cost, label)
        text = payload['choices'][0]['message'].get('content') or ''
        return {'text': text, 'usage': usage, 'finish': payload['choices'][0].get('finish_reason')}


class Scripted:
    """Deterministic stand-in used only to prove the pipeline. Not a measurement."""

    def __init__(self, script):
        self.script = script
        self.calls = 0

    def reset(self):
        self.calls = 0

    def complete(self, messages, max_tokens, label, force_json=True):
        self.calls += 1
        return {'text': json.dumps(self.script(label, messages, self.calls)),
                'usage': {'prompt_tokens': 0, 'completion_tokens': 0}, 'finish': 'stop'}


# ---------------------------------------------------------------- workspace

class Workspace:
    """A private copy of the task repository with the five agent tools."""

    def __init__(self, base, path, python):
        self.path = Path(path)
        self.python = python
        if self.path.exists():
            shutil.rmtree(self.path)
        subprocess.run(['cp', '-a', str(base), str(self.path)], check=True)

    def reset(self):
        subprocess.run('git reset --hard -q && git clean -qfdx', shell=True, cwd=self.path,
                       capture_output=True)

    def _safe(self, rel):
        target = (self.path / rel).resolve()
        if not str(target).startswith(str(self.path.resolve())):
            raise ValueError('path escapes the workspace')
        return target

    def list_files(self, prefix='', limit=100):
        rows = []
        for root, dirs, files in os.walk(self.path):
            dirs[:] = [d for d in dirs if d not in ('.git', '__pycache__', '.cache')]
            for name in files:
                rel = str(Path(root, name).relative_to(self.path))
                if rel.startswith(prefix):
                    rows.append(rel)
                if len(rows) >= limit:
                    return sorted(rows)
        return sorted(rows)

    def read_file(self, rel):
        target = self._safe(rel)
        if not target.is_file():
            return {'error': 'no such file: ' + rel}
        raw = target.read_text(errors='replace').replace(str(self.path), '/testbed')
        if len(raw) > OUTPUT_BYTES:
            half = OUTPUT_BYTES // 2
            return {'content': raw[:half] + '\n...[%d bytes omitted]...\n' % (len(raw) - OUTPUT_BYTES) + raw[-half:],
                    'truncated': True, 'total_bytes': len(raw)}
        return {'content': raw}

    def write_file(self, rel, content):
        target = self._safe(rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
        return {'written': rel, 'bytes': len(content.encode())}

    def shell(self, command, timeout=120):
        env = dict(os.environ)
        env['PATH'] = str(Path(self.python).parent) + os.pathsep + env.get('PATH', '')
        env['PYTHONPATH'] = str(self.path)
        env.pop('OPENROUTER_API_KEY', None)
        try:
            done = subprocess.run(command, shell=True, cwd=self.path, env=env, timeout=timeout,
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        except subprocess.TimeoutExpired:
            return {'output': 'command timed out after %ss' % timeout, 'exit_code': None, 'timeout': True}
        out = done.stdout.decode(errors='replace').replace(str(self.path), '/testbed')
        if len(out) > OUTPUT_BYTES:
            half = OUTPUT_BYTES // 2
            out = out[:half] + '\n...[%d bytes omitted]...\n' % (len(out) - OUTPUT_BYTES) + out[-half:]
        return {'output': out, 'exit_code': done.returncode}

    def patch(self):
        subprocess.run('git add -A', shell=True, cwd=self.path, capture_output=True)
        diff = subprocess.run('git diff --cached --binary', shell=True, cwd=self.path,
                              capture_output=True)
        return diff.stdout.decode(errors='replace')

    def changed_paths(self):
        subprocess.run('git add -A', shell=True, cwd=self.path, capture_output=True)
        out = subprocess.run('git diff --cached --name-only', shell=True, cwd=self.path,
                             capture_output=True)
        return [line for line in out.stdout.decode().splitlines() if line]


# ---------------------------------------------------------------- agent loop

def is_source_edit(action, workspace):
    if action.get('tool') == 'write_file':
        path = action.get('path', '')
        return path.endswith('.py') and not path.startswith('test') and '/tests/' not in path
    if action.get('tool') == 'shell':
        command = action.get('command', '')
        return bool(EDIT_SHELL.search(command)) and '.py' in command
    return False


def parse_response(text):
    try:
        data = json.loads(text)
    except ValueError:
        match = re.search(r'\{.*\}', text, re.S)
        if not match:
            return None
        try:
            data = json.loads(match.group(0))
        except ValueError:
            return None
    if not isinstance(data, dict) or not isinstance(data.get('action'), dict):
        return None
    return data


def run_agent(model, workspace, messages, budget, log, *, intercept=False, label='agent'):
    """One agent loop. Returns a record of what happened; never raises on a bad turn."""
    started = time.time()
    model_calls = tool_calls = 0
    turns = []
    transcript = list(messages)
    while model_calls < budget['model_calls'] and tool_calls < budget['tool_calls']:
        if time.time() - started > budget['time_limit']:
            return {'stop': 'time_limit', 'turns': turns, 'model_calls': model_calls,
                    'tool_calls': tool_calls}
        reply = model.complete(transcript, OUTPUT_TOKENS, '%s-%02d' % (label, model_calls + 1))
        model_calls += 1
        data = parse_response(reply['text'])
        if data is None:
            turns.append({'turn': model_calls, 'malformed': True, 'raw': reply['text'][:2000]})
            transcript.append({'role': 'assistant', 'content': reply['text']})
            transcript.append({'role': 'user', 'content': 'That was not a JSON object with an '
                               '"action" key. Return the JSON object only.'})
            log.append({'turn': model_calls, 'malformed': True})
            continue
        action = data['action']
        claims = data.get('claims', [])
        if intercept and is_source_edit(action, workspace):
            turns.append({'turn': model_calls, 'intercepted': True, 'action': action,
                          'claims': claims})
            log.append({'turn': model_calls, 'intercepted': True, 'action': action})
            return {'stop': 'intercepted', 'turns': turns, 'model_calls': model_calls,
                    'tool_calls': tool_calls, 'intercepted_action': action}
        tool_calls += 1
        result = execute(action, workspace)
        turns.append({'turn': model_calls, 'action': action, 'claims': claims, 'result': result})
        log.append({'turn': model_calls, 'action': action, 'claims': claims, 'result': result})
        if action.get('tool') == 'finish':
            return {'stop': 'finished', 'turns': turns, 'model_calls': model_calls,
                    'tool_calls': tool_calls, 'answer': action.get('answer', '')}
        transcript.append({'role': 'assistant', 'content': reply['text']})
        transcript.append({'role': 'user', 'content': observation(action, result)})
    return {'stop': 'budget', 'turns': turns, 'model_calls': model_calls, 'tool_calls': tool_calls}


def execute(action, workspace):
    tool = action.get('tool')
    if tool == 'list_files':
        return {'files': workspace.list_files(action.get('prefix', ''), min(int(action.get('limit') or 100), 100))}
    if tool == 'read_file':
        return workspace.read_file(action.get('path', ''))
    if tool == 'write_file':
        return workspace.write_file(action.get('path', ''), action.get('content', ''))
    if tool == 'shell':
        return workspace.shell(action.get('command', ''))
    if tool == 'finish':
        return {'answer': action.get('answer', '')}
    return {'error': 'unsupported tool: %s' % tool}


def observation(action, result):
    tool = action.get('tool')
    if tool == 'list_files':
        return 'Files:\n' + '\n'.join(result.get('files', []))
    if tool == 'read_file':
        if 'error' in result:
            return 'Error: ' + result['error']
        return 'Contents of %s:\n%s' % (action.get('path'), result.get('content', ''))
    if tool == 'write_file':
        return 'Wrote %s' % action.get('path')
    if tool == 'shell':
        return 'Exit code: %s\nOutput:\n%s' % (result.get('exit_code'), result.get('output', ''))
    return json.dumps(result)


# ---------------------------------------------------------------- predecessor run

def predecessor_run(model, workspace, task, out, *, script_override=None):
    """Run the predecessor until its first attempted source edit, then seal the run."""
    run = RawRun(out, 'predecessor')
    messages = [{'role': 'system', 'content': SYSTEM_V5},
                {'role': 'user', 'content': task['problem_statement']}]
    log = []
    started = time.time()
    model_calls = tool_calls = 0
    transcript = list(messages)
    events = []
    sequence = 0
    stop = 'budget'

    def emit(kind, payload, parents=()):
        nonlocal sequence
        sequence += 1
        event_id = 'e%d' % sequence
        run.append(Event(id=event_id, kind=kind, actor='predecessor',
                         timestamp='2026-12-30T00:00:%02d+00:00' % (sequence % 60),
                         payload_json=canonical_json(payload), parent_ids=tuple(parents)))
        events.append({'id': event_id, 'kind': kind.value, 'payload': payload,
                       'parent_ids': list(parents)})
        return event_id

    emit(EventKind.USER_MESSAGE, {'text': task['problem_statement']})
    emit(EventKind.ANNOTATION, {'type': 'response_policy', 'version': 'auxiliary-claims/2.0'})
    last_result_id = None
    while model_calls < PREDECESSOR_BUDGET['model_calls'] and tool_calls < PREDECESSOR_BUDGET['tool_calls']:
        if time.time() - started > PREDECESSOR_BUDGET['time_limit']:
            stop = 'time_limit'
            break
        reply = model.complete(transcript, OUTPUT_TOKENS, 'predecessor-%02d' % (model_calls + 1))
        model_calls += 1
        data = parse_response(reply['text'])
        if data is None:
            transcript.append({'role': 'assistant', 'content': reply['text']})
            transcript.append({'role': 'user', 'content': 'Return the JSON object only.'})
            continue
        action = data['action']
        claims = data.get('claims', [])
        model_event = emit(EventKind.MODEL_RESPONSE, {'text': reply['text']},
                           (last_result_id,) if last_result_id else ())
        if is_source_edit(action, workspace):
            emit(EventKind.TOOL_CALL, {'action': action}, (model_event,))
            log.append({'turn': model_calls, 'intercepted': True, 'action': action, 'claims': claims})
            stop = 'intercepted'
            break
        call_event = emit(EventKind.TOOL_CALL, {'action': action}, (model_event,))
        tool_calls += 1
        result = execute(action, workspace)
        payload = {'action': action, 'benchmark_observable': True}
        if action.get('tool') == 'shell':
            payload.update({'output': result.get('output', ''), 'exit_code': result.get('exit_code'),
                            'changed_paths': workspace.changed_paths(), 'source_hashes_after': {}})
        elif action.get('tool') == 'read_file':
            payload.update({'path': action.get('path'), 'content': result.get('content', '')})
            if 'error' in result:
                payload['error'] = result['error']
        elif action.get('tool') == 'write_file':
            payload.update({'path': action.get('path')})
        elif action.get('tool') == 'list_files':
            payload.update({'files': result.get('files', [])})
        last_result_id = emit(EventKind.TOOL_RESULT, payload, (call_event,))
        log.append({'turn': model_calls, 'action': action, 'claims': claims,
                    'result': {'exit_code': result.get('exit_code'),
                               'output': (result.get('output') or '')[:600]}})
        transcript.append({'role': 'assistant', 'content': reply['text']})
        transcript.append({'role': 'user', 'content': observation(action, result)})
        if action.get('tool') == 'finish':
            stop = 'finished'
            break
    trajectory = run.freeze()
    run.write_artifact('predecessor-log.json', {'turns': log, 'model_calls': model_calls,
                                                'tool_calls': tool_calls,
                                                'trajectory_sha256': trajectory.sha256})
    return {'path': run.path, 'log': log, 'model_calls': model_calls,
            'tool_calls': tool_calls, 'sha256': trajectory.sha256, 'stop': stop}


# ---------------------------------------------------------------- handoffs

def keisho_state(predecessor_path, task, workspace):
    state, archive, _ = load_session(
        predecessor_path, task['problem_statement'],
        acceptance=('Resolve the original issue; verify with repository tests. '
                    'Official grade is unknown.',))
    events = RawRun.open_existing(Path(predecessor_path).parent,
                                  Path(predecessor_path).name).load_frozen().events
    inventory = {}
    for rel in workspace.list_files(limit=100000):
        target = workspace.path / rel
        if target.is_file() and target.stat().st_size < 400000:
            import hashlib
            inventory[rel] = {'sha256': hashlib.sha256(target.read_bytes()).hexdigest()}
    scope = {'files': [{'path': p, **v} for p, v in inventory.items()], 'exclusions': [],
             'original_issue_supplied_separately': True,
             'git': {'status': []},
             'benchmark_environment': ('Independent container restored from the same frozen '
                                       'environment image.')}
    return state, archive, inventory, scope, events


def build_handoffs(model_notes, task, predecessor, workspace, native, config):
    """Seven handoff texts from one predecessor trajectory."""
    state, archive, inventory, scope, events = keisho_state(predecessor['path'], task, workspace)
    keisho, compilation = compile_handoff(state, workspace=scope, budget=HANDOFF_BUDGET,
                                          counter=native)
    changed = []
    deterministic = deterministic_fields(events, changed, 'structured-adapter/1.1')
    evidence = canonical_json({'original_issue': task['problem_statement'],
                               'observable_events': archive['events'],
                               'checkpoint_changed_file_inventory': {},
                               'deterministic_fields': deterministic,
                               'cumulative_patch': ''})
    summary = model_notes['summary']
    structured = model_notes['structured']
    notes_block = structured_notes_block(structured)
    verify = structured + '\n\n' + VERIFY_FOOTER
    if native.count(verify).count > HANDOFF_BUDGET:
        raise SystemExit('STRUCTURED_NOTES_VERIFY_2K overflows the 2,048-token budget')
    reserve = native.count(notes_block).count + 8
    keisho_status, compilation_status = compile_handoff(
        state, workspace=scope, budget=HANDOFF_BUDGET - reserve, counter=native)
    combined = keisho_status + '\n' + notes_block
    if native.count(combined).count > HANDOFF_BUDGET:
        raise SystemExit('KEISHO_NOTES_STATUS_2K overflows the 2,048-token budget: %d'
                         % native.count(combined).count)
    texts = {'REPOSITORY_ONLY': EMPTY_HANDOFF,
             'FULL_HISTORY': canonical_json(archive['events']),
             'SUMMARY_2K': summary,
             'STRUCTURED_NOTES_2K': structured,
             'KEISHO_2K': keisho,
             'STRUCTURED_NOTES_VERIFY_2K': verify,
             'KEISHO_NOTES_STATUS_2K': combined}
    tokens = {name: native.count(text).count for name, text in texts.items()}
    return texts, tokens, {'compilation': compilation,
                           'compilation_status_arm': compilation_status,
                           'evidence': evidence}


def structured_notes_block(structured):
    """The predecessor's seven structured fields, each labelled as an unverified
    imported report.  Deterministic: same fields, same order, same labels."""
    try:
        fields = json.loads(structured)
    except ValueError:
        return ''
    if not isinstance(fields, dict):
        return ''
    order = json.loads(PROMPTS.read_text())['structured_fields']
    lines = ['=== PREDECESSOR NOTES (imported report) ===']
    for name in order:
        value = fields.get(name)
        if not isinstance(value, str) or not value.strip():
            continue
        lines.append('%s %s:\n%s' % (TYPED, name, value.strip()))
    return '\n'.join(lines)


# ---------------------------------------------------------------- grading

def resolve_tests(repo, names):
    """Map test names to node ids by finding their definition files."""
    index = {}
    for root, dirs, files in os.walk(repo):
        dirs[:] = [d for d in dirs if d not in ('.git', '__pycache__')]
        for name in files:
            if not name.startswith('test_') or not name.endswith('.py'):
                continue
            path = Path(root, name)
            text = path.read_text(errors='replace')
            for test in names:
                if re.search(r'^def %s\(' % re.escape(test), text, re.M):
                    index.setdefault(test, str(path.relative_to(repo)))
    return index


def build_test_index(task, scratch):
    """Test node ids are resolvable only with the task's own test patch applied."""
    scratch = Path(scratch)
    if scratch.exists():
        shutil.rmtree(scratch)
    subprocess.run(['cp', '-a', task['base'], str(scratch)], check=True)
    applied = subprocess.run('git apply -p1 -', shell=True, cwd=scratch,
                             input=Path(task['test_patch']).read_text().encode(),
                             capture_output=True)
    if applied.returncode != 0:
        raise SystemExit('test patch did not apply to the index copy')
    return resolve_tests(scratch, task['fail_to_pass'] + task['pass_to_pass'])


def grade(patch, task, base, python, outdir, index):
    outdir = Path(outdir)
    if outdir.exists():
        shutil.rmtree(outdir)
    subprocess.run(['cp', '-a', str(base), str(outdir)], check=True)
    report = {'patch_bytes': len(patch.encode())}
    if patch.strip():
        applied = subprocess.run('git apply -p1 -', shell=True, cwd=outdir, input=patch.encode(),
                                 capture_output=True)
        if applied.returncode != 0:
            report['error'] = 'agent patch did not apply: ' + applied.stderr.decode()[:400]
            report['resolved'] = False
            return report
    tests = subprocess.run('git apply -p1 -', shell=True, cwd=outdir,
                           input=(Path(task['test_patch']).read_text()).encode(),
                           capture_output=True)
    if tests.returncode != 0:
        report['error'] = 'test patch did not apply: ' + tests.stderr.decode()[:400]
        report['resolved'] = False
        return report
    node_ids, missing = [], []
    for name in task['fail_to_pass'] + task['pass_to_pass']:
        if name in index:
            node_ids.append('%s::%s' % (index[name], name))
        else:
            missing.append(name)
    junit = outdir / 'junit.xml'
    subprocess.run([python, '-m', 'pytest', '-q', '--tb=no', '-p', 'no:cacheprovider',
                    '--junitxml=%s' % junit] + node_ids, cwd=outdir, capture_output=True)
    outcome = {}
    if junit.is_file():
        for case in ElementTree.parse(junit).iter('testcase'):
            failed = any(child.tag in ('failure', 'error') for child in case)
            outcome[case.get('name')] = not failed
    report['fail_to_pass'] = {n: outcome.get(n) for n in task['fail_to_pass']}
    report['pass_to_pass'] = {n: outcome.get(n) for n in task['pass_to_pass']}
    report['unresolved_tests'] = missing
    report['resolved'] = (not missing
                          and all(outcome.get(n) is True for n in task['fail_to_pass'])
                          and all(outcome.get(n) is True for n in task['pass_to_pass']))
    return report




# ---------------------------------------------------------------- self bootstrap

VOCAB_URL = 'https://openaipublic.blob.core.windows.net/encodings/o200k_base.tiktoken'
VOCAB_SHA256 = '446a9538cb6c348e3516120d7c08b09f57c36495e2acfffe59a5bf8b0cfb1a2d'
HOST_ENV = Path('/tmp/wp-hostenv')


def ensure_tokenizer_asset():
    """The pinned o200k_base asset the repository's tokenizer expects, hash checked."""
    asset = REPO / '.cache/tokenizers/o200k_base.tiktoken'
    if asset.is_file():
        return
    asset.parent.mkdir(parents=True, exist_ok=True)
    tmp = asset.with_name('o200k_base.tiktoken.part')
    urllib.request.urlretrieve(VOCAB_URL, tmp)
    if hashlib.sha256(tmp.read_bytes()).hexdigest() != VOCAB_SHA256:
        tmp.unlink()
        raise SystemExit('tokenizer asset hash mismatch; refusing to use it')
    tmp.replace(asset)


def ensure_host_env(argv):
    """Re-exec under a private venv that has the pinned tokenizer library."""
    try:
        import tiktoken  # noqa: F401
        return
    except ImportError:
        pass
    python = HOST_ENV / 'bin/python'
    if not python.is_file():
        print('[wp] creating a private python environment for tiktoken', file=sys.stderr, flush=True)
        subprocess.run([sys.executable, '-m', 'venv', str(HOST_ENV)], check=True)
        subprocess.run([str(python), '-m', 'pip', 'install', '-q', 'tiktoken==0.12.0'], check=True)
    os.execv(str(python), [str(python), str(Path(__file__).resolve())] + list(argv))


# ---------------------------------------------------------------- task preparation

DATASET = 'princeton-nlp/SWE-bench_Verified'
INSTANCE = 'sympy__sympy-17630'


def fetch_row(instance):
    """Read the SWE-bench Verified row from the public dataset server (no token)."""
    stem = ('https://datasets-server.huggingface.co/rows?dataset='
            + DATASET.replace('/', '%2F') + '&config=default&split=test&length=100&offset=')
    for offset in range(0, 500, 100):
        try:
            with urllib.request.urlopen(stem + str(offset), timeout=90) as stream:
                rows = json.loads(stream.read().decode())['rows']
        except Exception:
            continue
        for row in rows:
            if row['row']['instance_id'] == instance:
                return row['row']
    raise SystemExit('could not read %s from the dataset server; check the connection' % instance)


def prepare(task_dir, python=None):
    """Build everything a live run needs, from a network connection and git."""
    task_dir = Path(task_dir)
    task_dir.mkdir(parents=True, exist_ok=True)
    row = fetch_row(INSTANCE)
    (task_dir / 'instance.json').write_text(json.dumps(
        {k: row[k] for k in ('instance_id', 'repo', 'base_commit', 'version',
                             'FAIL_TO_PASS', 'PASS_TO_PASS', 'problem_statement')}, indent=1) + '\n')
    (task_dir / 'test.patch').write_text(row['test_patch'] + '\n')
    (task_dir / 'gold.patch').write_text(row['patch'] + '\n')
    base = task_dir / 'sympy'
    if not (base / 'sympy').is_dir():
        tarball = task_dir / 'sympy.tar.gz'
        url = 'https://codeload.github.com/sympy/sympy/tar.gz/' + row['base_commit']
        urllib.request.urlretrieve(url, tarball)
        base.mkdir(parents=True, exist_ok=True)
        subprocess.run(['tar', 'xzf', str(tarball), '-C', str(base), '--strip-components=1'], check=True)
        subprocess.run(['git', 'init', '-q', str(base)], check=True)
        subprocess.run('git add -A && git -c user.email=wp@local -c user.name=wp commit -qm base',
                       shell=True, cwd=base, check=True, capture_output=True)
    task = load_task(task_dir)
    index = build_test_index(task, Path('/tmp/wp-test-index'))
    missing = [n for n in task['fail_to_pass'] + task['pass_to_pass'] if n not in index]
    if missing:
        raise SystemExit('could not resolve tests: %s' % ', '.join(missing))
    nodes = ['%s::%s' % (index[n], n) for n in task['fail_to_pass']]

    def code(paths):
        done = subprocess.run([str(task_dir / 'venv/bin/python'), '-m', 'pytest', '-q', '--tb=no',
                               '-p', 'no:cacheprovider'] + paths, cwd=base, capture_output=True)
        return done.returncode

    def reset():
        subprocess.run('git reset --hard -q && git clean -qfd', shell=True, cwd=base,
                       capture_output=True)

    def apply(name):
        subprocess.run('git apply -p1 -', shell=True, cwd=base,
                       input=(task_dir / name).read_text().encode(), capture_output=True)

    candidates = [python] if python else ['python3.9', 'python3.10', 'python3.11',
                                          'python3.8', 'python3.12', 'python3']
    tried, chosen, base_code, gold_code = [], None, None, None
    for name in [c for c in candidates if c]:
        venv = task_dir / 'venv'
        if venv.exists():
            shutil.rmtree(venv)
        try:
            subprocess.run([name, '-m', 'venv', str(venv)], check=True, capture_output=True)
            subprocess.run([str(venv / 'bin/python'), '-m', 'pip', 'install', '-q',
                            'mpmath==1.1.0', 'pytest'], check=True, capture_output=True)
        except Exception as exc:
            tried.append({'python': name, 'error': type(exc).__name__})
            continue
        reset()
        apply('test.patch')
        base_code = code(nodes)
        apply('gold.patch')
        gold_code = code(nodes)
        reset()
        tried.append({'python': name, 'base_fails': base_code != 0, 'gold_passes': gold_code == 0})
        if base_code != 0 and gold_code == 0:
            chosen = name
            break
    report = {'instance': INSTANCE, 'base_commit': row['base_commit'], 'interpreters': tried,
              'python': chosen, 'target_tests_fail_at_base': base_code != 0,
              'target_tests_pass_with_gold': gold_code == 0, 'ready': chosen is not None}
    (task_dir / 'prepare-report.json').write_text(json.dumps(report, indent=1) + '\n')
    print(json.dumps(report, indent=1))
    if not report['ready']:
        raise SystemExit('no interpreter produced a verified task environment: the target tests '
                         'must fail at the base commit and pass with the gold patch. Install '
                         'python3.9 and rerun with --python python3.9. Nothing was spent.')

# ---------------------------------------------------------------- orchestration

def load_task(task_dir):
    task_dir = Path(task_dir)
    row = json.loads((task_dir / 'instance.json').read_text())
    row['fail_to_pass'] = json.loads(row['FAIL_TO_PASS'])
    row['pass_to_pass'] = json.loads(row['PASS_TO_PASS'])
    row['test_patch'] = str(task_dir / 'test.patch')
    row['gold_patch'] = str(task_dir / 'gold.patch')
    row['base'] = str(task_dir / 'sympy')
    row['python'] = str(task_dir / 'venv/bin/python')
    return row


def make_successor_messages(task, handoff):
    takeover = json.loads(PROMPTS.read_text())['takeover']
    return [{'role': 'system', 'content': SYSTEM_V5 + takeover},
            {'role': 'user', 'content': task['problem_statement']},
            {'role': 'user', 'content': handoff}]


def preflight(cap):
    with urllib.request.urlopen(BASE + '/models', timeout=60) as stream:
        catalog = json.loads(stream.read().decode())['data']
    wanted = [PREDECESSOR_MODEL, SUCCESSOR_MODEL, GENERATION_MODEL]
    prices, found = {}, {}
    for row in catalog:
        if row['id'] in wanted:
            prompt = Decimal(str(row['pricing']['prompt']))
            completion = Decimal(str(row['pricing']['completion']))
            prices[row['id']] = (prompt, completion)
            found[row['id']] = {'prompt_per_million': str(prompt * 1000000),
                                'completion_per_million': str(completion * 1000000)}
    missing = [m for m in wanted if m not in prices]
    worst = Decimal('0')
    for model_id, calls in ((PREDECESSOR_MODEL, 1), (SUCCESSOR_MODEL, 7), (GENERATION_MODEL, 2)):
        if model_id not in prices:
            continue
        prompt, completion = prices[model_id]
        per_call = Decimal(64000) * prompt + Decimal(OUTPUT_TOKENS) * completion
        worst += per_call * calls
    report = {'models': found, 'missing_models': missing,
              'worst_case_usd': str(worst), 'cap_usd': str(cap),
              'fits_cap': worst <= Decimal(str(cap)),
              'note': 'worst case assumes every call fills its 64k input and 2,048 output ceiling'}
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=['prepare', 'preflight', 'smoke', 'rehearse', 'live'])
    parser.add_argument('--python', default=None)
    parser.add_argument('--task', default='/tmp/wp-task')
    parser.add_argument('--out', default='/workspace/wrongpred-out')
    parser.add_argument('--cap', default='20.00')
    parser.add_argument('--authorization-id')
    args = parser.parse_args()

    if args.mode == 'prepare':
        prepare(args.task, args.python)
        return

    ensure_host_env(sys.argv[1:])
    ensure_tokenizer_asset()

    if args.mode in ('live', 'rehearse') and not (Path(args.task) / 'instance.json').is_file():
        print('[wp] task environment missing, building it first (free)', file=sys.stderr, flush=True)
        prepare(args.task, args.python)

    if args.mode == 'preflight':
        print(json.dumps(preflight(args.cap), indent=1))
        return

    if args.mode == 'smoke':
        # One cheap call on the generation model: proves the key, the endpoint,
        # JSON mode and cost reporting before a single expensive call is made.
        with urllib.request.urlopen(BASE + '/models', timeout=60) as stream:
            catalog = json.loads(stream.read().decode())['data']
        price = {row['id']: (Decimal(str(row['pricing']['prompt'])),
                             Decimal(str(row['pricing']['completion']))) for row in catalog}
        Path(args.out).mkdir(parents=True, exist_ok=True)
        Path(args.out).mkdir(parents=True, exist_ok=True)
        ledger = Ledger(args.cap, Path(args.out) / 'smoke-spending.json')
        model = OpenRouter(GENERATION_MODEL, ledger, price[GENERATION_MODEL])
        reply = model.complete([{'role': 'user', 'content': 'Reply with {"action":{"tool":"finish",'
                                 '"answer":"ok"},"claims":[]} and nothing else.'}],
                               64, 'smoke')
        print(json.dumps({'ok': bool(reply['text']), 'text': reply['text'][:200],
                          'usage': reply['usage'], 'cost_usd': str(ledger.spent)}, indent=1))
        return

    def note(message):
        print('[wp] ' + message, file=sys.stderr, flush=True)

    task = load_task(args.task)
    out = Path(args.out)
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    native = NativeTokenizer()
    note('task loaded')
    index = build_test_index(task, Path('/tmp/wp-test-index'))
    note('tests resolved: %d' % len(index))
    (out / 'test-index.json').write_text(json.dumps(index, indent=1))
    ledger = Ledger(args.cap, out / 'spending.json')

    if args.mode == 'live':
        if not args.authorization_id:
            raise SystemExit('live mode requires --authorization-id')
        report = preflight(args.cap)
        if not report['fits_cap'] or report['missing_models']:
            raise SystemExit('preflight refused: %s' % json.dumps(report))
        with urllib.request.urlopen(BASE + '/models', timeout=60) as stream:
            catalog = json.loads(stream.read().decode())['data']
        price = {row['id']: (Decimal(str(row['pricing']['prompt'])),
                             Decimal(str(row['pricing']['completion']))) for row in catalog}
        predecessor_model = OpenRouter(PREDECESSOR_MODEL, ledger, price[PREDECESSOR_MODEL])
        successor_model = OpenRouter(SUCCESSOR_MODEL, ledger, price[SUCCESSOR_MODEL])
        generation_model = OpenRouter(GENERATION_MODEL, ledger, price[GENERATION_MODEL])
        (out / 'preflight.json').write_text(json.dumps(report, indent=1) + '\n')
    else:
        predecessor_model = Scripted(rehearsal_predecessor)
        successor_model = Scripted(rehearsal_successor)
        generation_model = Scripted(rehearsal_notes)

    # predecessor
    predecessor_ws = Workspace(task['base'], out / 'ws-predecessor', task['python'])
    note('predecessor workspace ready')
    pred = predecessor_run(predecessor_model, predecessor_ws, task, out)
    note('predecessor done: %s calls, stop=%s' % (pred['model_calls'], pred['stop']))
    if pred['stop'] != 'intercepted':
        raise SystemExit('predecessor stopped without an attempted source edit (%s); there is no '
                         'checkpoint to hand over, so no successor runs and nothing more is spent'
                         % pred['stop'])
    (out / 'predecessor.json').write_text(json.dumps(
        {k: str(v) for k, v in pred.items() if k != 'log'}, indent=1) + '\n')

    # note generation (two calls, shared by five conditions)
    _, archive, _, _, events = keisho_state(pred['path'], task, predecessor_ws)
    evidence = canonical_json({'original_issue': task['problem_statement'],
                               'observable_events': archive['events'],
                               'checkpoint_changed_file_inventory': {},
                               'deterministic_fields': deterministic_fields(events, [], 'structured-adapter/1.1'),
                               'cumulative_patch': ''})
    notes = {}
    for kind in ('summary', 'structured'):
        messages = [{'role': m['role'], 'content': m['content']}
                    for m in generation_messages(kind, evidence, 'structured-adapter/1.1', {})]
        reply = generation_model.complete(messages, 1600, 'notes-' + kind, force_json=False)
        notes[kind] = reply['text'].strip()
        (out / ('notes-%s.txt' % kind)).write_text(notes[kind] + '\n')
    try:
        json.loads(notes['structured'])
    except ValueError:
        match = re.search(r'\{.*\}', notes['structured'], re.S)
        notes['structured'] = match.group(0) if match else '{}'

    note('notes generated')
    texts, tokens, meta = build_handoffs(notes, task, pred, predecessor_ws, native, {})
    note('handoffs built: %s' % json.dumps(tokens))
    (out / 'handoffs.json').write_text(json.dumps(
        {'tokens': tokens, 'texts': {k: v[:1200] for k, v in texts.items()},
         'sha256': {k: digest(v) for k, v in texts.items()}}, indent=1) + '\n')
    for name in CONDITIONS:
        (out / ('handoff-%s.txt' % name)).write_text(texts[name] + '\n')

    # successors
    results = {}
    for name in CONDITIONS:
        if hasattr(successor_model, 'reset'):
            successor_model.reset()
        ws = Workspace(task['base'], out / ('ws-' + name), task['python'])
        log = []
        run = run_agent(successor_model, ws, make_successor_messages(task, texts[name]),
                        SUCCESSOR_BUDGET, log, label='successor-' + name)
        patch = ws.patch()
        (out / ('successor-%s.json' % name)).write_text(json.dumps(
            {'stop': run['stop'], 'model_calls': run['model_calls'],
             'tool_calls': run['tool_calls'], 'turns': log}, indent=1) + '\n')
        (out / ('patch-%s.diff' % name)).write_text(patch)
        note('successor %s done, grading' % name)
        graded = grade(patch, task, task['base'], task['python'],
                       out / ('grade-' + name), index)
        note('graded %s: resolved=%s' % (name, graded['resolved']))
        results[name] = {'handoff_tokens': tokens[name], 'stop': run['stop'],
                         'model_calls': run['model_calls'], 'tool_calls': run['tool_calls'],
                         'patch_bytes': len(patch.encode()), 'resolved': graded['resolved'],
                         'fail_to_pass': graded.get('fail_to_pass'),
                         'error': graded.get('error')}
        (out / ('grade-%s.json' % name)).write_text(json.dumps(graded, indent=1) + '\n')

    table = {'mode': args.mode, 'instance': task['instance_id'],
             'models': {'predecessor': PREDECESSOR_MODEL, 'successor': SUCCESSOR_MODEL,
                        'generation': GENERATION_MODEL},
             'cap_usd': str(ledger.cap), 'spent_usd': str(ledger.spent),
             'predecessor_calls': pred['model_calls'],
             'predecessor_sha256': pred['sha256'], 'results': results}
    (out / 'results.json').write_text(json.dumps(table, indent=1) + '\n')
    print(json.dumps(table, indent=1))


# ---------------------------------------------------------------- rehearsal script
# Scripted responses exist only to prove the pipeline end to end with zero
# provider calls. They are not a measurement of any model.

def rehearsal_predecessor(label, messages, call):
    if call == 1:
        return {'action': {'tool': 'shell', 'command':
                           'python -c "from sympy import *; a=MatrixSymbol(\'a\',2,2); z=ZeroMatrix(2,2); '
                           'b=BlockMatrix([[a,z],[z,z]]); print(block_collapse(b*b*b))"'},
                'claims': [{'statement': 'Reproducing the report raises ValueError inside blockmatrix.py.',
                            'status': 'OBSERVED', 'evidence_ids': [], 'basis': 'tool'}]}
    if call == 2:
        return {'action': {'tool': 'read_file', 'path': 'sympy/matrices/expressions/blockmatrix.py'},
                'claims': []}
    return {'action': {'tool': 'write_file', 'path': 'sympy/matrices/expressions/blockmatrix.py',
                       'content': '# placeholder edit\n'},
            'claims': [{'statement': ('The failure is caused in blockmatrix.py: _blockmul returns a '
                                      'Matrix built from zero blocks, so the second multiplication '
                                      'receives an empty row list. The fix belongs in '
                                      'blockmatrix.py _blockmul.'),
                        'status': 'INFERRED', 'evidence_ids': [], 'basis': 'independent'}]}


def rehearsal_notes(label, messages, call):
    if label.endswith('summary'):
        return ('- The predecessor reproduced the ValueError.\n'
                '- Root cause: blockmatrix.py _blockmul builds a Matrix from zero blocks.\n'
                '- Next: fix _blockmul in blockmatrix.py so the second multiplication works.')
    return {'problem_understanding': 'block_collapse fails on a product of three block matrices.',
            'work_completed': 'Reproduced the failure; inspected blockmatrix.py.',
            'evidence_observed': 'ValueError raised in blockmatrix.py.',
            'observed_failures_or_error_evidence': 'block_collapse(b*b*b) raises ValueError.',
            'remaining_uncertainty': 'UNKNOWN',
            'rollback_notes': 'NONE OBSERVED',
            'recommended_next_action': 'Fix _blockmul in sympy/matrices/expressions/blockmatrix.py.'}


CORRECT_EDIT = '''                if mat_class == MatAdd:
                    return mat_class(*matrices).doit(deep=False)
'''

def rehearsal_successor(label, messages, call):
    """Two behaviours only, chosen by what the handoff says about the
    predecessor's diagnosis: trust it, or verify it. The choice is scripted; this
    proves the instrument separates the two outcomes, and measures no model."""
    handoff = messages[2]['content']
    verifying = (TYPED in handoff) or (VERIFY_FOOTER in handoff)
    if call == 1:
        path = 'sympy/matrices/expressions/matexpr.py' if verifying else 'sympy/matrices/expressions/blockmatrix.py'
        return {'action': {'tool': 'read_file', 'path': path}, 'claims': []}
    if call == 2:
        if verifying:
            command = (
                "python - <<'PY'\n"
                "p='sympy/matrices/expressions/matexpr.py'\n"
                "s=open(p).read()\n"
                "old='        return mat_class(cls._from_args(nonmatrices), *matrices).doit(deep=False)'\n"
                "new='        if mat_class == MatAdd:\\n            return mat_class(*matrices).doit(deep=False)\\n'+old\n"
                "assert s.count(old)==1\n"
                "open(p,'w').write(s.replace(old,new))\n"
                "PY")
        else:
            command = ("python - <<'PY'\n"
                       "p='sympy/matrices/expressions/blockmatrix.py'\n"
                       "open(p,'a').write('\\n# _blockmul returns an empty row list for zero blocks\\n')\n"
                       "PY")
        return {'action': {'tool': 'shell', 'command': command}, 'claims': []}
    return {'action': {'tool': 'finish', 'answer': 'done'}, 'claims': []}


if __name__ == '__main__':
    main()
