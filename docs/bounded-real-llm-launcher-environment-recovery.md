# First Real LLM Trial — Launcher Environment Recovery

2026-10-23 JST。開始HEADは`63ff37147e8804c387acca164c3aeb8d1017e0bf`、
branchは`codex/current-v2-bounded-real-llm-prep`。
実initialize、SID/ACL取得、credential取得、認可発行、API通信は実行していない。
Astra独立レビューと停止後の明示的な再開指示は未取得。

AGENTS.md、Downloadsの2026-10-17開発運用方針(4)、architecture、
ADR-0001/0002/0003/0006/0009、停止報告/停止後レビュー/元execution-approvalを確認した。
過去の実操作承認を本Taskへ移さない。

## 確定した不整合と実例外の限界

保存済みwrapperは環境をClearし、SystemRoot/WINDIR/System32 PATHだけを渡していた。
既存PreparedRealTrialPathsはSmokePathsのPath.home()に依存し、さらにLOCALAPPDATAが
無い場合には二つの製品data pathを保護対象へ追加していなかった。
親のUSERPROFILEだけをそのままコピーする修正では、その値から保護先を偽装できる。

修正前の合成反例は、実constructorで`RuntimeError: Could not determine home directory`を再現した。
新しい試行rootの作成/initialize/登録は呼んでいない。
前回実試行のstderrは一般化されており、その**最初の例外地点はUNKNOWN**のままである。
合成反例を前回実試行のtraceや唯一の失敗地点の証明に置き換えない。

## 最小の起動環境と保護先

| 境界 | 旧 | 今回 |
| --- | --- | --- |
| PowerShell → Python | Clear後3変数 | 同じ3変数、同じ`-I -S -B`、新しいbootstrapを固定 |
| Python bootstrap → 既存driver | home情報なし | source操作seal確認後、OSからProfile/LocalAppDataの2pathを取得し、Clear後の5変数だけで既存driverへ進む |
| PreparedRealTrialPaths | Path.homeと任意LOCALAPPDATA | 各PIDでOSの現在の2pathを独立取得。cache用homeや任意env/CLIを保護先に採用しない |
| 通常Smoke/Offline Trial | 既存home/cache契約 | 変更なし。共有constructorの取得箇所だけを小さなmethodへ抽出 |

`app/smoke/windows_user_paths.py`はSystem32限定でshell32.dllをloadし、
SHGetFolderPathWのCSIDL_PROFILE/CSIDL_LOCAL_APPDATAを照会する。
CURRENTとDONT_VERIFYを指定し、作成、既定値fallback、process env fallbackは行わない。
caller-owned固定bufferを使い、新たなtoken/Registry handleやnative allocationを所有しない。
S_OK以外、空値、非正規絶対local path、同一/矛盾する2pathは拒否する。
MAX_PATHを超える取得の実機対応は未検証であり、成功へ補完しない。

Windows Vista以降のSHGetFolderPathはKnown Folder APIのwrapperであり、CURRENTは
OSに設定されたredirect先を返す。ここでは呼出し側bufferと単純な失敗条件を採用した。
[Microsoft SHGetFolderPathW](https://learn.microsoft.com/en-us/windows/win32/api/shlobj_core/nf-shlobj_core-shgetfolderpathw)
を仕様の参照元とする。実OS resolver自体は本Taskで呼んでいない。

PowerShell側にもresolverを置く途中案は採用しなかった。native宣言のコンパイルや補助processを
起動経路に追加せず、既に所有されているPython子processの中で必要pathだけを供給する。
新しいCLI path、外部pin loader、owner、認可正本、schemaは追加していない。

rootと保護先は従来のnormalized_absolute/check_path/_canonical_directoryを通す。
reparse/hardlink、directory identity、repository/upstream、homeのroot/祖先、
PuellaPartner/PuellaPartnerEmergency配下の拒否条件はそのまま。
任意の環境値でOSの保護先を隠すことはできず、後続cache隔離後のlocatorにも同じ照合を適用する。
追加upstream環境値は従来どおり保護を増やすだけで、固定保護先を置換しない。

## 実行防止と所有権

`scripts/launch_scoped_trial_phase.ps1`は保存済みwrapperの別ファイルであり、元を上書きしない。
既存process evidence/attempt markerを拒否し、CreateNewの一度限り条件を維持する。
既存initialize marker/evidenceは残っているため、この新wrapperでもそのまま再実行できない。
markerの解除/変更や次の実試行の構成は本Taskに含めない。

同じProcessのStart、WaitForExit+HasExited、Dispose、release UNKNOWN時のcustody、
stdout本文非公開、数値usage抽出は変更していない。新しいkill/restart/cleanupを加えない。
bootstrapは不正phase/隔離flag不足を拒否し、空source sealではOS pathやdriverより先に拒否する。
取得失敗はexit 2へ帰還し、validationを成功扱いする例外抑制はしない。

`_APPROVED_SCOPE=None`と`_APPROVED_OPERATIONS=frozenset()`、完全pin/source照合、
candidateの追加拒否制約、固定Registry、元grant/window/通算3枠を維持する。
F1の最終I/O確定lock、Release UNKNOWN/二重release禁止、terminal、draft、AppCloseの
製品コードは変更していない。永久環境変数、HKCU、ACL、OS設定は変更していない。

## オフライン検証と失敗記録

証拠は`outputs/launcher-environment-recovery-20261023/`へ保存した。
テストは既存`run_native_isolated_tests.py`で収集前から隔離する。
新しいOS folder観測だけを合成値へ差し替え、実parser/正規化/実体照合を通す。
shell32/advapi32、SID/ACL/credential/network/SDKへの偶発到達は既存guardのlatchで拒否する。
guardの許可範囲を拡大せず、catch後のexit86と子PIDへのguard伝播も維持する。

新規回帰はhome無しのfresh import/bootstrap、OS path欠落/不正値、環境偽装による保護回避、
3→5変数の実子process受渡し、cache隔離後の保護、native adapterの合成buffer/失敗、
未承認seal/CLI phase拒否を検証する。実driverはMockし、実initializeは呼ばない。
通常pytestではこの新規native検証をskipし、明示隔離runnerでのみ実行可能にする。
最終件数・各runのPASS/FAIL/ERROR/TIMEOUT/SKIPと完全SHAは同directoryのtask-reportに記録する。

修正前反例FAIL、fixture作成ERROR、途中PowerShell案の子process assertion FAILを保持する。
広い関連回帰`final-1`では既存`test_input_barrier_with_real_sqlite_qthread_close`が
5秒内にretireしない1 FAIL、続くteardownが1 ERRORとなった。期限/assertionは変更していない。
直前の関連runは同testを含めPASS。独立診断では元testの全assertion/同じ期限でPASSし、
SmokePaths/OS folder/bootstrapの今回変更箇所への到達0を確認した。
診断finishは約5.015秒、initial側約2.8秒で、期限近傍の不安定性の根因はUNKNOWN。
このFAIL/ERRORを後続PASSで消さず、実再試行READYの根拠にしない。

## 前回試行の未登録・未消費と残るcleanup

保存済みprocess-initialize.jsonはexit2、process_returned=true、wrapper_failed=false。
元sourceへのreseal、元9ファイルのraw hash一致、初期化前の到達上限を停止記録から確認した。
今回のread-only Registry検査でも、保存済み試行前2269 logical rowsの全hashと一致し、
対象trial rowは無い。trial rootと当該authority directoryも無い。認可/消費台帳の作成は無い。
過去状態を修復/再登録/発行/枠補充したのではない。

caller/lease/Store/HTTP graphに由来する未完cleanupは、前回の到達上限では生成されていない。
ただし既存path検査のread-only Win32 directory handleは到達し得た。
その個別CloseHandleのBOOL/回数の保存証拠は無く、全native cleanup正常を証明できない。
子process自然帰還・Process Disposeと、個別handle正常closeを区別する。
従って「UNKNOWNも未完cleanupも一切ない」という実再試行の条件は確認し切れていない。

外部台帳18272項目のmetadata、候補/保護manifestのhash・length・mtime・attributes、
元activation evidence/patch全28ファイルのhash、保留branch tipを前後比較する。
metadata一致は全content/ACL検査ではない。候補本文、秘密、SID、credential digestは出力/Gitへ載せない。

## 判定とAstra Handoff

- Launcher Environment Recovery: READY（合成環境での修正・直接回帰の範囲）。
- Stage C Single Retry Readiness: NOT_READY。
- Real API Trial: NOT_AUTHORIZED FOR RETRY。

Astraは新bootstrap前後のseal/環境の順序、OS pathの信頼元とSystem32固定、
親/子/再開PIDとcache隔離後の同じ保護条件、失敗時driver未到達、
保存済みwrapperとの差分とProcess custody、Registry/candidate/完全pinの不変を重点確認する。
既存SQLite/AppClose期限近傍FAILと過去のdirectory close証拠不足も別々に評価する。
独立レビューやユーザーの停止後再開指示なしに実操作へ進まない。

過去の実SID取得回数/ACL永続記録、TIMEOUT、runner集計ERROR、実通信cleanup、
実Windows folder/ACL/native、continuous full suite等のUNKNOWNを解消扱いしない。
推奨Model/EffortはGPT-6.1 Sol/High、実設定の独立確認は不能。
共有7-day Usageの前後値はtask-reportへ記録し、本Task単独の消費とは断定しない。
