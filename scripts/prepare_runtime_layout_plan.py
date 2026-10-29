"""Offline authoring only. Runtime execution stays in the existing coordinator.

stdin is the previously saved public final plan. Only fixed repository source
is hashed here; installed runtime/bootstrap pins remain prior expected values.
"""
import argparse
import hashlib
import json
from pathlib import Path
import re
import sys

REPO=Path('C:/onseiAi/Puella-Partner')
PYTHON=Path('C:/Users/aotog/AppData/Roaming/uv/python/cpython-3.10.20-windows-x86_64-none/python.exe')
BOOTSTRAP=(
    'scripts/run_real_tts_first_trial.py','scripts/prepare_runtime_layout_plan.py',
    'app/smoke/tts_first_trial_coordinator.py','app/smoke/tts_runtime_inputs.py','app/smoke/tts_runtime_layout.py',
    'app/smoke/tts_entry_assets.py','app/smoke/tts_source_pin.py','app/smoke/stage_b_dependencies.py',
    'app/smoke/paths.py','app/services/fresh_private_directory.py','app/services/emergency_files.py',
)
RUNTIME=((str(PYTHON),'f6b63c94be28804775ed65c067c51fa0c076d35fb091ebca04841252a2201ea5'),
         (str(PYTHON.parent/'python310.dll'),'0aca066bafb92dac1b0d301dfe38e9f7aec75e1d5fb580b01e2b912b8bc4fba2'))


def command(manifest, sha, recipe, launch, *, saving):
    entry=REPO/'scripts/run_real_tts_first_trial.py'
    argv=[str(PYTHON),'-I','-S','-B',str(entry),*(['--save-recipe'] if saving else []),str(launch)]
    # All fixed paths here contain no spaces/metacharacters. CMD supplies only
    # native binary stdin redirection; no .bat/.ps1, evaluated text or pipeline.
    if not all(re.fullmatch(r'[A-Za-z0-9_:\\.-]+',v) for v in (*argv,str(recipe))):raise ValueError('fixed command token refused')
    call=("& 'C:\\Windows\\System32\\cmd.exe' /d /c '"+' '.join(argv)+' < '+str(recipe)+"'") if saving else (
        "& '"+str(PYTHON)+"' -I -S -B '"+str(entry)+"' '"+str(launch)+"'")
    return f'''& {{
  $ErrorActionPreference='Stop'; $readBudget=[long[]]@(0)
  if ($PSVersionTable.PSVersion.Major -ne 5 -or $PSVersionTable.PSVersion.Minor -ne 1 -or $Host.Name -cne 'ConsoleHost' -or -not [Environment]::Is64BitProcess) {{ throw 'STOP_NO_RETRY: host' }}
  $manifest='{manifest}'
  for ($path=$manifest; $path; $path=[IO.Path]::GetDirectoryName($path)) {{
    if ((Get-Item -LiteralPath $path -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) {{ throw 'STOP_NO_RETRY: manifest reparse' }}
  }}
  $size=(Get-Item -LiteralPath $manifest -Force).Length; $readBudget[0]+=$size*2
  if ($size -gt 1MB -or (Get-FileHash -LiteralPath $manifest -Algorithm SHA256).Hash.ToLowerInvariant() -cne '{sha}') {{ throw 'STOP_NO_RETRY: manifest' }}
  $fixed=Get-Content -LiteralPath $manifest -Raw | ConvertFrom-Json
  $check={{
    for ($path=$manifest; $path; $path=[IO.Path]::GetDirectoryName($path)) {{
      if ((Get-Item -LiteralPath $path -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) {{ throw 'STOP_NO_RETRY: manifest reparse' }}
    }}
    $size=(Get-Item -LiteralPath $manifest -Force).Length; $readBudget[0]+=$size
    if ($size -gt 1MB -or $readBudget[0] -gt 128MB -or (Get-FileHash -LiteralPath $manifest -Algorithm SHA256).Hash.ToLowerInvariant() -cne '{sha}') {{ throw 'STOP_NO_RETRY: manifest' }}
    foreach ($pin in @($fixed.bootstrap)+@($fixed.artifacts | Where-Object {{ $_.name -ceq '{recipe.name}' }})) {{
      for ($path=$pin.path; $path; $path=[IO.Path]::GetDirectoryName($path)) {{
        if ((Get-Item -LiteralPath $path -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) {{ throw 'STOP_NO_RETRY: reparse' }}
      }}
      $size=(Get-Item -LiteralPath $pin.path -Force).Length; $readBudget[0]+=$size
      if ($size -gt 16MB -or $readBudget[0] -gt 128MB -or (Get-FileHash -LiteralPath $pin.path -Algorithm SHA256).Hash.ToLowerInvariant() -cne $pin.sha256) {{ throw 'STOP_NO_RETRY: pin' }}
    }}
  }}
  & $check
  $code=$null
  try {{
    {call}
    $code=$LASTEXITCODE
  }} finally {{ & $check }}
  if ($code -ne 0) {{ throw 'STOP_NO_RETRY: native exit' }}
}}
'''


def build(plan,source,commit,out,layout_id,inputs_id,read_hash):
    from app.smoke import tts_runtime_layout as layout
    from app.smoke.tts_source_pin import slot_span
    canonical=layout.inputs.canonical
    if not re.fullmatch('[0-9a-f]{40}',commit) or slot_span(source)[2] is not None:raise ValueError('fixed CLOSED baseline required')
    pin=dict(path=str(REPO/'app/smoke/tts_real_entry.py'),role='source',kind='raw',size=len(source),sha256=hashlib.sha256(source).hexdigest())
    value=layout.recipes(plan,pin,layout_id=layout_id,inputs_id=inputs_id)
    documents={
        'layout-recipe.json':canonical(value['layout_recipe']),
        'inputs-recipe.json':canonical(value['inputs_recipe']),
        'parent-copy-map.json':canonical(dict(files=value['copy_map'],directories=value['directories'],status='UNAPPROVED')),
        'scope-summary.json':canonical(dict(value['counts'],parent=952,worker=10204,plan_sha256=layout.inputs.PLAN_SHA256,
            status='UNAPPROVED',admission=False,real_tts='NO_GO')),
    }
    bootstrap=[dict(path=str(REPO/p),sha256=read_hash(p)) for p in (*BOOTSTRAP,'app/smoke/tts_real_entry.py')]
    bootstrap.extend(dict(path=p,sha256=h) for p,h in RUNTIME)
    if not all(layout.inputs.digest(row['sha256']) for row in bootstrap):raise ValueError('fixed code pin refused')
    manifest=dict(version='puella-runtime-preparation-plan-v1',commit=commit,
        branch='codex/current-v2-bounded-real-llm-prep',origin='https://github.com/aotogonov15-dotcom/Puella-Partner.git',
        bootstrap=bootstrap,artifacts=[dict(name=n,path=str(out/n),sha256=hashlib.sha256(raw).hexdigest()) for n,raw in documents.items()],
        runtime_pins='prior-expected-values-not-newly-measured',status='UNAPPROVED',admission=False,real_tts='NO_GO')
    documents['manifest.json']=canonical(manifest)
    manifest_sha=hashlib.sha256(documents['manifest.json']).hexdigest()
    for prefix,key in (('layout','layout_recipe'),('inputs','inputs_recipe')):
        for suffix,saving in (('start',False),('save',True)):
            name=prefix+'-'+suffix+'-command.txt'
            documents[name]=command(out/'manifest.json',manifest_sha,out/(prefix+'-recipe.json'),
                                    Path(value[key]['launch_directory']),saving=saving).encode()
    record=dict(commit=commit,manifest_sha256=manifest_sha,counts=value['counts'],executed=False,
        commands={n:hashlib.sha256(raw).hexdigest() for n,raw in documents.items() if n.endswith('-command.txt')},
        launch_directories=[value[k]['launch_directory'] for k in ('layout_recipe','inputs_recipe')],
        parent_directory=str(layout.inputs.PARENT),source='CLOSED',admission=False,real_tts='NO_GO')
    command_pins='\n'.join(name+' SHA256 '+sha for name,sha in record['commands'].items())
    approval=f'''実TTS最終runtime配置・候補資料化 — 本人承認申請案（未承認・未実行）

対象commit {commit}
manifest SHA256 {manifest_sha}
{command_pins}
固定scope/plan SHA256 {layout.inputs.PLAN_SHA256}

本人の通常・非管理者・非AppContainer・64bit Windows PowerShell5.1 ConsoleHostの2 windowで実施する案です。
layout-start/layout-save、inputs-start/inputs-saveの各固定全文を変更せず各最大1回、合計4 entry呼出しまで。
2 creatorは既存coordinator、2保存entryは同じscriptの--save-recipeです。
保存entryは固定C:\\Windows\\System32\\cmd.exe /d /cをbinary stdinのfile redirectionだけに使います。
PS text pipeline、.ps1/.bat、ExecutionPolicy変更、Bypass/IEX/EncodedCommand、Codex代行は含みません。

A: {record['launch_directories'][0]}
操作前にTと両Launchの不存在、Tのvolume空き1GiB+64MiB以上をread-only確認し、不足/不一致なら起動せずSTOPします。
parent-copy-map.jsonのexact56 public sourceだけをS\\PySide6/shiboken6から読み、
{layout.inputs.PARENT} のexact56 targetへ排他copy・fsync・別HANDLE readbackします。
Tを含む13directoryを新規private DACL付きで作成・保持し、既存S/P/package/環境/ACLを変更しません。
最大56file、個別256MiB、write1GiB、source+readback2GiB、cooperative900秒、receipt1MiB。
source hashとtarget一致は転送確認だけで、信頼pinとして承認しません。

Aの公開結果RUNTIME_PARENT_LAYOUT_CANDIDATE/outer_returned=true、exit0、通常prompt復帰と、
保存receipt/Git/保護pin/source CLOSEDをCodexがread-only照合した後だけBへ進みます。
それ以外ではBを起動しません。同一承認による自動実行や自動再試行はありません。

B: {record['launch_directories'][1]}
inputs-recipe.jsonに固定したparent952/Worker10204、unique10346 target、直接169 directoryを読みます。
最大15000file、個別2GiB、read16GiB、60000entry、PE250000 reads/128MiB、result128MiB、cooperative900秒。
固定native/METADATA directory名だけを列挙し、新規名の本文やsubtreeを追加しません。

共通: canonical Python/stdlibと既存Windows custody APIのみをbootstrapに使います。
固定Python exe/python310.dllの期待SHAは既存保存値であり、command前後のhash照合が必要です。
manifest1MiB以下、pin個別16MiB・各command前後合計128MiB以内。Git/remote/保護状態の前後照合は外側のread-only確認です。
Git内強制guardや固定本人SID binding、独立VerificationHost、Job停止監督を提供するものではありません。
現current-user private Launch/ACL、source known pin、same-HANDLE read、既存UNKNOWN保持を使います。
900秒はcooperative期限で、同期I/OやUNKNOWN保持の強制終了保証ではありません。

事前拒否・非zero・失敗・取消・TIMEOUT・UNKNOWNは当該単回枠を消費済みとし、後続へ進みません。
部分T/Launch/file/Evidenceを保全し、再試行・再保存・修復・削除・別root・追加kill・枠補充をしません。
旧01/02の枠・owner認可・起動手順を流用しません。
既存SQLite145行差分、untracked5、旧Evidence/保護pin、remote、source CLOSEDを保持します。

候補DLL/MLの試験load、GPU/TTS、model/reference操作、download/通信、source activation/reseal、Git変更は禁止。
追加の本人SID独立取得・固定記録、追加診断/Host、全AST検査も含みません。
既存WindowsPrivacyがprivate ACL作成・検査のため内部でcurrent-user SIDを用いることは既存のままです。SIDは表示/記録しません。
両結果はUNREVIEWED/admission=false/real_tts=NO_GOです。
ledger/record/通常recipeの制御file固定、資産25copy、権利判断と実TTS試験は別の具体bytes/条件の承認を必要とします。
詳細契約: docs/real-tts-final-runtime-preparation.md
'''
    documents['approval-request.txt']=approval.encode()
    record['approval_sha256']=hashlib.sha256(documents['approval-request.txt']).hexdigest()
    documents['freeze-record.json']=canonical(record)
    return documents,record


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--prepare-only',type=Path,required=True)
    parser.add_argument('--commit',required=True)
    parser.add_argument('--layout-id',required=True)
    parser.add_argument('--inputs-id',required=True)
    args=parser.parse_args()
    out=args.prepare_only.absolute()
    if out.parent!=REPO/'outputs' or not out.name.startswith('runtime-final-preparation-plan'):raise ValueError('fixed fresh plan output required')
    from stat import S_ISLNK
    for path in (out,*out.parents):
        if path.exists():
            facts=path.lstat()
            if S_ISLNK(facts.st_mode) or getattr(facts,'st_file_attributes',0)&0x400:raise ValueError('plan reparse refused')
    out.mkdir();fixtures=out/'fixtures';fixtures.mkdir()
    import os
    os.environ.update(PUELLA_NATIVE_TEST_ROOT=str(out),PUELLA_NATIVE_FIXTURE_ROOT=str(fixtures))
    sys.path.insert(0,str(REPO));sys.path.insert(0,str(REPO/'scripts'))
    from native_test_guard import NativeTestGuard
    guard=NativeTestGuard(out);guard.install()
    raw=sys.stdin.buffer.read(16*1024**2+1)
    if len(raw)>16*1024**2:raise ValueError('saved plan bound')
    source=(REPO/'app/smoke/tts_real_entry.py').read_bytes()
    documents,record=build(json.loads(raw),source,args.commit,out,args.layout_id,args.inputs_id,
                           lambda name:hashlib.sha256((REPO/name).read_bytes()).hexdigest())
    for name,data in documents.items():
        with (out/name).open('xb') as stream:stream.write(data)
    guard.record('finished',violations=len(guard.violations))
    if guard.violations:raise ValueError('offline preparation guard refused')
    print(json.dumps(dict(status='PREPARED_NOT_EXECUTED',**record['counts'])),flush=True)


if __name__=='__main__':raise SystemExit(main())
