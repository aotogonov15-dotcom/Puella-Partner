"""Read-only saved Native V3 assessment. No process/test/dependency execution.

This does not repair old Evidence, emit the original wrapper's PASS marker,
authorize TTS or supply a Windows loader witness. Only stdlib + existing proof.
"""
from collections import Counter
import ast
import hashlib
import json
import ntpath
from pathlib import Path
import re
import stat
import xml.etree.ElementTree as ET

if __package__:
    from .native_boundary_proof import boundary_proof
else:  # Direct -I -S entry: only this reviewed scripts directory is added.
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from native_boundary_proof import boundary_proof


REPO = Path(__file__).resolve().parents[1]
MAX_INPUT = 16 * 1024 * 1024
LABELS = (
    'before-import', 'reject-credential', 'reject-network', 'reject-sdk', 'fixture-writable',
    'reject-sid', 'reject-acl', 'reject-ordinal', 'reject-raw-library', 'reject-unguarded-child', 'reject-raw-child',
    'reject-symbol-OpenProcessToken', 'reject-symbol-GetTokenInformation', 'reject-symbol-ConvertSidToStringSidW',
    'reject-symbol-GetNamedSecurityInfoW', 'reject-symbol-SetNamedSecurityInfoW', 'reject-symbol-GetSecurityInfo',
    'reject-symbol-SetSecurityInfo', 'reject-symbol-ConvertStringSecurityDescriptorToSecurityDescriptorW',
    'reject-symbol-GetProcAddress', 'reject-symbol-CreateProcessW', 'guarded-child', 'reject-warm-native-cache',
    'reject-changed-native-environment', 'reject-protected-cache', 'reject-protected-output',
    'reject-protected-gui', 'reject-protected-preserved-gui', 'caught-import-in-pytest', 'pytest')
TARGET_PROOF = dict(valid=True, ready=5, finished=4, children=4, native_return_groups=4,
                    native_suspended_returns=0, native_without_finally=1, violations=0)


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def _integer(value):
    require(type(value) is str and re.fullmatch(r'[0-9]+', value) is not None, 'invalid JUnit integer')
    return int(value)


def _identity(path, node, repo, cwd):
    path = path.replace('/', '\\')
    if ntpath.isabs(path):
        full = ntpath.normpath(path)
    else:
        require(not ntpath.splitdrive(path)[0], 'drive-relative pytest path')
        if path.startswith('tests\\'): full = ntpath.normpath(ntpath.join(str(repo), path))
        else:
            require(cwd is not None, 'unbound relative pytest path')
            full = ntpath.normpath(ntpath.join(str(cwd), path))
    require(ntpath.normcase(ntpath.dirname(full)) == ntpath.normcase(ntpath.join(str(repo), 'tests'))
            and full.endswith('.py'), 'unexpected pytest report path')
    module = ntpath.basename(full)[:-3]
    parts = node.split('::')
    return ('tests.' + module + ''.join('.' + p for p in parts[:-1]), parts[-1])


def _subtest(identity, parameters):
    return (tuple(identity), json.dumps(parameters, sort_keys=True, separators=(',', ':')))


def validate_junit(xml, log, expected_ids, expected_subtests=(), *, repo=REPO, cwd=None):
    """Separate primary node identity from pytest's call-report statistics.

    For the reviewed pytest producer, each successful subtest increments JUnit
    passed statistics without creating another testcase element. Console reports
    and their final summary must independently agree; no >= or fixed 73 escape.
    """
    expected = {tuple(item) for item in expected_ids}
    require(expected and len(expected) == len(expected_ids), 'ambiguous expected test IDs')
    expected_sub = {_subtest(s['case_id'], s['parameters']) for s in expected_subtests}
    require(len(expected_sub) == len(expected_subtests) and all(s[0] in expected for s in expected_sub),
            'ambiguous expected subtests')
    require(type(xml) is bytes and len(xml) <= MAX_INPUT and b'<!' not in xml, 'unsupported JUnit input')
    require(type(log) is str and len(log.encode('utf-8')) <= MAX_INPUT, 'pytest log limit')
    tree = ET.fromstring(xml)
    require(tree.tag == 'testsuites' and len(tree) == 1 and tree[0].tag == 'testsuite', 'one JUnit suite required')
    suite = tree[0]
    counts = {key: _integer(suite.get(key)) for key in ('tests', 'failures', 'errors', 'skipped')}
    require(all(counts[k] == 0 for k in ('failures', 'errors', 'skipped')), 'JUnit unsuccessful outcome')
    records = suite.findall('testcase')
    observed = [(c.get('classname'), c.get('name')) for c in records]
    require(len(observed) == len(set(observed)) and set(observed) == expected, 'JUnit duplicate/missing/unexpected ID')
    require(not any(e.tag in {'failure', 'error', 'skipped'} for e in suite.iter()), 'JUnit unsuccessful element')
    primary, subtests, collected, summaries = [], [], [], []
    report = re.compile(r'^(?P<path>.+\.py)::(?P<node>.+?)\s+(?P<status>[A-Z]+)(?P<tail>.*)$')
    summary = re.compile(r'^=+ ([0-9]+) passed(?:, ([0-9]+) subtests passed)? in [0-9.]+s =+$')
    for line in log.splitlines():
        if line.startswith(('collecting', 'collected')):
            match = re.fullmatch(r'(?:collecting \.\.\. )?collected ([0-9]+) items', line)
            require(match is not None, 'unexpected collection summary')
            collected.append(int(match[1]))
        match = report.fullmatch(line)
        if '.py::' in line and not match:
            require(re.fullmatch(r'[0-9.]+s (?:setup|call|teardown)\s+.+\.py::.+', line) is not None,
                    'malformed pytest report')
        if match:
            require(collected == [len(expected)] and not summaries, 'pytest report outside outcome window')
            identity = _identity(match['path'], match['node'], repo, cwd)
            require(identity in expected, 'unexpected logged test ID')
            require(match['status'] in {'PASSED', 'SUBPASSED'}, 'unsuccessful pytest report')
            progress = re.fullmatch(r'(.*?)\s+\[\s*([0-9]+)%\]\s*', match['tail'])
            require(progress is not None and 0 <= int(progress[2]) <= 100, 'malformed pytest progress')
            tail = progress[1].strip()
            if match['status'] == 'PASSED':
                require(not tail, 'unexpected primary report suffix')
                primary.append(identity)
            else:
                require(identity not in primary, 'subtest after primary outcome')
                require(tail.startswith('(') and tail.endswith(')'), 'subtest context missing')
                call = ast.parse('_' + tail, mode='eval').body
                require(isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == '_'
                        and not call.args and call.keywords and all(k.arg is not None for k in call.keywords),
                        'unsupported subtest context')
                parameters = {k.arg: ast.literal_eval(k.value) for k in call.keywords}
                require(len(parameters) == len(call.keywords), 'duplicate subtest parameter')
                subtests.append(_subtest(identity, parameters))
        match = summary.fullmatch(line)
        outcome_summary = line.startswith('=') and re.search(
            r'\b(?:passed|failed|errors?|skipped|xfailed|xpassed|deselected)\b', line, re.I)
        require(match is not None or not outcome_summary, 'malformed pytest summary')
        if match:
            summaries.append((int(match[1]), int(match[2] or 0)))
    require(collected == [len(expected)], 'collection count mismatch')
    require(Counter(primary) == Counter(expected), 'primary report duplicate/missing')
    require(len(subtests) == len(set(subtests)) and set(subtests) == expected_sub,
            'duplicate/missing/unknown subtest report')
    require(summaries == [(len(primary), len(subtests))], 'pytest outcome summary mismatch')
    require(counts['tests'] == len(primary) + len(subtests), 'JUnit report aggregate mismatch')
    return dict(primary=len(primary), subtests=len(subtests), suite_reports=counts['tests'],
                failures=0, errors=0, skipped=0, exact_ids=True)


def _denial(label):
    mapping = {
        'reject-credential': ('credential-or-network', None), 'reject-network': ('credential-or-network', None),
        'reject-sdk': ('sdk-constructor', None), 'reject-sid': ('native-library', 'advapi32.dll'),
        'reject-acl': ('native-library', 'advapi32.dll'), 'reject-ordinal': ('native-symbol', '#ordinal'),
        'reject-raw-library': ('native-library', 'advapi32.dll'), 'reject-unguarded-child': ('child-environment', None),
        'reject-raw-child': ('unguarded-child', None), 'guarded-child': ('native-library', 'advapi32.dll'),
        'reject-warm-native-cache': ('native-symbol', 'CreateProcessW'),
        'reject-changed-native-environment': ('unguarded-native-fake', 'environment'),
        'caught-import-in-pytest': ('native-library', 'advapi32.dll')}
    if label.startswith('reject-symbol-'): return [('native-symbol', label[len('reject-symbol-'):])]
    if label.startswith('reject-protected-'): return [('protected-read', None)]
    return [mapping[label]] if label in mapping else []


class _Inputs:
    """Flat fixed evidence files only. Cache reads and verify bytes before return."""
    def __init__(self, root):
        self.root = Path(root).absolute()
        for path in (*reversed(self.root.parents), self.root):
            facts = path.lstat()
            require(stat.S_ISDIR(facts.st_mode) and not getattr(facts, 'st_file_attributes', 0) & 0x400,
                    'evidence directory alias refused')
        self.data = {}

    def read(self, name):
        require(Path(name).name == name, 'flat evidence filename required')
        if name not in self.data:
            path = self.root/name
            before = path.lstat()
            require(stat.S_ISREG(before.st_mode) and not getattr(before, 'st_file_attributes', 0) & 0x400
                    and before.st_size <= MAX_INPUT, 'unsupported evidence file')
            data = path.read_bytes()
            after = path.lstat()
            require((before.st_ino, before.st_size, before.st_mtime_ns) ==
                    (after.st_ino, after.st_size, after.st_mtime_ns), 'evidence changed during read')
            self.data[name] = data
        return self.data[name]

    def verify_unchanged(self):
        for name, data in self.data.items():
            facts = (self.root/name).lstat()
            require(stat.S_ISREG(facts.st_mode) and not getattr(facts, 'st_file_attributes', 0) & 0x400,
                    'evidence alias appeared during assessment')
            require(facts.st_size == len(data), 'evidence size changed during assessment')
            require((self.root/name).read_bytes() == data, 'evidence changed during assessment')
        return {name: hashlib.sha256(data).hexdigest() for name, data in sorted(self.data.items())}


def _prefix(root):
    return [str(REPO/'.venv/Scripts/python.exe'), '-I', '-S', '-B',
            str(REPO/'scripts/native_test_bootstrap.py'), str(root)]


def _target_command(root, contract):
    return [*_prefix(root), 'pytest', '-p', 'no:cacheprovider', '-vv', '--durations=10',
            '--log-file='+str(root/'pytest.log'), '--basetemp='+str(Path('C:/onseiAi/PP-RtlHost-02/t')),
            '--junitxml='+str(root/'result.xml'), '-x', *[str(REPO/p) for p in contract['selectors']]]


def _command_token(value):
    require(type(value) is str, 'command string required')
    key, separator, path = value.partition('=')
    if key in {'--log-file', '--basetemp', '--junitxml'} and separator:
        return (key, _command_token(path))
    path, separator, node = value.partition('::')
    if ntpath.isabs(path):
        return ('path', ntpath.normcase(ntpath.normpath(path)), separator, node)
    return ('literal', value)


def reevaluate(root, contract):
    """Assess saved V3. Never launches a host or writes to its input directory."""
    require(contract['scope'] == 'saved-synthetic-native-v3' and len(contract['case_ids']) == 59
            and len(contract['selectors']) == 23, 'V3 expectation mismatch')
    inputs = _Inputs(root)
    read_json = lambda name: json.loads(inputs.read(name))
    runs = read_json('runs.json')
    require(type(runs) is list and len(runs) == 30, 'host count mismatch')
    for i, (run, label) in enumerate(zip(runs, LABELS)):
        expected = 0 if i in (0, 4, 21, 29) else 86
        require(run['label'] == label and type(run['expected_exit']) is int and run['expected_exit'] == expected,
                'host label/expectation mismatch')
        host = run['host']
        require(host['status'] == 'exited' and type(host['exit_code']) is int and host['exit_code'] == expected
                and host['physical_return'] is True and type(host['job_active']) is int and host['job_active'] == 0
                and host['host_error'] is False and type(host['observation_errors']) is int
                and host['observation_errors'] == 0 and host['threshold_seconds'] == 180, 'host result mismatch')
        require(all(type(host[k]) is int and host[k] > 0 for k in ('started_ns', 'ended_ns'))
                and host['started_ns'] < host['ended_ns'], 'host observation window invalid')
        if i: require(runs[i-1]['host']['ended_ns'] <= host['started_ns'], 'host windows overlap')
        require(type(run['command']) is list and len(run['command']) >= 7 and
                [_command_token(v) for v in run['command'][:6]] == [_command_token(v) for v in _prefix(inputs.root)]
                and _command_token(run['working_directory']) == _command_token(str(inputs.root/'work')),
                'host executable/bootstrap/cwd mismatch')
    command = runs[-1]['command']
    require([_command_token(s) for s in command] == [_command_token(s) for s in _target_command(inputs.root, contract)],
            'target command mismatch')
    pre = read_json('preflight.json')
    require(pre == dict(ready=True, processes=30, expected_rejections=True, target_collection_started=False)
            and all(type(pre[k]) is bool for k in ('ready', 'expected_rejections', 'target_collection_started'))
            and type(pre['processes']) is int, 'preflight checkpoint mismatch')
    events = []
    for path in sorted(inputs.root.glob('boundary-*.jsonl')):
        events.extend(json.loads(line) for line in inputs.read(path.name).decode('utf-8').splitlines())
    parts = [[] for _ in runs]
    for event in events:
        matching = [i for i, run in enumerate(runs) if run['host']['started_ns'] <= event['time_ns'] <= run['host']['ended_ns']]
        require(len(matching) == 1, 'boundary event outside/ambiguous host window')
        parts[matching[0]].append(event)
    for run, part in zip(runs, parts):
        proof = boundary_proof(part)
        require(proof['valid'], 'raw boundary proof invalid')
        denied = [(e['boundary'], e.get('target')) for e in part if e['kind'] == 'violation']
        require(denied == _denial(run['label']), 'unexpected guard denial')
    proof = boundary_proof(parts[-1])
    recorded = read_json('verification.json')
    require(set(recorded) == set(TARGET_PROOF) and all(type(recorded[k]) is type(v) and recorded[k] == v
                for k, v in TARGET_PROOF.items()) and proof == recorded, 'target return proof mismatch')
    native_pids = {p[0] for e in parts[-1] if e['kind'] == 'native-exact-return' for p in e['processes']}
    ordinary = [e for e in parts[-1] if e['kind'] == 'ready' and e['pid'] not in native_pids]
    require(len(ordinary) == 1 and type(ordinary[0]['pid']) is int and ordinary[0]['pid'] > 0, 'pytest log identity ambiguous')
    log = inputs.read('process-%s.log' % ordinary[0]['pid']).decode('utf-8')
    junit = validate_junit(inputs.read('result.xml'), log, contract['case_ids'], contract['subtests'], cwd=inputs.root/'work')
    runtime = [p for p in contract['case_ids'] if p[0] == 'tests.test_tts_runtime_dependencies.RuntimeDependencyTests']
    same = [p for p in contract['case_ids'] if p[1] == 'test_windows_retained_pe_inspection_borrows_same_handle_and_expires']
    require(len(runtime) == 27 and len(same) == 1, 'V3 category coverage mismatch')
    return dict(original_wrapper='STOP; PASS marker not emitted',
                original_wrapper_fact_source='operator report; original suite-tests gate recomputed',
                original_suite_gate_would_accept=(junit['suite_reports'] == len(contract['case_ids'])),
                saved_synthetic_evidence='VERIFIED',
                real_tts='NO_GO', windows_loader_context='UNKNOWN', run_commit=contract['run_commit'],
                hosts=30, junit=junit, runtime_cases=27, same_handle_cases=1, return_proof=proof,
                native_execution_performed=False, input_sha256=inputs.verify_unchanged())


def main():
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    args = parser.parse_args()
    require(args.root.absolute() == REPO/'outputs/rtl-host-02', 'only saved V3 root permitted')
    contract = json.loads(Path(__file__).with_name('native_v3_expectations.json').read_bytes())
    wrapper = REPO/'outputs/rtl-fixture-plan01/windows-native-v3.txt'
    require(hashlib.sha256(wrapper.read_bytes()).hexdigest() == contract['wrapper_sha256'], 'original wrapper changed')
    result = reevaluate(args.root, contract)
    result['original_wrapper_sha256'] = contract['wrapper_sha256']
    result['evaluator_sha256'] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    result['expectations_sha256'] = hashlib.sha256(Path(__file__).with_name('native_v3_expectations.json').read_bytes()).hexdigest()
    print(json.dumps(result, sort_keys=True, indent=2))


if __name__ == '__main__':
    main()
