# Executor post-return receipt 実装契約

[ADR-0006](decisions/0006-executor-owned-physical-return.md) の A＋D 実装。既存の activation/request authority、allocation call-start、provider-entry、semantic first-winner、保存/retry/UNKNOWN 契約は変更しない。default application の保存付き送信は disabled。独立審査、main merge、push は未実施。

## 構成と証拠

`app/workers/chat_delivery_executor.py` が executor-owned holder、型、Qt/synchronous backend を提供する。`ChatWorkerRunner` は original/continuation の private runnable、registration/submission frame、receipt 検証・受領、completion publication、map handoff を所有する。

`DeliveryBinding` は request ID、exact worker/handle identity、ランダムな execution generation、ORIGINAL/CONTINUATION、単調な delivery generation を持つ。executor は reservation 時にこの immutable binding と recipient を独立 snapshot として固定する。session とランダムな ticket ID、receipt evidence がさらに exact delivery を相関する。これらは runtime/storage authority ではない。public callback/handle/registration に runnable getter は追加しない。

内部 finally の slot は body/entry と worker 未呼出しの補助事実だけである。runner は外側 receipt を照合し、受領事実を保持し、executor acknowledgement を回収するまで accepted delivery の map を解放しない。同期 submit frame が残る場合は receipt があっても completion/map release を延期する。explicit unaccepted は run return を要求せず、reservation/物理 cleanup と拒否 publication を解消する。

receipt 受領後の map handoff と executor resource cleanup は別である。`handle.is_return_settled()` は receipt/registration/submission/map の完了を表す。pool/observer/runnable は executor に連続して所有され、runner の `all_executions_completed()` と adapter/participant/AppClose aggregate に残る。map 空や handle completion だけでは safe exit にならない。

MainWindow の chat quiescence/worker-completed surface も runner aggregate を確認する。record を retirement 済みでも executor cleanup は barrier に残る。runner は holder release 後に独立した `executor_progress_changed` を通知し、window の quiescence 再観測を起こす。observer 内の completion 通知に cleanup 完了を要求しない。

## API と互換性

`ChatWorkerRunner(executor=QtDeliveryExecutor(capacity=8))` が明示 composition。無指定の runner も専有 Qt backend を使う。`executor_capacity` で無指定 backend の上限を変更できる。

| 操作 | 実装上の責任 |
|---|---|
| reserve(reservation, target, entry, notify) | submit 前の固定長 slot に exact ticket を保持する。caller field/return loss 後も同じ reservation で回収する。reservation は acceptance ではない。 |
| submit(reservation) | RESERVED だけを call-start へ進める。UNCERTAIN/ACCEPTED を再投入しない。Qt の start caller return より先に uncertainty/ownership を保持する。 |
| observe(reservation) | body-free acceptance/entry/receipt/ack/cleanup/release/conflict の読み取り。lookup absence、exception をゼロへ変換しない。 |
| recover(reservation) | 外側 drain fact の receipt publication と resource cleanup の再駆動。accepted target は実行しない。 |
| acknowledge(reservation, receipt, recipient) | exact receipt/recipient を検証し、冪等な受領を保持する。runner も receipt を先に保持する。 |
| release(reservation) | receipt handoff または正の拒否と cleanup が完了し、矛盾がない場合だけ capacity を解放する。final fact は recipient cell に残り、release return loss も同じ cell で回収する。 |
| close_new_admission() | 新しい ORIGINAL を拒否する。既存の invocation continuation、receipt、cleanup は維持する。 |
| observe_shutdown() | 未帰還/不明、handoff、cleanup/holder release、矛盾、generation を bool/int で合成する。 |

非同期 injected executor は `receipt_protocol = 1` と上記 callable surface を必須とし、構築時に不適合を `ExecutorIncompatible` で拒否する。さらに backend は外側帰還観測、正の拒否、retention/recovery、上限と cleanup を実際に保証する責任を負う。shape 検査は任意 backend の意味的正しさや security isolation を証明しない。runner は receipt identity/entry/acceptance を実行時に照合し、矛盾を保持して fail closed とする。

同期 executor は `SynchronousDeliveryExecutor(start_callable)` を明示する。legacy `thread_pool=` を使う場合は `synchronous_delivery = True` の明示契約が必要。start の全 run frame が inline で帰還することが前提で、configured synchronous backend の外側から entry/return を保持する。run 後に start が例外を返しても同じ receipt を回収する。bare asynchronous `start(job)` や共有 QThreadPool の無条件 injection は拒否する。同期契約を偽って非同期実行する backend は out-of-contract。

## Qt resource と scheduling

各 ticket は parentless QThreadPool 一つと Python observer Thread 一つを持つ。pool は maxThreadCount=1、autoDelete=False、exact runnable 一つのみを start する。queue の remove/clear/移動/再投入は行わない。observer が GUI 外で `waitForDone(-1)` を観測し、固定 target の actual entry と相関して receipt を保持した後、通知できる。[Qt waitForDone](https://doc.qt.io/qt-6/qthreadpool.html#waitForDone) と [QRunnable ownership](https://doc.qt.io/qt-6/qrunnable.html) を基準にする。

receipt の成立は observer 自身の帰還を要求しない。通知 callback が保持中でも receipt は照会でき、observer cleanup は pending。runner の Qt lifecycle driver が外側から observer の ident と is_alive を確認する。drain/observer 終了後だけ GUI owner が pool/runnable を明示 disposal し、holder を release する。GUI の通常 progress/observation には waitForDone/join や worker 待機を置かない。autoDelete/destruction は帰還証拠に使わない。

runner と child QTimer の lifecycle owner は構築 thread に固定する。default composition では GUI thread で構築し、QObject を別 thread へ移動しない。worker/cancel/observer callback は Python thread ID の比較で scheduling を選び、Qt `currentThread()`/`QObject.thread()` の一時 wrapper を生成・親付けせず、GUI owner だけが resource を reap する。

### Exact cleanup ownership（P1 修正）

pool/runnable ごとに予約時から cleanup cell を保持し、`READY`（削除前）、`DELETING`（削除責任を確保済み）、`UNKNOWN`（呼出し・寿命証拠が不明）、`DELETED`（削除の寿命証拠を保持、公開待ち）、`COMPLETE`（個別公開済み）を区別する。exact wrapper と `delete_committed` は caller return より先に保持する。削除の線形化点は executor lock 内の `delete_committed=True` / `DELETING` への遷移であり、以後同じ対象に delete を再呼出ししない。

ticket 全体の `cleanup_active` が pool と runnable の削除・証拠公開・最終公開を一つの実行責任へまとめる。実 QThreadPool の `destroyed` callback から runner recovery に同期再入しても実行中の owner へ合流する。Qt delete と寿命観測は lock 外で行い、pool/runnable/observer/notify の参照は両対象の公開と最終 cleanup 公開まで保持する。observer 自身の終了は従来どおり削除前の独立条件である。

削除成功直後に primitive/helper の return または証拠公開を失った場合、確保済みの同じ削除責任と exact wrapper を再観測する。[Shiboken の delete/isValid 契約](https://doc.qt.io/qtforpython-6.11/shiboken6/shibokenmodule.html) に基づき、専有・parentless pool、固定 membership、`autoDelete=False`、外部削除・wrapper invalidation 禁止の supported path で、削除フレームが退出した後の wrapper invalidity を同じ実行の寿命証拠として保持する。`destroyed` signal や invalidity は delivery の帰還証明には使わない。wrapper の寿命観測が失敗する、まだ valid、または own delete の確保前から invalid なら cleanup pending のままとし、盲目的な再削除・settled・capacity release・quit を許さない。証拠公開の再駆動は削除を再実行しない。

`tests/test_executor_cleanup_ownership.py` は実Qt検証を subprocess に隔離する。original/continuation、pool/runnable 双方の再入、native delete 直後の return loss、寿命証拠保持・個別/最終公開の failure、観測 failure と unknown outcome を検証する。未完 cleanup 中の owner/barrier と参照保持、回復後の exact receipt/generation、各対象の delete 一回、quit 一回を確認する。`tests/executor_cleanup_subprocess.py` の診断用 `--baseline` は指定旧HEADの disposal だけを読み出し、旧P1の access violation を隔離して再現できる（通常 pytest では実行しない）。UNKNOWN inspection のテストは storage close と receipt に加え、owner が保持する exact attempt の complete observation と pending physical work ゼロを待つ。意図的な owner settlement 遅延でも production の reconciliation 拒否を維持する。

初期上限8は、既存の一件送信中心の composition に headroom を残しつつ、同時に所有する Qt worker/observer を最大各8へ制限する保守的な値である。最適 throughput 値を主張しない。固定長8 slot に RESERVED、未帰還、不明、cleanup pending、handoff 未完、conflict をすべて数え、隠れた executor queue は設けない。original の上限到達は submit 前の正の拒否。continuation の容量不足は同じ未呼出し義務を保持し、容量解放後に進める。accepted invocation の取消や成功扱いはしない。

runner は50msから最大1sへ backoff する single-shot QTimer で通知喪失、receipt/ack/release publication、observer cleanup を再観測する。新しい submit は早い観測を予約できる。永久 pending/conflict は責任を保持し、有界 poll を行う。再観測は business write retry/budget を変更しない。終了 observer の観測が失敗した場合は、同じ pool の観測だけを再開する。observer 起動自体が永久に不明なら新 observer/target を重複起動せず BLOCKED を維持する。

Windows/Python 3.10.20/Qt 6.11.1 の synthetic provider による64 delivery（8 batch）のローカル測定では、start の中央値0.782ms、最大1.232ms、全体515.119ms、測定中 holder peak 3、終了時0だった。性能 SLA ではない。別の held execution テストで上限1/8を実際に満たし、pool/observer が各上限を超えず、追加 original を拒否し、帰還後に全 slot を解放することを検証する。GUI tick は delivery tail/observer callback 保持中にも進む。

## F2/F3 と aggregate

F2: registry release の開始前に exact execution の `_registry_release_pending` を保持する。lock/release/retirement publication の一時失敗後、`pending_registry_release_retries` が mechanical progress を維持し、participant の50ms→最大1s timer が自動回収する。まだ retirement-ready ではない logical BLOCKED はこの flag を立てず、idle logical/retention だけでは poll しない。semantic/retry policy は core が従来どおり所有する。

F3: authorize/close 例外後、aboutToQuit 未観測・quit API 未呼出しなら provisional claim を取り消し、既存 AppClose backoff で再評価する。再試行と各 callback frame の後に全 owner と participant/executor generation を再確認する。成功済み authorize/close は記録して再実行せず、例外で帰還成否が不明な window 操作は既存の冪等な authorization flag/Qt close 契約に従う。無条件 finally quit は optional path に置かない。quit 呼出し開始は一回だけ保持し、quit API 自体の exception/return loss 後に再呼出ししない。

adapter の bool/int aggregate に pending_executor_deliveries/handoffs/cleanup、executor_conflicts、executor_generation を追加した。participant の stable double collect と final obligation generation に executor generation も含める。receipt cleanup と storage close-job Thread/SQLite QThread の物理帰還は独立して確認する。

## 検証と限界

`tests/test_executor_post_return_receipt.py` は専有 Qt original/continuation の run 内 helper callback 保持、actual delivery tail 保持、帰還後 observer callback 保持、cancel/shutdown、GUI tick、notify/publication/submit/ack/release loss、reserve caller/field loss、stale session/ticket/execution/delivery/kind/worker/evidence、actual entry 不明、同期 executor、bare async 拒否、capacity/continuation 待機、物理 disposal、F2 自動回復/永久失敗/idle BLOCKED、F3 例外/late owner/generation/永久失敗/quit一回を検証する。original/continuation とも、accepted/uncertain の後の typed rejection exception を正の拒否へ変換せず、同じ ticket を一度だけ submit する。protocol の正の `ExecutorRejected` も未帰還を捏造せず解消する。

既存 runner/adapter/owner/AppClose 回帰を維持する。既存 ManualPool は configured executor の run 呼出しの外側で receipt を作る。共有 Qt test pool は専用 fault-injection backend が全 pool drain と exact entry を観測し、fixture が probe object cleanup を所有する。これらを production 専有 pool membership の証拠とはせず、専有 backend の証拠は新 suite で確認する。private duplicate-run probes は既存の対象外境界を維持する。

実 OpenAI API/GPU/TTS/LoRA、upstream 書込み、製品の保存付き送信、schema/recovery mutation は実行・変更しない。UNKNOWN/conflict、永久実行停止、observer 起動/観測の永久不明、process death 後の復元、強制終了、bounded な時間内の必ず成功する safe exit は保証しない。
