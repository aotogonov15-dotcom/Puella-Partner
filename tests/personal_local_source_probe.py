"""Guarded separate-PID fixture replay/competition and synthetic crash probe."""
import json
from pathlib import Path
import sys

from app.services.personal_local_authority import TrialExecutionApproval,parse_spec
from app.services.personal_local_trial import PersonalLocalRealTrialConfig,canonical,PersonalLocalRealTrialLaunch
from app.services.personal_local_source import SyntheticApprovalSource,_SourceAuthority
from app.smoke.budget import RequestBudget


ledger, input_file, output_file, mode = sys.argv[1:]
_SourceAuthority._root = classmethod(lambda cls:Path(ledger))  # Fixed test-only source location.
data=json.loads(Path(input_file).read_bytes())
config=PersonalLocalRealTrialConfig.from_bytes(canonical(data['config']))
spec=parse_spec(data['spec'])
phase='source'
fault_reached=False
try:
    source=SyntheticApprovalSource.approve(config,spec,approval_id=data['approval_id'])
    if mode in {'crash-intent','crash-published'}:
        publish=RequestBudget._publish
        def abort(cls,path,value):
            if mode=='crash-published':publish(path,value)
            # A synthetic process-abort exception, not a hard kill or power loss.
            # No compensation/row completion is run. Bootstrap keeps its guard
            # finally and the outer Host still proves process-tree return.
            raise KeyboardInterrupt('synthetic reservation crash')
        RequestBudget._publish=classmethod(abort)
    elif mode=='unknown-commit':
        base=_SourceAuthority._base
        calls=[]
        def unknown(cls):
            global fault_reached
            calls.append(True);base()
            if len(calls)==2:
                fault_reached=True
                raise OSError('synthetic commit result UNKNOWN')
        _SourceAuthority._base=classmethod(unknown)
    phase='reserve'
    token=TrialExecutionApproval.synthetic(config,spec,source=source)
    phase='launch'
    launch=PersonalLocalRealTrialLaunch.from_approval(token)
    assert launch.admitted()
except KeyboardInterrupt:
    Path(output_file).write_text(json.dumps(dict(status='ABORTED',phase=phase)))
    raise SystemExit(70)
except (ValueError,OSError):
    result=dict(status='REFUSED',phase=phase)
    if mode=='unknown-commit':result['fault_reached']=fault_reached
    Path(output_file).write_text(json.dumps(result))
    raise SystemExit(7)
Path(output_file).write_text(json.dumps(dict(status='ISSUED',phase=phase)))
