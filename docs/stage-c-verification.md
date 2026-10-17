# Stage C Fake worker 検証記録・Review Handoff

2026-10-17。開始baseline: `71bb329ab015d3f5f1a6d4b5868ee633f2b00530`。
branch: `codex/stage-c-isolated-worker`。実装契約は[Stage C基盤](stage-c-worker.md)。

## 検証の安全境界

実SDK/モデルbackendの親process importを拒否し、plugin autoloadを無効にした許可runnerを使用。
既存 `tests/test_openai_chat_service.py::test_owned_sdk_client_is_created_with_retry_zero_and_closed`
一件は、monkeypatch target解決に実OpenAI SDK importを要するため除外する。
他のAPI/モデル名を使う既存unit testはFake/合成API、cold childの拒否probe、静的source抽出である。
実GPU load、CUDA初期化、Codec dummy encode、実TTS/Playback、実OpenAI SDK/API、
SilentCipher checkpoint、download、環境変更は実行していない。

## 実行記録（失敗を保持）

非機密log/JUnit/host帰還記録はignored `outputs/stage-c-verification/`に保持する。

| 実行 | 結果・意味 |
|---|---|
| 最初の手動Fake | 往復は成功。graceful帰還を先に確認するとreportのprocess件数が0になる保持不備を検出し、cleanup前後のexact evidence保持を修正。最終証拠に使用しない。 |
| `focused-1` | 29 PASS / 2 FAIL。内側異常exit 7と外側redirectorのcleanup exit 124の混同、test用base Pythonのsymlink表記拒否。各processのexit記録と明示した実体pathによるprobeへ修正。 |
| `focused-2` | 31 PASS、15.04秒。初回FAILの取消しではなく修正後の証拠。 |
| `related-1` | 46%の進捗時点で中断、終了summary/JUnit未取得。進捗記号は384 PASS / 5 FAIL / 42 ERROR / 1 SKIP。長い専用rootのStage B path長拒否を含む。完走成功としない。 |
| `path-probe` | 1 ERROR。既存`_short_enough`が250文字以上の合成model pathを拒否することを単独再現。assertion/timeout/guardは変更しない。 |
| collection補助 | repository全体の探索を中断。テスト実行結果として扱わない。全件本実行は`tests`を明示。 |
| `focused-3` | 38 PASS、18.49秒。遅延生成後cancel、artifact回収失敗後の再cleanup、追加protocol不整合を含む。 |
| `full-1-host` | hostの起動前SyntaxError。pytest未起動。helper生成を修正し、元logは保持。 |
| `full-2` | TIMEOUT / host exit 124。3929 PASS / 5 SKIPの進捗、71%付近で停止。終了summary/JUnitなし。選択5525件、実SDK importの1件除外。 |
| `remaining-1` | 1620 PASS、820.81秒、host exit 0。root signaled / Job active=0、total=1501、host帰還822.172秒。通しTIMEOUTの取消しには使わない。 |
| `manual-success` | 3 exact process、各exit 0、両pipe EOF、physical return、output cleanupを記録。製品READYはFalse。 |

許可全件のhostは既存non-debug Job watchdogを再利用し、短い新規専用root
`C:\onseiAi\Puella-Smoke\runs\sc-full-2`を使用する。独立host上限は1200秒であり、
個別test・Stage B/Cの実行/cleanup timeoutは延長しない。実観測は1912.484秒で帰還し、
1200秒閾値に対するwatchdog観測遅延の理由はUNKNOWN。厳密な20分以内帰還を証明しない。
root signaled、Job active=0、Job total=927。hostのroot signaled＋Job emptyは
containmentの証拠であり、各descendantのexact receiptとは区別する。

## 確定したcoverageと終了判定

`allowed-collection.log`の5525 node IDと、通しrunの進捗・補完runを照合した。
重複を除いて **5520 PASS / 5 SKIP / 未実行0 / conflicting結果0**。
関連回帰（Stage B/C、隔離Smoke/path、TtsService、CharacterSession、WAV、AppClose、
shutdown frame）はこの中に **1205 PASS / 1 SKIP** を含む。
新Stage Cはfocused最終38 PASSに加え、補完runでも38 PASS。
全ての関連ケースの検証を完了したレビュー候補としてlocal commitへ進めるが、
**Full allowed suite passed: NO（通しTIMEOUT）** は維持する。
分割coverageは同一processの通し成功やheap/GC/実行順序の安定性を証明しない。

SKIPはWindows symlink権限による既存2件と、既存registration fault testの3ケース。
SDK実importの既存1件は明示除外であり、SKIPと混同しない。
`coverage.json`にnode照合・SKIP一覧・log SHA-256を保存した。
最終read-only inventoryでTask固有host/workerとFake TTS fixture名に一致するPythonは0件。
これは現在の残存検査であり、中断した`related-1`の全descendant exact帰還を
遡って証明するものではない。

## 重点検証と証拠の範囲

Stage C focusedはFakeの5段階往復、遅延、stderr過多、guard拒否、起動失敗、
作成後suspended/assignment後return loss/pipe部分構築、異常exit、hang、途中frame、
過大/不正/重複/遅延frame、ID/generation/claim/handle/output不整合、構造化errorを扱う。

短命descendant、stderrを保持する長命descendant、外側controllerの先行exitを別々に再現。
Job close直前に独立複製した全exact process handleを、owner帰還後に再waitし、すべてsignaled。
直接process生存中のEOFを確認し、EOFからphysical returnを推定しない。
キャンセル後の成功応答を受理せず、WAVが存在する状態でもwriterの帰還前には削除しない。
未知の帰還とartifact unlink失敗は成功reportを返さず、同じownerのcleanup再試行へ残す。
既存artifact sentinelは保持し、製品Session/OwnedWavRegistryへのhandoffを作らない。

既存v4 protocolのfieldと順序はread-only upstream sourceと照合した。
Stage Cの成功はfirst-party Fakeとの互換性の証拠であり、実LocalWorker/Runtimeは未検証。
実VoiceEngineをimportして比較する検証は許可範囲外のままである。

## 維持する未解決事項

P1 Qt native abortの歴史的根因UNKNOWN、P2 cross-process timeoutの歴史的保持主体未同定
（PARTIAL）。今回の結果で解決済みとはしない。`C:CON`/`C:PRN`、TOCTOU/native I/O完全隔離、
敵対的Python/native code、実Runtime互換性、SilentCipher checkpointの利用許諾も未解決。
読み取り不可`.pytest_cache_n1_n2/`、`.pytest_cache_owner_correction/`はUNVERIFIED、ACL変更なし。

保護manifestはuntrackedのまま保持し、変更・stage・削除しない。
SHA-256: `CB72D09DFCC8F69AD0EEBD0C559BCDE2BD473AA885E67A631B8B8CB9787F5604`。
開始共有7-day Usage: **79%使用**。終了値はTask最終報告に記録する。
共有枠の差をTask単独消費量と断定しない。

## Astra High Review Handoff

判定: **Stage C Fake基盤の独立レビューへ提出可。実Runtimeと統合の承認ではない。**
新規blocking findingは自己検証で未検出。通し全件TIMEOUTとwatchdog観測遅延は
未解決の検証残件として必ず引き継ぐ。全件PASSとは扱わず、merge/実Runtimeの許可へ変換しない。重点review:

- `_DiagnosticProcess`の既定NUL経路とStage C pipe経路が同じcreation/Job所有権を維持すること。
- graceful検証後、例外/部分起動、cleanup再入・return lossでもexact証拠と未完slotが残ること。
- 外側/内側/descendantのexit、EXIT debug event、signaled、Job empty、EOFが区別されること。
- cancel時の遅延応答、artifactの削除時期、二重cleanup、未知帰還の成功拒否。
- real選択のpreflight拒否、`-I -B -S`、秘密env非継承、guard、SilentCipher不達。
- 共有Fake変更の製品回帰、default persistence OFF、Session/AppClose/保存契約の非変更。

必要な回帰はStage C focused、既存Stage B native return、隔離Smoke、TtsService/Session/
OwnedWavRegistry/AppClose、許可全件。実worker・GPU・モデル・SDKを使う再reviewへ拡張しない。

## 変更ファイル

- `app/smoke/stage_c.py`: 明示plan、JSONL、pipe、既存tree ownerの同期診断。
- `app/smoke/stage_c_child.py`: Fake専用guard、固定合成要求の制限、fault scenario。
- `app/smoke/worker_bootstrap.py`: Stage C `-I -B -S`入口。
- `app/smoke/stage_b_process.py`: 明示stdio handle指定とCreateProcess application指定。
- `app/smoke/fake_worker.py`: 既存Fake protocolを再利用可能な`serve`へ整理。
- `scripts/stage_c_worker.py`: Fake専用CLI。
- `tests/test_stage_c_worker.py`: 38件の動作・失敗・物理帰還・所有権検証。
- `tests/stage_c_tree_worker.py`: 外側exit/pipe保持/短命descendantの合成controller。
- `docs/stage-c-worker.md`: 実装契約・実行手順・安全境界。
- `docs/stage-c-verification.md`: 本検証記録とReview Handoff。
- `docs/architecture.md`、`README.md`: Stage Cへの入口。

## Stage C cleanup P2修正（baseline `faa059f`）

2026-10-17。AstraのP2-A/P2-B、P3を受けた追加作業。上記foundation Taskの
TIMEOUT・分割coverage・失敗履歴は維持する。P3の通し途中件数は保存logを再集計して
**3929 PASS / 5 SKIP**へ訂正した。空白を含むparameter IDを取りこぼした旧集計との差は17件。
旧logと旧coverage JSON自体は変更していない。

### 修正と元原因・資源の分離

- P2-A: `os.pipe()`の各作成段階を注入検証し、作成済みpairだけをdrain/closeする。
  `pipe_created`と実EOFを分離し、存在しなかったstreamをEOF証拠にしない。
- P2-B: 個別FD close失敗を保持しても、残りFD、既存Stage B ownerの停止要求・exact帰還、
  独立して可能なartifact回収を継続する。Stage B共有sourceと安全契約は変更していない。
- cleanupより先に`primary_status`と元例外objectを保持する。`WorkerCleanupError`は
  primary outcomeとpending資源名を持ち、raw close例外で元timeoutを置き換えない。
- 失敗履歴`cleanup_errors`と現在の`pending_resources`を分離する。再cleanupは未完slotだけを
  操作する。閉じられない親writerのpairはEOF待ちとして残す。
- 帰還evidence/cleanup診断の生成が失敗しても他cleanupを続け、同じevidence/診断責任を
  再試行する。例外objectを文字列化せず、log/reportには固定operation IDだけを出す。
- unlink失敗testは単なる`PermissionError`期待から、primary `ok`と元PermissionErrorの
  保持を検証する複合例外へ更新した。失敗を無視するassertion緩和ではない。

### 証拠と検証経過

新規記録は`outputs/stage-c-p2-correction/`。既存記録を上書きしない。

| 実行 | 結果 |
|---|---|
| baseline | 9 FAIL（修正前）。未作成readerのKeyErrorと、close失敗によるJob停止未到達等を再現。test自身のfinallyで所有FD/Jobを回収。 |
| focused-1 | 46 PASS / 1 FAIL。旧unlink例外型の期待差。元例外とprimaryの保持を追加検証して修正。 |
| focused-2 | 62 PASS、27.67秒。P2・診断失敗・Stage C・既存Stage B exact帰還。 |
| focused-3 | 67 PASS / 1 FAIL。root signaled直後のJob accounting遅延を即残存判定したhost probe。 |
| focused-4 | 70 PASS / 1 FAIL。同じhost判定。既存100ms cadenceで再観測し、同じ10秒cleanup予算内で区別。assertionや実行timeoutは変更しない。 |
| focused-5 | 71 PASS、30.61秒。 |
| focused-final | 73 PASS、30.65秒。元例外の非文字列化と割込み保持も追加。 |
| observed-focused | 73 PASS、24.92秒。host exit 0、26.031秒、root signaled / Job active=0 / total=203、host/observerエラー0。 |
| cleanup-final | 最終P2 regressions **16 PASS、5.28秒**。継続中のclose障害で未回収FDだけを再試行するassertionと、複数writer同時障害も含む。 |
| related-final | **1296 PASS / 1 SKIP / 1 deselected、806.73秒**。host exit 0、807.735秒、root signaled / Job active=0 / total=1712。host/observerエラー0。 |
| full-once | 最終実装に対して1回だけ実行し、**TIMEOUT（1200.000秒、exit 124）**。途中 **4351 PASS / 5 SKIP / 1 FAIL**、開始4358 / 終了4357 node。外側root signaled / Job active=0 / total=1888。通し全件PASSではない。再実行・分割での置換・追加commitはしない。 |

関連SKIPは既存symlink権限不足。実OpenAI SDK importを伴う
`test_owned_sdk_client_is_created_with_retry_zero_and_closed`の既存1件だけをdeselectし、
追加除外はしていない。通しrunの5 SKIPは従来のsymlink権限2件とprivate target3件である。
実装sourceとtestは通し開始前snapshotから変更していない。終了後は本記録だけを確定する。

### 通しrunの失敗・停止証拠

`full-once/summary.json`は本文を含まないjournal集計であり、pytestの完了reportではない。
TIMEOUTで`pytest.xml`と`observer.json`は未生成。途中件数を全件coverageへ変換しない。
host側は観測エラー0、test側observerの最終エラー件数は未取得である。

- 途中FAIL: `tests/test_emergency_recovery.py::test_normal_close_waits_file_worker_and_qt_owner_cleanup`。
  call phaseの失敗時刻は`35636437000000 ns`。直前の子processはPID `29036`、creation
  `134367171598118697`、public wait/communicate帰還後のraw wait `0`、returncode `0`。
  最終traceback未出力のため、どのassertion/復号操作が失敗したかは未確定。
  Stage C P2、既知Qt P1、歴史的cross-process P2との因果関係を断定しない。
- TIMEOUT時の未完了node:
  `tests/test_tts_service.py::test_binding_invalidation_without_nested_exit_continues_forced_stop`。
  hash `65fd142f9b45e32e32249f66f42e78fca8632ae2b9b78411c689f19144e1bef8`、
  開始`36619296000000 ns`、setup PASS、call/teardown終了未観測。
  node開始から停止判断までは8.485秒であり、このnode固有のhangとは判定しない。
- 外側root PID `17804` / creation `134367169528807698`。
  単調時計開始`35427781000000 ns`、deadline/停止判断`36627781000000 ns`。
  `TerminateJobObject` raw `1`、root raw waitは`258`から`0`へ遷移、public post-wait `0`。
  最終Job accountingはactive `0`、total `1888`。Job emptyとroot signaledを別々に確認。
  停止要求・帰還・handle closeは同じ単調時計tick内で記録された。ゼロ時間保証ではない。
- hostのnative wait実測最大125 ms（要求最大100 ms）、wait間gap最大0 ms。
  使用時計は`GetTickCount64()`、resolution 15.625 ms。旧runの1912.484秒帰還の
  根因を確定する証拠ではなく、今回の外側期限遵守と停止結果の観測である。
- test journalにはdebug event/Continue、stop decision、native wait/accounting、
  public wait、pipe EOFを保存。全行JSONとして読め、切れた行は0。
  最後のnodeはQt/QProcess内であり、その内部native frameまではhookしていない。
  native abortを示す完了reportはなく、終了コード124は外側watchdogの停止結果である。

失敗理由を確定するための再実行や、assertion緩和・timeout延長・追加deselectは行わない。
P2のfocused証拠は提出可能だが、通し検証は未完了かつ途中FAILがあり、**追加local commitなし**。

### watchdogと観測の境界

`python -B -m scripts.observe_worker_verification --label <new-label> --root <new-absolute-root> tests`
で許可範囲を実行する。実SDK importを伴う既存1件だけを従来どおり除外する。
root/labelは未使用を要求し、既存cache/log/ACLを修復・削除しない。

以前の1200秒閾値に対する1912.484秒帰還は、P2修正の因果的証拠ではない。
旧hostにはwait/停止操作の前後時刻がなく、遅延箇所を遡って確定できない。
新hostはnon-debug Jobへsuspended所属後に開始し、monotonic deadlineを各wait前に確認する。
100ms以下のnative wait、停止要求、accounting、root PID/creation、raw wait、public post-waitを
RAMへ記録し、停止・帰還確認・handle cleanup後にだけfileへ保存する。
1200秒実行閾値と単一10秒cleanup予算は延長しない。観測記録の失敗でもnative停止は実行する。
hostはtest側pipe/`communicate()`を待たず、test内frameと独立してJob全体を停止する。
短い正常/hang/descendant/先行exit/assignment失敗/観測失敗probeでこの経路を確認した。
OS suspend/スケジューラ停止/native API stallの根因解消や厳密な実時間上限は証明しない。
raw waitの前後差と操作間gapから、今回観測できた遅延だけを区別する。

明示pytest observerはnode IDをhash化し、function名・単調時刻・phase結果を記録する。
parameter本文、絶対path、環境値、例外本文は観測へ出さない。
public `Popen.wait/communicate`の前後と帰還後raw wait、Job accounting、
debug event/Continue/停止要求（job key・PID/creation）、Stage C停止判断、pipe EOFを記録する。
観測失敗は元例外を置き換えず、完了時のobserver error件数で別に失敗判定する。
ctypes last-errorと元のreturn/exceptionを保持する。実SDK/model import/network拒否を維持する。
別cold processの内部Python frameまではhookを継承せず、外側の既存owner/公開waitを観測する。
観測付きrunを無観測heap/GC/順序の安定性証明にはしない。

### Astra High focused re-review handoff

判定: **P2修正のfocused re-review可。通し検証はTIMEOUTかつ途中FAIL、commit・統合不可。**
対象はbaseline `faa059fa7eef3a364ad99f29f9f5a773b315e2c9`からの未commit差分。
重点: 未作成endpoint、failed close後の残り回収、
primary object identity、exact OS帰還とEOF、pending slotのみの再試行、診断失敗での非干渉。
必要回帰は新P2 regressions、Stage C、Stage B native return、observer/host probe、
TtsService/Session/WAV/AppCloseと送信上限/保存先分離/default OFF。
`outputs/stage-c-p2-correction/`のbaseline、各focused失敗、related-final、full-onceを参照する。
新規P2 16件、Stage C 38件、Stage B exact帰還11件、host 6件、observer 3件を再評価する。
baseline 9 FAILからの修正を確認し、実装報告だけで許可判定しない。
途中FAILの詳細と通しcoverage未完了は検証blocking残件として引き継ぐ。
通しTIMEOUT/FAIL/native abortの証拠を残し、分割成功で置き換えず、commitしない。
既存Qt P1、歴史的cross-process P2、device path/TOCTOU/native IO制限、実Runtime未検証は継続する。

### P2修正Taskの最終状態

- branch `codex/stage-c-isolated-worker`、HEADは`faa059fa7eef3a364ad99f29f9f5a773b315e2c9`を維持。
  通し検証未完了のため追加commit/stageなし。merge/push/branch削除も実施しない。
- 保護manifestのSHA-256は上記期待値と一致。untrackedのまま変更・stage・削除なし。
  読み取り不可cache 2箇所はUNVERIFIED、ACL変更なし。
- `post-full-integrity.json`で本検証文書以外の9ファイルの通し開始前hash一致、Stage B共有source非変更、
  旧coverage記載の保存log 5ファイルのhash一致を確認。本検証文書だけを結果で更新した。
  通しjournal内でも新P2 regression 16件のcall PASSを確認。
- `final-process-inventory.json`のTask関連Python process残存は0。
  これは補助inventoryであり、exact handle/creationとJob accountingの証拠を代替しない。
- 共有7-day Usageは開始 **81%使用**、終了 **82%使用**。共有枠の差をTask単独消費量と断定しない。
- 実workerはpreflightで拒否、実GPU/TTS/OpenAI要求0。SilentCipher/実SDKを使用せず、
  通常製品起動・保存契約とdefault persistence OFFを維持する。

今回の変更対象は以下の10ファイル（新規6、既存4）。新規証拠はignoredな専用outputへ保全する。

- `app/smoke/stage_c.py`
- `docs/stage-c-worker.md`
- `docs/stage-c-verification.md`
- `tests/test_stage_c_worker.py`
- `tests/test_stage_c_cleanup.py`（新規）
- `scripts/observe_worker_verification.py`（新規）
- `tests/worker_verification_entry.py`（新規）
- `tests/worker_verification_observer.py`（新規）
- `tests/test_worker_verification_host.py`（新規）
- `tests/test_worker_verification_observer.py`（新規）

## Stage C evidence retry P2修正（Astra focused REQUEST_CHANGES後）

2026-10-17。追加commitは禁止のまま、証拠再取得の新P2と限定診断を実施した。
開始HEADは`faa059fa7eef3a364ad99f29f9f5a773b315e2c9`、main/origin/mainは
`71bb329ab015d3f5f1a6d4b5868ee633f2b00530`。開始時の既存4変更・新規6ファイルと
保護manifestをAstra `sc-rereview/initial-hashes.json`の全11 hashと照合し、すべて一致した。
`outputs/stage-c-evidence-retry/initial-integrity.json`へ記録した。旧記録は変更しない。

### 新P2の原因と解放順序

前回修正では、共有ownerが物理帰還後に`exception_evidence()`で失敗すると、次回は
`verified=True`のため取得を省略した。Stage Cの`_capture_return()`も例外証拠を要求せず、
未取得のままhandleを解放して完了できた。Astraの独立probeは取得回数1のまま完了する
反例を保存している。前回の`base_evidence`回帰は復旧後の実取得をassertしていなかった。

最小の解放gateとしてStage C専用`_WorkerJob(DiagnosticJob)`を追加した。
停止・debug event・exact OS帰還は共有実装を再利用し、共有sourceは変更しない。

| 状態 | 次の責任 |
|---|---|
| OS帰還未確認 | 既存ownerが停止・event pump・exact handle wait・Job accountingを続ける |
| OS帰還済み、例外証拠未取得（`None`） | 同一Job/record handleを保持し、close入口で再取得する |
| 証拠取得済み（空tupleも有効） | snapshotを保持し、native handle解放を進める。証拠の重複取得はしない |
| metadata/handle close失敗 | 元原因・snapshot・未完slotを保持して再cleanupする |

`_capture_return()`はsnapshot未取得なら完了にせず`return_evidence`を保持する。
初回取得失敗後の同じcleanup内で無条件に再取得せず、次のcleanupで有効handleから試す。
証拠失敗中でも物理帰還後のpipe EOF/FD/artifact回収は進む。primary timeout/okと
cleanup例外履歴は独立に保持する。native custody取得前のJob構築失敗には存在しない証拠を
要求しない。製品owner、Session、保存、実Runtimeの契約は変更しない。

新回帰7件は、hang/既にverifiedの正常終了 × 一時/継続障害4件、空/非空snapshotを取得後の
native handle close障害2件、custody取得前のJob構築失敗1件。
継続障害では取得回数1→2→3、Job/handle同一、pending、実record handle signaledを確認し、
復旧後の4回目で取得して一度だけ解放する。一時障害は次cleanupの2回目で取得する。
snapshot取得後のclose失敗では再取得0回、各native handleの成功closeは一度だけである。
非空snapshotの保持testは合成markerを使い、実native例外を発生させた主張ではない。

### 実行記録（新規専用output）

各runは既存`VerificationHost`を使う。Task用orchestratorは`outputs/stage-c-evidence-retry/run.py`。
専用rootを新規作成し、90/120/180/240/300秒の外側上限を指定した。既存のtest timeout、
assertion条件、除外条件は緩和しない。1200秒の通し全件検証は**実行していない**。

| run | 結果 |
|---|---|
| baseline | 修正前4 FAIL / 1 PASS。成功済み証拠保持はpositive control。testのfinallyで所有資源を回収。 |
| baseline-assertions | 同じ修正前4 FAIL / 1 PASS。解放spyが未取得解放を拒否し、取得未実行/再試行欠落を固定assertionで検出。元logも保持。 |
| evidence-first | 21 PASS、7.02秒。最初の新5件＋旧16件。 |
| focused | collection ERROR、0件。Stage B testファイル名の指定誤り。exit 4の記録を保持し、実在するpathへ訂正。 |
| focused-corrected | 84 PASS、27.96秒。 |
| emergency-single-minimal | 1 PASS、2.61秒。native/Popenラップなしの最小観測。 |
| emergency-prefix-minimal | 8 PASS、18.95秒。直前7 node＋対象の既存順序。 |
| emergency-prefix-native | 同じ8 nodeがPASS、19.41秒。native/Popenラップあり。 |
| related-ownership | **475 PASS / 1 SKIP / 1 FAIL、200.31秒**。下記Stage B分類FAILを保持。再実行で置換しない。 |
| related-qt | 176 PASS、43.01秒。AppClose、Emergency Recovery、product composition、main/default OFF。 |
| focused-final | **85 PASS、28.12秒**。P2 23、Stage C 38、Stage B exact帰還11、host 6、observer 7。 |
| evidence-final | **23 PASS、7.59秒**。pending evidence slotと復旧後の元cleanup例外保持assertionを強化した最終test。実装変更なし。 |

SDK実importを伴う既存1件だけを従来どおり禁止deselectに指定し、今回選択したファイルには
そのtest自体を含めていない。追加除外はない。SKIP 1件は既存Windows symlink権限不足。
全runで外側root signaled、Job active=0、host/observerエラー0を確認。
最終focusedの外側29.265秒・Job total=222、最終P2の外側8.875秒・Job total=44。
最終Task関連process inventory残存は0。inventoryはexact handle証拠の代替ではない。

### Emergency Recovery FAILの限定診断

旧通しの4351 PASS / 5 SKIP / 1 FAILと1200秒TIMEOUTは維持する。JUnit、最終traceback、
observer終了reportがないため、旧FAILの具体的assertion/例外分類は**UNKNOWN**。
Astraが確認した208.656秒時点のFAILと、全体予算到達TIMEOUTは別の観測である。
旧1912.484秒帰還の根因も解決していない。

対象の3条件を弱めず、順序を保つ独立assertionへ分けて固定IDを付けた:
`ER_NORMAL_SAFE_QUIT`、`ER_NORMAL_OWNER_THREAD_CLEANUP`、`ER_NORMAL_EMPTY_CHECKPOINT`。
probeはQt disposed、Storage physical close、Emergency settled、破棄通知数とowner外件数を
boolean/件数だけで返す。会話、環境、path、例外本文は追加観測へ出さない。

observerは失敗時点で例外型・source basename/行・固定assertion ID・期待True/実booleanを
保存できるようにした。限定診断flagではpytest/JUnitのraw longreprとcapture sectionを
固定通知へ置換するが、失敗判定・元例外は保持する。秘密を持つ例外の非文字列化と
redaction、boolean採取をunit fault-injectionで確認した。

最小観測はnode/probe/失敗metadataだけであり、完全無観測の対照ではない。
native/Popenのラップだけを外し、単独1回・直前7 node付き1回・native付き同順序1回を
比較した。必要なQt回帰でも対象が1回実行され、合計4回とも3条件はTrue、Qt disposed/
Storage physical close/Emergency settled=True、破棄通知4・owner外0だった。
native付き限定runでは子process exit 0、公開wait/communicate帰還後raw wait 0も観測した。
観測の有無による差はこの範囲では出ていない。単独PASSや近傍順序PASSで旧FAILを取り消さず、
full collection/heap/GC/長い先行順序の間接作用やobserverの影響を排除したとも判断しない。
不足するのは旧失敗時点の例外分類/3 booleanと、再現条件である。原因確定のために反復を増やさない。

### 関連ownership FAILと診断側の限界

`test_partial_failure_exact_tree_return[exit2-python_exit-2-base]`が
`tests/test_stage_b_partial_process.py:49`でAssertionError。
期待failure kind=`python_exit`に対し実際は`timeout`だった。元30秒のtest側実行上限は変更しない。
Stage C専用JobはこのStage B runには使われず、共有sourceも不変だが、間接作用を含む
帰属/根因は未確定。共有契約やtimeoutを変更してこの失敗を修正しない。

該当nodeのJob key=7、total=3、停止要求raw 1、最終active=0、raw wait 0、ownerの
Job/process retained=Falseを観測した。外側hostは201.187秒、exit 1、Job active=0/total=198。
失敗は正常終了分類の期待差であり、後続回収の未到達を示すものではない。
ただし関連回帰全体はPASSではなく、**Stage B契約の総合判定はUNVERIFIED**とする。
独立11 exact帰還回帰PASS、共有source不変、上記停止帰還の観測は個別の証拠として残す。

このnodeのobserverではctypes HANDLEの`int()`変換により一部identityがUNKNOWNだった。
診断だけを`.value`対応へ補正し、PID再openをせず同じhandleで観測するunit probeを追加した。
公開waitラップは入口のctypes last-errorも復元する。最終focused 85件で確認したが、
失敗した関連runやEmergency限定比較を再実行してはいない。古いUNKNOWNを後から既知へ変換しない。
根因と無関係なnative IO/スケジューラ/観測介入の可能性は残る。

### Astra High focused re-review handoff（evidence retry）

判定: **新P2のfocused再審査へ提出可。追加commit・統合は保留。**
baseline HEAD `faa059fa7eef3a364ad99f29f9f5a773b315e2c9`の未commit差分を対象とする。
開始review hashは`initial-integrity.json`、今回の試験と失敗は専用output、最終hashは
`end-integrity.json`を参照。前回10ファイルに診断用の既存test/probe 2ファイルが加わり、
既存6変更・新規6、stage/commitなし。前回の変更をreset/破棄せず保護した。

重点は次の4点:

1. `verified`と証拠None/空tupleを分離し、未取得時は同一live handleからclose前に取得すること。
2. 継続/一時障害、成功済みsnapshot、handle close失敗、未作成Job/pipe、元timeoutと残りcleanup。
3. 旧P2-A/BとStage B exact帰還、diagnostic redaction/last-error/identityの非干渉。
4. Emergency旧FAIL UNKNOWNと、新しいStage B部分失敗分類FAILをcommit前の検証残件として評価すること。

共有7-day Usage: 開始**83%使用**、終了**84%使用**。差はTask単独消費量ではない。
実GPU/TTS/OpenAI要求0、SilentCipher未使用、real worker拒否、default persistence OFF。
保護manifestは期待SHA-256を維持し、未変更・未stage・未削除。読み取り不可cache 2箇所は
UNVERIFIED、ACL変更なし。旧P1 Qt abort/P2 cross-process timeout、device path、TOCTOU、
native IO完全隔離、実Runtime未検証を解決済みとしない。local commit、通し再実行、統合は行わない。
