# Long Character Prompt v2

ユーザー承認済みの全文投入・schema 2・限定 R5・通常 completeness／final 後 Speech・期限管理。
既存 Conversation の ID・履歴・digest を保持し、新規 Turn を v2 で継続する。
既定 persistence OFF、実ユーザー DB upgrade 禁止、実 API／GPU／TTS 禁止を維持する。

## Policy と容量

`chat_context.py`、schema 1 DDL／checksum／domain validator、旧 initial command は凍結する。
新規 Turn は短い設定も `recent-pairs-v2`／`InitialTurnCommandV2` を使う。直接生成の snapshot
も同じ容量を検証する。v1 canonical bytes と digest は変えない。

| 対象 | v2 上限 |
|---|---|
| 組立て後 instructions 全体 | 262,144 UTF-8 bytes |
| 今回 user 本文 | 16,384 UTF-8 bytes |
| Context | 327,680 units |
| 履歴 | 同一 Conversation の最大12成功 pair |
| cost | UTF-8 bytes + 64/message |
| Character JSON | 8 MiB（従来どおり） |

CRLF・結合文字・非 BMP・NBSP 等を正規化・要約・切詰めしない。通常 user の前後空白も保持する。
履歴と seq は元 initial transaction から一度だけ取得する。最新成功 pair から選び、最初の
不適合で停止し、古い順で送る。受理済み activation／instructions／request を読み直さない。

## モデル情報と期限

exact `gpt-5-mini` の text-only Responses のみ対応。
[公式モデル情報](https://developers.openai.com/api/docs/models/gpt-5-mini) の context window
400,000 tokens／最大出力128,000 tokensを根拠とし、製品生成予約32,768、推定余裕8,192、
reasoning `minimal`、truncation `disabled` を固定する。byte-based cost U に対し
`U + 8,192 + 32,768 <= 400,000` を検証する。保守的なローカル推定であり、exact token 数、
alias の実体不変、provider の受理・提供・利用権限を保証しない。

immutable `ModelCapacity` を request に捕捉する。revision は
`gpt-5-mini-text-responses-20261020-r1`、確認日2026-10-20、期限 `2026-11-19T00:00:00Z`
（11月19日09:00 JST）。受理前と provider entry 前に同じ revision／model／予約／送信条件を
検証する。別モデル fallback・自動再送はない。API 容量エラーも typed に分類する。

期限は容量情報の再確認期限であり、モデル廃止日ではない。repository maintainer／release
責任者が公式根拠を再確認し、新 revision を管理されたアプリ更新に同梱する。
同一 revision の手編集、起動・再起動・再確認操作による延長はしない。
失効時は入力、確認日・期限・revision・アプリ版と更新手順を示す。オフラインでは管理された
更新の適用まで送信を停止する。保存・閲覧・Recovery・terminal 保存・exact Stop・AppClose は
各操作固有の安全条件の下で維持する。

wall／monotonic の乖離が5秒を超える場合に加え、直前の有効な観測からの小さな逆行も
process 内で latch する。期限ちょうどの失効も保持し、OS 時刻の補正だけでは解除しない。
明示「容量情報を再確認」で時刻基準・revision・model・容量・有効期間を再検証する。
失敗した再確認自身が観測した失効・時計異常も保持する。外部信頼時刻を使わないため、
別 process 間の任意の時計改変の検出保証はない。

## Schema と Recovery

schema 2 は既知 v1／v2 Policy を許す。fresh DB は旧凍結 checksum の記録と新 migration 記録
を作る。upgrade は同じ v2 DDL を使い、旧全記録を保持する。旧 verifier は v2 を拒否し、
再初期化・downgrade しない。通常 Startup は自動 migration しない。

未 upgrade v1 は `UPGRADE_REQUIRED` で新規送信・create／rename／Settings 等の通常 write を
閉じる。inspection-only は無変更。ADR-0007 の専用 RECOVERY は元 command・ID・seq・Policy・
本文 bytes・凍結 terminal・権限を同じ transaction で照合し限定保存する。provider 再実行、
現在 Profile／モデル期限への依存はない。復旧後も通常 READY へ昇格せず、再計測 source と
別の明示 maintenance 要求を必要とする。

## 限定 R5

入口は `ProductComposition.request_schema_upgrade(request)`。ProductPersistence が既存の
PersistenceShutdownParticipant の close job で source／Settings／callback の物理帰還を待ち、
replacement Store を core の所有集合へ launch 前に登録する。DB／backup connection は同じ
Store QThread に保持し、close 失敗も既存 settlement に残す。manifest／inventory／cleanup は
既存 EmergencyBackup の serial file worker を使い、その物理帰還後に Future を返す。
第二の DB 保存 owner、一般 migration engine、独立終了機構は作らない。

今回の権限は `outputs/long-character-v2/` 配下に `create_isolated_fixture()` が新規作成した
fixture のみ。既存 directory を認可しない。exact DB path、store ID、source digest、isolation ID、
maintenance ID、program／checksum、backup／cleanup path を immutable request と全世代へ固定する。

| 耐久 phase／観測 DB | 許可する処理 |
|---|---|
| PREPARING + source | source／backup 完全一致検証。SQL 禁止 |
| BACKUP_READY + source | backup 全値・checksum・identity、未反映、排他確認後だけ SQL |
| BACKUP_READY + exact target | COMMIT return loss の照合。SQL 再実行禁止 |
| COMMITTED_UNVERIFIED + target | backup 比較、primary close/reopen と独立 v2 検証 |
| COMMITTED_UNVERIFIED 以降 + source | 証拠矛盾として BLOCKED。再 migration 禁止 |
| VERIFIED_CLEANUP_PENDING + target | 耐久検証証拠と exact plan を照合後、登録 backup cleanup |
| MAINTENANCE_BLOCKED | 最後の確定 phase を保持。transient 原因解消と元 predicate 成立時のみ明示再開 |
| COMPLETE | 完了 artifact、cleanup 証拠、現在 schema／migration／domain を検証し既存 Startup へ |

manifest は checksum chain を持つ immutable 世代。fsync、同一 volume の Windows write-through
MoveFileEx、readback を使い、旧検証世代を上書きしない。partial／未知 file、空の未登録 directory、
checksum／ID 不一致、PENDING、UNKNOWN、Recovery、hot journal、未帰還 owner は開始／READY を拒否する。
不正な最新世代を無視して過去へ戻らない。

source → backup → target → reopen target は全 table の column 位置／宣言情報、全 rowid／PK 集合、
全 SQLite cell type・NULL・TEXT bytes・BLOB bytes を比較する。許容差分は store_meta の版と新
migration row だけ。旧 checksum、本文、旧 NULL、seq、revision、next_seq、Policy、digest を含む。
比較不成立なら backup を保持し、cleanup／READY を禁止する。

cleanup は今回新規作成した exact backup のみ。検証済み target、backup checksum／identity と
耐久 plan を必要とする。途中の不在は既存 plan がある場合だけ回収する。既存／未知 backup は
削除しない。COMPLETE 後の現在 DB に移行時全体 digest を恒久要求せず、正常な Turn 追加を許す。
AppClose は新工程を閉じ、必要な証拠保持・settlement と全 connection／file／Store／Settings／
executor の物理帰還を完了する。未完 phase を残す延期終了は通常 READY 復帰と区別する。

P1/P2是正（2026-10-20）: file worker の終了と Recovery 解消は別条件である。入口は
editor／held／live request と完全なRecovery観測を確認し、同期再入を拒否する。source／
Settingsの物理帰還後にも再確認する。既存serial file workerの一つのjobが共通file排他を
R5開始前から工程終了まで保持する。最新inventoryと最終dispositionの照合後だけ進め、
SQL直前とCOMMIT前も再照合する。SQLとconnectionの責任はStore QThreadに留め、workerへ
SQLを移さない。Storeはfile応答を待てるが、file workerはStore Futureを待たない。
file workerの物理帰還と既存通知責任の回収まで元jobを保持する。AppCloseは新工程を閉じ、
受理済みtransaction／connection／workerのsettlementを待つ。

cleanupは同じfile worker・共通排他内で削除直前の全inventory、権限、immutable request、
最新耐久chain、検証済みsource digest、exact cleanup plan、primary／backup identityと
backup checksumを再確認する。owner確認後の未知artifact・別ID・差替え・不一致では
削除を開始しない。cleanup途中の不在を回収できるのは、元の耐久plan・backup証拠と
target再検証が成立する場合だけである。v1の限定Recovery完了はUPGRADE_REQUIREDへ進み、
通常READYと区別したまま、別の明示maintenance要求を必要とする。

## 通常 completeness と Speech

Service は stream／非 stream とも provider `completed`、error なし、incomplete_details なし、
非空 UTF-8 final を確認し、delta から final を補わない。ChatWorker も typed COMPLETE と本文を
再確認する。INCOMPLETE／FAILED／status 欠落／UNKNOWN／UNVERIFIED を成功にしない。
Stop／切替／AppClose の先行 winner は後着 final／error で置換しない。

通常 delta は exact worker／request の暫定表示だけ。canonical final の最終受理後、全文を一度
だけ Speech に feed／finish する。delta と final が異なる場合も final のみ配送する。同期再入後に
current request と Speech authority を再検証する。永続 final-only bridge と保存責任は維持する。

## 検証

focused は `test_long_character_v2.py`。`test_long_character_v2_exec.py` は50,000文字の GUI 保存、
main／sub 継続、別 PID 復元、Fake 送信、正常 AppClose を検証する。v1 golden、保存／UNKNOWN、
Recovery、Worker、製品 composition、Input/AppClose、Character 編集の関連回帰も使用する。
実行別ログは ignored `outputs/long-character-v2/logs/` に失敗と修正後 PASS を区別して保持する。
実 API の token 数・品質・料金・実音声遅延と、実 DB upgrade は対象外。
