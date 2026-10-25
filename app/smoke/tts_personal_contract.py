"""Sony-only personal trial decision; no license assertion/execution authority.

Pure metadata/expected bytes. Existing pin/file custody performs physical reads.
Real records stay local; no credential, asset access, new ledger or source gate.
"""
import hashlib
from pathlib import Path

SCOPE = 'personal-local-real-tts-first'
SONY_REVISION = 'a1c4d021905e0dc5b24be5f68db5fc4dba410ee1'
SONY_NAMES = ('dec_c.ckpt','dec_m_0.ckpt','enc_c.ckpt','hparams.yaml')


def personal_conditions(plan):
    return dict(license_status='UNKNOWN',prohibition_status='NOT_CONFIRMED',
                sony_revision=SONY_REVISION,purpose='personal-local-only',
                single_user_pc=True,publish=False,share=False,distribute=False,sell=False,
                decision='accept-limited-technical-trial-risk',
                record=str(Path(plan['root'])/'licenses/personal-local-decision.json'))


def record_documents(plan):
    """No self-reference: only immutable target pins and shared scope fields.

    The source-owned plan pins both full documents. Neither file can authorize
    launch or substitute the independently checked reference rights record.
    """
    from app.smoke.tts_real_entry import canonical
    root=Path(plan['root'])
    sony=root/'Models/44_1_khz/73999_iteration'
    pins={Path(p['path']):p for p in plan['files']}
    targets=[dict(filename=name,size=pins[sony/name]['size'],sha256=pins[sony/name]['sha256']) for name in SONY_NAMES]
    facts=dict(version=1,repo='Sony/SilentCipher',revision=SONY_REVISION,files=targets,
               license_status='UNKNOWN',prohibition_status='NOT_CONFIRMED')
    facts_bytes=canonical(facts)
    binding={k:plan[k] for k in ('scope','commit','root','evidence','started_utc','expires_utc','limits','gpu','voice','text_sha256')}
    reference=pins[Path(plan['voice']['reference'])]
    reference_rights=pins[Path(plan['rights_records']['reference'])]
    binding['reference_pin']={k:reference[k] for k in ('path','size','sha256')}
    binding['reference_rights_pin']={k:reference_rights[k] for k in ('path','size','sha256')}
    decision=dict(version=1,conditions=personal_conditions(plan),target=binding,
                  sony_facts_sha256=hashlib.sha256(facts_bytes).hexdigest(),
                  is_license=False,is_execution_authorization=False)
    return {root/'licenses/sony-license-facts.json':facts_bytes,
            root/'licenses/personal-local-decision.json':canonical(decision)}


def validate_personal(plan):
    from app.smoke.tts_real_entry import canonical
    if plan['scope']!=SCOPE or canonical(plan['personal_local'])!=canonical(personal_conditions(plan)):
        raise ValueError('personal local decision conditions unavailable')
    facts=Path(plan['root'])/'licenses/sony-license-facts.json'
    decision=Path(plan['root'])/'licenses/personal-local-decision.json'
    # Facts, operator decision and reference rights may never masquerade as
    # each other. A Sony decision cannot make reference rights confirmed.
    if (Path(plan['rights_records']['sony'])!=facts
            or Path(plan['rights_records']['reference']) in {facts,decision}):
        raise ValueError('independent rights records required')
    pins={Path(p['path']):p for p in plan['files']}
    module=Path(plan['repo'])/'app/smoke/tts_personal_contract.py'
    code=pins.get(module)
    if code is None or code['role']!='source' or code['kind']!='raw':
        raise ValueError('personal contract source pin required')
    try:documents=record_documents(plan)
    except KeyError:raise ValueError('personal target pin incomplete') from None
    for path,data in documents.items():
        item=pins.get(path)
        if (item is None or item['role']!='notice' or item['kind']!='raw'
                or type(item['size']) is not int or item['size']!=len(data)
                or item['sha256']!=hashlib.sha256(data).hexdigest()):
            raise ValueError('personal decision or facts pin mismatch')
