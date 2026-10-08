# 独立した保存対応 Chat execution adapter

`PersistenceChatExecutionAdapter` は、受理済み exact Chat request を initial 保存から provider 実行、semantic terminal、terminal 保存へ接続する。`main.py` と `MainWindow` の default composition では使用しない。ADR-0001〜0003 の authority、first-winner、original history、retry、物理責任を維持する。

## 呼出し契約

呼出し側は `ActivationOwnedChatRequestRegistry` で受理済みの exact request、受理時の不変 `ChatSubmission`、READY store に対応する LIVE `Conversation`、捕捉した binding の `ChatExecutionFence` を渡す。`predecessor_resolved=True` は呼出し側ですでに先行 Turn の persistence dependency が解決済みであるという明示的な前提であり、adapter 内部に WAIT_PREDECESSOR_STORAGE、held request、draft、会話自動作成を実装しない。前提違反、失効 request、非 LIVE binding、非 READY store は preparation を拒否する。

`prepare()` は execution record を登録してから core の durable preparation を開始する。core は storage submission より先に ticket と immutable command を登録する。initial COMMIT の validated evidence と original snapshot が得られるまで worker allocation／dispatch／provider／raw delta は開始しない。

prepare は execution ごとに `UNACCEPTED / IN_PROGRESS / ACCEPTED / UNCERTAIN` を区別する。callback-capable admission check より先に `IN_PROGRESS` を予約し、nested/concurrent prepare による二重 owner を禁止する。core の `TurnPreparationRegistration` は exact request に結び付き、登録直前の `UNCERTAIN` と登録直後の `ACCEPTED / registered_ticket` を caller receipt の公開より先に保持する。authoritative な `acceptance=UNACCEPTED` または core 未呼出しが証明された場合だけ `UNACCEPTED` とし、同じ execution/request、同じ accepted input・Conversation・fence・時刻指定で再駆動できる。`completed`、receipt 不在、lookup failure は未受理証明に使わない。stop/shutdown/失効後は再駆動しない。これは initial write retry ではなく、まだ責任を受理していない preparation の再駆動である。

prepare の return loss では registration slot または `ticket_for_request()` の exact 登録を回収し、既存 ticket へ typed preparation failure を接続する。`ACCEPTED` は二度 prepare しない。core retirement は request-owner 参照を解放するため、lookup の不在だけを未受理証明にしない。受理の成否を証明できない `UNCERTAIN` は input と未知の責任を保持して新 ticket を禁止し、advance で既存 ticket の回収を続ける。後から lookup が空になっても `UNCERTAIN` を未受理へ変更しない。registration は受理の事実のみを保持し、runtime/write authority を追加しない。

event loop は `advance()` を繰り返し呼ぶ。処理は nonblocking で、`next_retry_at()` は core の monotonic deadline をそのまま返す。storage 結果、callback、retirement、worker 帰還の progress でも advance を継続する。retry timer 発火は advance の再呼出しだけを行い、新 command／budget／backoff を作らない。使用開始後の core の drive と semantic event は adapter 経由に揃える。別 inspection owner を使う必要がある場合の `request_reconciliation()` は既存 core API を使用し、adapter に inspection/write recovery policy を追加しない。

## 所有権

| Owner | 責任 |
|---|---|
| adapter | exact accepted input/request、bound snapshot、worker/event mailbox の接続、stop/shutdown latch、callback 再配送、request retirement |
| TurnPersistenceOwner | initial/terminal の論理保存責任、validated evidence、original snapshot、semantic first-winner、frozen payload、retry／reconciliation、storage physical observation |
| ChatWorkerControl | stop/global gate/exact activation の runtime provider-entry commit |
| ChatWorker | snapshot 専用 provider path、typed event の volatile mailbox。claim／受領失敗時に同じ event を保持 |
| ChatWorkerRunner | dispatch 前に予約した exact handle、worker.run の物理帰還 |
| ConversationStore | storage admission、SQLite/QThread、canonical result/history、delivery／retirement |

store close、Session、TTS、Speech start authority、AppClose、QApplication.quit は adapter が所有しない。raw delta は Speech start permit ではない。callback は caller の event loop から `advance()` 中に呼ばれ、本文を含まない terminal decision を通知する。callback が例外を返せば同じ decision を再配送するため、受領側は重複に対応する。

## Snapshot と provider result

adapter は core の original snapshot を一度だけ exact object として bind する。provider builder は canonical order の historical user/assistant pairs と最後の accepted current user、accepted instructions のみを使う。SQLite、現在 profile、UI history／editor を再取得しない。後続の DB mutation や profile/input 変更は snapshot を変更しない。

bound worker は `stream_snapshot_with_metrics()` だけを使用し、legacy current-user-only path に fallback しない。bound service は Responses の explicit status/error/incomplete facts と final output_text の型、UTF-8、非空を `ResponseCompleteness` に変換する。status 欠落は UNVERIFIED/INVALID として扱い、stream delta は final 不在の代替にしない。completed／incomplete／invalid／empty／provider error を本文や exception message の parsing で分類しない。legacy service/worker の一般 path は維持する。

## Provider-entry と再入

既存 `begin_provider_entry()` が control stop/global gate/exact activation ordering を維持する。adapter の authorization は runtime currentness を調べ、`commit_provider_entry()` は core lock 内で exact ticket／snapshot、confirmed initial、未 claim、evidence を検証する。callback-capable validation 後に local state を再確認する。

pure commit scope の lock 順序は adapter → fence → registry → control/global gate → core → storage → exact admission。storage guard は READY と既存 recipient/attempt identity/latch を保護し、最終 runtime leaf は stop/global gate、exact request/fence、exact activation を再確認する。runtime leaf が拒否すれば persistence entered は立たない。runtime commit と entered field の代入間には external callback、clock、SQL を挟まない。generation 更新は paired commit の後に行う。

worker allocation 中の再入からは entry を許可しない。dispatch reservation、exact worker/control/handle identity、未帰還に加え、worker の run 開始または正常 dispatch return を入口と最終 pure leaf の双方で確認する。registration/dispatcher callback 中に、まだ run していない worker の entry を先取りしない。未登録の呼出しは preparation ticket を拒否 terminal に変えず、そのまま entry を閉じる。

entry coordination は exact execution に一つだけ置き、`NOT_STARTED → IN_PROGRESS → COMMITTED → INVOKED` または `REJECTED` を区別する。`entry_coordinating` は commit 後も outer coordination の帰還まで残り、commit/invocation の状態と分離する。`IN_PROGRESS` を callback 前に予約し、nested/sequential/concurrent enter は outer duty を commit/reject しない。Control 自身も authorization 中の nested runtime entry を閉じる。runtime commit は従来どおり Control の leaf、persistence entered は従来どおり core の evidence である。

runtime leaf と同じ保護 scope で exact worker を `invocation_owner` に固定し、commit 成立時には `COMMITTED / invocation_phase=ASSIGNED` を公開済みにする。guard 復帰 callback が runner を同一 thread で呼んでも、commit 後の duty は `IN_PROGRESS` に隠れない。worker の `snapshot_invocation` handoff が一度だけ `INVOKED / STARTED` へ進め、authority lock の外で bound service を呼び、帰還／例外で `RETURNED` を記録する。commit 後に handle の observation を再び要求せず、後着 stop、callback failure、outer enter の return loss でも割当済み duty を維持する。outer finally は nested invocation の進行を巻き戻さない。runner が帰還しても `ASSIGNED / STARTED` が残れば `physical_returned=False` とし、silent retirement しない。commit 前に拒否された場合は runtime/evidence の両方が未 entered のままである。

allocation は `NOT_STARTED / IN_PROGRESS / ALLOCATED / REGISTERED / UNCERTAIN` を独立に追跡する。最終 snapshot acquisition の後、`commit_execution_admission()` が canonical ticket の exact snapshot、request binding、initial/materialization、未 claim、shutdown/mismatch/block と storage READY を guard 内で再確認し、既存 fence/registry/control/global gate/exact activation leaf が allocation responsibility を予約する。snapshot read 前の確認だけで factory を呼ばない。factory 後と runner reservation 時にも同じ eligibility を確認する。

factory は未 dispatch の worker を一つ構築し、渡された `allocation` slot を `ChatWorker` constructor へ転送するか、side effect 成立直後に `allocation.accept(exact_worker)` を行う。constructor は初期の native allocation 後、callback-capable な残りの構築より先に登録するため、構築途中／factory return loss でも exact worker が残る。割当前 failure を証明できる factory だけが `allocation.reject_unallocated()` を呼び、後続 advance の安全な再駆動を許す。exact worker を回収できない一般 exception は `UNCERTAIN` として duplicate allocation と retirement を禁止する。

callback 失効や allocation return loss 後は exact worker の `dispose_unstarted()` を再駆動し、cleanup が実帰還したことを `allocation_cleanup_completed` に記録する。追加 resource を持つ injected worker はこの method で cleanup を実装し、callback return loss に対応する。runner の未 dispatch rejection は handle の責任だけを解消し、worker cleanup の代用にはしない。cleanup failure／未観測 worker の間は `physical_returned=False` として本文と回収責任を保持する。runner reservation の validation 中も entry を閉じ、最終確認が完了してから `REGISTERED` にする。

complete final も callback-capable semantic clock／evidence validation 後に exact live predicate を再確認する。semantic claim は外部 terminal callback より前に凍結する。late final、duplicate event、cancel、shutdown、storage failure は既決 payload/winner を置換しない。

### Final leaf の受理証拠と continuation

Control は構築時に `ChatProviderEntryAttempt` を確保する。exact control／activation／operation と execution responsibility を commit 前に結び付け、authoritative runtime leaf で `UNACCEPTED → UNCERTAIN → ACCEPTED` を記録する。runtime bit と ACCEPTED の確立後、inner exact admission guard を出る前に persistence entered と invocation assignment を公開する。inner guard の `__exit__`、receipt allocation、内部 assignment callback の失敗でも、core と adapter の finally が同じ slot の ACCEPTED を回収する。runtime bit、caller return、runner return のいずれも acceptance／全責任解消の代替にはしない。slot は authority を新設・延命しない。

allocation／registration と runtime commit の最終 exact admission leaf は、core がその scope 限定で渡す `fresh` predicate を呼ぶ。canonical ticket の exact request／snapshot、initial COMMIT／materialization、未 entered／未 claim、shutdown／block／mismatch に加え、storage owner の `execution_admission_current_locked()` が READY、store binding、既存 attempt の logical identity／exact recipient／不可逆 latch を再確認する。この storage predicate は保持中の storage lock を再取得せず、observation、Future、SQL、外部 callback を呼ばない。guard 取得 callback の後に runtime request／fence／activation／stop/global gate も再確認する。freshness の結果を guard 外の runtime permit として保持しない。

| Stage | 受理済み責任の再駆動 |
|---|---|
| PREPARE accepted | 同じ登録 slot／ticket を回収し、initial／snapshot／semantic 保存を core の advance で継続する。二重 prepare はしない。 |
| allocation reservation | factory 未呼出しの pure reservation return loss は未割当を証明できる。同じ execution で最終 eligibility を再確認する。 |
| ALLOCATED | snapshot／storage／registration の一時機械的例外後、advance は同じ exact worker から次の未完 stage へ戻る。二度目の factory は呼ばない。authority 喪失なら dispatch せず明示 cleanup の実帰還を待つ。 |
| runner reservation／REGISTERED | opt-in `retain_registration` は pool 未呼出しを証明した `ChatWorkerRegistrationPending` と同じ handle を保持する。advance が `resume()` で最終 authority を確認し、未完 registration または dispatch へ進む。成立済み registration の field publication は繰り返さない。legacy start の rejection 契約は維持する。 |
| dispatch accepted／uncertain | 同じ handle／runnable の実帰還と mailbox を回収する。一般 exception／return loss から再 submit しない。 |
| runtime ACCEPTED／invocation ASSIGNED | 同じ slot から paired evidence／assignment を回収し、exact worker の invocation handoff を `_invoke()` へ接続する。元 runner の帰還後も未開始と証明できる handoff は、advance が同じ worker／handle の `continue_invocation()` delivery stage を予約する。worker.run／initial dispatch／registration／runtime commit を繰り返さない。delivery は既存 pool 上で authority lock の外から行い、一つの continuation をその実帰還まで保持する。 |
| invocation STARTED／RETURNED | STARTED は再呼出し禁止。provider callable の帰還／例外と runner の物理帰還を別々に回収する。semantic／callback／retirement は同じ責任を再配送する。 |

execution observation 内の mechanical evidence failure は authoritative rejection と区別して送出し、worker／handle を保持して同じ check を再駆動する。矛盾 latch は解除しない。allocation／commit／dispatch の acceptance が不明なら duplicate side effect と execution retirement を禁止し、canonical owner の責任を保持する。単なる進捗通知の不在や timeout を、未受理や物理帰還の証明にしない。

`invocation_started` は exact commit slot の独立した事実であり、handoff を実行する前に立てて以後は再呼出しを禁止する。continuation の pool submission return loss は既存 delivery を保持し、再 submit しない。未開始 handoff の mechanical failure からは、その delivery の実帰還後に次の再配送を許す。元 runner が帰還済みでも `invocation_continuation_pending` が残れば physical_returned は成立しない。first-winner／worker-finished classification は維持し、continuation の後着 result が既決 semantic state／reason を置換することはない。

## Stop、shutdown、物理帰還

entry coordination 中の runner 再入は worker.run を始めず、exact runnable を後続 dispatch または pending として保持する。direct worker callback が invocation handoff を失った場合も `ASSIGNED` の duty を retirement しない。provider は outer authority scope の外で呼び、invocation の例外帰還は `invocation_failed` として同じ duty に記録する。

cancel/supersession は typed StopCause、preparation/dispatch failure は typed PreparationFailure、entry 後の provider failure は typed ProviderFailure で core へ渡す。shutdown は new preparation と entry を閉じ、未 claim ticket を既存 INTERRUPTED へ接続する。initial wait 中の shutdown 後も late initial COMMIT を同じ frozen terminal obligation へ接続し、advance を継続する。

generic CANCELLED、`OpenAIChatServiceCancelled`、cooperative stop flag は user cancellation の証明ではない。adapter.cancel の typed cause、shutdown latch、registry/activation/fence の実失効だけを既知原因として扱う。原因不明の cancelled/finished は core の `worker_finished()` へ渡し、entry 前 `REJECTED / worker_finished_before_entry`、entry 後 `FAILED / worker_finished_without_result` とする。late typed cause は既決 winner を置換しない。mailbox の same-execution drain 再入は閉じ、callback から追加された event は同じ mailbox で後続 drive が回収する。

Runner は `on_reserved` で dispatch 前に exact handle を adapter へ渡す。明示 `ChatWorkerDispatchRejected` は未受理の事実であり、一般 exception／return loss は未受理を証明しない。後者では handle/runnable を保持し、stop を要求して実帰還まで追跡する。不明な dispatch が実帰還を示さない場合は physical pending のままとする。

worker の finished event/signal、runner の物理帰還、invocation／allocation cleanup obligation は別。reserved runnable の同一 thread 再入／並行 duplicate run は外側 run の物理帰還を先取りしない。event がなくても `runner_returned` を観測したら、既知 stop/shutdown を優先して core の worker_finished を呼ぶ。core retirement、全 physical obligation、mailbox の受領、terminal callback の受領、exact registry release が揃ってから execution を回収する。retirement/callback failure は同じ責任の再駆動であり、provider/write 再実行ではない。回収時に accepted input と snapshot/worker の重複本文参照を解放する。

## 検証と限界

`tests/test_persistence_chat_leaf_continuation.py` は R1〜R3 の inner admission acquisition／exit、commit receipt／assignment callback failure、uncertain commit、並行 commit、final storage／ticket／snapshot／runtime 失効、ALLOCATED と runner reservation の単発・反復 mechanical failure／回復、authority 喪失後 cleanup、SQLite latch と provider 中の threaded stop／storage observation を検証する。

`tests/test_persistence_chat_acceptance.py` は N1〜N4 の commit／receipt／factory return loss、同一 thread・並行 runner、未観測 allocation、cleanup 再駆動、snapshot 後と factory 内の storage／runtime 失効を検証する。

`tests/test_persistence_chat_execution.py` と `tests/test_persistence_chat_execution_corrections.py` は fake provider と一時 SQLite を使用する。normal one-turn、original history/provenance、DB/profile/UI 変更と history reread 禁止、initial UNKNOWN/mismatch/missing history/non-READY、retry deadline/budget、entry/prepare/registration/semantic の再入・競合、typed final/cancel、first-winner、late COMMIT、callback／retirement／prepare・entry・dispatch return loss、snapshot 取得中と factory 内の失効、logical と physical の分離、default 非接続を検証する。

実 API/GPU/TTS smoke、R1 製品 admission、storage-integrated AppClose、restart replay、inspection-only からの write recovery は対象外。UNKNOWN、矛盾、nonretryable failure、未観測 physical return の責任は保持する。timeout や storage close を安全終了や discard の代替にしない。
