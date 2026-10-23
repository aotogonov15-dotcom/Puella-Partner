# 製品 Input admission / held-draft

`InputAdmissionOwner` は [architecture の R1 admission](architecture.md#保存待ちと-r1-admission) を独立実装する。新しい保存 policy、runtime authority、discard consent は導入しない。[独立 UI / Speech bridge](ui-speech-bridge.md) への明示注入は可能だが、default composition へ接続せず、default persistence sending は disabled のままである。

実MainWindow/ChatPanelへの明示opt-in接続は[製品composition](product-composition.md)で実装済み。
実revisionとcanonical receiptのclear、shutdown時の未送信editor本文保持はQt editor adapterが担う。
本書の独立buffer契約を維持し、defaultのlegacy editorは変更しない。

## Composition と入口

明示 open 済みの `ConversationBindingOwner` と、同じ exact registry / preparation store を使う新規の専用 `PersistenceChatExecutionAdapter` を注入する。既に非 retirement execution がある adapter は、未知の predecessor を取り込まないため拒否する。store start/create/close、Conversation の自動作成、activation/Session の選択は行わない。

全 mutation と observation は構築した event-loop thread で行う。別 thread からの mutation は拒否する。provider/worker の通知は従来どおり canonical adapter/core に入り、その event loop が `advance()` を駆動する。同期 callback の再入は許すが、進行中の submit/advance を二重実行しない。private field の外部書換えや不正な injected owner は supported API の対象外である。

| API | 契約 |
|---|---|
| `capture(ChatSubmission, activation, selection)` | 本文・revision と exact activation/selection を不変な `InputIntent` に捕捉。request/Turn/worker は作らない。 |
| `submit(intent)` | 一回の intent の正式受理、未受理 draft、拒否を canonical `InputReceipt` に記録。同じ intent の重複は同じ receipt。再入中の `IN_PROGRESS` は未確定の観測であり clear の許可ではない。 |
| `intent.receipt` | submit の caller return / notification loss 後も受理事実を再取得できる。 |
| `submit(intent, draft_only=True)` | 同じ exact selection/activation の既存最新 draft を編集。依存が解消していても request へ昇格しない。 |
| `resubmit_draft(intent)` | 最新 draft への明示的な送信操作。editor の明示再試行と共通の `intent.resubmission` を送信前に保持し、再入・return loss・重複呼出しを同じ canonical intent/receipt へ合流させる。既存の再試行連鎖は末端の結果を回収する。保存完了や ack から呼ばない。 |
| `acknowledge(receipt)` | 自身の exact canonical ACCEPTED receipt だけを冪等に受領。draft/rejection/複製 receipt は受理証拠にしない。 |
| `acknowledged(receipt)` | exact canonical receiptの受領済みfactを読むだけ。ackのcaller return loss後も回収でき、複製receiptや別ownerを成功扱いしない。 |
| `cancel(accepted)` | exact request/fence の停止。preparation 後は adapter/core の責任を維持。 |
| `selection_changed(cause)` | 明示 open / character switch の前に旧 selection と exact request を fence。draft は元 selection/activation に固定したまま保持。 |
| `latch_shutdown()` / `begin_shutdown()` / `advance()` | callback-free latchで新 Input/Binding/adapter/runner admissionを先に閉じ、既存 stop・保存・回収・handoff を継続。途中のshutdownを同じownerで再駆動する。store の physical close や quit は行わない。 |
| `observe()` | 本文なしの件数・generation。ack/advance/close 等を実行しない。 |

`InputEditorBuffer` は Qt に依存しない独立した editor 契約である。`edit()` が revision を進め、`capture()` が現在値を捕捉する。`acknowledge(receipt)` は exact 受理を owner に確認した後、捕捉した submission object、owner、activation、selection、revision、本文が現在の値に一致する場合だけ clear する。後着 ack、同じ本文への再編集、新会話の捕捉は現 editor を消さない。受理された古い入力の ack は成立しても、現在値の clear は成立しない場合がある。

拒否/draft 後に同じ editor revision を明示的に再送する caller は `capture(..., new_attempt=True)` で再試行 intent を捕捉する。editor と `resubmit_draft()` は共通の捕捉処理で元 intent の `resubmission` に再試行を保持する。editor が先に捕捉してまだ submit していない場合も、draft 再送はその exact intent に合流する。どちらの経路も既存連鎖の末端を先に回収し、未確定または ACCEPTED の同じ値は同じ intent に合流する。ack 喪失を新 request/Turn の生成へ変換しない。新しい editor revision、別 submission object、activation/selection/owner は別入力として扱い、本文や数値 ID/revision の一致だけで合流させない。通常の capture と遅延通知から自動再送しない。実ChatPanelは製品opt-in editor adapterで接続済みであり、既存legacy editorの挙動は変更しない。

## 正式受理と状態

入力の空白除去、切詰め、Unicode 正規化は行わない。空/whitespace-only、invalid UTF-8、不正な submission ID/revision、本文または accepted persona の既存 UTF-8 上限超過を request 登録前に拒否する。非 READY、store/session 不一致、失効 activation/selection も拒否し、editor と既存 request を新 intent によって supersede しない。

未選択の activation/selection は capture 時に `None` として表現でき、submit は typed NOT_READY receipt を返す。未選択入力を新 Conversation/activation へ自動転用しない。

callback-capable な coordinator observation、registry acceptance、binding の後にも再検証する。正式な receipt/held/draft の公開は binding → registry → core → storage → exact admission の保護内で行い、現在 selection、LIVE、exact activation/request、store/session、fence を維持する。この保護内で provider/UI/SQL write を呼ばない。reject 前に内部 registry request ができていた場合は、その exact candidate だけを停止・release する。release 失敗は局所 observation に残して再駆動する。

有効な送信操作では、保護内で exact predecessor/held の stop cause、fence、未保存本文 handoff 責任を登録してから receipt を公開する。receipt 公開後に caller return を失っても、その停止責任は保持される。adapter への停止配送は保護を出た後に行い、配送障害は `advance()` で同じ責任を再駆動する。

| 先行状態 | 有効な送信操作の結果 |
|---|---|
| predecessor なし、または保存依存が論理解消済み | ACCEPTED / `READY_TO_PREPARE`。最大一件の preparation 前 slot に所有し、advance から明示 adapter handoff へ進む。 |
| A の initial 保存未確認、provider-entry 前の worker 待ち、UNKNOWN、terminal 保存未解決 | 未受理の最新 draft。新 request/TurnId/ticket/command は作らない。未終端 A は superseded で停止し、既決 winner と保存責任は残す。 |
| A は provider-entry 済み、initial 確認済み、未終端で有効 | B を exact request として ACCEPTED / `WAIT_PREDECESSOR_STORAGE` に保持してから A を supersede。B に TurnId/context/worker/Speech/DB command は作らない。 |
| preparation 前の受理済み B がある | B を停止して本文 handoff 責任を登録し、C を未受理 draft にする。 |

受理済み preparation 前 slot は全体で最大一件、未受理最新 draft も最大一件。最新未受理 draft の更新は既存契約どおり置換する。受理済み B の本文を C の draft へ上書きすることは handoff ではない。複数の停止済み本文が残る場合、それらは送信 queue ではなく個別の未保存データ責任である。

依存は元 store object/ID/session、ConversationId、CharacterId と exact predecessor execution/ticket に相関する。同じ Conversation の reopen でも旧保存依存を飛ばさない。後続の preparation は core の logical outcome と block の解消を確認し、exact binding の現在性を再確認してから進む。先行 SUCCEEDED の terminal 保存未解決を context から飛ばさない。保存依存解消は runner/executor の physical return や capacity 解放を意味しない。その責任は既存 owner に残し、worker capacity は既存 runner/executor が判定する。`WAIT_PREDECESSOR_STORAGE` を capacity 待ちの名前として使用しない。

保存依存とlive presentationのsupersession対象は別である。有効な次入力の正式ACCEPTED publicationでは、同じexact selectionに残る旧accepted requestも既存Input guard内で `SUPERSEDED` のstop/fence対象へ含める。保存済みSUCCEEDED、凍結本文、terminal commandは変更しない。これにより旧Speechや未配送finalが保存完了から実行許可を得ない。receiptの公開やcallback再入より前にexact fenceを失効させ、adapterの停止配送とbridge/Speechの物理cleanupはguard外で継続する。無効・拒否入力、同じ受理intentの重複送信はこのsupersessionを行わない。保存順序の依存条件、draft-only更新、未保存本文handoffは従来どおりである。

## Handoff と停止

adapter の optional `ChatPreparationHandoff` は callback-capable check より前に caller に確保され、adapter は canonical execution を core 呼出しより前に記録する。prepare の return loss でも同じ execution に接続する。`UNACCEPTED` の正の証拠がある場合のみ同じ execution/request/submission/binding/accepted time で再駆動する。`IN_PROGRESS` / `UNCERTAIN`、receipt 不在、空 lookup、一般 exception から新 Turn を作らず、不明な入力責任を保持する。

TurnId のない停止済み held は準備 `NOT_MATERIALIZED`、live terminal は `CANCELLED` または先行 shutdown の `INTERRUPTED` とする。これは架空の Turn ticket への core semantic claim ではない。`UnsavedInputData` は元 submission と exact binding/request を不変に保持し、明示 `NonMaterializedInputOwner` の typed receipt と `owns(data, receipt)` を確認するまで元 registry owner を release しない。recipient の accept return loss、誤 receipt、release failure、callback 再入は同じ data と duty へ合流する。

adapter が execution を登録した後の registry release は adapter の責任である。core preparation が proven UNACCEPTED で停止済みの場合だけ、未保存本文 handoff 後に adapter の `retire_unprepared()` が exact input/no ticket/no worker/stop を再確認して release する。受理不明または ticket がある場合はこの入口で回収しない。materialized ticket の non-materialization・late initial COMMIT・terminal・retry・UNKNOWN は既存 `TurnPersistenceOwner` に残る。

切替/shutdown は held を preparation せず、古い draft を新 selection へ転用しない。後着 storage/provider completion は adapter/core に捕捉した元保存先だけへ適用する。保存失敗を legacy sending へ切り替えない。

## 終了境界とoptional AppClose統合

input observation は held、draft、未確定 preparation、stop/rejected-candidate cleanup、未受領 ack、未保存 data handoff と recipient の private retention を含む。recipient への移管だけで全体の件数をゼロにしない。
[通常GUIの明示draft処理](normal-gui-draft-settlement.md)は未送信editor/Input draftだけを対象とする。
受理済み責任や未解決の保存結果が残る終了は引き続きBLOCKEDとなる。

明示compositionは [PersistenceShutdownRegistration](persistence-shutdown.md) に同じexact adapterの `admission` と、存在する場合は同じadmissionの `bridge` を渡す。participantはbinding/bridge/adapter/core/storage/既存runtime ownerの最終barrierへInput observationを合成する。input の `settled` は store/runner/Session/Speech の物理終了を証明せず、既存 `PersistenceShutdownParticipant` の代替ではない。default AppClose wiringや通常送信は有効化しない。

`progress_pending` はheld、preparation/frame、停止、handoffを示す。draft、未受領ack、recipient retentionだけではprogress timerを回さない。明示ackや外部状態の更新後はparticipantの `notify_progress()` で再確認を要求する。閉鎖後の拒否入力と冪等shutdownは新義務を作らず、quit callbackの再入で終了判定を永久失効させない。受理不明や機械的失敗には最大1sの再観測を使い、未保存責任を解消したと推定しない。未送信draftへの明示処理を完了しても、受理済み本文・UNKNOWN・cleanup責任は解消しない。

`tests/test_input_admission.py` は連続送信、initial/terminal保存待ち、held置換、draft更新と明示再送、入力revision、exact identity、切替/shutdown、再入、受理/prepare/handoff/release return loss、UNKNOWN、capacityとの分離を検証する。一時SQLiteの正常保存と recent-pairs context への成功predecessor反映も検証する。実OpenAI API、GPU/TTS、upstream write は使わない。


新規送信には[Long Character Prompt v2](long-character-prompt-v2.md)の全文・model revision・期限gateを追加した。受理前のtyped容量拒否ではrequest／ticketを作らず、editor ack／既存request supersedeを行わない。既存READY／binding／Stop／AppClose条件は維持する。
