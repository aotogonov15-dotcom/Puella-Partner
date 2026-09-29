# Puella-Partner アーキテクチャ

本書は現在承認された設計の入口である。Phase C/D の所有権基盤、独立審査で凍結された Phase E-A1C + A1C2 + A1C3 の統合契約、および C1A0 の first initialization 判定を C1A0A2 で限定改訂した契約を記す。Phase E の保存会話機能は、この文書を作成した時点では未実装であり、既存テストがその新機能を証明済みという意味ではない。

## 正本と矛盾の扱い

1. 現在承認された設計は本書から確認する。[ADRs](decisions/) は重要な判断の理由を記録する。
2. テストは観測可能な振る舞いの証拠、実装は現在の実際の動作の証拠。[README](../README.md#開発) は操作・開発の入口である。
3. 過去の Phase 報告、prompt、会話 transcript は履歴資料であり、現在の設計を自動的に上書きしない。
4. 文書・テスト・実装に食い違いがあれば黙って一方を選ばない。矛盾と承認済み判断・変更履歴を記録し、意図した動作を確定してから設計、テスト、実装を必要に応じて一緒に更新する。

検証は exact Chat authority、保存待ち、context、tombstone、storage settlement、startup recovery、AppClose barrier などの契約単位で行う。現在の Phase C/D テストは既存所有権の証拠であり、例えば [activation/Chat authority](../tests/test_chat_activation_ownership.py)、[Session](../tests/test_character_session.py)、[終了 barrier](../tests/test_app_close_coordinator.py) がある。Phase E の保存機能は未実装であり、後続実装では対応する fake/fault-injection テストを追加する。

## Phase C/D の実行基盤

- `ActivationId` が実行権限の基礎であり、受理済み `CharacterActivationPlan` の入力は不変。Chat は exact `ActivationOwnedChatRequest` と registry、worker、provider-entry gate によって認可される。provider-entry と stop/fence は順序付けられ、古い callback は新 request を操作できない。
- request の論理 terminal と worker の物理帰還は別。`finished` signal だけでは runner の帰還や exact record の回収を証明しない。
- `CharacterSession` と TTS `Runtime` の寿命は異なる。Product Speech は受理済み request/voice の provenance を要する。Runtime は zero-or-one の Character LoRA を不変に保持し、別 adapter へその場で切り替えない。
- Playback/source の物理解放、WAV の所有権、失敗時 cleanup と進捗による re-drive を維持する。`AppCloseCoordinator` が全 owner の最終終了 barrier を quit 直前に再確認する。
- 永続 storage ID を、これら runtime 権限に変換しない。

## Phase E の identity と authority

`ConversationId` は `ActivationId` ではなく、`TurnId` は request authority ではない。会話と Turn は永続し、activation/request は実行時に限られる。DB ack、revision、digest、marker、operation ID は相関・保存用の不活性値である。

| 判定 | 条件と効果 |
|---|---|
| Execution authority | exact activation/request/worker、admission、stop/shutdown、捕捉した会話・selection・delete fence を再確認して provider、live result、Speech/TTS/playback を許す。 |
| Presentation currentness | store session、operation ID、対象 ID、operation epoch、selection/load/view generation、repository revision によって現在の UI へ投影する。UNBOUND でも成立し得る。 |
| Historical/storage completion | 捕捉した永続対象と ticket/attempt を照合して command の完了・receipt を回収する。現在の表示や実行権限は不要。 |

CharacterId は store 内の character namespace で完全一致比較する。ConversationId は create 受理時、TurnId は durable preparation 開始時の `uuid4().hex`（32 桁小文字 hex）。retry は同じ ID を使う。会話内 `turn_seq` は transaction で割り当てる正の一意な順序である。CharacterId を別人物へ手動再利用した意図は検出できないため、再利用しない運用が前提となる。孤立履歴は残し、明示操作で閲覧・rename・delete できる。

CharacterId は会話永続化の character/profile 所有 namespace を一意に識別する。ファイル名・表示名の変更は同じ owner、CharacterId の変更は別 namespace であり、履歴を自動移管しない。同一 ID の複数 profile は「先勝ち」にせず、その ID の**全 profile**を曖昧として通常実行・受理から無効化する。schema 不正でも ID を確実に抽出できる JSON は衝突検査に含める。JSON 自体が壊れていれば profile error とし、ファイル名から ID を推測しない。曖昧な owner の履歴や現在有効な profile に安全に結び付かない孤立履歴は、ID を明示した閲覧・rename・delete はできるが、provider/TTS 実行・context authority を与えない。衝突解消後は明示 reload/restart で再検査し、過去の実行 authority を復活させない。同一 ID の一意な正当 profile が戻れば再接続できる。旧 ID を別人物に手動再利用することは禁止する運用上の前提であり、その意図は技術的に検出できない。別 ID へ保存履歴を黙って移管しない。既存 startup default profile の不正時停止を維持する。（E-A1C §§3/17）

## Conversation と Turn

Conversation の永続状態は `LIVE` と `DELETED`。`LOADING`、`DELETE_PENDING` 等は操作・表示状態である。Turn の永続状態は次の六つだけ。

| Turn | 成立条件 | 将来 context |
|---|---|---|
| `PENDING` | 初回 user 保存が commit。assistant は NULL。 | 不可 |
| `SUCCEEDED` | 完全で非空の final を exact live owner が受理し terminal を commit。 | commit 確認後のみ |
| `CANCELLED` | user cancel、supersession、会話/character 切替、authority 失効、delete 停止。 | 不可 |
| `INTERRUPTED` | shutdown または起動時の残存 PENDING 回復。 | 不可 |
| `FAILED` | provider-entry 後、有効な最終結果なしで終了。 | 不可 |
| `REJECTED` | 準備、allocation、dispatch、provider-entry 前の失敗。 | 不可 |

最初の semantic terminal claim が勝つ。worker の SUCCESS だけでは `SUCCEEDED` にならず、完全応答の証拠、非空 final、exact live 受理が必要。provider-entry commit が前後の失敗分類境界となる。Speech/TTS/playback の結果は Turn の意味を変更しない。同じ terminal payload の retry は冪等とし、別 terminal への書換えは禁止する。

**terminal 未 claim 時の順序:** 既決 terminal があれば常にそれを維持する。なければ generic な「結果なし worker 終了」を分類する前に、その時点ですでに観測可能な shutdown latch と exact authority の失効・停止・supersession を確認する。先行 shutdown は entry 前後とも `INTERRUPTED`、activation 失効、明示 cancel、新 message、会話/character 切替、delete 停止は `CANCELLED` とする。これらがなく有効 authority が続く場合に限り、結果なし終了は provider-entry 前 `REJECTED`（`worker_finished_before_entry`）、entry 後 `FAILED`（`worker_finished_without_result`）を claim する。原因不明の generic worker cancelled 通知も、既知の停止原因がなければ同じ entry 前後規則で分類する。既に generic claim が先に成立した後の失効通知は結果を置換しない。`finished` signal は物理 runner 帰還の証明ではない。（E-A1C §7）

**既存 E-A1C §§7/11 から抽出した完全な v1 `reason_code` 契約:** Turn 状態ごとの許可値は次の表に尽きる。原因は発生境界で typed code に分類する。

| Turn 状態 | 許可される `reason_code` |
|---|---|
| `PENDING` | `NULL` のみ |
| `SUCCEEDED` | `NULL` のみ |
| `CANCELLED` | `activation_failed`、`activation_revoked`、`user_cancelled`、`superseded`、`conversation_switched`、`character_switched`、`conversation_deleted` |
| `REJECTED` | `provider_entry_rejected`、`worker_allocation_failed`、`worker_dispatch_failed`、`preparation_failed`、`initial_save_failed`、`worker_finished_before_entry` |
| `FAILED` | `provider_error`、`provider_incomplete`、`provider_result_invalid`、`provider_empty_result`、`worker_finished_without_result` |
| `INTERRUPTED` | `app_shutdown`、`unclean_exit` |

照合は状態と code の完全一致で行い、trim、別名への読み替え、case folding をしない。非成功 terminal には、その状態に対応する非 `NULL` の code が必須で、`PENDING` / `SUCCEEDED` は `NULL` のみ。raw exception 文字列、UI 文言、provider message 本文は `reason_code` ではない。v1 の値を増やすには承認済み architecture / schema 変更を要する。最初に成立した semantic terminal とその reason が権威を持ち、後着イベントで置換しない。上記の terminal 未 claim 時の R6 優先順位は維持する。

次の五つを分ける。(1) Turn semantic result、(2) durable write の `COMMITTED` / `NOT_COMMITTED` / `UNKNOWN`、(3) logical persistence-ticket result、(4) attempt/receipt の物理完了、(5) store recovery 責任。`NOT_MATERIALIZED`、`OBSOLETED_BY_DELETION`、`RESOLVED_BY_DISCARD`、`ABANDONED_TO_RECOVERY` は Turn 状態ではない。

## 保存待ちと R1 admission

正常な送信は、入力・accepted persona・exact activation・ConversationId を捕捉し、durable preparation で TurnId/ticket を作り、LIVE 確認・seq 割当・PENDING INSERT と履歴候補 read を transaction で行う。**初回 commit の確認前に worker、provider、Speech を開始しない。** snapshot 作成後と provider-entry 時に exact authority を再確認し、受理した final は semantic result と不変な保存 payload を先に claim してから callback/描画する。terminal commit 前に「保存済み」と表示しない。

- A の初回 save 未確認中に B を送信操作したら、B は未受理の最新 draft。B に request、TurnId、ticket、DB command を作らない。A は新 intent により未終端なら `CANCELLED`、既存の初回 attempt と必要な terminal 責任は残る。続く C は draft B を置換する。ack から自動送信しない。無効・空・oversize 入力は A を supersede しない。
- provider 実行中の A を割り込む B は、既存 registry の exact request として最大一件だけ受理して `WAIT_PREDECESSOR_STORAGE` に保持できる。この B はまだ TurnId、context、worker、Speech、initial DB command を持たない。A の terminal 保存または解決を待ち、現在性を再認可してから durable preparation へ進む。A の有効な成功 terminal が未解決なら、B の context はそれを飛ばせない。
- held B 中の C は B を live `CANCELLED` / 準備 `NOT_MATERIALIZED` とし、C を未受理 draft にする。既に A が terminal 保存待ちなら新規入力は draft。held request は全体で最大一件、draft は最新一件。切替や shutdown は held を materialize せず終了し、draft を新会話へ転用しない。
- 依存待ちは storage command queue の外で保持する。先行 retry/照合を後続の待機 command が塞がない。retry backoff も transaction や worker を占有しない。隠れた無制限 queue、phantom Turn、自動再送は禁止。degraded storage では新 durable preparation を閉じる。

## Immutable ChatContextSnapshot と recent-pairs-v1

一つの exact request に、deeply immutable な snapshot を一度だけ結び付ける。捕捉するのは `conversation_id`、`character_id`、今回の `turn_id`/`turn_seq`、`current_user_text` 全文、accepted plan の `instructions` 全文、古い順の historical pair（TurnId、seq、user、assistant 全文）、`conversation_revision`、`history_upper_seq = current seq - 1`、`policy_version`、budget metadata、`persona_sha256`、`context_sha256`。snapshot は capability ではなく、全文を別保存しない。

digest の canonical 値は次の固定順 JSON 配列である。

```text
["recent-pairs-v1", character_id, conversation_id, turn_id, turn_seq,
 conversation_revision, instructions,
 [[historical_turn_id, seq, user_text, assistant_text], ...], current_user_text]
```

UTF-8、BOM/不要空白なし、非 ASCII はそのまま、必要な JSON escape のみ、Unicode 正規化なし、整数は十進整数。この serialization を変える場合は policy version も変える。persona digest は instructions の UTF-8 SHA-256。

| 上限・cost | 固定値 |
|---|---|
| historical pair | 最大 12 件 |
| 全体 budget | 65,536 units |
| persona | 最大 16,384 UTF-8 bytes |
| current user | 最大 16,384 UTF-8 bytes |
| 各 message/persona cost | UTF-8 bytes + 64 |
| pair cost | user cost + assistant cost |

persona と current user は全文を先に確保。候補は同一会話、current seq より前、保存済み `SUCCEEDED` の完全な pair のみ。最新から最大 12 件を調べ、pair 全体が収まるものを採用し、**最初に収まらない pair で停止**する。選んだ履歴は古い順に戻し current user を最後に置く。partial、失敗・中止・拒否・中断の user 側、UI error は除外。persona/current user を黙って切り詰めず、oversize は送信前に拒否し全文を editor に残す。これは token/window 保証ではない。

## 会話操作と切替

create は有効で一意な CharacterId に対する明示操作で初期 title `新しい会話`、commit 確認前に作成済みとしない。list/open は LIVE の読み取り、rename は expected title revision で競合検出、delete は後述の tombstone。title は trim 後 1～80 Unicode code points、改行・制御文字禁止、重複可。list は `updated_at_us DESC, created_at_us DESC, conversation_id ASC (binary)`。create では作成時刻を設定し、rename、Turn 追加・terminal commit では `updated_at_us = max(previous_updated_at_us, now_utc_us)` とする。open/delta/音声では変えない。時計逆行・同時刻でも Turn 順は seq、一覧は上記 tie-break を使う。履歴 load は provider/TTS/Speech/playback を開始しない。

| 操作・retry | 承認済み結果（E-A1C §§9/11） |
|---|---|
| create | `uuid4().hex` ConversationId を再利用し、同じ ID・owner・作成時刻を照合する。同じ create の既存行は冪等成功だが、後続 rename/title を初期 title に戻さない。同じ ID を別 owner/payload に転用せず、DELETED を復活させない。 |
| rename | exact owner と LIVE、expected `title_revision` を確認して更新する。同じ `last_rename_op_id` と payload は冪等成功。後続 rename 済みの古い retry は新 title を上書きせず、古い revision は `CONFLICT` / `SUPERSEDED` として終了する。別 target/payload への同一 ID 再利用は不可。 |
| delete | 同じ `delete_op_id` の確定済み tombstone は冪等成功。失敗・`UNKNOWN` は削除済みと表示しない。別 operation による DELETED への遅延変更、create retry による復活を拒否する。 |
| initial/terminal write | 同じ TurnId・operation ID・payload/revision だけを照合して retry する。既存の同一 terminal は冪等成功、異なる terminal/本文、DELETED 配下への write は拒否。`UNKNOWN` は同一性と durable 証拠を調査し、盲目的に再実行しない。確定した遅延 `COMMITTED` receipt は権威を保ち、delete COMMIT 後の依存 ticket は R2 で不要化する。 |

operation ID、target、payload は不変であり、同一 operation ID と異なる target/payload の組合せは整合性エラーとする（E-A1C §6）。冪等成功は対応する既存 commit の証拠がある場合に限り、古い操作の `CONFLICT` / `SUPERSEDED` を成功へ読み替えない。

同じ character 内の会話切替は旧 presentation を fence し、旧 exact Chat/Speech を停止・回収して新 selection revision の load だけを投影する。load 完了前は送信不可。`CharacterSession`、Runtime、LoRA を会話変更だけで交換しない。stop/fence が provider-entry に先行すれば entry 拒否、entry commit が先なら開始済み実行を協調停止・物理回収する。異なる character への切替は既存 activation architecture に従う。

startup の UNBOUND や孤立履歴でも、presentation currentness と storage admission により明示的な load、rename、delete ができる。ただし履歴操作から runtime authority は生まれない。古い非同期結果の receipt は回収し、現在の selection/generation に合わなければ投影しない。

## 削除と R2

delete 受理時に operation epoch/selection を進め、新 submit、context、dispatch、rename を fence し、対象 exact Chat/Speech を停止する。受理済み command/receipt の所有権は残す。delete transaction は全 Turn 削除、title NULL、削除時刻・operation ID・revision 更新を一体で commit し、非本文の tombstone を保持する。親 upsert、`DELETED → LIVE`、tombstone 配下の Turn write は禁止。delete 失敗や UNKNOWN では削除済みとしない。

**信頼できる delete COMMIT の確認だけ**が、その ConversationId の依存保存 ticket を `OBSOLETED_BY_DELETION` にできる。これは Turn 状態を変えず、retry を止め、不要な body/snapshot/draft 参照を解放するが、実行中 attempt と receipt は物理回収まで残す。遅延 callback は deleted data/presentation を復活させない。delete 成功前の save commit は delete により消え、delete 後の save は拒否される。

## 通常の破棄と R3

「選択した未保存データを破棄して終了」は、列挙した exact ticket/operation と payload revision/digest、許容する durable 結果の有限集合に対する明示同意である。対象の本文 preview/全文確認、保存済み部分、未保存部分、各代替結果を UI で示し、本文を同意記録やログへ複製しない。timeout や閉じる操作は同意ではない。

適用は既知の `NOT_COMMITTED`、または物理終了後に原子的な結果候補を安全に限定できる `UNKNOWN` に限る。UNKNOWN を成功/失敗に読み替えず、候補すべてへの同意が必要。initial 非保存なら Turn なし、terminal 非保存なら既存 PENDING は次回 `INTERRUPTED`、rename 非保存なら旧 title、delete 非保存なら LIVE、create 非保存なら会話なし。遅延した信頼できる COMMIT は権威を保つ。R3 consent は B1 consent へ自動転用しない。

`RESOLVED_BY_DISCARD` は論理的な retry 責任だけを終える。active transaction、command/receipt、connection/thread、既存 Chat/Speech/Playback/Session/Runtime/WAV の物理 barrier は免除しない。破損や不一致で結果集合を限定できなければ R3 では解消しない。

## Storage architecture

通常運用は専用 storage `QThread` 上の単一 SQLite connection。read/write を直列化し、GUI/Chat/TTS worker へ connection を渡さない。同一 store の多重 process 利用は lock で拒否する。SQLite backup API の一時 destination connection だけは同じ maintenance owner が管理する限定例外。DB は固定アプリ名 `PuellaPartner` の Qt `AppLocalDataLocation` 配下 `conversations/conversations.sqlite3` に置き、checkout や Irodori へ fallback しない。

### Genuine First Initialization — C1A0A2 による C1A0 の限定改訂

E-A1 で未定義だった正の bootstrap 判定を C1A0 で補正し、その fresh 境界だけを C1A0A2 で改訂する。`A` は Qt が固定アプリ名 `PuellaPartner` に対して解決した `AppLocalDataLocation` のアプリ root、`C = A/conversations`、`P = C/conversations.sqlite3` とする。`E` は canonical 会話 store に対応する、耐久的で本文を含まない bootstrap intent/control 証拠、`H = parent(A)` はその発見に使う既存の安定した control anchor とする。解決済みの `A` に `PuellaPartner` を重ねて付加せず、repository 内の代替保存先も設けない。「ここで会話保存の初期化または試行が既に始まったか」は `C` に対応する会話 store と関連 control/recovery 証拠について判定し、`A` 自体の存在を過去の会話使用とはみなさない。

自動 v1 bootstrap を `GENUINE_FIRST_INITIALIZATION / NEW_STORE_ALLOWED` として許すのは、次の**六条件すべて**が成立するときだけである。

1. canonical な `A/C/P` と `E` の control slot を filesystem を変更せず解決でき、同一性・アクセスが明確である。
2. canonical 会話 store の排他的 ownership を最初の証拠探索前に取得し、bootstrap、完全検証、必要な物理 settlement まで途切れず保持する。ownership 取得のために判定前の `A/C` を作らない。
3. 変更前の完全な探索で `C/P/E`、partial `E`、公開用一時 artifact、recovery/migration/backup/copy/過去使用の関連証拠が存在しない。既存 `A` の内容は、既知の用途・配置契約に基づき、会話保存と無関係な正当なアプリデータとしてすべて確実に分類できる。名前や拡張子だけでは分類しない。
4. 今回の exact な `E` を排他的に耐久公開し、内容・対象との対応・存在の耐久性を検証した後で初めて `A/C/P` を作成・変更する。
5. 継続して所有する同じ操作が `C` を排他的に新規作成する。`A` は既存でよく、不在なら `E` 公開後に作成する。既存 `C` の受入れ、作成競合、不確定結果は成功としない。
6. SQLite bootstrap 直前に ownership と対象の同一性、exact な今回の `E`、同じ途切れない操作が作成した `C`、`P` の不在、予期しない証拠の不在、既存 `A` 内容の無関係性を再確認する。

条件1～3は `E` 公開へ進むための候補判定であり、条件4～6の成立前に SQLite bootstrap は許されない。`P`/`C` の不在、空の `A`、marker 不在、最近のインストール、初回起動らしさは単独では許可にならない。既存 `A` が空、または既知の無関係な settings/cache/config のみを含み、`C` が不在なら、全六条件の下で fresh に進める。用途不明・分類不能な `A` の artifact は `RECOVERY_BLOCKED` とする。

#### Bootstrap intent と control slot

`E` が示すのは「この canonical 対象の会話 store bootstrap を耐久的に開始した」という事実だけである。保存・recovery の成功、ユーザー同意、実行・runtime 権限、再起動後の継続権限ではない。最低限、記録種別/format version、`bootstrap_attempt_id`、canonical target との相関、将来の `store_meta.store_id` と照合する事前割当て `store_id`、固定の作成 phase `INTENT` を含む。任意の timestamp は診断専用で、順序や権限を決めない。会話本文、title、preview、user/assistant message、本文入り SQL 値、credential、replay payload、Runtime/Activation capability を含めない。

`E` は同じ store owner が管理し、`A/C/P` が未存在でも canonical target から決定的に導出・発見できる単一 control slot に置く。最小の概念配置は既存の `H = parent(A)` にある、`C/P` 専用の `A` 外 slot であり、`E` 自身を読まなければ位置が分からない方式、最寄りの既存 ancestor によって位置が変わる方式を使わない。`H` は既存かつ使用可能でなければならず、`E` のために新しい ancestor を作らない。`H` が未存在・不明・使用不能なら `RECOVERY_BLOCKED`。公開用一時 artifact も同じ発見範囲に置き、成功後も `E` を `A` 内へ移動しない。literal なファイル名や OS API はここでは固定しない。

`E` は既存記録を上書きせず排他的に作成し、`A/C/P` の変更前に内容と存在の耐久公開を検証する。partial、zero-byte、不正形式、未知 version、対象・`store_id` の不一致は「不在」ではなく証拠である。公開失敗または耐久性不明なら `RECOVERY_BLOCKED` とし、`A/C/P` を変更せず残存 artifact を保全する。失敗した `E` を削除して fresh を再試行しない。成功後も `E` は不変の開始履歴として保持し、completion/disposition 状態へ書き換えない。対応する検証済み `P` と `E` の共存だけで未解決 incident とはしない。将来 `E` を除去するなら、代替の耐久履歴を先に確立する別途承認済み契約を要する。

#### 探索、同一操作の継続、起動時分類

探索対象は `C/P`、rollback journal、WAL/SHM、`E` と partial/一時公開 artifact、recovery directory/marker/partial marker、migration directory/manifest/backup、recovery copy/既知 backup、store metadata、既知の過去使用/control 証拠とその参照先を含む。`C/P` が不在でも `E` と関連場所を調べる。列挙・アクセス・参照先確認・相関が失敗すれば `RECOVERY_BLOCKED` とし、unknown を absent に正規化しない。探索範囲は canonical 管理領域と既知の関連場所であり、全ディスクの未知コピーの発見までは保証しない。

探索開始時に既存の `C` は空でも fresh ではなく、再起動後も同じである。例外 `CURRENT_BOOTSTRAP_CONTINUES` は、今回の操作が `C` 不在を観測し、exact な `E` を耐久公開し、自ら `C` を排他的に作成し、ownership を一度も失わず、同一性と証拠の再検査に成功した場合だけに使う。process restart、操作終了、ownership 喪失・再取得、同じ `bootstrap_attempt_id` の再読込では継続しない。

順序は **canonical location/control slot 解決 → exclusive ownership 取得 → 通常 admission 閉鎖維持 → 全証拠探索 → exact `E` の排他的耐久公開・検証 → 必要なら `A` 作成 → `C` の排他的新規作成 → ownership/identity/evidence/`P` 不在の直前再検査 → SQLite v1 bootstrap → 完全な v1 検証 → 残りの startup/admission 条件** とする。再検査だけを原子的保護とみなさない。作成競合、対象差替え、予期しない artifact、ownership 喪失、不明な race 結果は fail closed とする。

起動時分類は上記の `NEW_STORE_ALLOWED`、同一操作内だけの `CURRENT_BOOTSTRAP_CONTINUES`、`P` がある場合の `EXISTING_STORE`、欠落・partial・曖昧な証拠の調査を要する `RECOVERY_REQUIRED`、調査不能または C1A の recovery support 外の `RECOVERY_BLOCKED` に限る。`EXISTING_STORE` は利用許可ではなく無条件の起動時検査へ進む。既存 `C`、`E`、journal、recovery/migration 証拠は fresh にしない。partial/zero-byte/不正な `P` は既存 store の recovery 対象であり、自動上書きしない。

#### Crash 境界と履歴の限界

| crash 境界 | 次回起動時の扱い |
|---|---|
| `E` の耐久公開前、store/control 残存物なし | 新しい操作が全条件を独立に再評価できる。partial `E`/公開 artifact が残れば `RECOVERY_REQUIRED`、調査不能なら `RECOVERY_BLOCKED`。 |
| `E` 公開後、`C` 作成前（`A` 作成直後を含む） | `RECOVERY_REQUIRED`。`A` の有無によらず fresh 不可。 |
| `C` 作成後、`P` 作成前 | `RECOVERY_REQUIRED`。旧操作の継続権限は失効。 |
| partial `P` 作成後、schema commit 前 | `EXISTING_STORE` の recovery 経路。新規上書き不可。 |
| schema commit 後、完全検証前 | `EXISTING_STORE`。現在の store を完全検証する。 |
| v1 完全検証後 | `EXISTING_STORE`。`E` を保持し、次回も全 startup gate を通す。 |

部分的な bootstrap を成功と報告しない。`E` や partial primary/directory を自動削除・再作成せず、前 process の検証結果・所有権を復元しない。成功には schema、metadata、設定、integrity、FK、domain と残りの gate の検証が必要で、`E` や schema commit だけでは足りない。`P` が消えれば `C/E`、`C/P` が消えても `E` が prior-use 証拠となる。会話固有の artifact、control 記録、recovery/migration/copy が**すべて外部で消去**されれば、ローカル観測では過去使用と初利用を区別できず、全正条件が再成立した場合に fresh が可能となり得る。tamper-proof な履歴検知は主張せず、この限界を証拠探索の省略理由にしない。

注入した一時 root にも同じ規則を適用する。例えば既存の `H` の下に `A` を置き、`A` 不在、空の `A`、既知の無関係なデータを持つ `A`、未知の `C`、exact な同一操作の `E/C` 継続、partial/invalid `E`、公開・ownership・作成競合の失敗、各 crash 境界、`P` のみまたは `C/P` の削除、会話証拠の完全消去を検証する。テスト専用の fresh bypass は設けない。

設定は `journal_mode=DELETE`、`synchronous=EXTRA`、`foreign_keys=ON`、`busy_timeout=1000`、`secure_delete=ON`。通常 admission 前に検証する。write は明示 `BEGIN IMMEDIATE`、commit/rollback。create、initial append + seq + 履歴候補 read、terminal、rename、delete、startup recovery、migration を各 transaction とする。未知の commit は同じ ID/payload/revision を照合し、盲目的に retry しない。通常自動 retry は noncommit が確認できる BUSY/LOCKED のみ、100ms/500ms の最大二回追加。

v1 schema の意味上の列・制約は次の通り（E-A1C §11）。SQL の書式は固定しない。

| table | 列・制約 |
|---|---|
| `store_meta` | `singleton` INTEGER PK = 1、`format_tag` TEXT NOT NULL = `puella-partner-conversations`、`store_id` TEXT NOT NULL UNIQUE（UUID hex）、`schema_version` INTEGER NOT NULL = 1。`PRAGMA user_version` と一致させる。 |
| `schema_migrations` | `version` INTEGER PK、`applied_at_us` INTEGER NOT NULL、`migration_sha256` TEXT NOT NULL（64 桁 hex）、`maintenance_id` TEXT（既存 store 移行時は対応 ID、新規初期化では NULL 可）。SQL/version/checksum/maintenance 対応を同じ migration transaction で確定する。 |
| `conversations` | `conversation_id` TEXT PK（UUID hex、binary 比較）、`character_id` TEXT NOT NULL（不変・binary 比較）、`title`（LIVE で必須、DELETED で NULL）、`created_at_us` INTEGER NOT NULL（不変）、`updated_at_us` INTEGER NOT NULL（created 以上）、`revision`・`title_revision`・`next_turn_seq` INTEGER NOT NULL（各 1 以上）、`deleted_at_us` INTEGER NULL、`last_rename_op_id` TEXT NULL UNIQUE、`delete_op_id` TEXT NULL UNIQUE（DELETED で必須）。CharacterProfile JSON への FK は設けない。 |
| `turns` | `turn_id` TEXT PK（UUID hex）、`conversation_id` TEXT NOT NULL（FK `ON DELETE CASCADE`）、`turn_seq` INTEGER NOT NULL（1 以上）、`status` TEXT NOT NULL（規定六状態）、`user_text` TEXT NOT NULL（全文・不変）、`user_utf8_bytes` INTEGER NOT NULL（正）、`assistant_text` と `assistant_utf8_bytes`（SUCCEEDED のみ非 NULL、後者は正）、`accepted_at_us` INTEGER NOT NULL、`terminal_at_us` と `terminal_op_id`（terminal のみ非 NULL、後者は UNIQUE）、`reason_code`（非成功 terminal で必須）、`context_policy_version` TEXT NOT NULL、`persona_sha256` TEXT NOT NULL、`context_sha256` TEXT NULL。 |

`UNIQUE(conversation_id, turn_seq)` を設ける。PENDING では assistant・terminal・reason が NULL。SUCCEEDED では非空 assistant と terminal 情報が必須で reason は NULL。非成功 terminal では assistant は NULL、terminal 情報と上記の状態別 `reason_code` 表に合う reason が必須。v1 の persistence / schema validation は未知 code、別状態の code、PENDING / SUCCEEDED の非 NULL reason、非成功 terminal の NULL reason を拒否する。所属・seq・user 本文と terminal の意味は delete 以外で変更しない。Repository は byte 数・digest を検証する。LIVE の CharacterId 変更、`DELETED → LIVE`、tombstone 配下の Turn INSERT/UPDATE は transaction 条件と trigger で拒否する。意味を持つ index は CharacterId 別 LIVE 一覧、会話内 seq UNIQUE、SUCCEEDED の降順 seq partial index、PENDING recovery partial index。未知・metadata 欠落 DB を空 store として上書きしない。

conversation `revision` は初回 append/seq 割当、terminal、delete、起動時 PENDING recovery の transaction で更新し、rename は expected `title_revision` を照合して title・title revision と conversation revision を更新する。（E-A1C §§9/11/13）

ticket は論理責任、attempt は物理実行、receipt はその結果。ticket の再試行でも attempt は重複実行せず、論理解消後も未回収 attempt があれば physical unsettled。repository revision は session 内の単調 serial であり再起動を越える authority ではない。履歴 read は seq の keyset pagination で最大 100 Turn/page。context は成功候補 metadata を最大 12 件取得してから本文を読む。

## B1 — ABANDONED_TO_RECOVERY

integrity 破損で結果が unbounded/`UNTRUSTED` のときの、退出 session に限る論理 persistence-ticket 結果である。Turn 状態でも `COMMITTED` / `NOT_COMMITTED` でもない。durable `UNKNOWN` のまま、保存・削除・rename・create 成功を主張しない。Chat/context/provider を再開する許可や再送 queue にもしない。incident を認識したら通常 storage/Chat admission と危険な retry を閉じ、未開始 command は記録された cancel completion で回収する。

別の明示 consent は store/session/shutdown generation、incident、exact ticket/operation/target、payload revision/digest、結果不明と marker failure fallback の受諾範囲を固定する。本文は UI で確認可能にし、記録には写さない。consent 拒否でも必須の物理回収は続けるが ticket/payload を保持し終了を解禁しない。

本文を含まない recovery marker を app-data の `conversations/recovery/<incident_id>/` に置く。形式、世代/checksum、incident/session/store identity と信頼分類、reason、exact ID と digest、既知 artifact inventory、maintenance 関連、事前 inspection 要求だけを記録する。title、preview、SQL parameter、raw exception、credential、replay payload は含めない。完全な durable publication と検証後だけ `PUBLISHED`。失敗・保証不明なら `FALLBACK_REQUIRED` と表示し、明示的な fallback 同意がある場合だけ後続条件へ進む。marker の存在だけでは consent や handoff 完了を証明しない。

owner は attempt/receipt/transaction/connection/thread と marker I/O を物理的に回収する。生存する coordinator が exact consent と late evidence、新たな義務を再照合してから ticket を確定する。信頼できる delete/operation COMMIT があれば R2/通常成功を優先し、bounded UNKNOWN の R3 は別の対応 consent がある場合だけ使う。遅延 initial COMMIT が新 terminal 義務を生めば新しい exact 範囲が必要。payload 解放は consent、全物理回収、marker/fallback、ticket 確定後。旧 payload を restart/replay 用に保持・再構成しない。

## B1-F1 必須の物理 settlement

**MANDATORY PHYSICAL SETTLEMENT** は、受理済み SQLite 処理を既存 owner が安全な物理終端まで回収する責任。**OPTIONAL RECOVERY MUTATION** は追加の検査・repair・cleanup・restore で、別の保全・recovery 許可を要する。C3 の有効な 62.1～62.7 は次の通り。

1. **62.1** 必須 settlement は、copy 未取得の処理前 primary/journal 像の保持に優先する。
2. **62.2** 証拠保全のために active transaction/SQLite owner を生かし続けない。
3. **62.3** 必要な rollback、進行中 commit finalization、statement/handle 回収、lock release、connection close に伴う SQLite-owned primary/journal 変更・削除は任意 cleanup ではない。
4. **62.4** 任意の repair、salvage、restore、cleanup は該当する保全・recovery 許可まで禁止する。
5. **62.5** 保全の対象は安全に取得済みの整合 copy、settlement 後の残存 artifact、その settlement に消費されない既存 maintenance/recovery/診断証拠。未取得の過去像を保全済みと主張しない。
6. **62.6** copy の取得失敗は必須 settlement の延期・省略・完了偽装を許さず、copy 成功を前提条件にしない。
7. **62.7** settlement が未完了なら `ABANDONED_TO_RECOVERY` 確定、B1 payload 解放、storage-settled、safe exit は不可。

未実行の新たな業務 write、abandoned operation 再実行、成功目的の新 commit はこの例外に含まれない。settlement 後も VACUUM、journal-mode conversion、artifact 手動削除、repair、salvage、restore、primary 上書き/切詰め、migration backup cleanup、対応関係を壊す move/rename を勝手に行わない。処理前 copy を安全に作れるなら保持するが、primary と journal を別時点で写しただけで整合 copy としない。marker の早期公開は最終 settlement の証明ではない。settlement 中 crash は safe shutdown でなく、次回 process の新 SQLite access へこの例外を持ち越さない。

## 起動時 recovery

既存 store は marker の有無に関係なく、通常 storage mutation/Chat admission 前に検査する。単独 ownership を取り、primary、rollback journal/WAL 等、recovery marker、migration manifest/backup/copy に加え、上記の `E` と partial/一時公開 artifact を、`C/P` が不在でも **潜在的に変更を起こす SQLite access より先に**発見する。任意の recovery access が証拠を消費し得るなら、影響する整合した集合を事前に保全し、できなければ `RECOVERY_BLOCKED` のまま延期する。曖昧な primary 欠落を新規 DB 作成へ置き換えない。`E` は B1 recovery marker でも migration `COMPLETE` でもなく、保存成功・実行権限・旧 payload replay を与えない。marker 不在や構造上の健全性から歴史的な abandoned operation の結果を推定しない。

identity/format、完全な `integrity_check`、`foreign_key_check`、schema の table/column/index/trigger、user/schema version、migration checksum、Turn 状態・NULL・seq・next_seq・byte 数、title/deleted/tombstone domain を検証する。利用可能な store の残存 `PENDING` だけを `INTERRUPTED` / `unclean_exit` に transaction で移す。書けなければ admission は閉じる。旧 ticket/payload の replay、provider/TTS 再実行、Activation/Session/Runtime authority の復元は行わない。解決済み incident は本文なしの resolution generation で閉じ、失敗すれば blocked。利用可能な現在状態は、失われた歴史的 outcome の証明ではない。

## R5 migration composition

recovery incident と migration maintenance は独立する。app-data の `conversations/maintenance/<maintenance_id>/` に、source store/backup identity、schema versions、ordered SQL/checksum、phase、検証・cleanup 状態を世代/checksum 付き manifest で保存する。`PREPARING`、`BACKUP_READY`、`COMMITTED_UNVERIFIED`、`VERIFIED_CLEANUP_PENDING`、`COMPLETE`、`MAINTENANCE_BLOCKED` を区別し、target schema version だけで通常 admission を開かない。backup は同じ maintenance owner の限定 connection で作成・検証・close し、最後の検証済み copy を retry で上書きしない。commit UNKNOWN は DB の maintenance ID/checksum を照合してから進める。

R5 の順序（E-A1C §14）は、(1) source store identity/schema/整合性確認、(2) source/target version、ordered migration SQL/checksum、backup ID/path、phase を含む manifest の durable `PREPARING` 公開、(3) 同じ maintenance owner の一時 destination connection と SQLite backup API による新規 path の coherent backup 作成、source 対応・schema・quick_check・FK・domain 検証、connection close と checksum 確定、(4) durable `BACKUP_READY` 公開、(5) immutable migration SQL と metadata の一 transaction、(6) DB 内 maintenance ID/checksum/version による commit 確認、(7) primary close/reopen と post-migration 検証、(8) durable `VERIFIED_CLEANUP_PENDING`、(9) 許可された backup/partial copy cleanup と不在確認、(10) durable `COMPLETE` 公開である。`PREPARING` 前、または検証・close 済み backup と `BACKUP_READY` の耐久確定前に migration SQL を始めない。manifest は旧検証済み世代を保持して新世代を耐久公開し、partial/未知記録を有効扱いしない。新しい copy が必要なら別 ID/path を使う。

再起動では `PREPARING` の primary 未変更と partial copy、`BACKUP_READY` の DB 側 migration 記録を照合する。source が確認できれば検証済み backup を維持して同じ migration を retry できる。target と正しい maintenance ID/checksum が確認できれば SQL 再実行をせず `COMMITTED_UNVERIFIED` として検証へ進む。`UNKNOWN` は調査が先で、調査不能なら blocked。検証は store/format、target table/column/index/trigger、schema/user version、migration sequence/checksum/maintenance ID、quick_check・FK、Turn 状態/NULL/seq/next_seq、tombstone、title/deleted、byte 数の domain を含む。`VERIFIED_CLEANUP_PENDING` の再開では必要な再検証後に cleanup を retry する。copy が既に不在なら durable 検証記録と primary 再検証から不在を確認し、検証記録なしの欠落を成功と推測しない。primary を自動 overwrite-restore しない。保守が物理回収済みで再開可能な durable 証拠を残せる場合のみ、通常 admission を閉じたまま次回へ延期して終了できる。失敗は `MAINTENANCE_BLOCKED` として最後の phase/証拠を保持し、ユーザーに保守状態を示す。

general integrity quarantine は任意の migration SQL retry と破壊的 backup cleanup を止める。ただし既に active な migration を含む SQLite transaction は必須の物理 settlement を行う。対象外の backup は守る。B1 consent は migration `COMPLETE` を与えない。general recovery の証拠処分が可能になった後も、R5 の post-migration schema/domain/整合検証、許可された backup cleanup、不在確認、`COMPLETE` 公開が独立に必要。未完了なら maintenance-blocked または既定の durable deferral とし、通常 admission は閉じる。

会話本文を含む migration backup や recovery copy は、保存した時点で処分責任を生む。未解決の本文入り copy を残したまま通常 admission を再開しない。未解決 incident 中は証拠と対応関係を保護し、後の削除は検証済み recovery disposition と、その copy の cleanup を明示的に許可する policy の下で行う（E-A1C2「R5 evidence and cleanup priority」）。B1 の終了同意は migration/recovery copy の任意削除を許可しない。通常の会話本文は規定のローカル SQLite に平文保存し、marker・ログ metadata へ複製しない。アプリの削除保証は管理下の内容に限り、OS backup、外部 copy、媒体の安全消去、provider 側削除を保証しない。（E-A1C §17、E-A1C2、E-A1C3）

## 終了

shutdown latch は新 submission/会話操作/通常 read-write admission を閉じる。未終端 materialized Turn は `INTERRUPTED` を claim し、既決 terminal は維持し、TurnId のない held request は `NOT_MATERIALIZED` で回収する。受理済み保存責任の照合・retry・delete・同意処理は必要な範囲で続ける。

storage-settled には全 ticket の定義済み論理結果、未開始/実行中 command と全 attempt/receipt の回収、transaction/commit/rollback 終了、全 connection の owner による安全な close、marker/evidence I/O の完了、storage QThread の物理終了、新しい義務が生まれないことが必要。`finished` signal、queue 空、timeout、consent、marker のいずれも単独では足りない。

storage-settled はアプリ全体の barrier の一つにすぎない。`AppCloseCoordinator` は quit 直前に Chat、Speech、Playback、CharacterSession、Runtime、worker、WAV/source release の全 owner を再確認する。論理 ticket 結果を未解決の物理所有権の代わりに使わない。

## 本書が固定しないもの

class/module の配置、正確な UI 文言、OS 固有の durable publication 手段、個々の race-test 関数名、内部 helper 名は、別途承認されなければ実装選択である。全 race matrix を逐語転載しないが、上記の順序・結果・数値・状態・物理境界を満たすテストで検証する。
