# SQLite Observer Readiness 02 — Job membership / exact return

状態: **Offline修正。新Native実行0、実SQLite要求0。実TTS NO-GO、windows-loader-context UNKNOWN。**
基準は`b220477d8a0abf7027fd72ddec0725a010f7e936`。
[既存観測器](real-tts-bounded-sqlite-observer.md)の設計、schema 5 / prepared-lease-v1、
source閉鎖、First-04/05および旧V3の失敗・UNKNOWNを維持する。本書は旧記録の訂正ではなく、
公開pin読取後の証拠評価と次の診断の追加条件である。

## 保存済み測定の判定

`outputs/wlb-pin-01`の6ファイルだけを読取り評価した。公開runtimeの再hash、再測定、DLLロードはしていない。
本人の通常・非管理者PS5.1実行は1回。PRE/POST VERIFIED、exit 0、通常prompt帰還は本人報告。
記録上はCreateProcessW 1回、measure claim 1件、ready/finished 1組、violations 0。
SQLiteへの明示LoadLibrary要求0は固定measure経路の事実であり、Windows全体のDLLロード監査ではない。

| 原記録 | SHA-256（bytes不変） |
| --- | --- |
| candidate.json | 88962de8b648a2b4fa68f439a4f71ff1576fe00485a4a2ce72662dc3dbd3f4f7 |
| host.json | b1c37e37dd7f9a50bfc53e4f8b7a2eb25254a582ba002e576e208eda71390850 |
| host-events.json | 43f3028c8c08570ebc43c9fe26876898381625650e149837c72e62c0f2eb958d |
| invocation.json | f9988ca95e12aab453547068884c5c10a268250e360f84c1e26118f89bb7412a |
| measure-claimed.json | c06760a6a326c0196ccb7f49963e15095211f1c132b4d963f79228049d583ec4 |
| boundary-34540.jsonl | 82d3d7ab5a9081f954ab079f28f9e4842e994370da2f77dd42732fc80f137e3e |

Job値はQueryInformationJobObjectのBasicAccountingInformation（class 1）の
TotalProcesses/ActiveProcessesを取得した値。累計2は終了済みmemberを含むJob accountingであり、
2回の測定、2回のCreateProcessW、2個の未返却HANDLEの証拠ではない。
rootはPID 34540 / creation FILETIME 134377156338514017。
時刻329888468000000 nsにactive 2/total 2、root wait 0の329888609000000 nsにactive 1/total 2、
329888703000000 nsにactive 0/total 2、root wait 0、exit 0。
termination 0、CloseHandle成功3件、host/observation error 0。elapsed 0.344秒。

**第2memberのPID、image、creation、所属時刻、個別waitはUNKNOWN。**
全eventのPID/creationはVerificationHostのroot identityを付加したもの。Query行のPIDを第2memberと解釈しない。
accounting取得の間で起きた経緯、ConsoleHost/conhost、runtime redirector等を現存証拠から確定できない。
ソース中のvenvに関する一般的commentは、このcanonical実行の原因証拠ではない。
旧measurementの取得成功とaggregate帰還は支持されるが、全memberのexact帰還を支持しない。
原記録のcandidate labelやmarkerを変更しない。

## 二つのJob境界

| 境界 | 必須条件 / 保証 | 保証しないこと |
| --- | --- | --- |
| 外側VerificationHost | 自分が作ったroot HANDLEのsignal、Job active 0、既存thread/process/Job close、180秒＋回収10秒。新reportはreturn_scope=root-handle-and-job-active-zero / member_identity_coverage=root-onlyを明示 | 全memberのPID/image/個別HANDLE wait。totalを1とも2とも固定しない |
| 内側DiagnosticJob | suspended DEBUG_PROCESSで作成、assign後resume。同creatorがCREATEでexact duplicateを保持、creation/membership確認、EXIT通知を受けContinue後に各duplicate wait 0。Job active 0かつtotal==records数。今回helperでは最終records数1も必須 | 完了recordやhelper自己申告だけによる帰還。観測漏れmemberを許容しない |

外側はobserver/helperを含み得るcontainmentで、内側の単一helper契約の代替ではない。
内側の累計値が2なら、単一条件を2へ緩和せず拒否する。未対応memberやwait不明ならexact帰還を発行しない。
DiagnosticJobの同frame cleanup/terminate/pump、Release/Stop receiptとUNKNOWN時の保持を再利用する。
外側aggregateから内側member identityを推定する新managerやPID再openは追加しない。

## 最小実装

helperは既存OS初期breakpointの後、最初の明示SQLite要求より前にstartup 1行をflushし、
IsDebuggerPresent確認下でDebugBreakする。optional checkpoint callbackを既存debug pumpに追加した。
callbackなしの初期breakpoint/他例外/second-chance処理は従来どおり。

停止時はlog最大64KiB、exact startup 1行、nonce/PID/native TIDを、実eventとprocess.info、保持recordの
creation、Job所属、total=active=1、direct/duplicate WAIT_TIMEOUTへ結合する。
同creatorだけが既存HANDLEで照合する。attemptedをcallback前にラッチし、成功後だけContinueの許可を保持。
callback失敗やContinue失敗で再承認/再読取/再発行しない。拒否eventはpendingのまま、既存ownerが先に停止してからdrainする。
別の意図しないcheckpoint、重複/変更startup、要求前後の順序不一致は拒否。
所有者は成功時だけcheckpoint.jsonを排他作成し、helperはDebugBreak帰還後に最大4096 bytesの
exact startup/session/PID/TID/snapshot ackを照合してから要求0へ進む。
OS初期breakpointを取り違えて単にContinueされても、ack不在なら要求0の前でSTOPする。
ackは既存の新規Evidence namespace内だけに置き、Pipeや別ownerを作らない。

対象SQLite LOAD_DLL eventでも、checkpoint成立と同一processのlive membershipを再照合する。
checkpoint前の対象imageは拒否し、先にContinueしてDllMainへ進めない。
ただしlive snapshotは停止時点の事実である。Continue後からload開始までのmember不変を防止する機構ではない。
累計所属数と最終exact waitで、途中の追加memberも成功へ丸めず検出する。OS/runtimeでの適合は未実測。

`physical_return`の成功遷移で実際のaccounting、direct wait、各保持duplicateのPID/creation/EXIT通知/waitを
新しいdata snapshotへ採取する。close後にverifiedだけから未観測値を生成しない。
`process-return.json`はこのsnapshot、checkpoint、owner cleanup帰還を別々に保存する。
FakeLoadRunのcleanupはowner slotを消去するため、保存には元Jobのdata参照を使い、第二のclose ownerを作らない。
初期化失敗ならsnapshot null、cleanup UNKNOWNなら既存_hold_reportedで同frame保持。publisher失敗でも再closeしない。
module参照のFreeLibrary receipt、借用GetModuleHandle、event file HANDLEの既存close責任は変更しない。
source/copyの保持scopeは同じExitStackでhelper exact returnまで維持し、その返却はobserver-returnへ別記録する。
新Thread/Pipe、環境検索の緩和、source認可、lease generation変更は追加しない。

## 公開pin候補のレビュー範囲

rootは`C:/Users/aotog/AppData/Roaming/uv/python/cpython-3.10.20-windows-x86_64-none`。
両source identityのvolume serialは正確な整数`4100706547580181534`。浮動小数へ変換しない。

| 相対path | size | SHA-256 | FILE_ID_128 |
| --- | --- | --- | --- |
| python.exe | 91648 | f6b63c94be28804775ed65c067c51fa0c076d35fb091ebca04841252a2201ea5 | a3a01600000001000000000000000000 |
| DLLs/sqlite3.dll | 1615872 | fa7b7587bf087755a56a75625b24646380c5b9fdda25f57fd5b966afd2c4d023 | 5c2f1600000002000000000000000000 |

Python hashは既存承認procedure値と一致。SQLiteの以前の承認hashは存在せず、今回candidateが初の取得値。
source same-HANDLE snapshotとhashから得たpinとして、次回限定比較への採用候補にできる。
loaded image identity、export/ABI、SQLite版、署名/配布元真正性を証明した値ではない。
mtime/links/pre/post raw snapshot自体は6ファイルに保存されず、measure正常終了の制御経路が照合成立を支持する。

静的edgeはimportの8件、API-set CRT heap/math/runtime/string/time/utility各l1-1-0.dllと
kernel32.dll、vcruntime140.dll。delay/forwarderはparserの今回出力にない。
API-set名だけで実provider pathを確定せず、vcruntime140をOS依存と自動認定しない。
推移先/既ロードmodule/KnownDLL/SxSの実選択、遅延動的ロード、runtime ABIはUNKNOWN。

## 次の限定観測条件（未承認・未実行）

manifestは既存canonical schemaを使用する。最終commitに結合したexact JSONとSHAは新規
`outputs/sqlite-readiness02-plan01`へ別成果物として作成し、旧6ファイルや消費済みwrapper/hashは変更しない。
SQLite dependency名は上記8件をexact sortedで格納し、要求/180秒/10秒等は既存契約値を維持する。
CLIのSHA照合は人の承認そのものではなく、承認済みbytesへの一致検査である。

| 項目 | 固定条件 / STOP |
| --- | --- |
| entry/runtime | scripts/run_windows_loader_bridge.py、固定canonical python.exe、-I -S -B、--execute-native --contract-sha256 <reviewed SHA> --commit <新SHA>。通常・非管理者64bit PS5.1 ConsoleHost、Restricted維持 |
| 新規書込み先 | C:/onseiAi/Puella-Partner/outputs/wlb-host-01 と C:/onseiAi/PP-WlbHost-01 のみ。既存/alias/reparseなら起動前STOP。今回作成しない |
| 対象 | 上記source 2、同保持SQLite sourceからA/B各1copy。公開runtime/System32のdebug image metadata、対象exe/A/Bだけ同HANDLE hash。private資産0 |
| 上限 | runner最大1回、helper1、明示SQLite LoadLibraryExW最大4要求、各自refのみFreeLibrary。outer180秒＋回収10秒、inner180秒＋既存回収10秒、外側がcontainmentを担う |
| 要求 | absolute A 0x900、bare sqlite3.dll 0x800（A再利用）、自分の2ref返却/READY後absolute A再load 0x900、ref返却後absolute B 0x900負例。fallback/枠補充0 |
| 正常証拠 | bounded helper startup/4要求/resolve/free/finished、checkpoint snapshot/単回ack、CREATE/LOAD/UNLOAD実event file identity、内側process-return exact1、module返却、retained scope返却、外側host exit0/active0/root wait/close成功、Git保護前後一致 |
| STOP/UNKNOWN | pin/identity/PE不一致、未知member、checkpoint欠落、前提違反、report欠落、module release不明、未返却、timeout、guard違反、Git/source不一致。再試行/修復/昇格/強制終了/環境変更0 |
| 判定 | A-only prefixとB宣言外拒否が成立しても限定診断のみ。実TTS NO-GO / windows-loader-context UNKNOWN / production台帳未完成を維持 |

承認申請文案: 「新commit、manifest SHA、ソースhash、手順全文の独立レビューを照合した上で、
上表の公開SQLite限定診断だけを本人の通常・非管理者PS5.1から最大1回承認する。
DLL loadはDllMain等を実行し得る。export/SQL/API/GPU/TTS/正式Trial/source activationは0。
失敗・UNKNOWNでは単回枠を補充せず全証拠と状態を保全する。外側旧member2の正体と個別waitが
未証明のままという制限を受け入れ、この診断の内側exact1条件は緩和しない。」

**この文案は承認ではない。** 新manifestのreview結果と、stdin exact bytes、前後Git/保護hash、
token確認、source/runtime事前条件を含む新手順全文を固定・レビューしてから本人の承認を得る。
もし外側全memberの個別identity/帰還を実行前提とするなら、既存証拠では不足し、今回の内側修正でも解消しないためHOLD。
今回の変更自体の実Windows互換性、checkpointに至るJob accountingも未観測である。

## Offline検証記録

sqlite-readiness-p01は43 PASS（新9件を含む）、slot消去finding修正後p02は44 PASS、ack追加後p03は46 PASS。
初回default reg01はcanonical interpreterにpytestがないため6 error（5method、1methodは2subtest）。
環境変更せず、既存venvの同じpure probe reg02は43 PASS。bridge01は13 PASS。各guard violation 0。
pytest runner/Native runner/実SQLite/helperは起動していない。旧測定や旧Native PASSを新codeの実機PASSと扱わない。
実Astra/highの独立検証ar01は43 PASS、slot消去修正後ar02は44 PASS、最終ar03は46 PASS、
failure/error/guard violation各0。cleanup後owner.job参照のfindingと初期breakpoint前提のfindingを
本Task内で修正し、再レビューはOffline実装GO、blocking findingなし。
新Native手順全文は未レビューで実行GO未判定。templateのpin採用は限定source比較用途だけをレビューした。

開始共有7-day Usage 48%。Main推奨Very High、実効gpt-6.1-sol/xhigh。
問題解析Astra/xhighと最終独立レビューAstra/highを分離。全agentにWeb/通信/download/API禁止を指示。
Mainはverify_repo_state.ps1をRestricted前提で直接実行せず、実在sourceを確認した同等readonly Git検査を用いる。
reviewerは利用可能なexec shellで同scriptを実行した（policy変更/迂回なし）。初回allowlist未指定のFAILを実異常と混同しない。
既存cache directoryのpermission warningは変更・修復しない。
