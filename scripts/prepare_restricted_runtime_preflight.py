"""Prepare the NON-EXECUTABLE 02 proposal from frozen public input on stdin.

No runtime/identity acquisition. Owner authorization is deliberately absent.
Final actual authorization and its command require a later explicit approval.
"""
import hashlib
import json
from pathlib import Path
import re
import sys


def build(data, commit, source_hash):
    from scripts import restricted_runtime_preflight as entry
    require = entry.require
    require(type(commit) is str and len(commit) == 40 and all(c in '0123456789abcdef' for c in commit))
    scope = entry.canonical(data['scope'])
    plan = entry.canonical(data['plan'])
    wrapper = data['wrapper']
    require(entry.digest(scope) == entry.SCOPE_SHA and entry.digest(plan) == entry.PLAN_SHA
            and entry.digest(wrapper.encode()) == entry.OLD_SHA)
    prior = re.findall(r"@\('([^']+)','([0-9a-f]{64})'\)", wrapper)
    require(len(prior) == 134)
    pins = {}
    protected = set(entry.ALLOWED) | set(entry.CHANGED)
    for name, old_hash in prior:
        if name.startswith('outputs/'):
            continue
        pins[name] = old_hash if name in protected else source_hash(name)
    require(protected <= pins.keys())
    for name in ('scripts/restricted_runtime_preflight.py', 'scripts/prepare_restricted_runtime_preflight.py'):
        pins[name] = source_hash(name)
    pins['outputs/restricted-runtime-preflight-plan02/scope.json'] = entry.SCOPE_SHA
    pins['outputs/restricted-runtime-preflight-plan02/runtime-plan.json'] = entry.PLAN_SHA
    pins['outputs/final-runtime-preflight-plan01/run-approved.ps1'] = entry.OLD_SHA
    entry_sha = pins['scripts/restricted_runtime_preflight.py']
    manifest = dict(version='restricted-public-preflight02-v1', commit=commit,
                    entry_sha256=entry_sha, pins=sorted([name, value] for name, value in pins.items()))
    raw = entry.canonical(manifest)
    manifest_sha = entry.digest(raw)
    entry.validate_manifest(raw, manifest_sha, entry_sha)
    authorization = dict(version='public-preflight02-owner-v1', owner_sid_sha256=None,
                         manifest_sha256=manifest_sha, entry_sha256=entry_sha)
    # No valid owner record or executable command is manufactured in this Task.
    command = "throw 'NO_GO: owner authorization is unset; no real execution is approved.'\n"
    fixed = list(entry.RUNTIME)+[(str(entry.ENTRY), entry_sha), (str(entry.BUNDLE/'launch.json'), manifest_sha)]
    rows = ',\n'.join("    @('%s','%s')" % row for row in fixed)
    template = f"""& {{
  $ownerAuthorizationSha = 'UNSET_REQUIRES_SEPARATE_APPROVAL'
  if ($ownerAuthorizationSha -cnotmatch '^[0-9a-f]{{64}}$') {{ throw 'NO_GO: owner authorization is unset' }}
  if ($Host.Name -cne 'ConsoleHost' -or $PSVersionTable.PSEdition -cne 'Desktop' -or $PSVersionTable.PSVersion.Major -ne 5 -or $PSVersionTable.PSVersion.Minor -ne 1 -or -not [Environment]::Is64BitProcess) {{ throw 'STOP: Windows PowerShell 5.1 ConsoleHost required' }}
  $fixed = @(
{rows},
    @('{entry.BUNDLE/'owner-authorization.json'}',$ownerAuthorizationSha)
  )
  foreach ($pin in $fixed) {{
    for ($ancestor=$pin[0]; $ancestor; $ancestor=Split-Path -Parent $ancestor) {{
      if ((Get-Item -LiteralPath $ancestor -Force -ErrorAction Stop).Attributes -band [IO.FileAttributes]::ReparsePoint) {{ throw 'STOP: bootstrap reparse path' }}
    }}
    if ((Get-FileHash -LiteralPath $pin[0] -Algorithm SHA256 -ErrorAction Stop).Hash.ToLowerInvariant() -cne $pin[1]) {{ throw 'STOP: bootstrap hash' }}
  }}
  & $fixed[0][0] -I -S -B $fixed[2][0] --entry-sha256 {entry_sha} --manifest-sha256 {manifest_sha} --authorization-sha256 $ownerAuthorizationSha
}}
"""
    record = dict(commit=commit, entry_sha256=entry_sha, manifest_sha256=manifest_sha,
                  interpreter_sha256=entry.RUNTIME[0][1], python_dll_sha256=entry.RUNTIME[1][1],
                  scope_sha256=entry.SCOPE_SHA, plan_sha256=entry.PLAN_SHA,
                  owner_authorization='UNSET', owner_authorization_created=False, executable=False,
                  real_execution='NO_GO', source='CLOSED', legacy01_attempt='CONSUMED_POLICY_REFUSAL',
                  output=str(entry.OUTPUT), files=10577, directories=168,
                  limits=dict(files=15000, file_bytes=2*1024**3, read_bytes=16*1024**3,
                              names=60000, pe_reads=250000, pe_bytes=128*1024**2,
                              result_bytes=128*1024**2, seconds=900, cleanup_seconds=10))
    approval = f"""Public Runtime Preflight 02 — 承認申請案（未承認・本人認可未設定・実行NO_GO）
commit {commit}
entry SHA256 {entry_sha}
manifest SHA256 {manifest_sha}
interpreter SHA256 {entry.RUNTIME[0][1]}
python310.dll SHA256 {entry.RUNTIME[1][1]}
scope SHA256 {entry.SCOPE_SHA}
runtime-plan SHA256 {entry.PLAN_SHA}

本人SIDは未取得・未設定。owner-authorization.jsonは作成していません。
後日、本人PS5.1で独立した読取・本人確認を別途承認し、SID hashだけをこのGit外固定記録へ結合します。
その記録のSHAとentry/manifestのSHAを含む短いcommand全文を固定・審査し、新しい実行承認が必要です。
今のstart-command.txtは必ずSTOP。templateの書換え・実行は今回承認しません。

将来の本人実行は通常・非管理者Windows PowerShell 5.1 ConsoleHostから最大1回。
ExecutionPolicyはRestrictedのまま、.ps1/Bypass/IEX/EncodedCommand/旧01流用/Codex代行なし。
Python entryは自己process/thread tokenを照合し、別ユーザー/SYSTEM/admin/偽装/取得・解放UNKNOWNを拒否。
固定canonical CPythonとstdlib、およびtoken照合用の固定Windows kernel32/advapi32をbootstrapに使用します。
これは候補DLLの試験ロード許可ではありません。固定hashの認可前bootstrap読取はentry/manifest/owner記録だけ。
owner認可成立後にPython binary/hash・self-token・Git・source/保護pinを検査し、child前後に独立再照合します。

公開対象unique10577、直接census168。最大15000 files、個別2GiB、再読16GiB、60000 names、
PE250000 reads/128MiB、candidate128MiB。既存childは900秒＋回収10秒、UNKNOWNでは帰還保持が続き得ます。
外側Job active0を内側exact帰還へ昇格しません。前後検査の読取/Git時間は既存wrapper同様child900秒の外です。
出力は {entry.OUTPUT} のfresh排他作成のみ。起動前拒否でも本人の単回枠は消費、再試行しません。
初回例外・POST異常を保存し、失敗/TIMEOUT/UNKNOWNではSTOP、削除/再作成/修復/追加強制終了なし。
Gitの読取子processは旧wrapper同様使いますが、候補collector childは既存VerificationHostから1回のみです。

model/reference/credential、ML import/preload、候補DLL試験ロード、GPU/TTS、通信/download、
環境/ACL変更、配置copy、source activation、Git変更は実行承認に含めません。
取得成功は未審査candidateのみ。schema6 admission BLOCKED、実TTS NO_GO、Sony UNKNOWN、透かし必須。
旧Evidence/SQLite145行/untracked5/remote/source CLOSEDを保持します。
"""
    return {'scope.json': scope, 'runtime-plan.json': plan, 'launch.json': raw,
            'owner-authorization.template.json': entry.canonical(authorization),
            'start-command.txt': command.encode(), 'future-start-command.template.txt': template.encode(),
            'freeze-record.json': entry.canonical(record), 'approval-request.txt': approval.encode()}


def main():
    # Preparation never accepts a real owner SID/hash or an execution mode.
    require_args = len(sys.argv) == 3 and sys.argv[1] == '--commit'
    if not require_args:
        raise ValueError('prepare-only commit required')
    repo = Path(__file__).resolve().parents[1]
    out = repo/'outputs/restricted-runtime-preflight-plan02'
    from stat import S_ISLNK
    for path in (out, *out.parents):
        if path.exists():
            info = path.lstat()
            if S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
                raise ValueError('preparation reparse path')
    out.mkdir()
    fixtures = out/'fixtures'; fixtures.mkdir()
    import os
    os.environ.update(PUELLA_NATIVE_TEST_ROOT=str(out), PUELLA_NATIVE_FIXTURE_ROOT=str(fixtures))
    sys.path.insert(0, str(repo)); sys.path.insert(0, str(repo/'scripts'))
    from native_test_guard import NativeTestGuard
    guard = NativeTestGuard(out); guard.install()
    data = sys.stdin.buffer.read(16*1024**2+1)
    if len(data) > 16*1024**2:
        raise ValueError('saved input bound')
    artifacts = build(json.loads(data), sys.argv[2], lambda name: hashlib.sha256((repo/name).read_bytes()).hexdigest())
    for name, raw in artifacts.items():
        with (out/name).open('xb') as stream:
            stream.write(raw)
    guard.record('finished', violations=len(guard.violations))
    if guard.violations:
        raise ValueError('preparation guard refused')
    print('PREPARED_NON_EXECUTABLE_OWNER_UNSET', flush=True)


if __name__ == '__main__':
    raise SystemExit(main())
