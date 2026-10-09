# Pool Delivery Execution Boundary（B案）

Status: Accepted (2026-10-09)

帰還証明の契約は後続の [ADR-0006](0006-executor-owned-physical-return.md) で拡張した。configured-executor-only boundary と private delivery 非公開は維持する。executor-owned post-return receipt backend と F1/F2/F3 の修正を承認済み実装タスクで追加した。具体 API と検証は [実装契約](../executor-post-return.md) を参照する。feature branch は独立審査待ちである。

## Context

ChatWorkerRunner は original delivery と invocation continuation の実帰還を、worker finished、semantic terminal、submission frame の帰還、publication、map owner release から分離して追跡する。callback が private な submitted runnable または bound `run` を捕捉して直接呼ぶと、configured executor による actual delivery より先にその generation の entry token を取得できる。旧 direct submitted-runnable counterexample はこの経路を使っていた。

ユーザー承認済み B案と independent architecture review（APPROVE BOUNDARY / B ACCEPTABLE）に従い、実行主体を supported API contract として確定する。今回の範囲は canonical documentation と regression tests であり、production hardening は追加しない。

## Decision

### Supported API boundary

runner が生成する original `_AcceptedChatDelivery` と continuation `_InvocationContinuation` は **runner-private physical execution object** である。その `run` の実行権限は **runner-configured executor** に限る。executor は同期でも非同期でもよい。例えば configured executor の `start(job)` がその場で `job.run()` を実行することは supported である。ADR-0006 により同期 executor も exact run の外側から帰還を証明し、非同期 executor は receipt protocol への適合を要する。bare `start(job)` だけでは十分ではない。executor は受理した exact delivery の配送・実帰還を担当し、callback/observer へ runnable や bound `run` を再公開しない。

callback、observer、adapter、将来の MainWindow は canonical handle / receipt / observation API を使う。

| Surface | Payload / 利用方法 |
|---|---|
| `on_reserved(handle)` | exact `ChatWorkerExecutionHandle`。dispatch 前の registration handoff。 |
| `execution_completed(handle)` | exact handle。lock 外の progress notification。通知だけで完了を決めず owner を再観測する。 |
| `on_terminal(execution, decision)` | mutable な `PersistenceChatExecution` と core の frozen semantic decision。immutable value だけの callback ではない。claim と callback 受領、物理回収は別。 |
| continuation `can_run()` | 引数なしの predicate。delivery を受け取らず、既存 exact duty の実行条件を確認する。 |
| handle | `identity`、`control`、stop、completion / rejection / unstarted / return-settled observation、continuation pending publication。runnable getter はない。 |
| registration receipt | `bind()`、`handle`、`registered_handle`、`acceptance_uncertain`、`frame_active`。exact acceptance/handoff の証拠であり実行権限ではない。 |
| runner / adapter observation | `owns_execution()`、`owns_invocation_continuation()`、`all_executions_completed()`、`live_execution_count`、execution の `runner_returned` / `physical_returned`、adapter/core observation。recovery API は同じ fact の settlement を進め、実帰還を作るために delivery を直接 run しない。 |

callback が cancel/shutdown/advance、canonical recovery、再観測を行う責任と、executor が delivery を実行する責任を分離する。handle の `control`、receipt、execution record が mutable であることは、内部状態の書換えや private delivery の実行を認可しない。

### Unsupported access と旧 counterexample

private `_candidate`、handle `_owner`、runner maps、registration/observation job の `_delivery`、private class、private introspection、executor の private-object capture を使って delivery または bound `run` を取得・保持・再公開し、外部 callback から直接実行することは unsupported / out-of-contract である。旧 direct submitted-runnable counterexample はこの分類に入る。そこから executor の actual delivery の多重実行防止や physical-return semantics を保証するとは主張しない。

これは Python object の security isolation ではない。private access を完全に隔離する sandbox、reflection 防止、悪意ある executor/callback に対する防御を提供しない。configured executor の同期実行と、executor から捕捉した private job を外部 callback が実行する misuse は区別する。

### Physical return / settlement と generation

supported executor 配送では exact delivery generation ごとに entry と実帰還を追跡する。ADR-0006 では accepted delivery の実行フレーム外にいる configured executor の観測 owner が exact post-return receipt を保持・提供する。runnable 内部 finally の slot、completion callback、map 削除、Future 完了、terminal COMMIT は代替証拠にならない。queue 内・実行中の delivery を callback の帰還、getter failure、notification、cancel/shutdown/advance、worker finished、semantic first-winner だけで物理完了にしない。owner-before failure と guard-exit failure も外側 receipt を要し、publication/recovery/map release は別に完了させる。同期 executor で delivery が先に帰還しても、生存中 registration/submission frame の責任を先取りしない。

submission acceptance uncertainty / return loss は再 submit の根拠ではない。未呼出しの証明がある same duty のみ再駆動し、実 call 開始後に provider/worker を重複実行しない。未開始 continuation の帰還は既存 ACCEPTED invocation duty を消さず、独立した次 delivery generation へ接続する。old handle、old notification、old delivery return は current generation の帰還・ownership・settlement を証明しない。runner の帰還後も invocation、allocation cleanup、callback acknowledgement、core/storage retirement の責任が残れば execution は retirement しない。

この保証は既存の process 内回復に限る。permanent failure、実帰還の不明、interpreter/primitive slot の破損、process death に対する bounded shutdown、private direct-run misuse の多重実行・帰還 semantics は保証しない。

## Consequences / MainWindow integration

B案の boundary canonicalization は既存 ownership と同期 executor support を維持し、runtime authority を新設しない。後続 ADR-0006 の production 実装で receipt barrier を追加した。MainWindow は canonical handle/receipt/observation を保持し、receipt completion と独立 cleanup 進捗の通知後に exact owner/generation と全 barrier を再確認する。private runnable や bound `run` を UI callback、signal、adapter field、公開 getter に渡してはならない。optional storage-integrated AppClose participant と executor receipt barrier は実装済みで、default app の保存付き送信は disabled である。

[ADR-0001](0001-activation-authority.md) の runtime authority、[ADR-0002](0002-physical-ownership.md) の logical/physical 分離、[ADR-0003](0003-persistence-orchestration.md) の first-winner・retry/reconciliation/storage policy、[ADR-0004](0004-allocation-call-start.md) の allocation call-start は変更しない。schema、semantic reason、保存方針も変更しない。

## Verification

以下は boundary tests の対象範囲である。run 自体の外側 receipt、専有 pool/resource/barrier の検証は別途 [ADR-0006 実装検証](../../tests/test_executor_post_return_receipt.py) に追加した。正式 QThreadPool original/continuation の supported-path F1 は private direct-run misuse と区別して再現・修正を検証する。

[boundary tests](../../tests/test_pool_delivery_execution_boundary.py) は実 callback payload、handle/receipt public surface、同期 executor の original/continuation と exactly-once/reentry/return loss/cancel、実 QThreadPool の queued/active delivery と cancel/shutdown/advance、generation isolation、production AST dependency を固定する。

既存 runner/adapter regressions は削除・skip・xfail 化しない。private object を用いる既存 fault-injection/duplicate probe は機械的回復の診断証拠として維持するが、外部 callback の private submitted-runnable direct run を supported にする根拠にはしない。正規の callback overlap、owner-before/guard-exit failure、return loss、cancellation/shutdown、acceptance uncertainty、physical settlement、semantic first-winner、generation race の coverage は維持する。

## References

[Architecture](../architecture.md#owner-core-の実装-api)、[execution adapter](../persistence-chat-execution.md#pool-delivery-execution-boundaryb案)、[ChatWorkerRunner](../../app/workers/chat_worker_runner.py)。
