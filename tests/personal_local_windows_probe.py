"""Fixed fixture-only participant in the existing supervised test host."""
import json
from pathlib import Path
import sys
from test_personal_local_windows import os_environment,COMMIT,ID
from app.services.personal_local_consent import ConsentNamespace,ConsentSubject,ConsentSession
from app.services.personal_local_trial import PersonalLocalRealTrialConfig,canonical
from app.services.personal_local_authority import parse_spec

local,incoming,output=map(Path,sys.argv[1:])
try:
    raw=json.loads(incoming.read_bytes());config=PersonalLocalRealTrialConfig.from_bytes(canonical(raw['config']))
    spec=parse_spec(raw['spec']);env,_=os_environment(local)
    namespace=ConsentNamespace.reopen_fixture(env)
    subject=ConsentSubject.capture_fixture(config,spec,namespace,approved_commit=COMMIT,approval_id=ID)
    launch=ConsentSession.begin_fixture(subject,namespace).confirm_fixture().issue_fake(config,spec)
    if not launch.admitted():raise ValueError('not admitted')
except (ValueError,OSError):
    output.write_bytes(b'{"status":"REFUSED"}');raise SystemExit(7)
output.write_bytes(b'{"status":"ISSUED"}')
