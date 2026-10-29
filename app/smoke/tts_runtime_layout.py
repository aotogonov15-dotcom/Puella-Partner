"""Fixed public parent placement. Transfer evidence is never runtime admission.

Pure plan validation and borrowed I/O only; the coordinator owns every scope.
No source fallback, recursive copy, installed-runtime inspection or code load.
"""
import hashlib
from pathlib import Path
import time

from app.smoke import tts_runtime_inputs as inputs

STAGE = 'runtime-parent-layout-v1'
MAX_FILES, MAX_FILE, MAX_WRITE, MAX_READ = 56, 256*1024**2, 1024**3, 2*1024**3


def validate_spec(recipe, directory):
    inputs.require(type(recipe) is dict and set(recipe) == {
        'stage','launch_directory','preparation_id','closed_source','runtime_plan'})
    inputs.require(recipe['stage'] == STAGE)
    rows = recipe['runtime_plan']['profiles']['parent']['inputs']
    selected = [row for row in rows if row['source'] != row['target']]
    # Reuse the fixed plan/source/Launch checks, without altering candidate v1.
    inputs.validate_spec(dict(recipe,stage=inputs.STAGE,profiles=['parent'],
                              targets=sorted(row['target'] for row in selected)),directory)
    inputs.require(len(selected) == MAX_FILES)
    pairs = tuple(sorted((inputs.public_target(row['source']),inputs.public_target(row['target'])) for row in selected))
    inputs.require(len({dst for _,dst in pairs}) == MAX_FILES)
    for src,dst in pairs:
        inputs.require(any(src.is_relative_to(inputs.SITE/name) for name in ('PySide6','shiboken6'))
                       and dst.is_relative_to(inputs.PARENT) and src != dst)
    directories = {inputs.PARENT}
    for _,dst in pairs:
        directories.update(p for p in dst.parents if p.is_relative_to(inputs.PARENT))
    return pairs,tuple(sorted(directories,key=lambda p:(len(p.parts),str(p))))


def recipes(plan, source, *, layout_id, inputs_id):
    """Offline authoring of exact, non-authorizing operator input documents."""
    def base(identity, stage):
        return dict(stage=stage,launch_directory=str(inputs.REPO/'outputs'/('real-tts-inputs-'+identity)),
                    preparation_id=identity,closed_source=source,runtime_plan=plan)
    layout=base(layout_id,STAGE)
    candidate=dict(base(inputs_id,inputs.STAGE),profiles=['parent','worker'],targets=sorted({
        row['target'] for profile in ('parent','worker') for row in plan['profiles'][profile]['inputs']}))
    inputs.require(layout_id != inputs_id)
    pairs,directories=validate_spec(layout,Path(layout['launch_directory']))
    paths,census,_=inputs.validate_spec(candidate,Path(candidate['launch_directory']))
    return dict(layout_recipe=layout,inputs_recipe=candidate,
                copy_map=[dict(source=str(src),target=str(dst)) for src,dst in pairs],
                directories=[str(p) for p in directories],census=[str(p) for p in census],
                counts=dict(copies=len(pairs),targets=len(paths),directories=len(directories),census=len(census)),
                status='UNAPPROVED',admission=False,real_tts='NO_GO')


def place(recipe, pairs, read_file, write_file, *, cancelled=lambda:False, clock=time.monotonic):
    """Copy from a held source, then independently read back the new target.

    Equality proves transfer only. Neither observed hash becomes a trusted pin.
    write_file must return only after flush/fsync/exact close is confirmed.
    """
    from app.smoke.tts_runtime_trust import _snapshot
    start=clock()
    state=dict(phase='layout_start',target_index=0,files=0,read_bytes=0,write_bytes=0)
    result=[]
    def check():inputs.require(not cancelled() and clock()-start < inputs.SECONDS)
    def read_at(reader, before, offset, size):
        check()
        inputs.require(0 <= size <= 1024**2 and offset+size <= before[2]
                       and state['read_bytes']+size <= MAX_READ)
        state['read_bytes']+=size
        block=reader(offset,size)
        inputs.require(type(block) is bytes and len(block)==size)
        return block
    try:
        inputs.require(len(pairs)==MAX_FILES)
        for index,(src,dst) in enumerate(pairs,1):
            state.update(phase='layout_source',target_index=index);check()
            primary=None
            try:
                with read_file(src) as (before,reader,recheck):
                    try:
                        before=_snapshot(before)
                        inputs.require(0 <= before[2] <= MAX_FILE and state['write_bytes']+before[2] <= MAX_WRITE)
                        state['phase']='layout_write'
                        value=hashlib.sha256()
                        with write_file(dst) as write:
                            for offset in range(0,before[2],1024**2):
                                block=read_at(reader,before,offset,min(1024**2,before[2]-offset))
                                count=write(block)
                                inputs.require(type(count) is int and count==len(block))
                                state['write_bytes']+=count;value.update(block)
                            check();recheck()
                        check();recheck()
                    except Exception as error:
                        primary=inputs.CandidateFailure(state,error);raise primary from error
            except Exception as error:
                raise primary if primary is not None else error
            expected=value.hexdigest()
            state['phase']='layout_readback'
            with read_file(dst) as (after,reader,recheck):
                after=_snapshot(after)
                inputs.require(after[2]==before[2] and after[4]==1 and after[:2]!=before[:2])
                value=hashlib.sha256()
                for offset in range(0,after[2],1024**2):
                    value.update(read_at(reader,after,offset,min(1024**2,after[2]-offset)))
                inputs.require(value.hexdigest()==expected);check();recheck()
            result.append(dict(source=str(src),target=str(dst),size=before[2],sha256=expected,
                               source_identity=list(before),target_identity=list(after),transfer_equal=True))
            state['files']+=1
        state['phase']='layout_result';check()
        result=dict(version='puella-runtime-parent-layout-candidate-v1',preparation_id=recipe['preparation_id'],
                    runtime_plan_sha256=inputs.PLAN_SHA256,files=result,status='UNREVIEWED',admission=False,
                    real_tts='NO_GO',source_activation=False,timeout_model='cooperative-only-no-job',
                    owner_identity='product-private-launch-no-fixed-SID-binding')
        inputs.require(len(inputs.canonical(result)) <= 1024**2)
        return result
    except inputs.CandidateFailure:raise
    except Exception as error:raise inputs.CandidateFailure(state,error) from error
