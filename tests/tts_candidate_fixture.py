"""Shared synthetic plan factory; stdlib/application metadata only, no Qt."""
import hashlib
from pathlib import Path
from app.smoke.tts_real_entry import canonical


def synthetic_bytes(asset):
    if asset.filename=='tokenizer_config.json':return b'{"tokenizer_class":"PreTrainedTokenizerFast"}'
    if asset.filename=='tokenizer.json':return b'{}'
    return b'synthetic-'+asset.role.encode()


def candidate(tmp_path):
    root=tmp_path/'root'; root.mkdir(); (root/'worker').mkdir(); (root/'assets').mkdir()
    pins=[]
    roles=['interpreter','entry','source','dependency','dll','notice']
    for role in roles:
        path=root/'licenses/rights.txt' if role=='notice' else root/'repo/app/smoke/worker_bootstrap.py' if role=='entry' else root/role
        path.parent.mkdir(parents=True,exist_ok=True)
        path.write_bytes(b'synthetic-'+role.encode())
        pins.append(dict(role=role,path=str(path),size=path.stat().st_size,sha256=hashlib.sha256(path.read_bytes()).hexdigest(),kind='raw'))
    source=root/'repo/app/smoke/tts_real_entry.py'
    source.write_bytes(b'"""Synthetic source fixture only."""\n_APPROVED_REAL_PIN = None\n')
    pins.append(dict(role='source',path=str(source),size=source.stat().st_size,sha256=hashlib.sha256(source.read_bytes()).hexdigest(),kind='seal'))
    from app.smoke.tts_entry_assets import PUBLIC_ASSETS
    assets={root/'cache/hf/hub'/a.relative:(a.role,synthetic_bytes(a)) for a in PUBLIC_ASSETS}
    assets.update({root/'cache/hf/hub'/a.relative.parts[0]/'refs/main':('hub_ref',a.revision.encode()) for a in PUBLIC_ASSETS})
    assets.update({root/'Models/44_1_khz/73999_iteration'/n:('sony',b'synthetic-sony') for n in ('enc_c.ckpt','dec_c.ckpt','dec_m_0.ckpt','hparams.yaml')})
    assets[root/'assets/reference.wav']=('reference',b'synthetic-reference')
    for path,(role,data) in assets.items():
        path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(data)
        pins.append(dict(role=role,path=str(path),size=len(data),sha256=hashlib.sha256(data).hexdigest(),kind='raw'))
    entry=str(root/'repo/app/smoke/worker_bootstrap.py')
    plan=dict(version=3,scope='real-tts-first',started_utc='2020-01-01T00:00:00Z',expires_utc='2020-01-01T01:00:00Z',
              commit='1'*40,root=str(root),evidence=str(tmp_path/'evidence'),interpreter=str(root/'interpreter'),entry=entry,
              argv=['-I','-S','-B',entry,'--reviewed-real',str(root),str(root/'real-tts-pin.json')],cwd=str(root/'worker'),files=pins,
              pin=str(root/'real-tts-pin.json'),repo=str(root/'repo'),upstream=str(root/'upstream'),site_packages=str(root/'site-packages'),
              text_sha256=hashlib.sha256(b'synthetic').hexdigest(),
              gpu=dict(device='cuda:0',precision='bf16'),voice=dict(reference=str(root/'assets/reference.wav'),settings={},lora=None),
              rights={k:True for k in ['base','codec','tokenizer','sony','reference']},
              rights_records={k:str(root/'licenses/rights.txt') for k in ['base','codec','tokenizer','sony','reference']},
              limits={k:1 for k in ['worker','runtime','preload','claim','prepare','generate','play']},
              timeouts=dict(start=10000,preload=600000,claim=600000,prepare=600000,generate=600000,shutdown=2000,kill=1000,cleanup=10000,drain=2000),
              activation_diff='synthetic reviewed activation',reseal_diff='synthetic reviewed reseal')
    plan['limits'].update(api=0,credential=0)
    plan['environment']={k:str(root/v) for k,v in dict(HOME='home',USERPROFILE='home',TEMP='tmp',TMP='tmp',HF_HOME='cache/hf',TORCH_HOME='cache/torch',NUMBA_CACHE_DIR='cache/numba').items()}
    plan['environment'].update(HF_HUB_OFFLINE='1',TRANSFORMERS_OFFLINE='1',HF_HUB_DISABLE_TELEMETRY='1',SystemRoot=str(tmp_path/'synthetic-os'),WINDIR=str(tmp_path/'synthetic-os'),PATH=str(tmp_path/'synthetic-os/System32'))
    for name in ('cache/torch','cache/numba'):(root/name).mkdir(parents=True)
    for name in ('home','tmp','upstream','site-packages'):(root/name).mkdir(parents=True,exist_ok=True)
    (tmp_path/'evidence').mkdir()
    (tmp_path/'synthetic-os/System32').mkdir(parents=True)
    from app.smoke.tts_source_pin import transitions
    plan['activation_diff'],plan['reseal_diff']=transitions(plan)
    Path(plan['pin']).write_bytes(canonical(plan))
    return plan
