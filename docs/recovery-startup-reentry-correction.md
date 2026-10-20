# Recovery → Startup 再入場是正

## UI遷移ack是正（2026-10-20）

Task: Recovery Re-entry — UI Transition Acknowledgment Correction。
推奨GPT-6.1 Sol / Very High。実行Model/Effortのexact metadataは取得できず、一致確認不可。
開始HEADは`2f17f0961f2df79a2fec1525971c156b1f5016a0`、branchは
`codex/long-character-prompt-v2`。共有7-day Usageは開始64%。終了値と最終commit完全SHAは
チャット最終報告に記録し、共有枠の変動をTask単独消費量としない。

先行Astraレビューの`outputs/long-character-v2/review-reentry-20261020-01/review-results.json`と
`native-probe/pytest.log`を参照した。タイトルへの実`QStackedWidget.setCurrentWidget()`が
副作用前に例外を返すと、`accepted=True`だけを根拠に次の配送を成功ackしていた。
Emergencyは唯一の未完了通知を破棄し、Startupはタイトル以外で入場待ちのまま残った。

### 受理・表示・継続の責任

`_RecoveryEntry.accepted`はexact Recovery証拠を一度受理したfactとして保持する。
UIの完了と通知ackは同じrecordの`transition`から判断する。

| 状態 | 意味と再配送 |
|---|---|
| `pending` | 正当性確認後のUI引継ぎ前。まだ画面完了のackではない |
| `title` | 起動先を捕捉済み、タイトル表示が未確定。同じ通知からこの表示だけを回収する |
| `dispatched` | 既存の通常route／upgrade表示へ引継ぎ済み。Navigationを再dispatchしない |
| `complete` | タイトル表示確定、または通常routeの帰還を確認済み。重複配送はackだけを返す |

`entering`は同期配送frameの再入ガードで、未完了の再入はFalseを返す。
新規owner・終了制御・保存権限ではなく、既存StartupのUI進行記録だけである。
`_entry_pending`は入場gate、`_title_pending`はタイトル通過待ちのまま分離する。
入場gateを解除するのは従来の`_complete_entry()`だけである。

タイトル回収では毎回、元effect（generation／Navigation／Binding）、同じStore/session、
Settings worker、Recovery epoch/certificate、exact OPEN_NORMAL record/result/ack、
file worker・core・adapterの責任解消とshutdown latchを再確認する。
画面revisionは元revisionのまま、またはその一回の遷移で`+1`かつ実currentWidgetが
exact titleである場合だけ認める。別画面を往復してtitleへ戻っただけでは認めない。
表示前例外は未完了の通知を保持する。表示後return lossは現在のwidget／revision／effectを
確認し、`setCurrentWidget()`を繰り返さず完了できる。
例外だけを無視して成功にせず、`accepted`をFalseへ巻き戻さない。

`_title_confirmation`は表示後に再検証したeffectとrevisionだけを保持する不活性な表示証拠。
stack変更・通過・shutdownで失効する。通常Startupもこの表示確定を共用する。
確定前はTitleScreenを無効にし、同期`proceed()`で一回限りのUI latchを消費しない。
`continue_title()`とRecoveryの明示original-openも確定したtitleを要求する。
表示確定後の明示操作は既存の一回限りの通過／Navigationへ接続する。

通常routeの帰還は内側の`_complete_entry()`で記録するため、外側Startup呼出しのreturn lossで
完成済みNavigationを作り直さない。通常route自体の未確認例外は`dispatched`のまま保持し、
新しいNavigationを推測・再作成しない。今回の再試行対象は未完了のタイトル表示に限る。
OPEN_NORMAL、durable Recovery、SQL、保存owner、既決Stop／Navigation／shutdown winnerは再実行・変更しない。

### 回帰証拠と残件

今回の新規証拠はignored `outputs/ui-reentry-20261020/`、SQLite/INI/TEMP/TMPは
短い`outputs/long-character-v2/u20-*`の新規隔離rootを使用する。
既存ログ・backup・ACL制約cache・venv・モデル資産は変更しない。

`test_recovery_startup_reentry.py`に実stack呼出し境界の表示前例外、表示後return loss、
同期AppClose、同期再配送／早期title操作、受理済み未完了通知の失効、
タイトルON/OFF×4起動先、Startup帰還喪失を追加した。
同じOPEN_NORMAL submission／resultを保持し、再配送後のStore再submissionとcore再finishが0回、
完了後のNavigation／selection／activationのexact identityが同一であることを確認する。
既存の通知再入テストは、進行中の配送を成功ackにしない期待へ強化した。

別PID probeは実`app.exec()`で同じ3つのnative title境界を通す。
既存Store hookの`before_recovery_promote`を数え、OPEN_NORMALが1回だけであること、
同じ元Turn ID/seqから履歴を再構築して次の明示Fake送信を保存できることを確認する。
同期AppCloseは実`currentChanged`内から開始し、送信0回・新規Navigationなし・後着通知拒否を確認する。
自然なevent loop帰還、全Store QThread、Settings worker、file worker、close job、
既存Qt ownerの正式barrier／native回収を帰還証拠にする。

途中の失敗は別記録として保持する。
`before`は旧sourceで新規契約の4 FAIL（未導入completed属性・未完再入ackを含む）。
`first`は58 PASS / 1 FAIL、`before-diagnostic`は1 FAILで、新規テストが
`open_original()`による正当な保留通知の再配送を観測していた。Startup直接入口へ観測を修正した。
`correction`は新規Recovery 50 PASS後、probeがworker専用メソッドをStoreに求めた
`AttributeError`で1 FAIL、子PIDは`0xC0000409`。これは正常な物理帰還証拠ではなく、
製品のnative異常解消の証拠にもしない。正しい既存Store hookによる計測へ修正した。
`eight`／`focused`はPowerShellの未引用`@`引数省略で対象が空になり、収集段階で中断した。
traceのtest開始記録はなく全件検証として扱わない。runnerは対象省略を起動前に拒否するよう修正した。
`native-signal-close`は2 PASS / 1 FAIL。実title変更後の同期closeを強化した際、終了済みの
遅延通知が破棄済みstackを読む順序を検出した。終了／effectのpure確認をwidget観測より前へ移した。
故障callback内の検証は外側でassertし、製品の例外回収がテストassertionを飲み込まないようにした。
`3141cdbc6055c011b5433a8b6483a86dc24869f3`で重要回帰124件はPASSしたが、追加の
`focus-observation`で通常titleのkeyboard focus喪失1 FAILを検出した。
確定前の無効化中にfocusを要求していたため、有効化後にcurrent titleを再確認してfocusを設定する。
通常／Recovery両方のfocusとEnter通過を製品回帰へ追加し、別のlocal commitへ収める。
修正後の結果および最終commit上の重要回帰は各`*-corrected`／`final-*` logと最終報告を参照する。

| local commit前の検証 | 結果 |
|---|---|
| `independent-original`（保存済みAstra native probe、変更なし） | 3 PASS |
| `eight-corrected`（元Recovery 8件、後続assertion／teardownまで） | 8 PASS |
| `focused-corrected`（Recovery／Startup／Settings lifetime／AppClose／shutdown） | 334 PASS / 1 deselected |
| `related`（R5保管／F4／v2／Speech／Stop／Startup custody／別PID起動） | 170 PASS / 2 SKIP |
| `precommit-title`（通常title／設定／受理済み未完失効／全起動先） | 37 PASS |
| `native-signal-corrected`（実title境界4件＋別PID Fake E2E 5件） | 9 PASS |
| `focus-corrected`（通常／Recovery keyboard focus＋native境界＋別PID） | 11 PASS |

各実行の先頭にHEADとsource SHA-256を保持する。途中sourceのPASSは最終commitの結果へ読み替えない。
特に`focused-corrected`／`eight-corrected`はタイトルlatchとclose観測順序の最終強化前であり、
最終commitでは元8件・新規Recovery全件・通常title・native probe・別PID・直接重要回帰を再実行する。
focus追補後の最終commit検証は`final-corrected-core`／`final-corrected-eight`／
`final-corrected-critical`に分け、最初のcommit上の124 PASSと区別する。
SKIPはhardlink作成WinError 5とjunction作成exit 1。deselectedは既知のhardlink作成拒否1件。
この除外でACLを変更せず、環境制約をPASSへ読み替えない。

先行レビューの長いpath由来17 FAILは短いrootで修正なしにPASSした履歴であり、今回の新規FAILではない。
hardlink作成のWinError 5、junction作成権限、過去native異常、clipboard、app-data layout、
watchdogと長文Editor性能の残件は継続する。連続full suite／実ユーザーDB／HKCU／LOCALAPPDATA／
実API／GPU／TTS／checkpointの検証は行わない。

### Astra重点再レビューへの申し送り

受理factとcomplete ackの分離、元revisionから一回だけのtitle遷移、
表示後例外時のcurrentWidget／effect／epoch再確認、同期再入中のFalse、
確定前のUI latch非消費、AppClose後の非再入、完成済みrouteの非再dispatchを独立評価する。
元Recovery 8件の後続assertion、全起動先、draft保持、UNKNOWN／古い世代の拒否、
main/subと全文50k、VERIFIED_RETAINED、F4、Speech／exact Stop、別PIDの物理帰還を確認する。
R5／v1/v2 canonical・容量・default persistence OFF／明示`--persistent`は変更しない。
main統合・push・branch削除は行わず、独立再レビューはPendingとする。
開始・commit前・終了には`verify_repo_state.ps1`を適用する。main／origin/mainと実remote mainは
`5ab242a27214440178569320a778a1e2c4e5f055`。最初のsandbox内remote照会はnetworkエラー、
読み取り専用の権限拡張後の照会は成功した。remote上のfeature／保留branch refは見つからず、
local tipを確認対象とする。manifestのuntracked／SHA-256、保留branch tipは指定値を維持する。
別の最新版開発方針文書は特定できず、実在AGENTS.mdとarchitecture／関連ADRを適用した。

## 先行Recovery再入場是正の記録

2026-10-20。Task: Recovery → Startup Re-entry Handoff Correction。
推奨はGPT-6.1 Sol / Very High。実行Model/Effortのexact metadataは取得できず、一致確認不可。
開始branchは`codex/long-character-prompt-v2`、HEADは
`81475d59e8d2e66d51e878a60d04747db88fd075`。
main / origin/main / 読取り専用で照会した実remote mainは
`5ab242a27214440178569320a778a1e2c4e5f055`。
共有7-day Usageは開始55%。終了Usage・最終commit SHA・最終commit検証結果はチャット終了報告に記録する。
共有枠の変動はTask単独消費量としない。独立Astraレビュー・統合判断は別途必要。

## 根因と修正

[Integration Gate](long-character-prompt-v2-integration-gate.md)の3版比較と
`outputs/ig21/{main,previous,current}.log/.jsonl`、durable gate probeを確認した。
本Taskでも開始sourceで同じ8 node＋Startup draft 1 nodeを再実行し、
**8 FAIL / 1 PASS / exit 1、144.07秒**を再現した。
保存/disposition/元owner handoffが完了しStoreがREADYでも、Startupの失敗起動に由来する
`_entry_pending=True`が残り、Recovery側の`character_selection()`がdecoratorで無実行となる。
`_routed=True`と非READYの旧StartResultにより通常入場にも戻れず、`open_original()`は成功を返していた。

製品変更は`emergency_backup.py`と`persistent_startup.py`に限定する。
保存owner、SQL、schema、R5、Input/Binding/provider権限は追加・変更しない。

1. 自動CHECK/空inventoryのpromotionは、Startup初回結果・Settings読込とcallback frame帰還を待つ。
   初回failure表示による正規のview更新を、復旧開始後の別操作と混同しない。
2. Recovery開始時にexact Startup effect（generation/Navigation/Binding）、view revision、
   Store session、Settings worker、scan/action世代を捕捉する。非同期完了時に新しい世代を取り直さない。
   初回入場が未完でNavigation不在なら、この操作自身の既存本文保護viewを先に投影し、
   SQL受理後の正規の保護表示を別ユーザー操作と混同しない。投影中の別generation/Bindingは拒否する。
3. 元command/Turn/seq/terminalの復旧・disposition/readbackは既存ADR-0007をそのまま使用する。
   OPEN_NORMALのexact record/resultを元coreで回収・ackし、finish未完なら同じ通知を保持する。
4. 同じfile workerで最新inventory certificateと保管物を再確認する。登録済みjobはqueued markerで
   同一性を保持し、enqueueの前後return lossから重複jobを作らない。
5. file worker/通知/queue、元ticket/handoff/retention、adapter/registryの責任解消と
   exact Store/Settings/epoch/effect/resultを確認した後、Startupが通知を一度だけ受理する。
   旧StartResultの失敗事実は保持する。受理factはQt通知より前に記録し、再配送から再routeしない。
6. 通常のtitle/起動先へ戻り、入場gateの解除は既存title通過と共通の`_complete_entry()`だけで行う。
   明示「元の会話を開く」は復旧後titleを通過できるが、通常openのexact Navigation受理を戻り値で確認する。
   metadata/history/render/Settings rememberと既存sending_readyは従来どおり必要。

OPEN_NORMAL後のpeer追加は再確認で閉じ、追加copyを旧同意に含めない。
後続のcurrent CHECK/明示解決は、完了済みの同じStoreのOPEN_NORMAL recordを保持しつつ、
その操作開始時のeffectと新しいinventoryに対応する別通知を作る。旧通知の再利用やDB再writeはしない。
検証境界間の外部変更は次のexact send leaseでも検出し、UIのREADYを送信permitへ代用しない。

## 安全性と互換性

未完record、未ack、UNKNOWN/EVIDENCE_MISMATCH、result/operation/digest/owner不一致、
不完全scan、旧certificate、別generation/view、別Store/Settings worker、AppClose/core latchでは
新規入場を拒否する。同期再入・通知return lossは同じ受理factへ合流する。
未送信draft/heldを自動破棄・送信せず、旧providerを再実行しない。
古い受理済み通知のackは、後から選んだCharacter/Conversationを変更しない。

未upgrade v1の歴史的限定Recovery後はUPGRADE_REQUIREDを表示し、入場gateを閉じたまま
別の明示maintenance要求を待つ。RecoveryをR5の開始権限にしない。
VERIFIED_RETAINED、backupのidentity/hash・双方向検証、v1 golden、v2容量/期限、
50,000文字の全文instructions、default persistence OFF、final後Speech、exact Stopは変更しない。
Store/Settings/file worker/QThreadの物理帰還と既存AppClose barrierをそのまま使用する。

## 証拠と検証

全新規stdout/stderr・per-node call/teardown・owner snapshotはignored
`outputs/reentry-20261020/`。TEMP/TMP/SQLite/INIは各実行の専用root、
R5対象は`outputs/long-character-v2/reentry-*`以下の新規合成fixtureだけを使用する。
runnerのwatchdog停止は正常なowner帰還の証拠にしない。

- `before.log`：元8件の全FAILを再現。`after-first.log`は9 PASS / exit 0。
  後半の履歴再構築・後続send・peer publication・lease・AppCloseまで完走した。
- 新規`test_recovery_startup_reentry.py`：正常/設定起動先、exact証拠、未完/UNKNOWN/不一致、
  古い世代/遅延callback、SQL実行中のgeneration変更、Character切替、AppClose/core latch、
  同期再入/二重通知/return loss、file check登録return loss、draft保持、v1製品復旧を検証する。
- `related.log`：**1842 PASS / 2 SKIP / 1 deselected / exit 0、409.88秒**。
  本Taskで新たに実行したStorage/create/initial/terminal/Binding/Input/core/shutdown/Settings/
  通常Startup/AppClose/rename/F2の回帰。元1842 PASSの記録とは別実行である。
  途中のsourceに対する広域証拠であり、最終commitのfocused/関連/別PID検証は終了報告と最終logを参照。
  SKIPは既存junction作成権限制約、除外は実ユーザーapp-data layout 1件。
- 別PID Fake E2Eと最終commit検証のnode・結果・exitは各log/JSONLとチャット終了報告に記録する。
  通常AppClose後の同Conversation継続、main/sub ID/history/digest、全文50k、正式保管、
  F4/worker帰還、Speech/Stop、Startup custody/native owner-threadを対象にする。
- 最終sourceの`precommit-complete.log`は**41 PASS / exit 0**（追加32件＋元8件＋Startup draft）。
  `recovery-exec-corrected.log`は**2 PASS / exit 0**。別PIDのrestore/次回起動断念について、
  実`app.exec()`内の同Conversation履歴再構築・明示後続送信・元Turn ID/seqを確認し、
  通常AppCloseによるStore/Settings/file/core/native回収後にevent loopが自然帰還した。
  初回`recovery-exec-precommit.log`の2 FAILはadapter進捗完了をterminal保存完了と誤認した
  probe待機条件の不備。coreの論理責任解消も待つよう直し、最終DB assertionは維持した。
- `feature-e2e.log`は600秒の診断watchdogで中断。per-nodeは**546 PASS / 2 SKIP / 1 FAIL**、
  549件のteardown PASS、残り9件は未完。FAILは既知領域の`copy_windows`で、
  中断前に詳細tracebackを回収できず根因UNKNOWN。通常Startup/長文/R5/Speech/Stop/Navigation/
  別PIDの完了nodeはJSONLに保持する。watchdogのexit 1をnative異常/正常owner帰還に読み替えず、
  未完Startup custodyは別の新規PIDで全41件を再実行する。clipboard解析は自動拡張しない。

途中結果も保持する。`reentry-new.log`は追加テストの同一widget再選択による観測不備と、
draftが正しく入場を閉じる場合の期待/cleanup不備で2 FAIL / 22 PASS / 1 teardown ERROR。
widget変更を実確認し、draftの拒否をassertしfinallyで合成入力を回収した
`reentry-second.log`は24 PASS。元8件の期待は緩和していない。
`focused.log`は136 PASS / 2 FAIL。そのうち1件は新規peer追加後の再入場停止を検出し、
current操作開始時のeffect捕捉へ是正した。`peer-probe.log`にも同じ失敗を保持する。
残る1件は既知hardlink作成WinError 5で、復旧8件と分離する。
`peer-and-eight.log`の9 PASS / 1 FAILと`alias-diagnostic.log`は、自動CHECKが初回表示より先に
effectを捕捉する競合を検出した証拠。初回Startup観測/frame帰還待ちで是正した。
`focused-corrected.log`は138 PASS / 2 FAIL（同じalias表示競合とhardlink）。
`eight-latest.log`の8 PASS / 1 FAIL、`alias-protection-view.log`の1 FAILも保持する。
SQL受理で必要になる既存保護viewを操作開始時に投影してrevisionを捕捉する是正後、
`alias-owned-projection.log`は1 PASS / exit 0。
これらの失敗や最終是正前のPASSを、最終sourceの結果として読み替えない。

過去の0xC0000409、0xC0000005、Startup draft timeout、teardown ERROR、広域中断/continuous full suite、
clipboard/Qt app-data layout、watchdog不安定性、長文Editor性能の残件は維持する。
今回の正常終了から過去native異常の原因解消は断定しない。hardlink/junctionのACL変更もしない。

## Git・保護対象とReview Handoff

実在AGENTS.md、architecture、ADR-0007/0008/0009、Startup custody、Recovery/Store/
Composition/Persistence/Binding/Navigation/AppCloseの実装・テストを参照した。
別の最新版開発方針文書は特定できず、実在AGENTS.mdを適用した。
実API/GPU/TTS/checkpoint/依存追加、実ユーザーSQLite/HKCU/LOCALAPPDATAへのアクセス、
upstreamへの書込み、merge/push/branch削除/reset/clean/config変更は行わない。
既存outputs/model cache/venv/ACL制約cacheを保持する。
保護manifestはuntrackedのままSHA-256
`CB72D09DFCC8F69AD0EEBD0C559BCDE2BD473AA885E67A631B8B8CB9787F5604`、
保留branchは`1278bf7f7a8dd61453b483dec698794e6b3e1a09`を維持する。

Astra重点：開始時effectと初回Startup観測の順序、元record/result/ackの照合、
最新inventory追加後の別通知と旧callback失効、queued markerとreturn loss、
受理factの同期再入、title/明示openとdraft保護、v1 upgrade待ちを実コードから独立評価する。
元8件の後半assertion、SQL中のgeneration変更、AppClose/core latch、Qt実event loopの
Store/Settings/file worker/QThread帰還、R5保管物/長文の別PID回帰を確認する。
hardlink環境FAILと過去native異常UNKNOWNは今回の製品修正の判定から分離し、未解決として引き継ぐ。
