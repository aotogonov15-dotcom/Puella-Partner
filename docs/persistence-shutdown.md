# Optional persistence shutdown participant

後続の[自動退避・復旧確認](emergency-recovery.md)はfileworkerの実帰還と通知frameを
MainWindowの既存Chat barrierへ追加する。退避・書出し・ユーザー同意は、本書の保存・
mandatory settlement・Storage/Settings排他・Qt cleanup条件を解除しない。

`PersistenceShutdownParticipant` は、注入した composition の保存責任を既存
`AppCloseCoordinator` の runtime barrier に合成する。default `main.py` と
`MainWindow` の通常送信は legacy path のまま。Conversation 自動作成・選択、
通常editorの送信wiring、history UI、schema、R2/R3/B1/R5 は追加しない。
明示登録したInput admission / held-draftと独立UI/Speech bridgeの終了責任は合成する。
ADR-0001〜0005 の authority、first-winner、retry、physical ownership、executor
boundary を維持し、帰還証明は [ADR-0006](decisions/0006-executor-owned-physical-return.md)
の承認済み契約で拡張する。executor receipt backend と barrier 接続、resource 上限、
F1/F2/F3 修正を実装した。具体 API と検証は [実装契約](executor-post-return.md) を参照する。
feature branch は独立審査待ちで、default persistence sending は disabled。

## Exact ownership と使用 API

`PersistenceShutdownRegistration(owner, adapter=None, admission=None, bridge=None)` を participant の作成時、
または shutdown 前の `register()` に渡す。同じ owner/adapter の重複登録は冪等。
同じ owner に異なる driver、または別 owner の adapter を結び付けると拒否する。
shutdown 後は登録を変更できない。`AppCloseCoordinator(..., persistence=participant)`
が終了判定を合成する。participant 不在なら既存の終了 path を維持する。

永続起動compositionはshutdown前に`register_storage_close_guard(store, guard)`で、
登録済みownerに属するexact Storeのmetadata worker帰還条件を一度だけ追加できる。
guardはGUI thread上のpure/nonblockingな観測であり、通常/mandatory physical closeの開始前に
双方で検証する。false/例外ならStoreを保持し、既存shutdown進捗で再観測する。
SettingsWorkerはshutdownで受付・未書込みlock待機を閉じ、開始済み処理の結果と実thread帰還を
回収する。Future完了は帰還証明の代用にしない。guardはlogical ticketを成功扱い・破棄・
recoveryするpolicyを持たず、非登録compositionのclose開始条件は従来どおり。
このguardだけではStorage QThreadの自律障害終了を制御できない。永続起動の設定write workerは
queue公開前にexact Thread/受付closerをStore自身へ登録し、Storeの全finalization経路で
SQLite必須回収→設定受付close/実帰還観測→元QThreadで排他解放の順序を守る。
SettingsのFuture完了/通知喪失やGUI jobのreturn lossによってこのStore-owned責任を失わない。
詳細と実SQLite障害probeは[永続起動契約](persistent-startup.md#起動と所有権)を参照する。

Inputを含むcompositionは同じexact adapterの `admission` を登録する。bridgeがある場合は
同じexact admissionの `bridge` も登録する。driverはbridge → admission → adapter → coreの
最も外側一つだけであり、内側ownerを二重にadvanceしない。bindingはadmissionから観測する。
adapterは専用Input ownerの関連を一度だけ記録する。登録から既存Input/bridgeを省く構成と
Inputの二重接続は拒否する。shutdown latchとobservationでもexact関連を照合し、登録後の
bridge後付け等の不一致を安全終了へ変換しない。全compositionを揃えてから登録する。
bridgeのSpeech ownerはAppCloseに注入したexact pipelineと一致する必要があり、constructorと
後続registerの両方で検証する。全runtime ownerの生成・強参照保持・owner-thread破棄は
composition rootの責任である。別Speech ownerをlocal bridgeのlogical terminalで代替しない。

| Owner | 責任 |
|---|---|
| AppCloseCoordinator | global admission、runtime 全 owner の barrier、最終 quit authority |
| Participant | exact registration、Qt progress scheduling、観測の合成、exact close-job、body-free blocker 通知 |
| Input admission / Binding | accepted exact request、held/draft、supersede停止配送、未保存本文handoff、受理ack、元selection/loadの回収 |
| Bridge | canonical finalの受領/ack、native render、presentation完了、exact Speech停止配送。Speechの物理所有権は既存pipelineに残る |
| TurnPersistenceOwner | semantic winner、initial/terminal、retry/非変更照合、history/receipt/unsaved body |
| Adapter | worker、invocation、action/continuation、mailbox、callback acknowledgement、registry retirement |
| Configured executor（ADR-0006） | exact ticket の acceptance/未帰還、retained receipt/handoff、observer/pool/runnable cleanup、resource 上限 |
| ConversationStore | SQLite、connection/exclusive ownership、storage owner QThread の物理終了 |

core の `storage_owners()` は関連する exact storage lifecycle owner の tuple を返す。
後から core に登録された inspection owner も含む。connection、ticket 本文、private
maps、runner-private runnable を公開しない。persistent ID と observation generation
は不活性な相関値であり、execution/write authority を付与しない。

## Shutdown と progress

AppClose の global latch が成立した後、callback-capable admission closer より前に
participant の `latch_shutdown()` を呼ぶ。全登録 owner/adapter の callback-free
latch を揃えてから `begin_shutdown()` が canonical shutdown を実行する。
Input/bridgeのcallback-free latchもこの段階に含む。一つのlatchが失敗しても他の登録の
admissionを閉じる。失敗・途中までのshutdownは完了と扱わず、同じownerで再駆動する。
未 claim は core の `INTERRUPTED / app_shutdown`、既決 winner はそのまま。
adapter は preparation/provider-entry を閉じ、worker に cooperative stop を要求する。
initial wait 後の late COMMIT も同じ frozen terminal の保存へ接続し、provider を再開しない。

`drive()` は Qt thread で nonblocking な `adapter.advance()` を主要 drive とする。
adapter 不在の場合だけ `owner.advance()` を呼ぶ。participant は terminal、retry
classification/budget、UNKNOWN 解決、inspection write recovery を再実装しない。
Input登録時は `admission.advance()`、bridge登録時は `bridge.advance()` が内側の既存driveを
呼ぶ。shutdownではbridgeの通常50ms timerを停止し、participantのsingle-shot progressへ
駆動を移す。timer停止やbridgeのlogical settledはQt objectの破棄許可ではない。
core の `next_retry_at()` に合わせて single-shot QTimer を wake し、write retry は
core の既存 predicate と 100ms/500ms budget が判断する。

runner completion と `notify_progress()` は wakeup のヒント。再入・重複通知は
coalesce し、通知だけで責任を解消しない。進捗がない mechanical/physical 待ちと
一時 failure は 50ms から最大 1s の間隔で再観測する。idle な logical BLOCKED や
recipient retention だけでは timer を回さない。外部で既存 core API による非変更
照合などを追加した場合は `notify_progress()` で再駆動する。publication failure は
同じ責任を保持し、通知の再配送を行う。
Inputのheld、preparation/frame、停止配送、handoff、binding load、bridge callback/render等の
機械的待ちも再観測する。draft・Input ack・recipient retentionだけならtimerを停止する。
明示ackや外部ownerの状態更新後はcallerが `notify_progress()` を呼ぶ。ackを自動生成せず、
draftを送信・保存・破棄してtimerや終了条件を解消しない。

## Inputの最終barrier

`PersistenceShutdownObservation.inputs / bindings / bridges` は本文を含まないtyped aggregate。
これらのsettledもpreclose drainと最終quitの条件に含む。Inputはheld/draft、未確定preparation、
submit/advance/callback frame、停止・rejected candidate cleanup、未受領ack、未保存data handoffと
recipientのprivate retentionを合成する。bindingは未回収loadとlive binding、bridgeは未完final/
presentation/Speech/renderとactive progressを報告する。取得失敗・不正なrecipient件数をゼロに
変換しない。blockerは固定code `input.admission / held / draft / preparation / stop / handoff /
retention / ack / binding / bridge` と既存persistence codeであり、本文やraw exceptionを含まない。

停止済みheldはpreparation `NOT_MATERIALIZED` と元binding/request/submissionを持つ
`UnsavedInputData` へ接続する。typed exact receiptとrecipientのowns確認後にregistryをreleaseする。
accept/releaseのreturn lossも同じdataで回収する。移管後のretentionは全体barrierに残る。
既決terminalとcoreのretry/terminal/UNKNOWN/executor receipt契約は変更しない。

Input/Binding/Bridge/recipient generationも共通区間のdouble collectとAppCloseのqueued/provisional
quit再確認に含む。late obligationやgeneration変化でquitを延期し、元責任を保持する。
閉鎖後の拒否入力、冪等shutdown、空のbridge progressは新義務のない判定を失効させない。
未保存draft等の正常終了時のdiscard/追加保存/recovery policyは未承認・未実装である。
このsliceは保持したままBLOCKEDになる既存契約だけを使う。正常なsafe exitを保証するpolicyを
導入する場合は別の承認を要する。

## Adapter の body-free aggregate

`observe_shutdown()` は結果回収・advance・callback・mailbox acknowledgement を
行わず、同じ coordination mutex で aggregate を読む。after-unlock drive hook を
起動しない。すべての値は bool/int であり、worker/input/snapshot/runnable を含まない。

| Field | 残る責任 |
|---|---|
| new_admission_closed | preparation と provider-entry の shutdown latch |
| pending_preparations | ticket 未回収、IN_PROGRESS、acceptance UNCERTAIN |
| pending_workers | exact handle の runner return/map settlement 未完 |
| pending_actions | action、registration frame/uncertainty、progress owner/continuation |
| pending_invocations | accepted/uncertain entry、entered evidence、ASSIGNED/STARTED invocation、continuation |
| pending_semantic_events | worker mailbox の未受領 event |
| pending_callback_acknowledgements | terminal callback の未受領・実行中 |
| pending_cleanup | allocation/invocation/worker の物理回収未完 |
| pending_registry_retirements | exact execution/request retirement 未完 |
| obligation_generation | preparation/entry/stop/progress 境界で進む session-local generation |
| pending_executor_deliveries | RESERVED、acceptance uncertainty、accepted exact delivery の receipt 未取得 |
| pending_executor_handoffs | receipt publication/recipient acknowledgement 未完 |
| pending_executor_cleanup | observer/pool/runnable cleanup と holder release 未完 |
| executor_conflicts | exact binding/receipt の矛盾。後着成功で解除しない |
| executor_generation | executor の責任変化。participant の final generation に合成 |
| pending_registry_release_retries | retirement-ready の exact request に実際に release を開始した後の未完責任 |

shutdown latch の重複、閉鎖後に拒否した新規 preparation、retirement 完了後の空の
advance は generation を進めない。quit callback の同じ canonical 操作への再入が
新しい義務を作らない場合、終了判定を永久に失効させない。

`pending_worker_count()==0` は adapter settlement の証明にならない。callback の
正常帰還とその acknowledgement、worker finished、runner return、cleanup、registry
release は別の責任。private delivery は configured executor だけが実行し、participant
から直接 run しない。

## ADR-0006 の executor barrier（実装済み）

accepted exact chat delivery の physical return は、その run frame 外にいる configured
executor の観測 owner が証明する。runner は exact post-return receipt と既存独立責任の
解消前に settled にせず、adapter aggregate は未帰還 ticket、acceptance uncertainty、
receipt publication/handoff と executor cleanup を含める。AppClose は observer/pool/runnable
の独立した cleanup と未完 evidence 責任も最終 quit barrier に含め、generation と全 owner
を再確認する。runner map handoff 後も executor aggregate と generation を合成する。

初期 Qt backend は single-delivery 専有 QThreadPool とし、exact runnable だけを投入、
membership 固定、追加投入・accepted delivery の外部削除・再投入禁止、GUI 外で drain と
actual entry/exact identity を確認する。resource 上限は8 reservation。original は上限時に
未受理拒否、continuation は同じ義務を保持して待つ。証拠取得・保持・通知は observer 自身の
cleanup と別であり、observer 帰還の確認を delivery receipt 公開の前提にして循環させない。

semantic terminal、storage COMMIT、delivery return、observer cleanup は独立条件である。
内部 finally、completion callback、Future 完了、map 削除、callback 帰還は receipt を代替
しない。lost notification、delayed receipt、publication/acknowledgement return loss は
retained evidence と同じ ticket で observe/recover し、duplicate submit しない。conflicting
evidence は保持して fail closed。cancel/shutdown、timeout、永久 blocking で accepted/uncertain
責任を破棄せず、不明をゼロ/成功へ変換しない。詳細は ADR-0006 を正本とする。

## Preclose drain と async close

`PersistenceObservation.drained` は admission closed、logical/physical/handoff/private
retention の全ゼロ、retry/照合なしを要する。`settled` はそれに全 storage の physical
close を加える。通常 close の開始条件に `settled` を使わず、全登録 core の drained、
全 adapter の settled と storage の未回収責任ゼロを再確認する。close 前に generation
を再確認し、initial/terminal admission、retry、late evidence を先に drain する。

上記 close 開始 predicate は executor receipt と未帰還/cleanup/evidence aggregate も
含む。内部 finally や runner map/worker 件数のゼロだけで安全終了を証明しない。

FAILED/INSPECTION/CLOSING の canonical storage owner は write admission が既に
閉じているため、logical obligation が残っても mandatory physical close を進める。
これは logical success や discard consent ではない。UNKNOWN、evidence mismatch、
inspection-only residual PENDING は barrier に残る。必要な receipt/history の回収と
private retention も core が引き続き所有する。

participant は store ごとに exact `_CloseJob` を thread start 前に登録する。
requested、accepted/uncertain launch、API executing/returned、result publication、
settlement を別々に保持する。`ConversationStore.close()` は専用 Python thread から
呼び、GUI thread を待たせない。実 SQLite close、exclusive owner release は従来どおり
storage QThread が実行し、close API がその QThread completion を確認する。

API result/return slot だけで close-job の物理帰還を証明しない。close worker の
Thread identity と `is_alive()==False`、API 帰還 fact、publication、canonical storage
physical observation が揃って settlement となる。正常 API 帰還後の launch return loss
や publication failure は同じ job の観測/公開を再駆動し、close を重複開始しない。
positive な exception return と thread 実帰還を確認した失敗だけが、同じ job/store の
canonical close を再駆動できる。受理不明の thread は保持し、duplicate launch しない。

この close-job return は exact Python thread と storage lifecycle の証拠であり、
original/continuation chat delivery の executor receipt とは別である。close-job/store の
物理終了から chat 帰還を推定せず、chat receipt から storage close 完了も推定しない。

## Final quit と BLOCKED

participant は core/adapter/store/Input/Binding/Bridge を double collect し、安定した共通区間が得られない
場合は fail closed とする。core は関連 recipient の retention/generation も合成する。
未保存データが `NonMaterializedDataOwner` に受領済みでも、その保持責任は残る。
timeout、close、cancelled Future は同意や本文破棄ではない。

AppClose は quit queue 直前と queued callback で全 runtime/storage barrier と最新
generation を再確認する。state/status、window authorize/close の同期 callback 後も
再確認する。quit publication 中の再入は除外し、late generation/obligation があれば
provisional quit を取り消して DRAINING/BLOCKED に戻る。`QApplication.quit()` を
実行した後の quit claim は一回だけ。authorize/close の例外後、actual teardown が始まって
いなければ provisional claim を解除し、既存の有界 backoff で全 barrier/generation を再確認する。
正常帰還済みの authorize/close 段階は再実行せず、途中の例外は window の冪等な操作を再評価する。
quit は finally で無条件に呼ばない。quit API の呼出し開始後は再呼出ししない。
window callback の後に延期した場合も owner と本文保持責任を残す。

保存に関する blocker/diagnostic は固定 code のみ。本文、prompt、SQL parameter、
raw exception、秘密をログへ出さない。physical close 済みでも logical BLOCKED、
通知/観測 failure、body retention、callback/retirement 未完なら safe exit としない。

## 検証と限界

`tests/test_executor_post_return_receipt.py` は専有実 QThreadPool の original/continuation、
delivery tail/observer callback 保持、通知/receipt/dispatch/ack/release loss、stale/conflict、
resource 上限/cleanup/GUI tick、F2 自動回復と idle BLOCKED、F3 例外後回復と late blocker、
quit exactly once を検証する。既存 tests の削除・skip・assertion 緩和は行わない。

`tests/test_persistence_shutdown.py` は fake owner/adapter と一時 SQLite で、各独立軸、
late COMMIT、first-winner、NOT_MATERIALIZED retention、UNKNOWN/矛盾/inspection、
finished/return 分離、callback acknowledgement、preparation/dispatch uncertainty、
close/publication/return loss、serial lock、Qt event loop、retry deadline、generation、
quit callback 再入、既存 runtime barrier、default 非統合を検証する。

`tests/test_input_app_close.py` はdraft/heldだけの終了、predecessor/late initial保存待ち、
未保存本文handoff、supersede/ack/prepare/notification/callback return loss、受理不明、
late generation/provisional quit、binding load、BLOCKEDのtimer停止/backoff、exact compositionと
Qt owner-thread、実専有QThreadPoolのdelivery tail/observer callback、Speechのlogical cancelと
physical return、一時SQLiteの非同期closeを検証する。

実 API/GPU/TTS、製品の保存付き送信、restart recovery はこの検証に含まない。
永久的な受理不明・物理 failure・未保存データ保持・UNKNOWN は BLOCKED のままになり得る。
process death、primitive slot/interpreter 破損、ADR-0005 の private direct-run misuse
に対する bounded shutdown は保証しない。
