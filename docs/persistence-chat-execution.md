# 独立した保存対応 Chat execution adapter

`PersistenceChatExecutionAdapter` は、受理済み exact Chat request を initial 保存から provider 実行、semantic terminal、terminal 保存へ接続する。`main.py` と `MainWindow` の default composition では使用しない。ADR-0001〜0003 の authority、first-winner、original history、retry、物理責任を維持する。

## 呼出し契約

呼出し側は `ActivationOwnedChatRequestRegistry` で受理済みの exact request、受理時の不変 `ChatSubmission`、READY store に対応する LIVE `Conversation`、捕捉した binding の `ChatExecutionFence` を渡す。`predecessor_resolved=True` は呼出し側ですでに先行 Turn の persistence dependency が解決済みであるという明示的な前提であり、adapter 内部に WAIT_PREDECESSOR_STORAGE、held request、draft、会話自動作成を実装しない。前提違反、失効 request、非 LIVE binding、非 READY store は preparation を拒否する。

`prepare()` は execution record を登録してから core の durable preparation を開始する。core は storage submission より先に ticket と immutable command を登録する。initial COMMIT の validated evidence と original snapshot が得られるまで worker allocation／dispatch／provider／raw delta は開始しない。

prepare の return を失っても execution record を削除して再 preparation しない。`execution_for(request)` と core の `ticket_for_request()` は exact 登録の読み取り専用照合に限り、見つかった既存 ticket へ typed preparation failure を接続する。登録を確認できない間も accepted input を保持し、同じ request の新 ticket を作らない。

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

worker allocation 中の再入からは entry を許可しない。dispatch reservation、exact worker/control/handle identity、未帰還を入口と最終 pure leaf の双方で確認する。未登録の呼出しは preparation ticket を拒否 terminal に変えず、そのまま entry を閉じる。

complete final も callback-capable semantic clock／evidence validation 後に exact live predicate を再確認する。semantic claim は外部 terminal callback より前に凍結する。late final、duplicate event、cancel、shutdown、storage failure は既決 payload/winner を置換しない。

## Stop、shutdown、物理帰還

cancel/supersession は typed StopCause、preparation/dispatch failure は typed PreparationFailure、entry 後の provider failure は typed ProviderFailure で core へ渡す。shutdown は new preparation と entry を閉じ、未 claim ticket を既存 INTERRUPTED へ接続する。initial wait 中の shutdown 後も late initial COMMIT を同じ frozen terminal obligation へ接続し、advance を継続する。

Runner は `on_reserved` で dispatch 前に exact handle を adapter へ渡す。明示 `ChatWorkerDispatchRejected` は未受理の事実であり、一般 exception／return loss は未受理を証明しない。後者では handle/runnable を保持し、stop を要求して実帰還まで追跡する。不明な dispatch が実帰還を示さない場合は physical pending のままとする。

worker の finished event/signal と runner の物理帰還は別。event がなくても physical return を観測したら、既知 stop/shutdown を優先して core の worker_finished を呼ぶ。core retirement、physical return、mailbox の受領、terminal callback の受領、exact registry release が揃ってから execution を回収する。retirement/callback failure は同じ責任の再駆動であり、provider/write 再実行ではない。回収時に accepted input と snapshot/worker の重複本文参照を解放する。

## 検証と限界

`tests/test_persistence_chat_execution.py` は fake provider と一時 SQLite を使用する。normal one-turn、original history/provenance、DB/profile/UI 変更と history reread 禁止、initial UNKNOWN/mismatch/missing history/non-READY、retry deadline/budget、再入および競合 thread の entry/stop、typed final、first-winner、late COMMIT、callback／retirement／dispatch fault、logical と physical の分離、default 非接続を検証する。

実 API/GPU/TTS smoke、R1 製品 admission、storage-integrated AppClose、restart replay、inspection-only からの write recovery は対象外。UNKNOWN、矛盾、nonretryable failure、未観測 physical return の責任は保持する。timeout や storage close を安全終了や discard の代替にしない。
