"""Synthetic PE read costs and refusal boundaries. Never opens real runtime."""
import ast
from contextlib import contextmanager
import inspect
import json
import os
from pathlib import Path
import struct
import unittest
from unittest.mock import patch

from app.smoke import tts_runtime_dependencies as deps
from app.smoke import tts_runtime_inputs as inputs
from test_tts_runtime_dependencies import pe_image


def prior_string_inspector():
    """Same structural parser, with only the pre-change string reader restored.

    This frozen ten-line baseline measures old I/O, not runtime compatibility.
    Only this repository's public function and fixed synthetic code are compiled.
    """
    tree=ast.parse(inspect.getsource(deps.inspect_pe))
    old=ast.parse('''def string(rva, end=None):
    spans = [a + d - rva for a, _, _, d in sections if a <= rva < a + d]
    _require(len(spans) == 1, 'PE string RVA refused')
    count = min(4096, spans[0], 4096 if end is None else end - rva)
    _require(count > 0, 'PE string outside directory')
    data = mapped(rva, count)
    end_string = data.find(b'\\0')
    _require(end_string > 0, 'PE string unterminated/empty')
    result = data[:end_string]
    _require(all(32 < c < 127 for c in result), 'PE string refused')
    return result.decode('ascii')
''').body[0]
    matches=[i for i,node in enumerate(tree.body[0].body) if isinstance(node,ast.FunctionDef) and node.name=='string']
    assert len(matches)==1
    tree.body[0].body[matches[0]]=old
    namespace=dict(deps.__dict__)
    exec(compile(ast.fix_missing_locations(tree),'<synthetic-prior-pe-string>','exec'),namespace)
    return namespace['inspect_pe']


def imports_image(names):
    """Parser-shaped synthetic AMD64 section; dense named imports, padded tail."""
    first=0x1100
    name_rva=(first+8*(len(names)+1)+255)&~255
    positions=[];payload=bytearray()
    for name in names:
        positions.append(name_rva+len(payload))
        payload.extend(b'\0\0'+name+b'\0')
    raw_size=((name_rva+len(payload)-0x1000+4096+4095)//4096)*4096
    image=bytearray(0x200+raw_size)
    image[:2]=b'MZ';struct.pack_into('<I',image,60,0x80);image[0x80:0x84]=b'PE\0\0'
    struct.pack_into('<HHIIIHH',image,0x84,0x8664,1,0,0,0,240,0x2022)
    struct.pack_into('<H',image,0x98,0x20b);struct.pack_into('<I',image,0x98+60,0x200)
    struct.pack_into('<I',image,0x98+108,16)
    struct.pack_into('<IIII',image,0x98+240+8,raw_size,0x1000,raw_size,0x200)
    struct.pack_into('<II',image,0x98+112+8,0x1000,40)
    struct.pack_into('<IIIII',image,0x200,first,0,0,0x1040,first)
    image[0x240:0x249]=b'peer.dll\0'
    for index,rva in enumerate(positions):struct.pack_into('<Q',image,first-0x1000+0x200+index*8,rva)
    offset=name_rva-0x1000+0x200;image[offset:offset+len(payload)]=payload
    return bytes(image),[p-0x1000+0x200+2 for p in positions]


class PeEfficiencyTests(unittest.TestCase):
    def setUp(self):
        self.directory=Path(os.environ['PUELLA_NATIVE_FIXTURE_ROOT'])/'pe-efficiency'/self._testMethodName
        self.directory.mkdir(parents=True)

    def parse(self,image,*,reader=None,parser=deps.inspect_pe,**limits):
        calls=[]
        def read(offset,size):
            calls.append((offset,size))
            return image[offset:offset+size] if reader is None else reader(offset,size)
        result=parser(read,len(image),**limits)
        return result,calls

    def test_import_delay_forwarder_ordinal_evidence_unchanged(self):
        old=prior_string_inspector()
        for args in ({'imported':'peer.dll'},{'delay':'late.dll'},{'forwarder':'other.#17'},
                     dict(imported='peer.dll',delay='late.dll',forwarder='other.Func')):
            image=pe_image(**args)
            self.assertEqual(self.parse(image)[0],self.parse(image,parser=old)[0])
        result,_=self.parse(pe_image('peer.dll','late.dll','other.#17'))
        self.assertEqual(result.edges,(('delay','late.dll'),('forwarder','other.dll'),('import','peer.dll')))
        self.assertEqual(result.symbols,('late.dll!#17','peer.dll!LoadLibraryW'))

    def test_nul_chunk_boundaries_and_maximum_length(self):
        old=prior_string_inspector()
        for length in (1,127,128,383,384,895,896,4095):
            image,positions=imports_image([b'X'*length])
            expected=deps.PeEvidence((('import','peer.dll'),),('peer.dll!'+'X'*length,))
            result,calls=self.parse(image)
            self.assertEqual(result,expected);self.assertEqual(result,self.parse(image,parser=old)[0])
            name_calls=[(o,n) for o,n in calls if positions[0] <= o < positions[0]+4096]
            self.assertTrue(all(o+n <= positions[0]+4096 for o,n in name_calls))
            self.assertEqual(sum(n for _,n in name_calls),name_calls[-1][0]+name_calls[-1][1]-positions[0])
        for name in (b'',b'X'*4096,b'bad name',b'bad\x1f',b'bad\x7f',b'bad\xff'):
            image,_=imports_image([name])
            for parser in (deps.inspect_pe,old):
                with self.subTest(name_length=len(name)),self.assertRaises(ValueError):self.parse(image,parser=parser)

    def test_first_nul_ignores_trailing_bytes_and_reads_short_names_cheaply(self):
        image,positions=imports_image([b'Valid\0\xffinvalid'])
        result,calls=self.parse(image)
        self.assertEqual(result.symbols,('peer.dll!Valid',))
        self.assertIn((positions[0],128),calls)
        self.assertFalse(any(o==positions[0] and n==4096 for o,n in calls))

    def test_section_and_forwarder_bounds_are_not_crossed(self):
        old=prior_string_inspector()
        for outside in (False,True):
            image,positions=imports_image([b'X'*127]);image=bytearray(image)
            boundary=positions[0]+(127 if outside else 128)
            raw_size=boundary-0x200
            struct.pack_into('<I',image,0x98+240+8,raw_size)
            struct.pack_into('<I',image,0x98+240+16,raw_size)
            calls=[]
            def read(offset,size):
                calls.append((offset,size));self.assertLessEqual(offset+size,boundary)
                return bytes(image[offset:offset+size])
            if outside:
                with self.assertRaises(ValueError):deps.inspect_pe(read,len(image))
            else:self.assertEqual(deps.inspect_pe(read,len(image)).symbols,('peer.dll!'+'X'*127,))
            self.assertTrue(calls)
            for parser in (deps.inspect_pe,old):
                forwarded=pe_image(forwarder='peer.'+'X'*(123 if outside else 122))
                if outside:
                    with self.assertRaises(ValueError):self.parse(forwarded,parser=parser)
                else:
                    result,trace=self.parse(forwarded,parser=parser)
                    self.assertEqual(result.edges,(('forwarder','peer.dll'),))
                    self.assertTrue(all(o+n<=0x800 for o,n in trace if o>=0x780))

    def test_short_read_and_exception_during_later_chunk_fail_closed(self):
        image,positions=imports_image([b'X'*300]);second=positions[0]+128
        failure=OSError('synthetic retained read failed')
        for mode in ('short','error'):
            def read(offset,size):
                if offset==second:
                    if mode=='error':raise failure
                    return image[offset:offset+size-1]
                return image[offset:offset+size]
            with self.subTest(mode=mode),self.assertRaises((ValueError,OSError)) as captured:
                self.parse(image,reader=read)
            if mode=='error':self.assertIs(captured.exception,failure)

    def test_image_budgets_reject_before_unapproved_read_and_long_names_use_more_calls(self):
        image,_=imports_image([b'X'*300])
        for limits,expected_calls in ((dict(max_reads=1),1),(dict(max_bytes=1),0),
                                      (dict(max_reads=100001),0),(dict(max_bytes=64*1024**2+1),0)):
            calls=[]
            def read(o,n):calls.append((o,n));return image[o:o+n]
            with self.assertRaises(ValueError):deps.inspect_pe(read,len(image),**limits)
            self.assertEqual(len(calls),expected_calls)
        old=prior_string_inspector()
        _,new_calls=self.parse(image);_,old_calls=self.parse(image,parser=old)
        self.assertGreater(len(new_calls),len(old_calls))
        self.assertLess(sum(n for _,n in new_calls),sum(n for _,n in old_calls))
        with self.assertRaises(ValueError):self.parse(image,max_reads=len(new_calls)-1)

    def candidate(self,images,parser=deps.inspect_pe,calls=None):
        paths=tuple(self.directory/('%02d.pyd'%i) for i in range(len(images)))
        bodies=dict(zip(paths,images));calls=[] if calls is None else calls
        @contextmanager
        def read(path):
            body=bodies[path]
            def at(o,n):calls.append((path,o,n));return body[o:o+n]
            yield (42,'a'*32,len(body),100,1),at,lambda:None
        recipe=dict(preparation_id='a'*32,runtime_plan={},profiles=['worker'],targets=[str(p) for p in paths])
        with patch.object(deps,'inspect_pe',parser):
            return inputs.collect(recipe,paths,(),set(),read,lambda *a:(),clock=lambda:0),calls

    def test_aggregate_read_and_byte_limits_remain_enforced(self):
        self.assertEqual((inputs.MAX_PE_READS,inputs.MAX_PE_BYTES),(250000,128*1024**2))
        self.assertEqual((deps.MAX_PE_TOTAL_READS,deps.MAX_PE_TOTAL_BYTES),(250000,128*1024**2))
        image,_=imports_image([b'Foo'])
        for mode in ('reads','bytes'):
            calls=[]
            with patch.object(inputs,'MAX_PE_READS',1 if mode=='reads' else 250000), \
                    patch.object(inputs,'MAX_PE_BYTES',1 if mode=='bytes' else 128*1024**2):
                with self.assertRaises(inputs.CandidateFailure) as caught:self.candidate([image],calls=calls)
            facts=caught.exception.facts
            self.assertEqual(facts['phase'],'candidate_pe')
            self.assertEqual((facts['pe_reads'],facts['pe_bytes']),(1,2) if mode=='reads' else (0,0))
            self.assertEqual(len(calls),2 if mode=='reads' else 1)  # hash, then only approved PE reads

    def test_many_short_imports_old_exhaustion_and_new_evidence_under_same_caps(self):
        names=[('Symbol%05d'%i).encode() for i in range(5000)]
        image,_=imports_image(names);old=prior_string_inspector()
        baseline,old_trace=self.parse(image,parser=old)
        current,new_trace=self.parse(image)
        self.assertEqual(current,baseline)
        self.assertEqual(len(current.symbols),5000)
        with self.assertRaises(inputs.CandidateFailure) as caught:self.candidate([image]*7,parser=old)
        result,new_calls=self.candidate([image]*7)
        self.assertEqual(len(result['files']),7);self.assertFalse(result['admission'])
        self.assertTrue(all(tuple(row['pe']['symbols'])==baseline.symbols for row in result['files']))
        metrics=dict(images=7,symbols_per_image=5000,old_per_image_bytes=sum(n for _,n in old_trace),
                     new_per_image_bytes=sum(n for _,n in new_trace),old_per_image_reads=len(old_trace),
                     new_per_image_reads=len(new_trace),old_stop=caught.exception.facts,
                     new_total_pe_bytes=7*sum(n for _,n in new_trace),new_total_pe_reads=7*len(new_trace),
                     aggregate_limits=dict(reads=250000,bytes=128*1024**2),
                     real_stop_reproduced=False,runtime_compatibility_proved=False)
        self.assertLess(metrics['new_total_pe_bytes'],128*1024**2)
        self.assertLess(metrics['new_total_pe_reads'],250000)
        self.assertEqual(len(new_calls)-7,metrics['new_total_pe_reads'])
        self.assertEqual(sum(n for _,_,n in new_calls)-7*len(image),metrics['new_total_pe_bytes'])
        (self.directory/'comparison.json').write_text(json.dumps(metrics,sort_keys=True),encoding='utf-8')
