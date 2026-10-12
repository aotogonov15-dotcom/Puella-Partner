# B1/R3 未保存本文保護と安全な終了UX

後続の[自動退避・復旧確認](emergency-recovery.md)でprivate永続checkpoint、元DB照合、
再起動後の原文書出し・復旧gateを追加した。以下は導入時の契約を記録する。
現在もB1 abandonment marker、R3不可逆discard、UNKNOWN write recovery、bounded exitは未実装である。

明示 `--persistent` と caller-started opt-in composition に適用する。default の
legacy 送信、schema、migration、ADR-0001〜0006、Storage/AppClose authority は変更しない。
本sliceは既存ownerの表示・操作を追加する。B1の永続recovery markerとR3の不可逆discardは導入しない。

## 実装前の棚卸しと追加範囲

| 既存機構 | 実装前の保証・不足 | 今回の追加 |
|---|---|---|
| Input / Editor | canonical receipt/revision、最大一件held、最新draft、停止済み未保存inputを保持。shutdown後の入力も保持するが確認操作がない | 元のownerから未受理draft、受理済み保存前input、停止済みhandoff、閉鎖後の編集本文を読み取り、確認・コピーする |
| Binding | accepted requestはexact Character/Conversationへ固定。切替は旧requestをfence | 製品のCharacter/Conversation/ホーム切替前に警告し、未保存内容が残る間は切替を止める |
| TurnPersistenceOwner | initial COMMIT、frozen terminal、typed retry、UNKNOWN、private payloadの責任を持つ | 未解決本文のread-only projectionを追加。terminal COMMITと表示ackを混同しない |
| Bridge / ChatPanel | canonical final表示・ack、暫定streamとfinalの区別、final-only Speech | assistant表示済み・保存未完了でもcanonical finalをCoreから確認・コピーできる |
| AppClose / Qt | logical/physical/handoff/generation、Settings/Storage/executor/runtime/Qt nativeの最終barrier。未保存責任が残ればBLOCKED | user closeの開始前に非同期確認。開始後は再開不能と終了待ちを明示し、確認・コピーを継続する |
| Persistent Startup | main作成/再開、4起動先、設定・履歴・エラー画面 | startupエラー画面からも確認・コピーを利用でき、終了ボタンをuser close preflightへ接続する |

## 所有権と状態表示

`UnsavedDataUX` はQt GUI threadの表示ownerである。書込みcommand、保存ticket、discard authorityを
持たない。100msのread-only表示更新とユーザー操作を既存compositionへ接続する。
表示状態が変わらないpollでは保存ownerへのprogress通知を出さず、idle BLOCKEDのbackoffを維持する。

`InputAdmissionOwner.protected_inputs()` はexact intentを読み取り、held/停止済みhandoff/recipientを
同一intentで重複排除する。ticket取得済みrequestはCoreから表示し、prepared受理と未受理draftを
区別する。`PersistenceEditor.retained_values()` は実editor、shutdown開始時、閉鎖後のrevisionを返す。
`TurnPersistenceOwner.retained_bodies()` はcanonical initial user本文とfrozen terminal assistant本文を
返す。`NOT_MATERIALIZED`の移管先も投影する。本文はrepr/ログへ載せない。

| 状態 | 表示と操作 |
|---|---|
| 未送信/held/draft/initial・terminal待ち | 「まだ保存されていない内容があります」。確認・コピー、終了前の会話継続。draftを自動送信しない |
| typed BUSY/LOCKEDで既存retry予約あり | 安全な保存再試行待ち。「保存の再試行を続ける」で唯一のBridge/Core progressを駆動。既存100ms/500ms、追加2回まで、exact command、全attempt物理帰還と非commit証拠を維持する |
| FAILED/上限到達/非retryable | 保存未完了と本文保持を表示。操作できない保存retryボタンは隠す。別requestによる再送や新Turn作成で修復しない |
| UNKNOWN/観測不能 | 保存結果を確認できないことを明示。確認・コピーを利用可能にし、write retryを提供しない。観測不能を「未保存なし」に正規化しない |
| terminal COMMIT確認済み | 本文の表示ackやmemory retentionの物理回収待ちと区別し、未保存警告を解除できる。実終了は引き続き全ownerのbarrierを待つ |

確認画面は本文を個別に選ぶ。説明・元の会話は本文の外に表示し、コピーはOwnerから取得した
`BodySnapshot(identity, label, text)` の `text` 全体だけを使う。QTextEditから逆取得せず、NBSP、
CRLF、Unicode段落/行区切り、連続改行、タブ、Unicode文字をアプリ側で正規化しない。
表示更新はcanonical snapshotを比較し、本文不変時はsetPlainTextを呼ばない。identity/revisionだけが
変わった場合も表示snapshotを更新して選択範囲を維持する。描画中のcopy再入は拒否し、clipboard
callback中の編集・再copyは最初に選んだexact snapshotを置換しない。

clipboardには通常のtextと `application/x-puella-body-utf8` を同時に渡す。原文UTF-8 MIMEは
Windows backendの実clipboardを別processから取得してbyte完全一致を確認した。標準text/Windows
`CF_UNICODETEXT`はQt/OSの改行変換が入り、CRLFや混在改行の完全一致を保証しない。コピー後の
画面にも貼り付け先による改行変換を明示する。原文一致が必要な受信側はUTF-8 MIMEを取得する。
この環境では、別processのQt textは原文のCRLF→LF、native textはLF→CRLFと一致し、他の文字は保持された。
貼り付け先アプリの正規化・外部のclipboard置換まで保証しない。
[QMimeDataの複数format/raw data契約](https://doc.qt.io/qt-6/qmimedata.html)に従う。

検証環境のPySide6/Qt 6.11.1ではPython-created QMimeDataのclipboard移管が終了時にnative crashを起こした。
製品は本文を一度も保持しない空のQt widgetからnative MIME containerだけを生成し、その空データを
除去してOwner snapshotを設定する。表示widgetやfactoryの本文をコピー元には使わない。全formatを
設定してから一度だけ公開し、Qt nativeの所有権に渡す。offscreen/Windowsの隔離process終了まで検証する。

別Character/Conversationの送信欄へ自動転用しない。表示中のinspection copyはcanonical ownerが
保存完了しても閲覧できるが、保存・破棄・安全終了の証拠にはならない。閉鎖後にreplace/clearされた
editor本文も既存ownerから確認できる。暫定streamはcanonical保存済み応答へ昇格しない。

## 終了・切替・再入

Window closeとstartupの「安全に終了」は `MainWindow.request_safe_close()` へ入る。
未保存内容がなければ既存AppCloseへ進む。未保存内容があれば同一のnonmodal dialogを表示し、
何も選択しなければshutdown latchを開始しない。「このまま会話を続ける」またはdialog closeは
入力・作業状態を保つ。Qt `exec()`、GUI threadでの待機やSQLite writeは使わない。

「保存・終了処理を進める」はAppCloseを開始する明示操作である。開始前に、再開不能であり
未保存問題が解消するまで終了できないことを表示する。これはdiscard同意ではない。開始後は
入力admissionを不可逆に閉じ、既存の停止・保存・必須物理回収を継続する。「確認を閉じる」は
shutdownの取消やadmission再開を行わない。二重close/操作は既存AppCloseへ合流する。

READY利用後、未保存本文を抱えたStoreがFAILED/INSPECTIONへ進んだ場合は、ユーザーの選択待ちで
必須settlementを止めずAppCloseへ接続する。起動失敗や本文を持たないcreate UNKNOWNの既存
startupエラー・再起動方針は維持する。Settings worker未帰還時の排他保持も既存契約に従う。

製品の画面切替は未保存内容が残る間は保留せず拒否し、警告する。保存完了後にユーザーが再び
目的の画面を選ぶ。遅延した選択callbackを自動実行しない。下位の `open_conversation()` / Binding
primitiveによる明示切替は従来どおり旧requestをfenceし、旧保存先と未保存本文のcustodyを維持する。
自動startupの既に受理されたcreate/open完了は新たなuser navigationとは区別する。

製品navigationはread-only checkpointを作り、許可判定の同期signal帰還後とmodal帰還後に
editor revision、exact Activation/Conversation selection、Binding/Input/Core observation、Storage phase、
current navigationを再検証する。Bindingのread-only load/selection generationも読み、自分のclear
以外の切替を検出する。Binding clearはcallback前のimmutable `BindingNavigationState` を返し、
Input/Bridge/MainWindowがその値をそのまま伝える。二段fenceの更新回数を推測せず、このOwner値と
最新状態を比較する。`NavigationCheckpoint` はGUI切替の失効判定だけに使い、保存・実行・終了の
authorityにはならない。編集後clearしたABA revisionも古い許可を失効させる。
reentrant navigationは外側のintentを失効させ、再帰notificationや遅延navigationを作らない。
HOME、Character選択、Conversation選択、caller-started opt-inメニューに共通適用する。

`PersistentStartup` は許可判定だけでなく、操作開始、proposed destination、実Binding変更、
UI表示、最後の同期notificationとその帰還を一つのpresentation処理として扱う。
callback frameは最後のnotification/復旧の帰還まで保持し、AppCloseのChat barrierへ含める。
modal Conversation選択のaccept/cancel/失効もProductCompositionのframe内で同じ復旧へ合流する。
async read/history/settingsの進捗は既存Startup driveで収束させる。

共通の `reconcile_navigation()` が最新Owner状態を投影する。失効した外側のdestinationを
再実行せず、最新Binding/readとStartup/viewを揃える。取消処理は自分のproposed navigationが
まだcurrentの場合だけsourceを採用し、後続の正当なnavigationを古いsourceで上書きしない。
復旧自体から最終notificationを再発行せず、再入guardと同一read dutyの照合で重複復旧を防ぐ。

| 最新状態 | 継続状態 |
|---|---|
| 同じexact load/selectionと確認済みhistory/settings | 同じ会話を継続。本文があればeditorを表示する |
| callbackが別load/selectionを設置 | そのOwnerのreadを採用し、履歴表示・Settings確認後に送信を開く |
| clearされ、元のtargetと有効なActivationがある | 元のtargetを独立したmetadata readで開き直す。古いselectionは復活させない |
| runtime authority失効、read失敗/無効 | 本文を表示して送信を閉じる。「画面 → 保持した入力の会話を開き直す」でexact targetへ明示復帰する |
| 受理済みCharacter/createの途中 | その既存操作の完了を待つ。editorを表示し、必要な明示main作成は同じOwnerへのmenu操作でも利用可能にする |
| shutdown開始済み | 本文へのアクセスを保つ。再開/再activation/readは開始しない |

`_ResumeTarget` はprofile/mode/exact ConversationRefだけの不活性なpresentation参照であり、
本文や保存責任、revoked selection、runtime authorityを所有しない。無効なreadを自動retryしない。
直前の確認済みtargetへ明示復帰する場合も、新しいmetadata検証を通す。同一Characterの有効な
Activation/Sessionは再利用する。authorityが失効した場合だけユーザーの明示復帰から既存
Orchestratorで新しいActivationを準備する。復帰中の入力変更はその同じtargetに保持し、
二重復帰を合流させる。新しいBindingやnavigationが入れば最新状態を尊重する。
accepted requestやdraftの保存先を再設定せず、保持editorを自動送信しない。
既存の復帰先はOwnerの検証済みselectionから更新し、clear中に公開された未成立の
proposed destinationで上書きしない。候補の準備中に後続HOME/Character選択が成立した場合も、
最終通知で追加された入力は直前の成立済みConversationから継続する。
通常のmissing-main/inspection/error契約、create UNKNOWNの追加作成禁止も維持する。
shutdown後の再開は行わない。

UX操作frameもwindowのChat終了barrierへ含める。AppCloseの保存/物理帰還predicateやgenerationを
UXで置き換えない。全責任解消後、既存finalizerがGUI threadでUX/dialog/timerをwindowの子として
回収する。native破棄callbackによるlate本文も従来のeditor retentionとbarrierで保持する。

## 未実装の境界と検証

不可逆discard、永久障害時のbounded exit、B1 durable marker/abandonment、process death後の本文復旧、
initial inspection-only/PENDINGのrecovery mutation、UNKNOWNの製品向け照合UIは未実装。
Coreの既存非変更reconciliation APIは維持するが、UXから新しいStore ownerを作る操作は提供しない。
retry不能な本文は確認・コピーできる状態でBLOCKEDを維持する。コピーだけでは終了責任を解消しない。
shutdown開始後の会話再開も提供しない。したがってSafe close UXの達成範囲はPARTIALである。

`tests/test_unsaved_data_ux.py` / `unsaved_data_ux_probe.py` は全製品操作を隔離subprocessの実
`app.exec()`、MainWindow、temporary SQLite、fake providerで検証する。未送信close/継続・copy、
正常終了、assistant表示済みterminal待ち/FAILED/UNKNOWN、initial UNKNOWN、typed retry/上限、
二重close、閉鎖後のlate入力/clear、held/draft/handoff、画面切替、観測喪失、idle BLOCKEDを含む。
`test_navigation_copy_review.py` / `navigation_copy_review_probe.py` は同期signal、実modal loop、
revision ABA、Binding identity変更、callback中のaccepted inputと元保存先、clear/描画後の取消、
再帰navigation、close競合、canonical draft/FAILED assistant、選択範囲、描画/clipboard再入を検証する。
`clipboard_read_probe.py` は別processのWindows clipboardのUTF-8/標準text/native textの一致範囲を検証する。
`test_navigation_state_consistency.py` / `navigation_state_consistency_probe.py` は最終通知、
modalのclear/rebind/cancel、後続navigation、復旧中のBinding変更、authority失効、無効readからの
明示復帰、受理済み保存先、close再入を検証する。本文保持/可視性だけで成功にせず、
実MainWindow/Qt event loopの明示sendから正しいConversationへのSUCCEEDED保存まで確認する。
既存product/startup/storage-settings/executor/Bridge/Input/AppClose/legacy回帰と最終exact HEAD
全件pytestも実施する。実OpenAI API/GPU/TTS/upstream writeは行わない。既知のWinError 5、
4件の待機不安定性、過去native abortの根因は別follow-upであり、本sliceで解消したとは主張しない。
