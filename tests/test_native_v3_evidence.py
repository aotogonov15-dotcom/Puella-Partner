"""Synthetic saved reports only; never invoke pytest or a Native host."""
import copy
import json
import os
from pathlib import Path
import unittest
import xml.etree.ElementTree as ET

from scripts import native_v3_evidence as evidence


IDS = [('tests.test_saved.Cases', 'test_a'), ('tests.test_saved.Cases', 'test_b')]
SUB = [dict(case_id=IDS[0], parameters=dict(i=1))]


def junit(ids=IDS, subtests=()):
    root = ET.Element('testsuites')
    suite = ET.SubElement(root, 'testsuite', tests=str(len(ids)+len(subtests)), failures='0', errors='0', skipped='0')
    for module, name in ids:
        ET.SubElement(suite, 'testcase', classname=module, name=name)
    return ET.tostring(root)


def console(ids=IDS, subtests=()):
    lines = ['platform win32 -- Python 3.10.20, pytest-9.1.1', 'collecting ... collected %d items' % len(ids)]
    for module, name in ids:
        parts = module.split('.')
        node = 'tests/%s.py::' % parts[1] + '::'.join(parts[2:]+[name])
        for sub in subtests:
            if tuple(sub['case_id']) == (module, name):
                context = ', '.join(key+'='+repr(value) for key, value in sub['parameters'].items())
                lines.append(node+' SUBPASSED('+context+') [ 50%]')
        lines.append(node+' PASSED       [100%]')
    lines += ['=== slowest 10 durations ===', '0.01s call tests/test_saved.py::Cases::test_a']
    suffix = ', %d subtests passed' % len(subtests) if subtests else ''
    lines.append('=== %d passed%s in 0.01s ===' % (len(ids), suffix))
    return '\n'.join(lines)


def contract():
    return json.loads((evidence.REPO/'scripts/native_v3_expectations.json').read_bytes())


def fixture(root):
    """Build the existing protocol's report shape, with no actual resources."""
    root.mkdir()
    expected = contract()
    runs, events = [], []
    for i, label in enumerate(evidence.LABELS):
        start = (i+1)*10000
        pid = 100+i
        host = dict(status='exited', exit_code=0 if i in (0,4,21,29) else 86,
                    physical_return=True, job_active=0, host_error=False, observation_errors=0,
                    threshold_seconds=180, started_ns=start, ended_ns=start+9000)
        runs.append(dict(label=label, expected_exit=host['exit_code'], host=host,
            working_directory=str(root/'work'), command=evidence._target_command(root,expected) if label=='pytest'
            else [*evidence._prefix(root),'probe','synthetic']))
        def event(kind, at, owner=pid, **facts):
            events.append(dict(kind=kind,pid=owner,time_ns=start+at,**facts))
        def ready(at, owner=pid):
            event('ready',at,owner,before_pytest=True,before_app=True,before_ctypes=True,isolated=True,no_site=True)
        ready(10)
        if label == 'guarded-child':
            event('child-launched',20,child_pid=999)
            ready(30,999)
            event('finished',50,999,violations=1)
        for boundary, target in evidence._denial(label):
            event('violation',40,boundary=boundary,target=target)
        if label == 'pytest':
            for group in range(4):
                process = 1000+group*3
                at = 100+group*100
                event('native-created-suspended',at,root_pid=process)
                event('child-launched',at+1,root_pid=process,native_fixed_fake=True)
                ready(at+2,process+2)
                if group != 3:event('finished',at+3,process+2,violations=0)
                records = [[process+j,100+j,124 if group==3 else 0] for j in range(3)]
                event('native-exact-return',at+4,root_pid=process,processes=records,created=True,resumed=True,complete=True)
        event('finished',8000,violations=len(evidence._denial(label)))
    def save(name,data):
        (root/name).write_text(json.dumps(data),encoding='utf-8')
    save('runs.json',runs)
    save('preflight.json',dict(ready=True,processes=30,expected_rejections=True,target_collection_started=False))
    save('verification.json',evidence.TARGET_PROOF)
    (root/'boundary-fixture.jsonl').write_text('\n'.join(json.dumps(e) for e in events),encoding='utf-8')
    (root/'result.xml').write_bytes(junit(expected['case_ids'],expected['subtests']))
    (root/'process-129.log').write_text(console(expected['case_ids'],expected['subtests']),encoding='utf-8')
    return expected


class NativeV3EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(os.environ['PUELLA_NATIVE_FIXTURE_ROOT'])/'junit'/self._testMethodName
        self.root.parent.mkdir(parents=True,exist_ok=True)

    def test_normal_primary_aggregate(self):
        result=evidence.validate_junit(junit(),console(),IDS)
        self.assertEqual((result['primary'],result['subtests'],result['suite_reports']),(2,0,2))

    def test_subtests_are_distinct_reports_not_new_primary_ids(self):
        result=evidence.validate_junit(junit(subtests=SUB),console(subtests=SUB),IDS,SUB)
        self.assertEqual((result['primary'],result['subtests'],result['suite_reports']),(2,1,3))
        self.assertNotEqual(result['suite_reports'],len(IDS))  # Original wrapper counterexample.

    def test_failure_error_skip_rejected_even_with_pass_log(self):
        for tag, attribute in (('failure','failures'),('error','errors'),('skipped','skipped')):
            for header in (False,True):
                with self.subTest(tag=tag,header=header):
                    xml=ET.fromstring(junit())
                    if header:xml[0].set(attribute,'1')
                    else:ET.SubElement(xml[0][0],tag)
                    with self.assertRaises(ValueError):evidence.validate_junit(ET.tostring(xml),console(),IDS)

    def test_duplicate_missing_and_foreign_primary_ids_rejected(self):
        for ids in (IDS[:1],IDS+[IDS[0]],IDS[:1]+[('tests.foreign','test_b')]):
            with self.subTest(ids=ids),self.assertRaises(ValueError):
                evidence.validate_junit(junit(ids),console(ids),IDS)

    def test_invalid_header_values_and_report_count_rejected(self):
        for value in ('1','3','73','-1','2.0','NaN',''):
            with self.subTest(value=value):
                xml=ET.fromstring(junit());xml[0].set('tests',value)
                with self.assertRaises(ValueError):evidence.validate_junit(ET.tostring(xml),console(),IDS)
        xml=ET.fromstring(junit());del xml[0].attrib['tests']
        with self.assertRaises(ValueError):evidence.validate_junit(ET.tostring(xml),console(),IDS)

    def test_subtest_missing_duplicate_unknown_owner_label_and_state_rejected(self):
        alternatives=[[],SUB+SUB,[dict(case_id=IDS[1],parameters=dict(i=1))],
                      [dict(case_id=IDS[0],parameters=dict(i=2))]]
        for sub in alternatives:
            with self.subTest(sub=sub),self.assertRaises(ValueError):
                evidence.validate_junit(junit(subtests=sub),console(subtests=sub),IDS,SUB)
        for state in ('SUBFAILED','SUBSKIPPED','SUBXFAIL','SUBUNKNOWN'):
            with self.subTest(state=state),self.assertRaises(ValueError):
                evidence.validate_junit(junit(subtests=SUB),console(subtests=SUB).replace('SUBPASSED',state),IDS,SUB)

    def test_collection_primary_summary_duplicate_truncated_and_progress_rejected(self):
        text=console()
        candidates=[text+'\n'+text, text.replace('collected 2','collected 1'),
            text.replace('test_b PASSED','test_a PASSED'),text.rsplit('\n',1)[0],
            text.replace('[100%]','[101%]'),text.replace('[100%]','[unknown]'),
            text.replace('2 passed in','3 passed in'),text.replace('PASSED','UNKNOWN')]
        for text in candidates:
            with self.subTest(text=text),self.assertRaises(ValueError):
                evidence.validate_junit(junit(),text,IDS)

    def test_bad_xml_and_multiple_suites_rejected(self):
        for xml in (b'<broken',b'<!DOCTYPE testsuites><testsuites/>',b'<testsuites/>',
                    b'<testsuites><testsuite/><testsuite/></testsuites>'):
            with self.subTest(xml=xml),self.assertRaises((ValueError,ET.ParseError)):
                evidence.validate_junit(xml,console(),IDS)

    def test_failure_summaries_foreign_reports_and_suffix_path_alias_rejected(self):
        text=console()
        for changed in (text+'\n=== 1 failed in 0.01s ===',text+'\n=== 1 skipped in 0.01s ===',
                        text+'\nforeign.py::test_bad FAILED [100%]',
                        text.replace('tests/test_saved.py','C:/foreign/tests/test_saved.py')):
            with self.subTest(log=changed),self.assertRaises(ValueError):
                evidence.validate_junit(junit(),changed,IDS)

    def test_interpreter_bootstrap_cwd_and_extra_options_rejected(self):
        expected=fixture(self.root)
        original=json.loads((self.root/'runs.json').read_bytes())
        for part in ('interpreter','bootstrap','cwd','extra-option','isolation','logfile'):
            runs=copy.deepcopy(original);run=runs[-1]
            if part=='interpreter':run['command'][0]='python'
            if part=='bootstrap':run['command'][4]='C:/foreign/bootstrap.py'
            if part=='cwd':run['working_directory']='C:/foreign'
            if part=='extra-option':run['command'][7:7]=['-k','test_a']
            if part=='isolation':run['command'][1]='-i'
            if part=='logfile':run['command'][11]='--log-file=C:/foreign/pytest.log'
            (self.root/'runs.json').write_text(json.dumps(runs),encoding='utf-8')
            with self.subTest(part=part),self.assertRaises(ValueError):evidence.reevaluate(self.root,expected)

    def test_full_saved_protocol_assessment_is_read_only_and_separates_verdicts(self):
        expected=fixture(self.root)
        before={p.name:p.read_bytes() for p in self.root.iterdir()}
        result=evidence.reevaluate(self.root,expected)
        self.assertEqual(result['saved_synthetic_evidence'],'VERIFIED')
        self.assertFalse(result['original_suite_gate_would_accept'])
        self.assertIn('STOP',result['original_wrapper'])
        self.assertEqual(result['real_tts'],'NO_GO')
        self.assertEqual(result['windows_loader_context'],'UNKNOWN')
        self.assertEqual((result['junit']['primary'],result['junit']['subtests'],result['junit']['suite_reports']),(59,14,73))
        self.assertEqual(before,{p.name:p.read_bytes() for p in self.root.iterdir()})

    def test_host_exit_return_and_preflight_tampering_rejected(self):
        expected=fixture(self.root)
        original=json.loads((self.root/'runs.json').read_bytes())
        for key,value in (('exit_code',1),('physical_return',False),('job_active',1),('host_error',True),('observation_errors',1)):
            runs=copy.deepcopy(original);runs[-1]['host'][key]=value
            (self.root/'runs.json').write_text(json.dumps(runs),encoding='utf-8')
            with self.subTest(key=key),self.assertRaises(ValueError):evidence.reevaluate(self.root,expected)
        (self.root/'runs.json').write_text(json.dumps(original),encoding='utf-8')
        (self.root/'preflight.json').write_text('{}',encoding='utf-8')
        with self.assertRaises(ValueError):evidence.reevaluate(self.root,expected)

    def test_missing_native_return_or_forged_proof_rejected(self):
        expected=fixture(self.root)
        path=self.root/'boundary-fixture.jsonl';data=path.read_text(encoding='utf-8')
        events=[json.loads(line) for line in data.splitlines()]
        removed=False;kept=[]
        for event in events:
            if event['kind']=='native-exact-return' and not removed:removed=True
            else:kept.append(event)
        path.write_text('\n'.join(json.dumps(e) for e in kept),encoding='utf-8')
        with self.assertRaises(ValueError):evidence.reevaluate(self.root,expected)
        path.write_text(data,encoding='utf-8')
        altered=dict(evidence.TARGET_PROOF,valid=False)
        (self.root/'verification.json').write_text(json.dumps(altered),encoding='utf-8')
        with self.assertRaises(ValueError):evidence.reevaluate(self.root,expected)

    def test_arbitrary_log_path_and_selector_changes_rejected(self):
        expected=fixture(self.root)
        inputs=evidence._Inputs(self.root)
        for name in ('../secret','C:/secret'):
            with self.subTest(name=name),self.assertRaises(ValueError):inputs.read(name)
        runs=json.loads((self.root/'runs.json').read_bytes());runs[-1]['command'][-1]='tests/foreign.py'
        (self.root/'runs.json').write_text(json.dumps(runs),encoding='utf-8')
        with self.assertRaises(ValueError):evidence.reevaluate(self.root,expected)
