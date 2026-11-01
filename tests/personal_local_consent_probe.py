"""Guarded child: synthetic observer/human and existing durable source only."""
import json
from pathlib import Path
import sys

from app.services.personal_local_consent import ConsentNamespace,ConsentSubject,ConsentSession
from app.services.personal_local_authority import parse_spec
from app.services.personal_local_trial import PersonalLocalRealTrialConfig,canonical
from test_personal_local_consent import environment,COMMIT,ID

local,input_file,output_file=sys.argv[1:]
try:
    data=json.loads(Path(input_file).read_bytes())
    config=PersonalLocalRealTrialConfig.from_bytes(canonical(data['config']))
    spec=parse_spec(data['spec'])
    env=environment(Path(local))
    ns=ConsentNamespace.reopen_fixture(env)
    subject=ConsentSubject.capture_fixture(config,spec,ns,approved_commit=COMMIT,approval_id=ID)
    receipt=ConsentSession.begin_fixture(subject,ns).confirm_fixture()
    launch=receipt.issue_fake(config,spec)
    assert launch.admitted()
except (ValueError,OSError):
    Path(output_file).write_text('{"status":"REFUSED"}')
    raise SystemExit(7)
Path(output_file).write_text('{"status":"ISSUED"}')
