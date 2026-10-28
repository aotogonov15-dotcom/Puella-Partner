# Bounded SQLite Loader Observer 01

Status: **Offline実装。実Windows実行0／実SQLiteロード0。実TTS NO-GO、windows-loader-context UNKNOWN。**
基準`0139ee4a960574b6d554a1501bc071860ca84a57`。
AGENTS、2026-10-17開発運用方針(4)、architecture、ADR-0002／0006、
[prepared lease](real-tts-prepared-startup.md)、[Loader Bridge](real-tts-windows-loader-evidence.md)を維持する。
製品source、Authority、TtsService、generation管理、既存NativeTestGuardを変更しない。

## 実装と承認境界

entryは`scripts/run_windows_loader_bridge.py`。引数なしではNative factoryより前に拒否する。
`-I -S -B`で固定scripts directoryのみを追加し、最初のsibling import前からsource-only loaderを使う。
既存pycは読取り選択せず、削除・更新もしない。site-packages／cwd／PYTHONPATHを追加しない。

明示CLIと完全manifestは、この**限定診断を本人が手動実行するための入力条件**である。
CLI flag／SHA／unsigned JSON自体が本人の承認を暗号学的に証明する仕組みではない。
別途の人による承認、レビュー済みcommit／全文、通常・非管理者ConsoleHostからの実行を必要とする。
製品sourceの実行許可にならず、アプリから観測器を呼ぶ経路も追加しない。

| mode | 今回の状態 | 次回の条件と効果 |
| --- | --- | --- |
| default | 実行拒否を合成検証 | 実処理なし |
| `--measure-public-pins --commit <reviewed SHA>` | 未実行 | 別承認後、固定public 2fileの同HANDLE metadata／SHA／SQLite PEを取得。SQLiteへの明示LoadLibrary要求0。candidateだけを保存して終了 |
| `--execute-native --contract-sha256 <reviewed SHA> --commit <reviewed SHA>` | 未実行・実pin未確定 | 取得値を独立レビューし、別の実行承認を得てからだけ実施。canonical manifestをstdinのexact bytesで渡す。未知値／欠落／自動埋戻しは拒否 |
| internal observer／helper／measure | 手動入口ではない | nonce、親PID、single-use claim、既存Job所属を照合。固定CLIから起動。外側VerificationHostの帰還証拠と組み合わせる。これらの自己申告record単独は認可ではない |

現在、実manifestは作成していない。合成testのpinを実環境へ転用しない。
**次に申請できるのはpublic pin読取まで。SQLiteロード本体はまだ承認判断できない。**

## 対象と未確定値

canonical rootは旧V3の公開手順が固定した
`C:\Users\aotog\AppData\Roaming\uv\python\cpython-3.10.20-windows-x86_64-none`。
interpreterはその`python.exe`、SQLiteは`DLLs\sqlite3.dll`だけとする。
3.10.20／64bit／同じsys.prefix・base_prefix／isolated・no-site・no-bytecodeを要求する。

| 値 | 根拠・扱い |
| --- | --- |
| Python exe／python310.dllの旧SHA | 旧V3手順に記録済み。本人の起動前検査で再照合する。ファイル一致を実Loader選択の証明にしない |
| SQLite由来 | 指定CPython bundle内のpublic DLLという候補。今回実fileを開いて確認していない |
| SQLite版 | UNKNOWN。SQLite export／`sqlite3` moduleを呼んで取得しない。hashで固定したbytesと版・ABIの証明は別 |
| Python／SQLite identity | 実volume serial＋FILE_ID_128は未取得。0／null／合成値を許可しない |
| SQLite SHA／size／全静的edge | 未取得。同HANDLEのbounded readとPE import／delay／forwarderで取得し、手動レビュー前はcandidate扱い |
| 推移先の実解決・OS提供者 | UNKNOWN。static名やSystem32配置をOS trust／完全閉包へ昇格しない |

manifestはASCII canonical JSON、最大32 KiB、全field exact。pin各32 MiB以下、
requests全4件、timeout 180／settle 10、commit、独立reviewed SHA、path、size、SHA、
非zero identity、sorted unique SQLite静的edgeを必須とする。`approved:true`等の追加fieldも拒否する。
`sqlite_observer_contract.py`と合成fixtureに形式があるが、fixtureは実行用manifestではない。

## HANDLE・moduleと既存owner

| 資源 | ownerと返却 |
| --- | --- |
| source／copy leafと祖先 | 既存retain_itemsの同creator／ExitStack。hash後のimmutable snapshotを新callbackで渡す。HANDLEや別close ownerをexportしない。source identity検査後にだけcopyし、同scopeのrecheckを続ける |
| eventのimage file HANDLE | 既存DiagnosticJobが所有・CloseHandle。新observer callbackは同creatorで借用、同HANDLEをseek/read/snapshotしcursorを復元。reopen／CRT移管しない |
| process／Job | 既存DiagnosticJob／_DiagnosticProcess／FakeLoadRun。CREATE eventの独立duplicate、EXIT論理通知、Continue、実signal、Job accounting、各closeを区別する |
| LoadLibraryExWの返却値 | helperのModuleReferencesが成功取得1回につき1つのRelease receiptを持つ。同じ数値HMODULEでも取得参照は別々。FreeLibraryだけを使いCloseHandleしない |
| GetModuleHandleWの返却値 | 借用。最初からsqlite3が存在すればSTOPし、FreeLibraryしない |
| Pipe／Thread | observer／helperでは新設しない。stdioは既存private NUL経路。entry／PowerShellのGit前後確認は別の一時Git processと標準stdioを使い同期waitする。製品Pipe／Thread／snapshot／ack契約を変更せず、Git確認や旧実測を新観測経路の帰還証明へ合算しない |

new callbackはimage eventを受ける前に一度だけラッチする。検査失敗ではeventをpendingのまま残す。
外側の既存cleanupが先にterminateし、その後同eventを処理・close・Continueする。
検査失敗後、先にContinueしてDLL bodyへ進ませる構成にはしない。
callbackなしの既存動作とWin64 union layoutは合成回帰で確認する。

コピーはA／Bの各一度、同じ保持sourceから各同bytesを書き、別identityを要求する。
保持fileはsource 2＋copy 2とその有限の祖先だけ。大量のCRT descriptor inventoryを作らない。
copy時のwriter 2、helper log、既存NUL以外のfile descriptorを追加保持する設計ではない。

unknown acquireでは次のloadへ進まず、未知HMODULEへFreeLibraryしない。
FreeLibrary失敗／返却不明は再呼出しせず、既知の他refだけを返す。
helperの失敗を成功へ変換せず、最終的なprocess kernel帰還を外側ownerが確認する。
DiagnosticJob cleanupがUNKNOWNなら同frameを保持し、既存VerificationHostのcontainmentに委ねる。
observer-resultはretained_scope_return_pendingを保持し、scope返却後だけobserver-returnを別記録する。
observer自身の帰還はこの内部recordではなく、外側hostのexit／Job／close証拠で確認する。

## flags・guard・4要求

専用SQLiteObserverGuardは既存NativeTestGuardの読取／書込／SDK／network境界を再利用する別profile。
旧profileの固定Fake例外やproduct guardを緩和しない。source-only import、public runtime／repo source／
新rootへの限定、socket／registry／SDK／Python subprocess／検索環境変更の拒否を追加する。
CreateProcessWはobserverの既存DiagnosticJob経路、LoadLibraryExWは固定helperのlookupに限定する。
cached pointerやnative内部syscall全体を封鎖するOS sandboxではなく、レビュー済み固定codeも信頼境界にある。

| 順番 | 取得要求 | flags | 続行条件 |
| --- | --- | --- | --- |
| 1 | fixture/A/sqlite3.dll absolute | 0x900 = DLL_LOAD_DIR＋SYSTEM32 | event HANDLE identity／SHAがA保持pinへ一致 |
| 2 | sqlite3.dll bare | 0x800 = SYSTEM32 | 既ロードAの実HMODULEを再利用。別imageならSTOP |
| 3 | 1／2の自分のrefを全返却後、READY相当marker、absolute A再load | 0x900 | 以前のinstanceを使い回さず、実unload／新mapを照合 |
| 4 | 3のrefを返した後、absolute B | 0x900 | 観測用に一度だけ許可する最後の負例。A-only照合が宣言外として拒否。Bの自分のrefを返して終了、追加load 0 |

プロセス全体のAddDllDirectory／PATH変更は0。bare要求のfallbackは0。
最後のabsolute BでDLL_LOAD_DIRとしてBが使われることと、Bをglobal探索先へ追加することは区別する。
実DLLロードではDllMain等の初期化codeが動き得る。SQLite export／SQL queryを呼ばないことを、
DLL codeが実行されないという説明へ置き換えない。
同名A／Bをproduction台帳へ同時採用する例外は作らない。
OS／canonical CPython内のbootstrap imageはfile HANDLEのmetadataをraw記録するだけで、
未取得hashを捏造しない。固定範囲外、ambient sqlite3、file HANDLE不在、identity不明はSTOP。
KnownDLL／API-set／SxS／既ロードmoduleの解決自体はUNKNOWN。範囲外SxS等を自動追加しない。

## 証拠と主張の範囲

helperのrequest／resolve／free／READY相当／finishedはPID・session・native thread・時刻へ結合する。
READY相当は一回、最初の2取得ref返却後・第3request前にだけ許す。製品READYではない。
実HMODULEをdebug image baseとlive instanceへ結合し、再利用・unload／reloadを判定する。
最終module一覧だけを完全な履歴として扱わない。process exitで全UNLOAD通知を必須にもしない。

既存correlatorには**A-onlyの限定観測projection**を渡す。
これはproduction validate_runtime_ledgerの完成台帳ではなく、その旨のUNKNOWNを必ず持つ。
checker v1のworker scope label／generation 1は診断内のprojectionであり、製品Workerを起動した意味ではない。
元のPE factsの未観測edgeを残し、OS raw記録・最後のB負例をfull閉包PASSへ丸めない。
observer-provenance／windows-loader-context／runtime-abi、全到達metadata／pluginの不足も保持する。

## 次回承認申請案

現在の第一申請は次に限定する。実行手順は新commit確定後の
`outputs/sqlite-observer-plan01/public-pin-read01.txt`を使用する（今回は実行しない）。

> 通常・非管理者・64bit Windows PowerShell 5.1 ConsoleHostから、レビュー済み新commitの
> public-pin-read01全文を最大1回だけ実行する。canonical Pythonとpublic SQLite DLLの
> 同HANDLE size／SHA256／identity、SQLite PE静的edgeを取得する。SQLite LoadLibrary要求、
> SQLite export、GPU／TTS／API／credential／downloadは0。書込みは新規
> C:\onseiAi\Puella-Partner\outputs\wlb-pin-01とその配下だけ。既存VerificationHost
> 180秒／settle 10秒を使う。失敗／UNKNOWN／TIMEOUTは再実行・修復・昇格・強制終了せず保全する。
> candidateを認可へ自動昇格せず、その場で終了する。実DLL観測は別承認とする。

実行commandの形は以下。実行承認はまだない。

```powershell
& 'C:\Users\aotog\AppData\Roaming\uv\python\cpython-3.10.20-windows-x86_64-none\python.exe' `
  -I -S -B 'C:\onseiAi\Puella-Partner\scripts\run_windows_loader_bridge.py' `
  --measure-public-pins --commit '<レビュー済み新commit>'
```

その結果の原記録と外側帰還が一致した後に、実manifest bytes／SHA／対象pin／依存を独立レビューする。
第二申請では新規`outputs/wlb-host-01`、`C:\onseiAi\PP-WlbHost-01`だけを使い、
上表4要求、outer VerificationHost＋observer＋helper、180秒／settle 10秒、max1 runnerを明示する。
manifestは通常pipelineでは改行されるため、Native観測時はProcessStartInfoのredirected stdinへ
reviewed canonical ASCII bytesを直接writeしてcloseする全文を別途固定する。
`--execute-native --contract-sha256 <独立レビューSHA> --commit <新commit>`以外へ展開しない。
**実pin未確定のNative全文を完成済み／GOとはしない。**

両段階とも、起動前・終了後にroot／branch／commit／tracked/index／known untracked 5件／remote／
URL rewrite／source Noneを照合し、保護対象hashを比較する。Restrictedを変更・迂回せずinline検査する。
正常token照会と一時tokenのDispose、canonical exe／python310.dllの旧pin再照合、fresh root／reparse検査も行う。
ConsoleHostへ戻ることは本人報告と外側hostの帰還証拠で別々に確認する。
OSが既定で動くことを含む全network監査ではなく、プログラムに外部通信・download経路を設けない。
API費用0、環境・既存ACL変更0。new public診断directoryは既存親のDACLを継承し、private資産を置かない。

## 今回の検証と前Taskの通信確認

Native entry／測定／DLLロードは未実行。合成probeはpytest／Native runnerを起動しない。
`sqlite-observer-p01`の25 test中1 errorはWinDLL mockをapp import前へ置いたfixture不備。
`p03`の29 test中1 errorはguard mockのContextVar欠落。両方を保全して修正した。
`p05`は32 PASS、追加修正後の`p06`〜`p09`は34 PASS。
関連default regression `reg01`は43 PASS、Bridge `bridge01`は13 PASS、guard violation 0。
初回Astraの25 PASSだけではisolated実entryや専用guardの成功証拠にならず、そこで指摘された
bootstrap path／pyc拒否をsource-only＋追加合成回帰で修正した。
さらにunload欠落を`sqlite-observer-red01`の33 test中1 failureとして保全し、旧／新instanceと
unload時刻を必須照合にした。cleanup UNKNOWN時の診断書込み失敗は既存_hold_reportedで
必ず保持へ接続し、失敗publisherの合成回帰を追加した。
実Astra／high最終`sqlite-observer-ar04`は34 PASS、failure／error／guard violation 0。
判定はOffline実装GO、public pin測定だけの申請GO、実SQLite観測NO-GOである。
測定用wrapperはWindows PowerShell 5.1.26100.9711のParseInputで構文error 0。
実行しておらず、source hashと最終commitの結合後もparserだけで確認する。
First-04／05、元V3 STOP／marker未発行、旧Evidenceの結果を変更・再実行していない。

前Taskのローカルreview sessionから、Bridge01中の2026-10-28T17:08:03.372Zのweb tool open 1回を確認。
指定はMicrosoft LearnのLOAD_DLL_DEBUG_INFOとDebugging Eventsの2 URL、response_length=short。
web引数にquery／upload body／credential／private資産本文はない。同じorchestration内のlocal unittest
commandは別tool引数であり、webのopen引数に含まれていない。
実transportのheader／IP／追加routing metadata／redirect／サーバ保存はローカル記録から未確認であり、
送信metadata皆無や影響皆無とは断定しない。今回の確認のために追加Web照会はしていない。

今回はMain／全子agentへWeb／API／download／network command禁止を明示し、reviewにはlocal
execと固定pure probeだけのtool allowlistを渡した。現APIにはagentのweb toolを除去する設定項目がなく、
tool単位の強制遮断はできていない。host側network制限は既存のままで、firewall／環境を変更していない。
開始共有Usage 36%。Main推奨Very High、実効gpt-6.1-sol／xhigh。独立レビューはgpt-6-astra／highを明示指定する。
