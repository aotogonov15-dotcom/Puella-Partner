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
| VERIFIED_CLEANUP_PENDING + target | 全値証明とclose/reopenを再確認。削除せず正式保管の耐久登録へ |
| VERIFIED_RETAINED | exact保管物・最新chain・DB側maintenance IDを再照合して既存Startupへ |
| MAINTENANCE_BLOCKED | 最後の確定phaseを保持。transient原因解消と元predicate成立時のみ明示再開 |
| COMPLETE | cleanup・不在確認まで終えた旧状態という意味を維持。今回のコードは生成しない。過去の誤削除を認証できないため自動READYを拒否し独立確認を要する |

manifestはchecksum chainを持つimmutable世代。fsync、同一volumeのWindows write-through
MoveFileEx、exact readbackを使い、旧世代を上書きしない。partial／未知file、世代欠落、不正な
最新記録、checksum／ID不一致では過去の正常世代へfallbackしない。

source → backup → target → reopen targetは全tableのcolumn位置／宣言情報、全rowid／PK集合、
全SQLite cell type・NULL・TEXT bytes・BLOB bytesを比較する。許容差分はstore_metaの版と新
migration rowだけ。旧checksum、本文、NULL、seq、revision、next_seq、Policy、digestを保持する。
COMMIT return lossでexact targetを確認できればSQLを再実行しない。確定COMMIT以降のsource観測は矛盾である。

### 正式保管と通常READY（案B・2026-10-20承認）

`VERIFIED_RETAINED`は、移行検証・COMMIT照合・target close/reopenが完了し、exact backupの
保管責任がdurableに登録されreadbackで確認された別の終端状態である。`COMPLETE`へ読み替えない。
登録先は元の`maintenance/<maintenance_id>/backup.sqlite3`。既存ProductPersistenceが保管責任を
継続し、既存Store QThread／serial file worker／終了barrierを再利用する。第二のDB ownerは作らない。

保管証拠はpolicy、custodian、store ID、maintenance ID、source/target schema、program/checksum、
sourceとtargetの全値digest、reopen確認、canonical backup path、identity、size、SHA-256、
manifest chain anchorを含む。本文は複製しない。登録済みbackupへのアプリ起因の削除、rename、
truncate、上書き、TTL／quota処分は禁止する。Emergency Recoveryの30日pruneには含めない。
将来の処分は別の安全契約と対象承認を必要とし、容量不足でもbackupを消さない。

DB側のmigration IDがNULLのfresh v2とR5 upgrade済みv2を区別する。DBのmaintenance IDから必須の
保管directory／記録／backupを要求し、記録側からstore、schema、migration、primary/backup identityを
照合する。directory全体が消えても「記録なし」で正常化しない。歴史的COMPLETEは安全な削除を
遡及証明できないため停止する。旧VERIFIED_CLEANUP_PENDINGにbackupがなければ保管完了へ進めない。

Startup／Store open、Character/Conversationのbinding／再binding、明示send前、通常の保存の既存
binding境界、異常通知と明示再確認で保管物を検証する。sendは既存file workerが共通file排他下で
最新Recovery certificateと保管検証を行い、exact Input receiptの公開まで排他を保持する。
SQL・connectionはStore QThreadだけが所有する。binding／保存では既存Store検証境界を利用し、
DB migration bindingと保管物を再確認する。GUIではhash／SQL／fsyncを待たない。

通常READYには現在DBのschema／migration／integrity／FK／domain、Recovery解消、Store単独所有、
Character activation、新しいBindingと履歴読込、AppClose未開始等、従来の条件すべてを要する。
保管記録だけではREADYにならない。再開後の正規Turn追加／renameに、移行時DB全体digest一致を
恒久要求しない。保管物は移行前資料であり、最新Turnのbackupではない。

検知した保管障害はsession内でlatchし、新規send、create、rename、Settings、bindingの受付を閉じる。
既存selection／exact request／winnerは撤回せず、既受理Turnのterminal保存と許可済みretry、exact Stop、
Character切替、AppCloseの責任を継続する。確定COMMITを取消し、backupへ自動restoreする処理はない。
正規の証拠が復旧しても同sessionで自動解除しない。次回Startupは完全な再検証を必要とする。

外部の非協調PIDはmutexを無視できる。最後の検証直後から次の境界までの変更未検出は承認された
残余リスクであり、外部変更後のoperation受理ゼロは保証しない。検知後は新規admissionを閉じる。
同権限による証拠一式の整合した改ざん、特権操作、媒体故障、電源断後の完全保全は保証しない。
checksum chainは認証ではない。hardlink／reparse／読取不能／共有違反は正常扱いしない。

メニュー「移行前backupの保管状態」とstatus barは保管済み／検証障害を表示し、詳細に保存先と容量を
示す。「移行前backupを再確認」は既存file workerへ再走査を登録する。本文を保守表示・記録へ出さない。

### File-sessionと終了責任（F4）

各file commandの結果／例外をcanonical holderへ一度保持してから、Futureへ通知する。通知前失敗・
公開後return lossは結果を変更せず、公開済みFutureを二重完了させない。副作用を再実行しない。
sessionの受付・deque登録・終了を同じConditionで順序付け、終了確定後の投入とworker同期再入を拒否する。
受付済みpendingは通常終了まで処理し、異常帰還ではactive／pendingを確定例外で回収する。
outer jobのqueue登録return lossも同じjobの受理事実を照合し、再投入しない。

operation完了、reply通知、native Thread帰還、GUI通知責任は別事実である。既存EmergencyBackupの
native帰還観測はsessionへ直接引き渡し、completion通知喪失だけでStoreを自己待機させない。
元job／通知は既存AppClose barrierに残し、Store／Settings／file worker／executor／callbackの
物理責任が揃うまで終了しない。未完phaseの延期終了は通常READYと区別する。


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
