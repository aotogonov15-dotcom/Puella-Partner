# 自動退避・再起動後の復旧確認・安全終了

明示 `--persistent` と caller-started opt-in composition の追加保護である。
通常起動のlegacy送信、DB schema/migration、ADR-0001〜0006、B1/R3の保存責任・
mandatory settlement・UNKNOWN write禁止・Navigation authorityは維持する。
本実装はB1の `ABANDONED_TO_RECOVERY` markerではない。終了同意・退避・書出しを
live Ownerの責任解消へ変換しない。

## 責任とデータ

| Owner | 責任 |
|---|---|
| Editor / Input / TurnPersistenceOwner | 原文と正式受理、元Character/Conversationへの固定、first winner、initial/terminal保存、retry/UNKNOWN、未保存本文custody |
| EmergencyBackup | GUI上のread-only snapshot、不変file jobの直列実行、返却結果と実Python thread帰還の観測、通知の再配送 |
| EmergencyFiles | private directory、世代・checksum検証、flush・exclusive publication・readback、起動scan、読み取り専用DB照合 |
| UnsavedDataUX | 通常保存・退避・書出しの区別、警告、原文確認・コピー・明示書出し、close前の会話継続 |
| AppClose / Storage / Settings / Qt | 従来の全logical/physical barrier、排他保持、mandatory cleanup、owner thread上のnative破棄・最終quit |

Editorはrevisionごとの元の検証済みtargetを不活性なIDとして捕捉する。入力が残る間の
下位Binding切替でそのtargetを付け替えない。Inputは元selectionとsubmission/revision、
受理済みならrequest IDと受理時刻を投影する。Turnはorchestration session/ticket/request ID、
store/Character/Conversation/Turn ID、canonical initial command、frozen terminal command、
原文user/assistantを一緒に投影する。persona本文・provider prompt・認証情報は複製しない。
未送信、受理済み準備待ち、SAVE_WAIT、RETRY_WAIT、FAILED、UNKNOWNを分ける。
terminal commandがない暫定streamをcanonical assistantへ昇格しない。

本文はrepr/ログへ載せない。JSONのescape表現は原文文字列を保ち、コピーのUTF-8 MIMEと
別ファイルのUTF-8 bytesはOwnerのsnapshotから取得する。表示widgetから本文を逆取得しない。
標準clipboard textの改行変換限界は[既存UX契約](unsaved-data-protection.md)と同じである。

## 配置・private権限・整合性

配置はWindows user Local data rootの `PuellaPartnerEmergency`。
SQLiteの `PuellaPartner/conversations` およびbootstrap control領域とは別の兄弟namespaceであり、
通常DBのwrite admissionや成功を退避の前提にしない。テスト/明示storeのapp rootからも同じ
兄弟関係で解決する。任意のJSONに書かれたpathをDB照合先として採用しない。

DirectoryはWin32 SECURITY_ATTRIBUTESにprotected DACLを設定して作成する。
current user SIDとSYSTEMだけに継承可能なfull accessを与え、本文を書く前にdirectory/fileの
DACL・reparse component・hardlinkを検証する。既存directoryが広いACL、junction/symlink、
不明な権限ならfail closedとし、そのACLを勝手に修復しない。既存DB/cacheのACLは変更しない。
退避は平文であり暗号化・別端末への同期・媒体安全消去は提供しない。同じOSユーザーや
SYSTEMによる内容変更、外部backup、媒体故障までは保護できない。

v1 checkpointはsession UUID、単調増加revision、entry集合を持つcanonical JSON。
ファイル名は `session.revision.sha256.json`。8 MiB/file、256 entries/checkpoint、
64 MiB/領域、2048 artifacts/scanを上限にする。上限・容量不足・権限不足では警告し、
scanは合計64 MiB/256 entries/5秒、照合batchは5秒の予算も持ち、超過は不完全/照合不可として保持する。
内部本文と既存記録を保持する。未承認の自動削除・retention cleanupは行わない。

private parentでexclusive `.partial` 作成 → 全bytes書込 → flush/fsync → 同じdirectory内に
exclusive MoveFileExW（WRITE_THROUGH）公開 → ACL・形式・checksum・原文readback検証を行う。
destination置換は使わず、異なるprocessは別sessionなので互いの記録を上書きしない。
direct Win32 APIにはextended-length path形式を渡し、長いuser/temp pathでも同じ検証を行う。
同じ論理snapshotは再公開せず、遅延した古いworker結果は新しいrevisionの成功を意味しない。
起動scanは各sessionの最新の完全・検証済みsnapshotを読む。不完全・破損・未知version等が
あれば記録を残して問題件数を表示し、送信を開かない。有効な旧revisionも確認できる。
SHA-256は整合性検査であり、悪意ある同じユーザーによる改変の認証ではない。

使用したWin32契約は[Creating a DACL](https://learn.microsoft.com/en-us/windows/win32/secbp/creating-a-dacl)、
[MoveFileExW](https://learn.microsoft.com/en-us/windows/win32/api/winbase/nf-winbase-movefileexw)。
flush/publication/readback済みのcheckpointを再起動後の検出対象とする。Windows APIの成功でも
停電・hardware cache・媒体破損・突然のprocess停止の100%復元は保証しない。

## タイミング・応答性・終了競合

Editorの変更通知と100msのOwner projectionでsnapshotを取得する。通常変更は350ms debounce、
本文が一度もない新規sessionは空checkpointを作らず、不要なfile待ちで通常終了を遅らせない。
本文が発生した後の空snapshotは、以前の退避が不要になった現在状態を記録するため公開する。
FAILED/UNKNOWNとuser closeは即時にfile jobを準備する。入力中に変更が続く間は最新値へ
coalesceするため、まだ公開・検証されていない編集の復元は保証しない。
保存失敗前の未送信draftも対象だが、正式受理・DB成功・送信の証拠にはしない。
Owner観測失敗で空のsnapshotを公開せず、以前の退避を保持して警告する。

filesystem・SQLite照合・書出しはGUI外の最大一つの非daemon Python threadで直列処理する。
latest pending snapshot一件と最大8件の操作queueを持ち、GUIでjoin・fsync・SQLite writeを行わない。
file jobの結果公開だけで終了させず、exact Threadの実帰還後に回収する。
Thread startの受理不明は同じthreadを保持してfail closed。completion callbackのreturn lossは
結果を保持して通知だけ再配送し、同じfile jobを再実行しない。
通知の正常帰還で既存AppCloseを起こし、Storage帰還後に残ったfile責任の解消も再観測する。
これらのpending job、callback frame、観測中frameをMainWindowの既存Chat barrierへ追加する。
worker未帰還・通知未完の間はQt ownerを破棄しない。永久filesystem待ちの強制終了は提供しない。
全件検証で露出したTTS終了再入について、public shutdown frameを既存lifecycle barrierに含め、
completion callback実行中のquiescent判定を閉じた。callback帰還を再通知し、元QProcessの早期破棄を防ぐ。

## 再起動のUXと復旧範囲

DB/startupのREADYやSettings成功に依存せず、バックグラウンドscanで前process/別processの
記録を検出してnonmodalな「退避データの復旧」を表示する。後で閉じてもstatus barから再確認できる。
元Character/Conversationと状態ごとに原文を確認・コピー・新規別ファイルへ書き出せる。
書出しはユーザーが選んだ明示pathにexclusive作成し、UTF-8原文のflush/readbackまで確認する。
既存fileを上書きせず、失敗時は別path/新規名を案内する。選択先のprivacy/外部削除は
退避領域の管理とは別であり、書出しが通常DBへの保存成功にならない。

「元のDBと照合する」は固定の元DBを `mode=ro` / query_onlyで開き、read transaction中に
既存v1 schema/domain/integrity/store IDを検証する。progress deadlineとbusy timeoutで
SQLiteの待機を制限し、threadの実帰還は別に待つ。hot journal等でread-onlyアクセスできなければ
UNAVAILABLEのまま保持し、repair/recovery writeを行わない。

| 照合結果 | 提供する操作・意味 |
|---|---|
| ALREADY_SAVED | 同じstore/Character/Conversation/Turn、initial本文・bytes・受理時刻・policy/persona、および退避に存在するterminalの全不変fieldが一致。再送不要。全entry一致時だけ復旧gateを開ける |
| DRAFT / UNTARGETED | Turn identityのない本文。同じtextの別Turnを保存済みと推定しない。原文の確認・書出し |
| ABSENT | 観測時点のTurn不在。UNKNOWN解消やwrite retry許可ではない。保持・書出し |
| PENDING | DB保存途中。inspection-onlyからterminalization/READYへ昇格しない。保持・書出し |
| CONFLICT / TARGET_MISMATCH | 元のidentity・payload・操作が不一致/不在。別Conversationへ転用せず保持・書出し |
| UNAVAILABLE | 非対応schema、権限、DB不在、lock、整合不良、deadline等。保持して再照合可能 |

未復旧の本文入りcopyがある間は保存付き送信を閉じ、既存Storage/Startupの非READYと併せて
fail closedにする。起動scan未完でも受理済みwriteを新たに作らない。UNBOUNDの正式拒否は従来通り。
通常DBへのreplay、UNKNOWNの無断retry、PENDING terminalization、別会話への自動転用はない。
照合・コピー・書出しだけではlive OwnerのUNKNOWN/保存責任を解消しない。
復旧完了の永続ack/disposition・管理copy削除・元editor/DBへの書戻しは未実装である。
DB一致を確認した記録も再起動時には再案内する。書出し済みでも未一致の記録は保護gateに残る。
この限界を隠して製品の完全復旧と主張しない。Startup recoveryはPARTIALである。

## 安全終了と標準有効化

user closeで退避を即時準備し、未保存本文があれば同じnonmodal dialogで継続・確認・copy・
別file書出し・安全な既存retry・退避retry・保存/終了処理開始を提供する。
退避済みと通常DB保存済みを区別し、退避不明/失敗にはデータ消失の可能性を明示する。
close開始前の取消は入力を保つ。開始後はadmissionを再開せず、二重closeは既存AppCloseへ合流する。
OS強制終了・停電では警告自体を表示できないことをUIにも明記する。

退避、書出し、終了同意でStorage/Settingsのmandatory settlement、排他保持、executor receipt、
Qt owner-thread cleanupを迂回しない。永久FAILED/UNKNOWN、draft custody、物理未帰還なら
BLOCKEDを維持し、確認・書出しを使える状態で待つ。不可逆discard、bounded exit、
ABANDONED_TO_RECOVERY、実行worker強制破棄、shutdown後の会話再開は未実装。Safe closeはPARTIAL。

通常起動のdefault persistence sendingはdisabledのまま。既存と追加の製品E2Eにより
正常保存/終了、障害時の退避・再起動確認、legacy不変性を検証する。標準切替にはAstra独立レビューに
加え、未一致データの復旧完了dispositionとretention管理、C1AXのtyped startup分類、
承認済みB1/R3の恒久障害終了policyの判断が残る。現状を標準有効化済み/準備完了とはしない。

## 検証・Astra Highへの引継ぎ

`test_emergency_recovery.py` / `emergency_recovery_probe.py` は実MainWindow、実 `app.exec()`、
temporary SQLite、fake providerを使う。FAILED/UNKNOWN→退避→process停止→別process起動→
nonmodal復旧・実UI照合・原文書出し、同一Characterの別Conversationへのidentity固定、
退避権限/容量障害相当、二重close、GUI tick、正常AppCloseのQt owner-thread cleanupを検証する。
停止注入processはfault simulationであり、安全終了成功には数えない。正常/再起動processのみ
既存全barrierを経たquitをassertする。別processのflush中/公開直後停止、2 processの独立session、
破損・旧形式・ACL、同じ本文の別Turn、initial/terminalのfield不一致、quota、原文exclusive export、
callback return loss、遅延worker/新revision、Owner観測喪失も検証する。

関連回帰は既存B1/R3、Navigation、Persistent Startup、Storage/Settings lifetime、Product composition、
Input/AppClose、Persistence shutdown、executor/Bridge/Core、legacy。最終報告にexact HEADの
全件pytest結果と残る不安定性を記載する。実API/GPU/TTS/upstream writeは実行しない。

Astraは実コードからprivate ACL/publication、snapshotの原文/identity固定、UNKNOWN非変更照合、
scan/recovery gate、callback/start return loss、late jobと最終quitの競合を独立probeで確認すること。
判定対象はこの安全な部分実装であり、標準有効化・不可逆disposition・write recoveryの承認ではない。
未解決事項は上記PARTIAL境界と実filesystem永久待ち/媒体故障/同じユーザー改変の保証外である。
