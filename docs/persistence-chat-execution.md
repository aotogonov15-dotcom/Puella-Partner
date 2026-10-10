# 独立した保存対応 Chat execution adapter

`PersistenceChatExecutionAdapter` は、受理済み exact Chat request を initial 保存から provider 実行、semantic terminal、terminal 保存へ接続する。`main.py` と `MainWindow` の default composition では使用しない。ADR-0001〜0003 の authority、first-winner、original history、retry、物理責任を維持し、allocation の線形化点は [ADR-0004](decisions/0004-allocation-call-start.md) に従う。

[ADR-0006](decisions/0006-executor-owned-physical-return.md) の executor receipt backend、resource 上限、adapter aggregate/AppClose 接続と F1/F2/F3 修正を実装した。具体 API・resource 管理と独立検証は [実装契約](executor-post-return.md) に記す。feature branch は独立審査待ちで、default persistence sending は disabled。

## 呼出し契約

[製品 Conversation binding](conversation-binding.md) を使う caller は `prepare_bound()` へ immutable binding を渡せる。受理時の exact selection token、検証済み READY/LIVE、request/activation、store/session、Conversation/fence を固定し、raw `prepare()` 経由での保存先・fence・store 差替えも拒否する。default 通常送信からは呼ばない。

呼出し側は `ActivationOwnedChatRequestRegistry` で受理済みの exact request、受理時の不変 `ChatSubmission`、READY store に対応する LIVE `Conversation`、捕捉した binding の `ChatExecutionFence` を渡す。`predecessor_resolved=True` は呼出し側ですでに先行 Turn の persistence dependency が解決済みであるという明示的な前提であり、adapter 内部に WAIT_PREDECESSOR_STORAGE、held request、draft、会話自動作成を実装しない。前提違反、失効 request、非 LIVE binding、非 READY store は preparation を拒否する。

`prepare()` は execution record を登録してから core の durable preparation を開始する。core は storage submission より先に ticket と immutable command を登録する。initial COMMIT の validated evidence と original snapshot が得られるまで worker allocation／dispatch／provider／raw delta は開始しない。

prepare は execution ごとに `UNACCEPTED / IN_PROGRESS / ACCEPTED / UNCERTAIN` を区別する。callback-capable admission check より先に `IN_PROGRESS` を予約し、nested/concurrent prepare による二重 owner を禁止する。core の `TurnPreparationRegistration` は exact request に結び付き、登録直前の `UNCERTAIN` と登録直後の `ACCEPTED / registered_ticket` を caller receipt の公開より先に保持する。authoritative な `acceptance=UNACCEPTED` または core 未呼出しが証明された場合だけ `UNACCEPTED` とし、同じ execution/request、同じ accepted input・Conversation・fence・時刻指定で再駆動できる。`completed`、receipt 不在、lookup failure は未受理証明に使わない。stop/shutdown/失効後は再駆動しない。これは initial write retry ではなく、まだ責任を受理していない preparation の再駆動である。

prepare の return loss では registration slot または `ticket_for_request()` の exact 登録を回収し、既存 ticket へ typed preparation failure を接続する。`ACCEPTED` は二度 prepare しない。core retirement は request-owner 参照を解放するため、lookup の不在だけを未受理証明にしない。受理の成否を証明できない `UNCERTAIN` は input と未知の責任を保持して新 ticket を禁止し、advance で既存 ticket の回収を続ける。後から lookup が空になっても `UNCERTAIN` を未受理へ変更しない。registration は受理の事実のみを保持し、runtime/write authority を追加しない。

独立した [Input admission owner](input-admission.md) は `prepare_bound(..., handoff=ChatPreparationHandoff(request))` で事前確保したcaller-owned receiptを渡す。adapterはcanonical executionをcore呼出しより前にreceiptへ記録し、caller return lossでも同じinput/execution責任を回収する。proven UNACCEPTEDでstop済みのexecutionは、callerがexact未保存本文を明示recipientへhandoffした後だけ `retire_unprepared(execution, submission)` で回収できる。adapterがno ticket/no worker/UNACCEPTED/stopとexact inputを確認してregistry releaseを所有する。UNCERTAIN/IN_PROGRESSやmaterialized ticketはこの入口では回収しない。default sending wiringは追加しない。

event loop は `advance()` を繰り返し呼ぶ。処理は nonblocking で、`next_retry_at()` は core の monotonic deadline をそのまま返す。storage 結果、callback、retirement、worker 帰還の progress でも advance を継続する。retry timer 発火は advance の再呼出しだけを行い、新 command／budget／backoff を作らない。使用開始後の core の drive と semantic event は adapter 経由に揃える。別 inspection owner を使う必要がある場合の `request_reconciliation()` は既存 core API を使用し、adapter に inspection/write recovery policy を追加しない。

## 所有権

| Owner | 責任 |
|---|---|
| adapter | exact accepted input/request、bound snapshot、worker/event mailbox の接続、stop/shutdown latch、callback 再配送、request retirement |
| TurnPersistenceOwner | initial/terminal の論理保存責任、validated evidence、original snapshot、semantic first-winner、frozen payload、retry／reconciliation、storage physical observation |
| ChatWorkerControl | stop/global gate/exact activation の runtime provider-entry commit |
| ChatWorker | snapshot 専用 provider path、typed event の volatile mailbox。claim／受領失敗時に同じ event を保持 |
| ChatWorkerRunner | runner registration の受理証拠と exact handle、registration/submission frame、delivery と worker.run の独立追跡。executor receipt の検証・受領と map handoff |
| configured executor（ADR-0006） | exact ticket の reservation/acceptance、run frame 外の post-return evidence、receipt 保持/照会/回復/ack、observer/pool/runnable cleanup と上限 |
| ConversationStore | storage admission、SQLite/QThread、canonical result/history、delivery／retirement |

store close、Session、TTS、Speech start authority、AppClose、QApplication.quit は adapter が所有しない。raw delta は Speech start permit ではない。callback は caller の event loop から `advance()` 中に呼ばれ、本文を含まない terminal decision を通知する。callback が例外を返せば同じ decision を再配送するため、受領側は重複に対応する。

## Pool Delivery Execution Boundary（B案）

[ADR-0005](decisions/0005-pool-delivery-execution-boundary.md) により、runner が生成する original / continuation delivery は runner-private physical execution object とし、実行権限を runner-configured executor に限定する。同期 executor は引き続き support し、configured executor 内の `job.run()` は正規配送である。ADR-0006 では帰還を exact run の外側から観測する責任も要し、非同期 injected executor は receipt protocol への適合を必須とする。bare `start(job)` のみの executor を無条件互換としない。

`on_reserved(handle)` と `execution_completed(handle)` は exact handle、`on_terminal(execution, decision)` は mutable な `PersistenceChatExecution` と frozen decision、continuation `can_run()` は引数なしである。callback/observer/adapter/MainWindow は canonical handle、registration receipt、owner observation と recovery API を使う。handle/receipt の documented public surface に physical runnable getter はない。callback が immutable value だけを受け取るという契約ではない。

private `_candidate` / `_owner` / runner maps の introspection や executor からの private-object capture により delivery または bound `run` を取得・保持・再公開し、外部 callback が直接実行することは unsupported / out-of-contract である。旧 direct submitted-runnable counterexample はこの分類とし、その多重実行・physical-return semantics は保証しない。Python object に対する security isolation や private access の完全隔離ではなく supported API contract である。

delivery entry/return/settlement の契約は、この executor boundary 内に適用する。finally の slot は body/entry の補助事実とし、executor の外側 receipt なしで map を解放しない。callback 帰還、notification、cancel/shutdown/advance は queued/active delivery の実帰還を代替しない。同期配送でも submission/registration frame、completion publication、map release、accepted invocation と allocation cleanup の責任を独立して回収する。old handle/notification/delivery return を current generation に適用しない。将来の MainWindow にも private runnable/bound `run` を渡さず、default application の保存付き送信は後続のままとする。AppClose には optional participant を注入できる。

## Executor-owned post-return receipt（実装済み）

[ADR-0006](decisions/0006-executor-owned-physical-return.md) の A＋D に従い、accepted exact delivery の physical return は、その run frame 外にいる configured executor の観測 owner が証明する。runner は exact post-return receipt の検証・受領と既存独立責任の解消まで settled にしない。内部 finally、completion callback、map 削除、Future 完了、semantic terminal、terminal COMMIT は receipt の代替にならない。

executor session、request/worker/handle binding、execution generation、ORIGINAL/CONTINUATION、delivery generation、exact ticket を固定する。reservation と execution acceptance は別であり、dispatch return loss 後は同じ ticket を observe/recover し、duplicate submit しない。positive な unaccepted evidence だけが rejection settlement を許す。duplicate receipt は冪等、stale は旧 ticket に限定、conflicting evidence は保持して fail closed とする。receipt の retained holder と exact recipient acknowledgement を回収可能にし、publication/ack return loss は同じ証拠へ合流する。通知は wakeup のヒントである。

初期 real Qt backend は single-delivery 専有 QThreadPool。exact runnable のみ、membership 固定、追加投入・accepted delivery の外部削除・再投入禁止とし、GUI 外で drain と actual entry/exact identity を確認する。証拠取得・保持・通知は observer cleanup と分け、observer 自身の帰還を receipt 公開の前提にしない。observer/pool/runnable cleanup は独立した barrier 責任である。autoDelete/object destruction は共通帰還証拠にしない。

初期上限は8 reservation。original の saturation は正の未受理拒否、continuation は同じ未呼出し義務を保持して容量解放後に進める。executor の上限付き holder と runner の50ms→最大1s polling が通知喪失・publication loss・cleanup を回収する。cancel/shutdown や永久 blocking は accepted/uncertain ticket を消さず、証拠不明を成功にせず、timeout を discard consent にしない。adapter aggregate と AppClose 最終 quit barrier は未帰還 ticket、receipt handoff、executor cleanup を含む。詳細な責任と failure 規則は ADR-0006、内部 API と互換性は [実装契約](executor-post-return.md) を参照する。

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
| runtime ACCEPTED／invocation ASSIGNED | 同じ slot から paired evidence／assignment を回収し、exact worker の invocation handoff を `_invoke()` へ接続する。元 runner の帰還後も未開始と証明できる handoff は、advance が同じ worker／handle の `continue_invocation()` delivery stage を予約する。worker.run／initial dispatch／registration／runtime commit を繰り返さない。delivery は authority lock の外から行い、初期 Qt backend は各 delivery の専有 pool と exact post-return receipt を提供する。 |
| invocation STARTED／RETURNED | STARTED は再呼出し禁止。provider callable の帰還／例外と runner の物理帰還を別々に回収する。semantic／callback／retirement は同じ責任を再配送する。 |

execution observation 内の mechanical evidence failure は authoritative rejection と区別して送出し、worker／handle を保持して同じ check を再駆動する。矛盾 latch は解除しない。allocation／commit／dispatch の acceptance が不明なら duplicate side effect と execution retirement を禁止し、canonical owner の責任を保持する。単なる進捗通知の不在や timeout を、未受理や物理帰還の証明にしない。

`invocation_started` は exact commit slot の独立した事実であり、handoff を実行する前に立てて以後は再呼出しを禁止する。continuation の pool submission return loss は既存 delivery を保持し、再 submit しない。未開始 handoff の mechanical failure からは、その delivery の実帰還後に次の再配送を許す。元 runner が帰還済みでも `invocation_continuation_pending` が残れば physical_returned は成立しない。first-winner／worker-finished classification は維持し、continuation の後着 result が既決 semantic state／reason を置換することはない。

### Paired entry evidence の収束

runtime `ACCEPTED`、persistence entered evidence、exact worker への invocation assignment、invocation 開始／帰還、semantic winner は独立した事実である。core は runtime side effect より先に、その leaf に結び付いた pure acceptance probe を ticket に保持する。entered publication と同期 finally が一時的に失敗しても、この probe と adapter の `entry_evidence_confirmed` が同じ execution の未完 handoff を追跡する。`advance()` と mailbox drain は `record_provider_entry()` を再駆動し、caller return を失った場合は canonical entered field を確認する。runtime bit 単独は記録証拠に使わない。

この再記録は既に受理された entry の evidence-only handoff であり、stop／shutdown／先行 semantic claim 後にも同じ exact ticket/request の事実を記録できる。現在の storage READY や snapshot を再取得して実行を認可する処理ではない。storage mismatch latch、write admission、retry／reconciliation policy はそのまま維持する。leaf 内では field publication のみを行い、generation 更新は composing guard を出た後に行う。

evidence pending 中も割当済み invocation は最大一回だけ実行できる。final／provider failure／generic finished は mailbox に保持し、evidence failure を `preparation_failed` や `worker_finished_before_entry` へ分類しない。core も proven accepted entry への REJECTED claim を拒否する。typed cancel／shutdown が先に winner を確定した場合はそれを維持する。未完 evidence は core の `pending_handoffs` と ticket retirement barrier、および adapter の completion barrier に残る。保存完了だけでこの責任を解消しない。

### Runner registration と frame return

adapter は execution の構築時に `ChatWorkerRegistration` を確保し、runner call 前に exact runner/worker へ固定する。runner は map insertion 前から同じ receipt に candidate handle/runnable を保持し、insertion 直前に受理不明、正常 insertion 直後に登録済みの fact を固定長 slot へ記録する。guard exit、receipt publication、`on_reserved` 入口、adapter handle handoff の failure は登録済みの fact を取り消さない。map entry の成立と caller への handle publication は別である。

| Registration observation | 許される次の stage |
|---|---|
| proven unregistered | registration frame の帰還と runner の authoritative map 不在確認後、同じ receipt/worker/candidate の registration だけを再駆動する。 |
| registered | 同じ receipt の canonical handle を回収する。二重 registration はせず、pool 未開始なら same-handle resume または cleanup へ進む。 |
| acceptance uncertain | lock/lookup の一時 failure や生存中 frame を不在証明にしない。duplicate registration と retirement を禁止し、lock 外の `registration_recovery` action で exact map observation を継続する。 |

registration frame と continuation submission frame の owner token は、開始前に確保した exact `bytearray` の帰還 slot を持つ。frame body を出た finally の先頭で、runner lock、allocation、field publication に依存せず帰還を記録する。`FRAME_ACTIVE → FRAME_PHYSICALLY_RETURNED → OWNER_RELEASE_PUBLICATION_PENDING → OWNER_RELEASED` を区別し、帰還後に owner-clear lock/publication が失敗しても、後続 resume/cleanup が stale token を回収する。帰還 slot が false の生存中 token は回収しない。古い finally は、回復中に予約された別の exact frame token を clear しない。

adapter の outermost progress driver も同じ帰還 slot を持つ。終了時の adapter lock 取得 failure が `_driving` を永久に true にしないよう、frame body の帰還を owner clear より先に記録する。後続 advance は帰還済み token だけを置き換え、古い finally は新しい生存中 driver を clear しない。dispatch/continuation/cleanup/terminal action の帰還証拠と外部 callback の lock-free boundary は従来どおり保持する。

### Frame owner の activation と guard exit

以下の内部 frame slot は現行 bookkeeping の説明であり、accepted runnable の run frame 外の post-return receipt ではない。delivery settlement には ADR-0006 の証拠を別途要する。

frame ownership は guaranteed return accounting の成立後にのみ開始する。adapter の外部 action と accepted invocation delivery は、guard enter 前に exact frame の固定長帰還 slot を確保し、owner publication とその guard exit を含む scope 全体を `try/finally` で囲む。owner token は同じ帰還 slot の identity に bind する。lock の release 自体が成功してから `__exit__` が例外を出す場合も、finally の先頭で primitive slot に帰還を記録してから fallible な owner cleanup/publication を行う。owner を取得しなかった再入／early return は他の frame の帰還を記録しない。

| Frame state | 観測と回収 |
|---|---|
| `FRAME_NOT_ACTIVE` | owner 未取得。予約 action／accepted invocation responsibility は残る。 |
| `FRAME_ACTIVE` | exact token の帰還 slot が false。この wrapper が実行中なので回収／置換しない。external call の開始とは別である。 |
| `FRAME_PHYSICALLY_RETURNED` | wrapper の finally が固定長 slot に帰還を記録した。external call 未開始なら同じ exact duty のみ safe redrive できる。 |
| `OWNER_CLEANUP_PENDING` | 帰還済み token を保持し、lock/field publication の回復を待つ。stale token のみ回収可能で、古い finally は新しい token を clear しない。 |
| `SETTLED` | 必要な outcome publication と frame owner release が完了した。action/runner/core の他の責任の終了証明とは別である。 |

guard exit が provider call より前に失敗した accepted invocation は、帰還済み exact frame と call-start slot の未開始事実から `ASSIGNED` へ戻す。同じ runtime ACCEPTED responsibility、worker、ticket、original snapshot を維持し、runtime commit／worker.run を繰り返さず continuation delivery を行う。call-start 済みなら provider を再実行せず、exact physical return と semantic/cleanup 責任を回収する。acceptance uncertain は引き続き observation/BLOCKED の責任であり、未開始と推測しない。

現行の元 runnable と invocation continuation の `run()` は、active publication と run guard exit を同じ finally で保護するが、この内部 slot は run 自体の post-return を証明しない。ADR-0006 では guard exit failure による未呼出しの場合も外側 receipt を待ち、元 runnable なら exact worker の未開始 cleanup、continuation なら同じ accepted invocation の次の delivery へ接続する。adapter driver、runner registration/submission の既存 frame bookkeeping と delivery の executor receipt は別である。entry coordination と semantic mailbox drain は flag の set/clear を guard 内の try/finally で完了してから guard を出る。admission leaf の commit slot は frame owner ではなく、既存 ADR-0004／runtime acceptance duty の証拠である。

callback / observation frame と accepted pool delivery frame は別の identity と寿命を持つ。original の registration/observation job (`_TrackedChatRunnable`) は pool に渡さず、構築時に結び付けた別の exact runnable (`_AcceptedChatDelivery`) だけを submit する。observation job の `run()` は control getter を観測するだけであり、delivery entry token / return slot を取得・返却・確定しない。callback の正常帰還、getter/lock failure、cancel/shutdown、completion notification は、queue 内の runnable の entry/return を証明しない。

accepted pool delivery の accounting は、frame owner acquisition より前に開始する。exact runnable instance とその一回限りの entry token が現行 submission generation を識別し、registration job、handle、worker と同じ execution に構築時から固定する。pool call の受理または受理不明後に instance を置き換えない。actual runnable の `run()` が entry token を取得してから control getter、getter 内 lock、run-owner lock、guard exit、body publication へ進む。duplicate 判定に callback ownership を使わない。現行 finally は owner 未取得でも固定長 slot を記録するが、その時点はまだ run frame 内であり、physical return の確定証拠ではない。ADR-0006 の外側 executor receipt と internal entry/worker-call facts を照合して settlement する必要がある。slot/interpreter 自体の破損は既存の process 内 recovery の対象外である。

| Delivery fact | 他の事実との区別と settlement |
|---|---|
| `DELIVERY_ACCEPTED` | pool call の受理。`RUNNABLE_ENTERED` や owner acquisition を証明しない。 |
| `RUNNABLE_ENTERED` | exact accepted runnable instance が entry token を取得した。owner 未取得の実行中 delivery も map に保持する。callback/observation はこの token を持たない。 |
| `FRAME_OWNER_ACQUIRED` | run-owner guard 内の active publication。delivery lifetime の開始ではない。 |
| `FRAME_BODY_STARTED` | worker/continuation body への publication。provider call-start とは別である。 |
| `RUNNABLE_PHYSICALLY_RETURNED` | ADR-0006 では owner 未取得の failure も含む外側 executor の exact post-return receipt を要する。現行 finally slot 単独では成立しない。元 delivery の再 submit/run は禁止。 |
| `RETURN_PUBLICATION_SETTLED` | exact receipt の検証・受領、completion/pending publication と submission/registration frame の cleanup が成立した状態。failure は同じ retained evidence から再駆動する。receipt 接続と独立 executor cleanup の barrier 追跡を実装済み。 |
| `MAP_OWNER_RELEASED` | exact map entry の解放。古い job の帰還を新しい job/generation、別 worker、再利用 request ID に適用しない。 |

callback/observation の failure だけでは delivery return publication / settlement へ進まない。entry coordination 中の同期配送や owner 未取得 failure も、外側 executor が exact post-return evidence を保持し、fallible な map publication を後続の canonical recovery に接続する設計である。continuation の各 job は独立した generation / entry / executor ticket を持ち、submission frame の帰還とは混同しない。continuation が未呼出しで帰還しても runtime ACCEPTED responsibility は残り、receipt 確認後に同じ worker の次の独立 delivery generation へ接続する。元 delivery の帰還時点で invocation が既に ASSIGNED/STARTED なら、worker.run 未呼出しの事実だけで snapshot/resource cleanup を行わず、その accepted duty の帰還後に既存 cleanup を行う。外側 receipt の取得・保持・回収は executor が担い、runner は受領・map handoff を担う。

これらは process 内の機械的回復に限る。新 authority、reason、retry/recovery policy を追加せず、factory/provider/callback の lock-free boundary と first-winner を維持する。

### Frame 帰還後の runner settlement

同期 executor で runnable が先に帰還しても、registration/submission frame が生存する間は exact map owner を解放しない。ADR-0006 では accepted delivery の exact post-return receipt、frame 帰還と必要な completion/rejection publication の settlement を確認してから map release と lock 外の progress signal へ進む。未受理と正当に証明された rejection は未発生の runnable return を要求しない。rejection helper 自体が失敗した場合の既存 recovery boundary は維持する。read-only observation は field publication/callback を実行しない。

recovery 中の authority 喪失は、invocation が未受理なら exact handle の未 dispatch rejection と同じ worker の cleanup/physical settlement へ接続する。既に runtime ACCEPTED の invocation は、一時 delivery/continuation rejection や後着 stop だけでは消滅せず、安全な再配送で同じ worker の未開始 duty を継続する。provider call は最大一回。これらは既存責任の機械的回復であり、runtime/storage/retry authority を追加しない。

### Continuation submission と外部実行

runner の continuation map は登録の証拠であり、pool submission の受理証拠ではない。同じ job に submit frame の exact owner、実際の pool call 開始／帰還 slot、accepted／returned の公開値を保持する。reservation の publication 前から finally まで frame owner が責任を持ち、終了時は公開 flag の clear より先に primitive owner slot を解放する。reservation 成立直後、pending flag、submit helper、reservation clear の一時 failure でも、実際の pool call が未開始なら次の advance が同じ job/worker/handle を submit する。`_submission_in_progress` や attempted の公開値だけで永久 pending にしない。callable／引数の準備後の wrapper が pool call 開始を記録し、正常帰還は accepted の証拠になる。開始後の一般 exception／return loss は uncertain として同じ delivery の実帰還だけを待ち、二度 submit しない。並行呼出しは生存中の frame owner へ合流する。

initial dispatch でも、registration callback／submit helper／attempted field publication の失敗が pool call より前だと証明できる場合、opt-in `retain_registration` は同じ handle を `ChatWorkerRegistrationPending` として保持する。registration frame の予約／解放も同じ owner slot で追跡する。pool call 後の一般 exception は従来どおり uncertain である。adapter の dispatch action 予約、action wrapper への entry、runner callable の取得は runner の実呼出しではない。runner 未呼出しの action は同じ pending action と worker/handle から再駆動し、typed stop／失効後は既存の registration 最終確認から cleanup へ進む。map entry、phase、caller return の一つだけで「queue 受理済み」や「factory 未呼出し」を推測しない。

実帰還後の pending flag publication が失敗しても、returned を先に記録して map owner を保持する。advance は cleanup だけを再駆動し、invocation や submission を繰り返さない。明示的な未受理 rejection と、実帰還した未開始 delivery だけが次の delivery を許す。timeout、空の queue、callback 不在は未受理証拠ではない。

handle の pending flag が false になった直後の return loss も、map owner の解放を証明しない。adapter は delivery の予約時から独立した pending responsibility を保持し、`owns_invocation_continuation()` の exact map observation が不在を確認してから解放する。cleanup の再駆動は handle flag が false でも行い、runner が同じ job を保持している間の adapter retirement を禁止する。

元 runnable の worker.run 帰還も、completion flag の publication と map owner の解放を分離する。wrapper は帰還の事実を先に保持し、completion publication が失敗すれば同じ runnable/handle から `recover_execution_return()` を再駆動する。completion flag が true でも exact map ownership が残れば `is_return_settled()` は false である。worker.run や provider を再実行して帰還証拠を作らず、実帰還前の completion callback にも依存しない。

adapter は lock 内で exact execution と次の action を予約し、coordination RLock のこの thread の全 recursion が解放された後に factory、runner start/resume、continuation submission、worker cleanup、terminal callback を呼ぶ。inner `with` の終了だけでは実行しない。outer prepare／entry／admission scope 内の nested advance と semantic notification は progress request／mailbox に保持し、outermost adapter unlock 後に drain する。別の既存 authority scope をこの thread が保持している場合も外部 action を延期し、後続の event-loop advance が回収する。`_driving` が drain owner を一つにし、再入 drain は同じ owner に合流する。各 drive は execution ごとに同じ stage を一回だけ進めるため、反復 failure／callback reentry が drain recursion を作らず、他の execution も進められる。semantic claim の順序は既存 core の first-winner と mailbox 順序を維持する。

共通 `ExternalCall` は side effect より前に確保する固定長 `bytearray`／list slot で、実呼出し開始、物理帰還、正常帰還、および必要な outcome を保持する。wrapper の finally が primitive slot に物理帰還を記録してから fallible な adapter／runner field publication を行う。slot 更新は custom `__setattr__`、container 拡張、lock 取得、外部 callback を呼ばない。`action.returned`、ALLOCATED、dispatch_returned、cleanup_completed、notified の publication が失敗しても、同じ action の outcome から publication だけを再駆動し、正常帰還した外部 target は繰り返さない。callback／cleanup 自体が例外帰還した場合の既存の再配送契約は維持する。provider と pool は必要な開始／帰還 facts だけを保持し、result／exception の重複本文参照を receipt に残さない。

最小 lifecycle は `RESERVED → CALL_NOT_STARTED → CALL_STARTED → ACCEPTED / UNCERTAIN → PHYSICALLY_RETURNED → RETURN_PUBLICATION_SETTLED`。call-start slot が未開始かつ frame owner が不在の場合だけ safe redrive できる。call が開始済みなら field 不在や publication failure から未開始へ戻さない。pool call の正常帰還は submission acceptance であり、runnable／provider の物理帰還とは別である。opaque factory の例外は既存 allocation slot の受理／proven-unallocated 証拠に従う。slot は process 内の機械的回復に限り、process death、interpreter／primitive slot の破損からの復元や新しい実行許可を提供しない。

reservation は ownership だけを保持し、将来の external call authority を与えない。延期された `allocate` も、callable／引数の準備後、factory の call-start 直前に既存の `commit_execution_admission()` と exact activation leaf を通す。exact execution/request、fence、activation、stop/shutdown/global gate、ticket の未 claim／未 entered／initial COMMIT／materialization、original snapshot/request binding、storage READY／store binding／evidence latch を canonical owners から再確認する。機械的な確認 failure は同じ未呼出し action を保持する。失効を確認した場合は固定 slot に invalidation fact を記録し、factory／worker／registration／dispatch を開始せず既存 semantic stop と予約 settlement を進める。settlement publication の失敗も同じ action で再駆動し、worker physical pending を残さない。core の storage/BLOCKED 責任の解消は別である。factory 内で失効した場合は既に call-start 済みであり、従来どおり exact allocated worker の cleanup を追跡する。

allocation の authoritative call-start は、その fresh validation と同じ保護境界の最終 leaf で exact action の事前確保 slot に記録する `CALL_START_COMMITTED` である。`RESERVED / CALL_NOT_STARTED → CALL_START_COMMITTED → EXTERNAL_CALL_ENTERED → RETURNED → PUBLICATION_SETTLED` を区別する。準備済み callable/arguments と original snapshot を同じ action に保持してから commit し、guard/helper の return loss 後もそれを回収する。commit 前に線形化した revoke/cancel は factory=0、commit 後の revoke は既存の factory invocation duty を消さず、その exact worker の registration/dispatch/provider を禁止して cleanup へ接続する。実呼出しの開始 slot が未開始の同じ action だけを再駆動し、call 開始後に retry/rollback しない。factory は全 authority locks の外で呼ぶ。commit は allocation 成功、runtime/provider-entry authority、guard 外へ持ち出せる freshness boolean/token ではない。

runner の明示的な reservation／pool rejection、`reject_unstarted()` の未 dispatch rejection は、それ自体が canonical evidence である。exact handle の事前確保した rejection slot を先に確定し、`ACTIVE → REJECTED_SETTLEMENT_PENDING → COMPLETION_SETTLEMENT_PENDING → SETTLED → OWNER_RELEASED` 相当の順で進める。rejection fact、`dispatch_rejected` publication、completion Event、runner map release は別の責任であり、後二つの publication が揃うまで exact handle/runnable を map に保持する。reservation callback が handle を公開する前に拒否した場合も、`start()` の既存 typed `ChatWorkerDispatchRejected` は exact handle を伴って adapter に渡す。adapter は identity を照合して同じ settlement owner を受領する。`recover_execution_return()` は実 runnable return に加え、明示 rejection の settlement も再駆動する。未受理 job に runnable return を要求せず、既に観測可能な rejection/completion を caller return loss によって再公開しない。adapter は rejection 後も map owner が残れば recovery と retirement barrier を維持する。continuation completion、allocation cleanup、physical return、terminal callback acknowledgement も canonical fact → publication/settlement → owner release の順を保つ。runner の completion signal は lock 外の進捗通知であり、canonical completion Event/map observation の代替にはしない。

external callback/pool が拒否を確定した catch 境界で、helper の取得/呼出し、runner lock bookkeeping、typed error の構築より先に rejection fact を exact handle の固定 slot へ記録する。fallible な `_reject_execution()` は publication/settlement だけを行う。未 dispatch cleanup は adapter lock 内で exact `reject_unstarted` action を予約し、lock 外で runner API を呼んでから outcome を merge する。runner start/resume、return/continuation recovery、未開始 rejection、worker cleanup、completion notification に adapter lock を継承させない。callback reentry/別 thread stop と成功後 return loss も同じ action/handle の責任に合流する。

dispatch action は `on_reserved` の入口で exact handle を事前確保 receipt に保持してから fallible な adapter registration を行う。runner の rejection error 構築自体が失敗した場合や、runner map release 後に helper return を失った場合も、同じ action の receipt から handle を回収する。未開始 rejection/worker cleanup の action は予約時の exact handle/worker に bind し、callback 中の再入で別 target へ切り替えない。

元 runnable の開始 publication が worker.run より前に失敗した場合、wrapper の帰還と worker 未呼出しを別々に保持する。runner map の return publication を回収し、同じ worker の未開始 allocation を明示 cleanup する。runner map owner が残る間は、worker cleanup 済みでも adapter retirement を禁止する。continuation wrapper の未開始帰還も accepted invocation duty を消さず、既存契約どおり次の delivery に接続する。

| 責任 | 受理証拠と exact owner | continuation と settlement |
|---|---|---|
| entry evidence | Control の ACCEPTED slot と prebound core probe、同じ ticket/request/execution | record_provider_entry と canonical entered 確認。pending 中は core/adapter retirement を禁止。 |
| allocation | adapter の同じ action／outcome と ChatWorkerAllocation の exact worker | factory 正常帰還後は publication のみ。proven unallocated だけ再割当、uncertain は owner 保持。 |
| registration | execution が事前確保した receipt の acceptance/candidate、runner map、exact frame の帰還 slot | authoritative 不在だけ registration redrive。登録済み handle を回収し、pool 未開始の same-handle resume または cleanup。受理不明は観測責任を保持。 |
| continuation submission | runner map の同じ job/handle、submit frame owner、pool call slot | proven unsubmitted は同じ job を再 submit。accepted/uncertain は実帰還、returned は cleanup のみ。 |
| dispatch | adapter action と runner の同じ reserved handle/runnable | 未開始 action／registration は再駆動。pool 受理不明は runnable の実帰還を保持。 |
| provider invocation | runtime slot、invocation_owner、invocation frame／call slot | accepted exact handoff の proven unstarted frame のみ再配送。実 call 開始後は callable の帰還／例外を待ち再実行禁止。 |
| allocation cleanup | adapter の同じ action／outcome、exact worker | 正常帰還後は completion publication のみ。例外帰還の再配送は既存 cleanup 契約に従う。 |
| semantic/callback | worker の同じ mailbox event、core の frozen first-winner | evidence 収束後に event を受領。claim 後の terminal callback を lock 外で再配送。 |

lock graph の commit 側は adapter → fence → registry → control/global gate → core → storage → exact activation admission を維持する。core/storage/Future の evidence ingestion は既存の protection を使い、Future publication callback はその publication lock を解放した後に実行する。runner は pool call、reservation callback、completion signal の前に runner lock を解放する。worker mailbox は通知前に event lock を解放する。provider callable と terminal callback には adapter、request/fence/activation、control、runner、core、storage、Future lock を持ち越さない。runtime leaf の内部 publication/probe は pure field inspection/update に限り、SQL、外部 callback、provider call は許さない。

## Stop、shutdown、物理帰還

entry coordination 中の runner 再入は worker.run を始めず、exact runnable を後続 dispatch または pending として保持する。direct worker callback が invocation handoff を失った場合も `ASSIGNED` の duty を retirement しない。provider は outer authority scope の外で呼び、invocation の例外帰還は `invocation_failed` として同じ duty に記録する。

cancel/supersession は typed StopCause、preparation/dispatch failure は typed PreparationFailure、entry 後の provider failure は typed ProviderFailure で core へ渡す。shutdown は new preparation と entry を閉じ、未 claim ticket を既存 INTERRUPTED へ接続する。initial wait 中の shutdown 後も late initial COMMIT を同じ frozen terminal obligation へ接続し、advance を継続する。

generic CANCELLED、`OpenAIChatServiceCancelled`、cooperative stop flag は user cancellation の証明ではない。adapter.cancel の typed cause、shutdown latch、registry/activation/fence の実失効だけを既知原因として扱う。原因不明の cancelled/finished は core の `worker_finished()` へ渡し、entry 前 `REJECTED / worker_finished_before_entry`、entry 後 `FAILED / worker_finished_without_result` とする。late typed cause は既決 winner を置換しない。mailbox の same-execution drain 再入は閉じ、callback から追加された event は同じ mailbox で後続 drive が回収する。

Runner は `on_reserved` で dispatch 前に exact handle を adapter へ渡す。明示 `ChatWorkerDispatchRejected` は未受理の事実であり、一般 exception／return loss は未受理を証明しない。後者では handle/runnable を保持し、stop を要求して実帰還まで追跡する。不明な dispatch が実帰還を示さない場合は physical pending のままとする。

worker の finished event/signal、runner の物理帰還、invocation／allocation cleanup obligation は別。ADR-0006 では supported executor 配送中も exact receipt 前の runner settlement を禁止する。`runner_returned` は original の exact receipt 受領（または正の未受理拒否）と handle/map settlement 後に成立する。executor resource cleanup と continuation は独立した aggregate に残る。event がなくてもこの field を観測して既知 stop/shutdown を優先し core の worker_finished を呼ぶ。execution 回収には receipt と core retirement、全 physical obligation、mailbox の受領、terminal callback の受領、exact registry release が必要である。retirement/callback failure は同じ責任の再駆動であり、provider/write 再実行ではない。回収時に accepted input と snapshot/worker の重複本文参照を解放する。

## 検証と限界

以下は既存回帰の対象範囲を記す。ADR-0006 の専有 backend、resource 上限、外側 post-return receipt／shutdown barrier と今回の F1/F2/F3 findings は `tests/test_executor_post_return_receipt.py` で独立検証する。下記の過去の修正ラベル（settlement tests の F1/F2 等）とは区別する。

`tests/test_pool_delivery_execution_boundary.py` は ADR-0005 の callback payload / public API surface、同期 executor、実 QThreadPool の canonical observation と stop/advance、generation isolation、production dependency を検証する。以下の既存 fault-injection coverage はすべて維持する。private job/map/slot を使う diagnostic probe は public API 契約の証拠とは区別し、外部 callback による private submitted runnable の direct run を support する根拠にはしない。

`tests/test_persistence_chat_callback_delivery.py` は実 QThreadPool の唯一 thread を別 job で塞ぎ、queue 内 original の callback getter/lock failure、cancel/shutdown/反復 advance、entry 未受理／受理済みの両方で owner と未帰還 fact を保持することを検証する。callback frame/getter/lock/return と actual delivery の overlap、cancel/shutdown/並行 advance、block 解除後の settlement、continuation の独立 generation と旧世代の遅延帰還、request ID 再利用も実 pool で検証する。accepted delivery の重複 submit、provider の重複呼出し、permanent pending を許さない。

`tests/test_persistence_chat_delivery_return.py` は original の entry/getter/getter acquire/実 release 後 exit/owner acquire 前/owner acquire/owner exit/body publication と continuation の対応境界、cancel/shutdown/並行 recovery、ownerless active delivery と duplicate callback、反復 return publication/runner cleanup lock failure、古い continuation 世代の帰還、request ID 再利用、preaccepted original の invocation/snapshot retention、および実 QThreadPool delivery を検証する。

`tests/test_persistence_chat_frame_activation.py` は A1/A2 の owner publication guard について、実 lock release 後の例外、全主要 action、反復 fault、同一 thread 再入／並行 advance、cancel/shutdown、帰還後の cleanup lock failure、古い finally と新 owner の競合、provider call 前／後の return loss、実 provider 例外、active provider、accepted invocation と continuation rejection、runner runnable/continuation と outer driver の同型境界、および entry/mailbox guard exit を検証する。正常帰還した external target と provider は重複呼出しせず、未開始の exact duty のみ安全に再駆動する。

`tests/test_persistence_chat_registration_recovery.py` は E1/E2 の insertion 前/後、guard exit、callback 前、exact handle/receipt publication failure、反復 lookup failure と受理不明、frame 帰還後の owner-clear lock/publication failure、active frame の並行 resume、帰還 cleanup の再入と新 frame 保護、同期 pool の settlement-before-release、cancel/shutdown、request ID 再利用、受理済み invocation の一時 continuation rejection 後の再配送、および adapter driver 帰還後の owner-clear lock failure と新 driver 保護を検証する。

`tests/test_persistence_chat_review_corrections.py` は D1〜D3 の拒否 helper entry/lock 前の fact retention、反復 publication failure、成功後 return loss、typed rejection error 構築 failure、allocation commit と全主要失効の threaded 両順序、commit 後の guard/helper/wrapper loss、実 SQLite close、DirectConnection callback の同一/別 thread cancel/shutdown/advance/reentry、cleanup と rejection action の return publication loss を検証する。

`tests/test_persistence_chat_settlement.py` は F1/F2 の明示 reservation／pool／未 dispatch／continuation rejection、rejection/completion publication の反復 failure と成功後 return loss、settlement 中の別 thread cancel/shutdown、自然な activation scope による allocation 延期後の全主要 authority/data eligibility 失効、healthy deferred allocation、call-start 確認と失効予約 settlement の failure、factory 内失効後の exact cleanup を検証する。

`tests/test_persistence_chat_action_lifecycle.py` は C1〜C4 の outer lock depth 2 以上、prepare／entry／admission／semantic 再入、別 thread stop、予約と clear の単発／反復 failure、same-job resume、accepted／uncertain return loss、全主要 action の物理帰還と publication 前後の loss、runner callable 未呼出し、provider／runnable の同型 failure、cleanup と retirement barrier を検証する。

`tests/test_persistence_chat_blocking.py` は B1〜B3 の entered field／recording method の単発・連続 failure と return loss、final/error/cancel/shutdown、core retirement barrier、登録済み未 submit job の再駆動と submission uncertainty、並行 continuation、帰還 cleanup failure、同期 start/resume/continuation、provider からの同一／別 thread cancel/shutdown/advance、factory/cleanup/terminal reentry、予約 action の配送／帰還 publication loss、通常 QThreadPool と一時 SQLite を検証する。

`tests/test_persistence_chat_leaf_continuation.py` は R1〜R3 の inner admission acquisition／exit、commit receipt／assignment callback failure、uncertain commit、並行 commit、final storage／ticket／snapshot／runtime 失効、ALLOCATED と runner reservation の単発・反復 mechanical failure／回復、authority 喪失後 cleanup、SQLite latch と provider 中の threaded stop／storage observation を検証する。

`tests/test_persistence_chat_acceptance.py` は N1〜N4 の commit／receipt／factory return loss、同一 thread・並行 runner、未観測 allocation、cleanup 再駆動、snapshot 後と factory 内の storage／runtime 失効を検証する。

`tests/test_persistence_chat_execution.py` と `tests/test_persistence_chat_execution_corrections.py` は fake provider と一時 SQLite を使用する。normal one-turn、original history/provenance、DB/profile/UI 変更と history reread 禁止、initial UNKNOWN/mismatch/missing history/non-READY、retry deadline/budget、entry/prepare/registration/semantic の再入・競合、typed final/cancel、first-winner、late COMMIT、callback／retirement／prepare・entry・dispatch return loss、snapshot 取得中と factory 内の失効、logical と physical の分離、default 非接続を検証する。

実 API/GPU/TTS smoke、R1 製品 admission、restart replay、inspection-only からの write recovery は対象外。optional AppClose 接続は [persistence shutdown](persistence-shutdown.md) を参照する。UNKNOWN、矛盾、nonretryable failure、未観測 physical return の責任は保持する。timeout や storage close を安全終了や discard の代替にしない。

## Optional shutdown composition

明示 [UI / Speech bridge](ui-speech-bridge.md) は新規adapterに `attach_result_recipient()` を行い、prepare登録時にcoreのfinal recipientを固定する。coreのcanonical final本文handoff/ackとadapterのpresentation完了ackは独立する。terminal callbackのdecisionだけから本文を取得できるとは仮定しない。`pending_presentations` をsettled/progress observationに含め、Speech logical terminalとUIの適用または旧viewへの配送停止までexact registry requestを保持する。Speechのphysical cleanup、Inputの最終AppClose barrier、保存付き通常送信の有効化は別条件である。

`latch_shutdown()` は callback-free に new preparation/provider entry と core admission を閉じる。`shutdown()` が canonical claim と cooperative stop を行う。`observe_shutdown()` は本文を含まない typed aggregate で、preparation uncertainty、allocated/registered worker、action/continuation、invocation/evidence、mailbox、terminal callback acknowledgement、physical cleanup、registry retirement と generation を分ける。読み取り時に advance/acknowledgement を行わない。`pending_worker_count()==0` だけでは settlement としない。具体的な終了順序と async close は [participant 契約](persistence-shutdown.md) に記す。private delivery の configured-executor boundary と core の policy は変更しない。

ADR-0006 の aggregate は未帰還 executor ticket、receipt handoff、observer/pool/runnable cleanup、矛盾と executor generation を独立 count に含む。runner map の handoff 後も executor の責任を合成し、close-job の thread return は chat delivery の receipt を代替しない。registry release を実際に開始した後の一時失敗は専用 retry count に保持し、自動 progress を続ける。未解決 logical ticket だけの BLOCKED は registry retry としない。
