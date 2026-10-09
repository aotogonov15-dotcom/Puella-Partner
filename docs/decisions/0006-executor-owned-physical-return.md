# Executor-owned exact physical-return evidence

Status: Accepted (2026-10-09)

採用方式: **A＋D — executor-owned exact post-return receipt と初期 Qt single-delivery 専有 QThreadPool**。

本 ADR はユーザー承認済み設計の正本化である。production implementation は今回未承認であり、executor receipt backend と resource 上限は未実装、F1/F2/F3 は未解決、storage-integrated AppClose feature branch は **not merge-ready**、default persistence sending は **disabled** である。既存 optional participant／adapter の存在を本契約への適合証明としない。

## Context

現行 [ChatWorkerRunner](../../app/workers/chat_worker_runner.py) の original `_AcceptedChatDelivery` と continuation `_InvocationContinuation` は、runnable 自身の `finally` で帰還 slot を設定し、runner の completion publication／map release を進める。しかし、その `finally` も `runnable.run()` の実行フレーム内にある。実際の `run()` が帰還する前に runner／[adapter](../../app/services/persistence_chat_execution.py) が settled になり得る。

設計変更の動機は、正式 QThreadPool の original／continuation で再現した **supported-path F1** である。[ADR-0005](0005-pool-delivery-execution-boundary.md) が対象外とした private submitted-runnable の外部 callback による direct-run misuse とは異なる。configured executor による正規配送の欠陥を、private access の境界で対象外にしない。既存 tests の通過や内部 return slot は新契約の実装済み証明ではない。F2/F3 も本正本化では解決しない。

## Decision

### Authority と証拠の境界

accepted exact delivery の physical return は、**その delivery の実行フレームの外側にいる configured executor の観測 owner** だけが証明する。executor は exact run の actual entry と post-return を相関し、取得した証拠を保持して runner に照会・再取得可能な post-return receipt として提供する。receipt は物理的事実の証拠であり、runtime／provider／storage authority ではない。

runnable 内部の `finally`／return slot、completion callback、map 削除、Future 完了、worker finished、semantic terminal、terminal COMMIT、callback 帰還、submission API の帰還は post-return receipt の代替にならない。内部 slot は entry／body／worker 未呼出し等の補助事実として保持できるが、それだけで delivery を returned／settled にしない。外側 executor の観測も、対象 identity／actual entry が不明なら帰還証明にならない。

### Exact ticket と acceptance の責任契約

以下は概念上の責任であり、具体的 API 名、Python signature、具象型を固定しない。executor ticket と既存 runner registration receipt／Turn lifecycle ticket／storage attempt receipt は別物である。

| 操作 | 必須責任 |
|---|---|
| `reserve` | submit より前に exact binding、ticket、証拠保持先、resource 責任を確保する。reservation は ownership であり execution acceptance や実行許可ではない。 |
| `submit` | exact ticket の delivery を configured executor へ渡す。未受理、受理済み、受理不明を区別し、acceptance の事実を fallible な caller return／通知より先に executor 側へ保持する。受理後に binding を交換しない。 |
| `observe` | 同じ ticket の acceptance、actual entry、post-return evidence と独立 cleanup 責任を nonblocking に照会する。照会失敗・不在を未受理／帰還／責任ゼロへ変換しない。runnable を返さず実行もしない。 |
| `recover` | 同じ ticket の既知事実、receipt publication、handoff／cleanup を再取得・再駆動する。accepted／uncertain delivery を duplicate submit／run しない。未呼出し・unaccepted の正の証拠がある同じ duty だけが submit へ進める。 |
| `acknowledge` | exact recipient が検証済み receipt を確実に受領した事実を冪等に保持する。acknowledgement の caller return loss 後も同じ ticket の受領状態を回収できる。受領／publication／cleanup は別責任である。 |
| `close_new_admission` | 新規 execution admission を閉じる。既存 accepted／uncertain ticket、証拠取得、必要な continuation duty、cleanup／handoff の責任を消さない。 |
| `observe_shutdown` | 未帰還 ticket、acceptance uncertainty、未完 receipt handoff／publication、observer／pool／runnable cleanup と generation を本文なしで合成する。読み取りで advance、acknowledge、run を実行しない。 |

reservation と execution acceptance の間に責任の空白を作らない。受理後の dispatch return loss は同じ ticket の観測／回収へ接続し、再 submit の根拠にしない。explicit rejection を unaccepted と扱えるのは、executor が当該 delivery を受理していないと正当に証明した場合だけである。一般 exception、空 lookup、失われた caller return は rejection evidence ではない。未受理の責任解消では未発生の run return を要求しないが、reservation cleanup と publication は必要である。

### Identity と receipt の照合

少なくとも次を submit 前に不変に相関する。

- executor session
- exact request／worker／handle binding
- execution generation
- delivery kind: `ORIGINAL`／`CONTINUATION`
- delivery generation
- exact executor ticket

request ID や Python object ID 単独で exact delivery を識別しない。original と各 continuation は別 ticket／delivery generation を持ち、旧世代の帰還は現世代や再利用 request ID の帰還を証明しない。相関値は実行権限を付与しない。

同一 ticket／binding／証拠の duplicate receipt は冪等に同じ責任へ合流する。stale receipt は対応する旧 ticket の責任にだけ適用し、現 ticket を settlement しない。session、binding、kind、generation、ticket または証拠が conflicting なら成功へ取り込まず、矛盾と exact ownership を保持して fail closed とする。後着の見かけ上の成功で矛盾を消さない。必須物理 cleanup を進めても未解決 evidence 責任は barrier に残る。

### 初期 Qt backend

初期 backend は **single-delivery 専有 QThreadPool** とする。各 accepted delivery の対象 pool へ投入するのは、その ticket に固定した exact runnable 一つだけである。

- pool membership を固定し、別 runnable／追加 delivery の投入を禁止する。
- accepted delivery の外部削除、再投入、pool 間移動を禁止する。
- configured executor の観測 owner が **GUI thread 外、対象 delivery の run frame 外** で pool drain を観測する。GUI からは nonblocking observation を使う。
- drain の成立だけでなく actual entry と exact identity の一致を確認して post-return evidence を取得する。空 pool、queue からの消失、entry 不明は証拠にならない。
- 取得した evidence を executor が保持し、runner の receipt 照会・再取得・handoff に接続する。通知を失っても保持を失わない。
- observer thread、pool、runnable の cleanup 責任と物理帰還を個別に追跡する。delivery return receipt だけで resource cleanup を完了扱いしない。

**証拠取得、証拠保持、通知、observer cleanup を分離する。** observer は対象 delivery の外側で drain／entry／identity を確認し、その post-return evidence を executor-owned holder へ保持してから通知できる。receipt の成立に observer 自身の帰還を要求しない。observer の通知 callback や終了処理がまだ動いていれば、その独立 cleanup 責任を executor observation／AppClose barrier に残し、別の外側 lifecycle owner が observer の物理終了を確認する。observer が自分の帰還を証明する receipt を待ってから delivery receipt を公開する循環を作らない。

`autoDelete`／object destruction は全 executor に共通する帰還証拠として採用しない。pool drain による delivery 帰還の証明と、pool／runnable object の解放も同一視しない。将来の別 backend は、同等の exact acceptance、外側 post-return、保持／回収、cleanup／shutdown 契約を証明した場合に拡張できる。

### Executor compatibility

| Executor／事象 | 契約 |
|---|---|
| real Qt | 上記の新しい専有 backend を用いる。現行 shared runner pool は本契約の実装済み backend ではない。 |
| synchronous executor | 引き続き support する。configured executor 自身が exact `run()` を呼び、その呼出しの外側で帰還を観測・保持する。run 内部の finally では代用しない。 |
| asynchronous injected executor | receipt protocol と exact recovery／resource／shutdown 契約への適合を必須とする。任意 injected executor の無条件互換を主張しない。 |
| bare `start(job)` のみ | 帰還証明には不十分。別途本契約を満たす configured executor の観測責任が必要である。 |
| explicit rejection | 正の unaccepted evidence の場合だけ未受理 settlement へ進む。accepted delivery を後から rejection に変更しない。 |
| dispatch return loss／acceptance uncertainty | exact ticket と責任を保持して observe／recover する。duplicate submit を禁止する。 |
| cancel／shutdown | admission と協調停止を制御するが、受理済み責任・帰還証拠・cleanup を暗黙破棄しない。 |

未対応 executor や証拠を取得できない executor を暗黙に成功／settled と扱わない。新規受理は fail closed とし、既に存在する accepted／uncertain 責任は保持する。具体的な適合検査・設定エラー surface は後続実装で定める。

### Resource ownership と saturation

専有 pool／observer の無制限生成を禁止する。resource owner は reservation から acceptance、receipt 保持／handoff、各物理 cleanup まで連続して所有し、**resource 上限と saturation 時の fail-closed behavior** を実装する必要がある。未帰還／cleanup pending／未受領 evidence の責任を捨てて容量を空けない。隠れた無制限 queue も導入しない。

上限に達した場合は新規受理を安全に閉じるか延期し、すでに受理済みの責任を保持して観測／cleanup を継続する。continuation の resource 不足も既存 accepted invocation を取消・完了扱いにしない。上限の数値、observer 数、scheduling／公平性／backpressure policy は未測定なので本 ADR で推測して固定しない。実装前に契約への適合と測定を確認する。

### Settlement と終了 barrier

runner は accepted／uncertain original・continuation の exact post-return receipt を検証・受領するまで settled にしない。registration／submission frame、return publication、exact map release、invocation、allocation cleanup、callback acknowledgement 等の既存独立責任も解消する必要がある。未解消の resource ownership を移管する場合は確実な handoff と移管先の barrier 追跡を要する。

adapter は未帰還 ticket、acceptance uncertainty、receipt handoff と cleanup を body-free aggregate observation に含める。現行 field 名／具象型の拡張方法は固定しない。map 空、`pending_worker_count()==0`、`runner_returned`／`physical_returned` の現行 boolean だけでは新契約を証明しない。

AppClose は executor の未帰還 ticket、observer／pool／runnable cleanup と未完 evidence 責任を最終 quit barrier に含め、generation と全 owner の predicate を quit 直前に再確認する。semantic terminal、initial／terminal storage COMMIT、physical executor return は独立条件である。

[storage close-job](../persistence-shutdown.md#preclose-drain-と-async-close) の API 帰還、exact Python thread 終了、storage QThread physical close は、その close-job／store に限定した証拠である。chat delivery の executor receipt を代替せず、delivery receipt も close-job return を代替しない。

### Evidence retention と failure handling

receipt は process 内で保持・照会・再取得可能とする。executor から exact recipient へ確実に handoff され、acknowledgement の成否／return loss が解決し、関連責任の追跡に不要になるまで証拠を早期解放しない。handoff 後の responsibility は全体 barrier に残る。receipt のためだけに不要な会話本文、snapshot、raw exception を保持・ログ記録しない。DB ledger、restart 復元、新 authority は導入しない。

| Failure／状態 | 責任と回復 |
|---|---|
| lost notification | 通知は wakeup のヒント。executor の retained evidence を exact observe／recover で再取得する。通知不在から再 submit／settled にしない。 |
| delayed receipt | exact ticket／worker／必要な payload と責任を保持し、物理 pending として再観測する。semantic／COMMIT 完了から receipt を補完しない。 |
| publication failure | 取得済み evidence と未公開 responsibility を保持し、同じ receipt の publication／handoff だけを再駆動する。delivery は再実行しない。 |
| acknowledgement return loss | executor 側の exact recipient の受領状態と受領側の保持事実を照合し、同じ ack を冪等に回収する。不明のまま holder を解放・再 submit しない。 |
| conflicting evidence | 矛盾を保持して fail closed。後着成功で解除せず、必須 cleanup と未解決 evidence の責任を分離する。 |
| callback exception | 通知／受領／callback acknowledgement の未完責任を保持して既存再配送契約に従う。例外は run return の証拠でも、semantic winner を置換する根拠でもない。正常帰還後の publication loss は publication のみ回収する。 |
| queued cancellation | accepted delivery の外部 queue 削除で未受理／帰還を捏造しない。協調停止の下で exact delivery の actual entry／return と cleanup を追跡する。worker／provider 未開始でも delivery return は別に必要である。 |
| active cancellation | stop は協調要求であり帰還証明ではない。actual return の receipt と既存 invocation／cleanup／callback 等の独立責任を待つ。 |
| shutdown | 新 admission を閉じても accepted／uncertain ticket と late evidence を所有し続ける。新義務を observation／generation／quit barrier へ反映する。 |
| permanently blocked execution／観測 failure | 未帰還／不明を pending／BLOCKED として保持する。実行可能な観測・必須 cleanup は継続するが、bounded な safe exit は保証しない。 |

証拠不明を成功、未受理、帰還、resource 解放へ正規化しない。timeout、cancel、close、Future 完了を discard consent にしない。process death／interpreter 破損後の証拠復元や、永久 blocking の強制終了 policy は採用しない。

## Existing ADR consistency

| ADR | 維持する契約と本 ADR の関係 |
|---|---|
| [ADR-0001](0001-activation-authority.md) | exact activation／request authority と persistent identity の分離。executor ticket／receipt／generation は実行権限にならない。 |
| [ADR-0002](0002-physical-ownership.md) | logical terminality と physical ownership の分離、必須 SQLite settlement と任意 recovery の境界。外側帰還証拠でこの分離を具体化する。 |
| [ADR-0003](0003-persistence-orchestration.md) | semantic first-winner、initial／terminal 保存、original history／snapshot、retry／非変更照合、UNKNOWN／retention／handoff を維持する。executor receipt を storage receipt と同一視しない。 |
| [ADR-0004](0004-allocation-call-start.md) | `CALL_START_COMMITTED` と factory duty、既存 authority locks／provider-entry を変更しない。executor reservation／acceptance は allocation commit の代替ではない。 |
| [ADR-0005](0005-pool-delivery-execution-boundary.md) | configured-executor-only contract、private delivery 非公開、同期 executor support を維持する。帰還証明の部分を本 ADR で拡張し、非同期 executor には receipt 適合を必須とする。 |

schema、reason domain、保存 policy、R1／R2／R3／B1／R5、default application composition は変更しない。private runnable を公開 API にしない。

## Consequences / implementation pending

本契約は accepted architecture decision であり、現行 runnable 内部 finally に依存した settlement は契約への適合を満たしていない。production／tests は今回変更しない。Qt receipt backend、同期・非同期 executor の適合、resource 上限、receipt retention／recovery／ack、runner／adapter／AppClose への接続と failure 検証は後続の承認済み実装タスクで行う。F1/F2/F3 は未解決であり、storage-integrated AppClose feature branch を merge-ready にしない。

具体的な数値・scheduling、API／型／適合検査、evidence holder と observer cleanup owner の配置は未決である。実装選択を本契約や ADR-0001〜0005 の authority／保存／semantic policy の緩和に使わない。追加の architecture decision が必要なら別途承認を受ける。

## References / change policy

[Architecture](../architecture.md#phase-cd-の実行基盤)、[execution adapter](../persistence-chat-execution.md#executor-owned-post-return-receipt承認済み未実装)、[persistence shutdown](../persistence-shutdown.md#adr-0006-の-executor-barrier承認済み未実装)。現行実装の照合 baseline は `065993481a432580795b0e7ca423f1390053bf48`。既存テストの範囲と新契約の未実装状態は各文書で区別する。

帰還証拠の authority、exact acceptance／identity、retention／handoff、resource／終了条件を変更する場合は承認済み設計変更と ADR の改訂または新 ADR を要する。
