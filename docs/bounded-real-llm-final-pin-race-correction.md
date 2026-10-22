# F1 Final Pin Invalidation Race Correction

2026-10-23 JST。対象はScoped Activation WiringのAstra F1/P1と直接影響範囲。
推奨GPT-6.1 Sol / Very High。実model slug・effortは確認不能（UNKNOWN）。
開始HEAD `12a98898765c8ee36b216527c81cb550a83ffe9c`、branch
`codex/current-v2-bounded-real-llm-prep`。独立再レビューは未実施。
AGENTS.md、Downloadsの2026-10-17開発運用方針原文、architecture、
ADR-0001/0002/0003/0006/0009、Sol報告・最新Astraレビュー・Release Ownershipを照合した。

## 根因と確定順序

旧`_validate_scoped_io`は`_validate_entry`の後にsealとsource pinを再読取りした。
candidateのファイル検査・Git子process中のStop/cancel/owner失効/cleanup開始を、
末尾のattempt/lease照合で検知できなかった。再検査だけを足しても確定までの競合窓が残る。

遅延可能なsource/台帳検査の後、`ProductExecutionObserver._scoped_entry_guard`が
既存adapter observation lock → fence → registry → control → provider gate →
Turn owner → Store guard → exact activation admissionを取り、最後に既存attempt lockを取る。
受付閉鎖も同じattempt lockへ接続した。raw observation lockを使い、unlock時のdriveを避ける。
新owner/schema/汎用state machineは追加しない。

clock/cancellation callbackはStore guardの前に完了する。Store guard内にsource/台帳I/O、
SDK、observer callbackを置かない。最後のpure leafでowner/Stop/admission/Store/terminal、
exact request/snapshot/attempt/proof/lease/source、認可、source scope/操作、cleanup/releaseを照合する。
登録はinitialize、送信はresumeを個別に要求する。

**確定点（linearization point）は、この保護下で既存attemptの`io_entries`を増やす瞬間。**
これは事実の記録で、次のI/Oへ持ち越せるpermitではない。各audit eventで再検査する。
失効が共有lock上で先なら新規I/Oを拒否する。entryが先なら同じpending attempt/leaseと
既存invocationが終了・回収責任を持つ。後続Stop/AppCloseはこの責任を消さず、既存barrierで
物理帰還とcleanupを待つ。I/O本体ではlockを保持しない。製品activation失効は既存exact admissionのcloseと順序付ける。

最終clock検査前のbuiltin monotonic時刻から、契約期限/容量期限の早い方の保守的deadlineを計算する。
validationと後続lock待機時間も含め、最後のleafでbuiltin monotonicと比較する。
検査後の待機による期限到達も拒否し、既存rollback/skew latch・元windowを維持する。
provider送信前とreal HTTP/SDK構築前も同じ検査を使う。network引数は確定前に検査する。
socket/registry直前のauditも維持する。拒否でdraft/terminal/耐久消費を変更しない。
UNKNOWNの再送/再発行/枠補充/二重releaseを追加しない。

## 回帰と証拠

新規回帰はAstraの4失効×socket.connect/winreg.QueryValueの8反例、認可/期限/pin/操作/
lease/wire/proof/source失効、最終確認後のattempt lock競合、別threadの受付閉鎖を検証する。
実Product adapter/core/registry/control/admissionと合成Storeで、pin中のStop/AppClose/cancel/
owner/fence/activation/cleanup、最終callbackの同期再入、entry先行の並行Stopも検証する。
副作用境界で別threadがStopを完了でき、Store close/quitが未完cleanupを追い越さないことを確認する。
呼ぶのは合成audit callbackだけで、実socket/registryは呼ばない。

関連回帰はRelease UNKNOWN/二重release禁止、部分constructor/HTTP close UNKNOWN、既決terminal、
消費済み3枠/4回目draft、親→bootstrap子→resume PIDの元pin/window/issued_at/消費世代、
Native隔離、製品editor/保存/final-only Fake Speechを含む。
FakeClient専用subclassは明示Fake seamを使い、本番exact-type guardと区別する。

command/JUnit/exit/PID別boundary/Job帰還は`outputs/f1-final-pin-20261023/`に保持する。

| run | 結果・理由 |
|---|---|
| before | 8 FAIL：修正前のDID NOT RAISE反例。ERROR/TIMEOUT/SKIP 0 |
| after-1 | 69 PASS / 11 FAIL：`_utc`のfloat戻り値の取り違えとFake/seal Mock seamの非互換 |
| after-2 | 88 PASS / 3 FAIL：seal Mock戻り値をscopeとして扱った非互換を修正 |
| focused-3 | 106 PASS / 6 FAIL：新規注入testのframe位置誤り。注入成立assertionも追加して訂正 |
| focused-final | 112 PASS。8反例もすべて拒否 |
| related-final | 369 PASS / 2 FAIL / 16 deselected：既存native Mock testに合成initialize policyを明示 |
| final-validation | 413 PASS / 16 deselected、pytest exit0。外側集計ERRORを別記 |

final-validationのrunnerは、preflight/本試験で再利用されたPID 23128の同じboundaryファイルを
「新規ファイル」の集計から除外し、12 ready/12 finished/12 childrenとしてERRORになった。
失敗を保持し、guard/assertionは緩和しない。readyで区切った再照合はpreflight 23 ready/finished・
意図的拒否21、本試験13 ready/finished・子12・違反0・不正flag0。Job physical_return=true/job_active=0。
`pid-reuse-reconciliation.json`で隔離を確認できるが、runnerのfile-set集計の既存制限は残る。
最終commit後の採用run・Usage・Git SHAは同directoryの`task-report.txt`/`summary.json`を参照する。
過去/途中FAIL・ERRORを後続PASSで消さず、timeout閾値を引き上げていない。

## 安全境界と再レビュー申し送り

全pytestは既存runnerを使い、22 preflight/23 Python PIDの検査成功後だけcollection/importを開始する。
guardは子PIDへ継承し、内部捕捉後も違反をexit86へ残す。合成identity/Dummy/Mock/Fakeと隔離rootだけを使う。
実SID/ACL、User credential、実digest/正式登録、実SDK構築、外部API、GPU/TTSは0。
preflightの意図的拒否probeは実native取得/接続成功ではない。

`_APPROVED_SCOPE=None`、空の操作集合、二つのseal、launcher guard、Registry起点の完全pin、
最大3枠、cleanup/Release UNKNOWN/Recovery/Startup/R5/AppCloseを維持する。
保護manifestは指定hashのuntracked、保留branch tipも指定値。candidateのmetadata/hash、
外部台帳13,734件のmetadata、過去証拠90件のhashは既存baselineと一致する。
台帳内容/ACLの全件一致は主張しない。実remote先端はオフライン条件のため未照会UNKNOWN。

過去180秒/600秒TIMEOUTの根因、過去実SID回数/ACL永続記録、continuous full suite、
実通信時cleanup/実Windows ACL/native/junction等のUNKNOWNを継続する。
Native guardは検証済みPython/ctypes経路の境界で、任意native拡張のOS sandboxではない。
外部source/認可ファイルの改変は既存検証境界で拒否する。新監視/認可失効ownerは追加しない。

Astra重点：pure leafと既存失効操作のlock対応、同期再入後の再照合、deadlineの待機時間、
exact proof/source差替え拒否、raw observation unlock、entry先行後の責任保持、
initialize/resume分離、Release UNKNOWN非退行、PID再利用の証拠集計制限。
独立再レビューと正式source有効化・実行への別途承認は引き続き必要。
