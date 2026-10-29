"""Prepare a fresh, non-executing approval bundle from saved public input.

stdin: {scope: saved scope object, wrapper: previously reviewed public wrapper}.
Only repository source/protection hashes are refreshed; installed runtime and
private DB/voice/model bodies are never opened by this preparer.
"""
import argparse
import hashlib
import json
from pathlib import Path
import re
import sys


def prepare(bundle, out, commit, *, initialized=False):
    from app.smoke.tts_final_scope import compile_scope
    from app.smoke.tts_bounded_runtime import validate_modules, validate_dll_bindings
    from scripts import trusted_runtime_preflight as collector
    repo=Path(__file__).resolve().parents[1]
    if not re.fullmatch('[0-9a-f]{40}',commit):raise ValueError('exact local commit required')
    if out.parent!=repo/'outputs' or not out.name.startswith('final-runtime-preflight-plan') or (out.exists() and not initialized):
        raise ValueError('fresh fixed preparation output required')
    if (hashlib.sha256(collector.canonical(bundle['scope'])).hexdigest()!=
            'd1845f03b929ab1d7bce4e085f8d6269fd732275a19125fd95404ab6e5c3631b'
            or hashlib.sha256(bundle['wrapper'].encode()).hexdigest()!=
            '1419df5a8823af5a3ddbde6504685ab8ab3cdfc74597fc2f52b7f988157bf57b'):
        raise ValueError('saved public preparation baseline mismatch')
    plan=compile_scope(bundle['scope'])
    for profile,definition in plan['profiles'].items():
        if definition['missing_required_modules']:raise ValueError('required module absent from saved scope')
        pins={Path(r['target']):dict(role='interpreter' if Path(r['target'])==collector.PYTHON else 'dependency')
              for r in definition['inputs']}
        searches={(kind,Path(p)) for kind,paths in definition['searches'].items() for p in paths}
        validate_modules(definition['modules'],pins,searches)
        native={p for p in pins if p.suffix.lower() in {'.dll','.pyd','.exe'}}
        validate_dll_bindings(definition['dll_bindings'],pins,native,definition['modules'],searches)
    scope=plan['observation_scope']
    # Collector safety/bootstrap is always an explicit public input, even when
    # it is not part of the product's module map.
    for profile in scope['profiles']:
        rows={row['path']:row for row in scope['profiles'][profile]}
        for path in collector.BOOTSTRAP:rows.setdefault(str(path),dict(path=str(path),reason='fixed public collector bootstrap'))
        scope['profiles'][profile]=sorted(rows.values(),key=lambda r:r['path'])
    paths={Path(r['path']) for rows in scope['profiles'].values() for r in rows}
    scope['census_directories']=sorted(str(p) for p in {p.parent for p in paths if p not in collector.OS_FILES and
        (p.suffix.lower() in {'.exe','.dll','.pyd'} or p.name=='METADATA')})
    raw=collector.canonical(scope);scope_hash=hashlib.sha256(raw).hexdigest()
    collector.validate_scope(raw,scope_hash)
    if len(paths)>15000:raise ValueError('bounded read count exceeded')
    text=bundle['wrapper']
    match=re.search(r'    \$filePins = @\(.*?\n    \)\n    function Assert-FilePins',text,re.S)
    if match is None:raise ValueError('reviewed wrapper structure missing')
    prior=re.findall(r"@\('([^']+)','([0-9a-f]{64})'\)",match.group())
    # Preserve known-untracked hashes from old evidence, never re-read their DB
    # bodies. Refresh only tracked public code + the two allowed changed sources.
    protected=[row for row in prior if row[0].startswith('%SystemDrive%/') or row[0]=='scripts/phase_d_prepare_local_manifest.py']
    if len(protected)!=5:raise ValueError('protected baseline missing')
    sources={p.relative_to(repo).as_posix() for p in paths if p.is_relative_to(repo)}
    sources.update({'scripts/sqlite_observer_native.py','tests/test_sqlite_loader_observer.py'})
    pins=protected+[(name,hashlib.sha256((repo/name).read_bytes()).hexdigest()) for name in sorted(sources)]
    pins.extend([('outputs/final-runtime-preflight-plan01/scope.json',scope_hash)])
    plan_bytes=collector.canonical(plan);plan_hash=hashlib.sha256(plan_bytes).hexdigest()
    pins.append(('outputs/final-runtime-preflight-plan01/runtime-plan.json',plan_hash))
    replacement='    $filePins = @(\n'+',\n'.join("        @('%s','%s')"%row for row in pins)+'\n    )\n    function Assert-FilePins'
    text=text[:match.start()]+replacement+text[match.end():]
    text=re.sub(r"\$expected = '[0-9a-f]{40}'",f"$expected = '{commit}'",text,count=1)
    old_scope=re.search(r'--scope-sha256 ([0-9a-f]{64})',text).group(1)
    text=text.replace(old_scope,scope_hash)
    text=text.replace('outputs\\trusted-runtime-preflight-01','outputs\\public-runtime-bounded-01')
    text=text.replace('--execute-public-preflight','--execute-bounded-preflight')
    text=text.replace('UNREVIEWED_PUBLIC_RUNTIME_CANDIDATE','UNREVIEWED_BOUNDED_RUNTIME_CANDIDATE')
    # The old source, output, scope and execution flag must all be replaced.
    if '--execute-public-preflight' in text or 'outputs\\trusted-runtime-preflight-01' in text:
        raise ValueError('old execution slot survived')
    if not initialized:out.mkdir()
    for name in ('scope.json','runtime-plan.json','run-approved.ps1','start-command.txt','freeze-record.json','approval-request.txt'):
        if (out/name).exists():raise ValueError('preparation artifact already exists')
    (out/'scope.json').write_bytes(raw);(out/'runtime-plan.json').write_bytes(plan_bytes)
    (out/'run-approved.ps1').write_text(text,encoding='utf-8',newline='\n')
    procedure_hash=hashlib.sha256(text.encode()).hexdigest()
    script=str(repo/'outputs/final-runtime-preflight-plan01/run-approved.ps1')
    command="& { $p='%s'; if ((Get-FileHash -LiteralPath $p -Algorithm SHA256).Hash.ToLowerInvariant() -cne '%s') { throw 'STOP: launcher hash' }; & $p }"%(script,procedure_hash)
    (out/'start-command.txt').write_text(command+'\n',encoding='utf-8')
    record=dict(commit=commit,scope_sha256=scope_hash,plan_sha256=plan_hash,procedure_sha256=procedure_hash,
        unique_files=len(paths),profiles={k:len(v) for k,v in scope['profiles'].items()},
        directories=len(scope['census_directories']),executed=False,source='CLOSED',
        limits=dict(files=15000,file_bytes=2*1024**3,body_read_bytes=16*1024**3,names=60000,
                    pe_reads=250000,pe_bytes=128*1024**2,result_bytes=128*1024**2,seconds=900,cleanup_seconds=10))
    (out/'freeze-record.json').write_bytes(collector.canonical(record))
    approval=f'''公開runtime限定現物照合 — 承認申請案（未承認・未実行）

対象commit {commit}、scope SHA256 {scope_hash}、runtime-plan SHA256 {plan_hash}、
run-approved.ps1 SHA256 {procedure_hash} を固定します。
本人の通常・非管理者Windows PowerShell 5.1 ConsoleHostから、start-command.txtの短い固定指示を最大1回だけ実行する案です。
ExecutionPolicy変更、Bypass、Invoke-Expression、Codex代行、旧枠/旧手順の再利用は含みません。policyで拒否されればSTOPします。

固定scopeは親{record['profiles']['parent']}／Worker{record['profiles']['worker']}、unique {len(paths)} public files、
直接census {record['directories']} directoriesです。全AST台帳は取得しません。hash/同一HANDLE identity/PE、選択metadata Name/Version、
固定directory名、Python version/OS buildを候補として記録します。新規名の本文は読みません。
最大15,000 files、個別2GiB、hash/解析再読16GiB、列挙60,000 entries、PE250,000 reads/128MiB、result128MiBです。
固定Python/collector bootstrap、scope/source/保護pinと前後hash、token確認は固定wrapperの明示範囲に限ります。
既存VerificationHostによるchild1回、900秒＋回収10秒、期限時の既存Job containmentを使用します。
帰還UNKNOWNでは10秒を超えて保持し得ます。外側active0を内側exact帰還の代わりにしません。

書込先は C:\\onseiAi\\Puella-Partner\\outputs\\public-runtime-bounded-01 配下のみ。
実DLL試験ロード、ML import/preload、GPU/TTS、model/reference/credential、外部通信/download、環境/ACL変更、
配置分離/copy、source activation、実Trial、Git変更は承認に含みません。
親VC runtime10群は固定source/将来targetを計画済みですが、現在配置での実TTS admissionはBLOCKEDです。
元のhash/identityを将来copy先へ転用しません。取得成功はtrust record完成や実TTS GOではありません。
source CLOSED、Sony許諾UNKNOWN、透かし必須、旧Evidence/SQLite差分/untracked5件を維持します。
失敗/不一致/TIMEOUT/UNKNOWN/未完成EvidenceではSTOPし、再試行/修復/枠補充/強制終了を行いません。
取得後は保存Evidenceだけを読み取り評価します。ABI/native内部/既ロードimageはUNKNOWNのままです。
'''
    (out/'approval-request.txt').write_text(approval,encoding='utf-8')
    return record


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--prepare-only',required=True);parser.add_argument('--commit',required=True)
    args=parser.parse_args();repo=Path(__file__).resolve().parents[1];out=Path(args.prepare_only).absolute()
    if out.parent!=repo/'outputs' or not out.name.startswith('final-runtime-preflight-plan'):
        raise ValueError('fixed repository artifact path required')
    if any(p.is_symlink() or getattr(p.lstat(),'st_file_attributes',0)&0x400 for p in out.parents):
        raise ValueError('preparation ancestor reparse refused')
    # Only generated plan artifacts are writable. Test/runtime guard is active
    # before application imports; saved protected evidence arrives via stdin.
    if out.exists():raise ValueError('fresh build evidence required')
    out.mkdir();fixtures=out/'fixtures';fixtures.mkdir()
    import os
    os.environ.update(PUELLA_NATIVE_TEST_ROOT=str(out),PUELLA_NATIVE_FIXTURE_ROOT=str(fixtures))
    sys.path.insert(0,str(repo));sys.path.insert(0,str(repo/'scripts'))
    from native_test_guard import NativeTestGuard
    guard=NativeTestGuard(out)
    guard.install()
    data=sys.stdin.buffer.read(16*1024**2+1)
    if len(data)>16*1024**2:raise ValueError('saved preparation input exceeded')
    result=prepare(json.loads(data),out,args.commit,initialized=True)
    guard.record('finished',violations=len(guard.violations))
    if guard.violations:raise ValueError('preparation guard refused')
    print(json.dumps(result),flush=True)


if __name__=='__main__':raise SystemExit(main())
