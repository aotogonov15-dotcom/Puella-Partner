# 永続起動・メインチャット・起動先設定

現行の[タイトル画面とアプリ共通設定](startup-destination-title.md)は既定ONの明示的な表紙を追加する。
ホームの「アプリ設定」からタイトルON/OFFと4起動先を保存し、次回起動から反映する。
タイトル通過に加え、既存READY・履歴表示・設定確認が揃うまで送信を閉じる。
前回参照の記録はchat表示の同期callbackが正常に戻った後に行い、取消された表示を記録しない。
以下の歴史的棚卸しと既存保存・復旧・終了の所有権契約は維持する。

[自動退避・復旧確認](emergency-recovery.md)を追加した。scanはDB/Settings非READYでも動作し、
未復旧copyがあれば保存付き送信を開かない。Startupは従来のStorage/Settings/Navigation契約を維持する。
後続の[Recovery Completion](recovery-completion.md)はADR-0007のRECOVERY sessionとtyped C1AXを追加する。
通常`ConversationStore.start()`は残存PENDINGを閉じる。製品opt-inだけが`start(recovery=True)`を利用し、
通常write/Settings/providerを閉じたまま検証する。復旧後の再開は新しいNavigation/Binding/historyを要する。

後続のB1/R3 [未保存本文保護](unsaved-data-protection.md)で、製品navigationとuser closeの
preflight、本文確認・コピーを追加した。起動設定、create/readの責任と物理終了契約は維持する。

## 現行mainの棚卸し

基点は `2010e4007d18e1ecdabbcd5dce1ec3fde3d6b4db`。ADR-0001〜0006とarchitectureを維持する。

- `main.py` / `MainWindow`はUNBOUND起動と明示Character選択、`ChatPanel`は履歴・editorを既に提供していた。home/selection画面、製品のStorage start、main作成/reopen、前回履歴表示は未接続だった。
- `ConversationStore`はOS提供のWindows user Local data rootから固定application `PuellaPartner`を解決する。専用QThread、exclusive owner、bootstrap intent、read-only検証→作成禁止の既存DB reopen、v1 schema/domain/migration checksum、READY gate、C1B create、metadata open、最近12成功pairのcontext read、物理closeは実装済みだった。
- CharacterIdは`config/characters/*.json`の`character_id`、会話ownerはDBの`character_id`。表示名/ファイル名やActivationIdを保存namespaceへ代用しない。
- app全体のUserSettings保存実装は無かった。既存JSONはCharacter/Voice設定であり、今回の個人用起動設定と重複しない。
- `compose_application(..., persistence_store=store)`はcaller-started専用storeのclose責任を引き取る明示opt-in。Binding/Input/immutable snapshot/Execution/Bridge/Speech/AppClose/Qt物理回収を既に接続していた。
- schema/migration/recoveryの新規policyは不要。残存PENDING、不明schema、欠落primary、ownership/intent不一致等は既存契約どおり非READYとなる。C1AXの詳細分類は未実装で、`StartResult.detail`を解析してauthorityに使わない。

## 起動と所有権

通常の `python -m app.main` はlegacy送信を維持する。新製品経路は明示的に起動する。

```powershell
.\.venv\Scripts\python.exe -m app.main --persistent
```

`compose_persistent_application(app, profile, ...)` はGUI threadで専用の未start storeを用意し、
`prepare_qt_resources()`でnative wrapperだけを確保し、既存composition/Startup/close guardを
完成させてからnonblocking `start()`でStorageを開始する。構築中のcustodyと失敗時の
rollbackは既存ProductCompositionが保持する。[Startup custody](startup-custody.md)を参照する。
Storageのfilesystem/SQLite workとSettings読込は別threadで進む。GUIは短いprogress観測だけを行う。
`PersistentStartup`はwindowのQObject childで、exact navigation、create command/receipt、
設定job、履歴read/表示を所有する。入力・Turn・provider・音声のauthorityは従来ownerに残る。

Settingsのexact workerとStorage close guardを保持してから、完成したGUI graphの`start()`で
threadを一度だけ開始する。開始失敗は送信不可のエラー画面へ進み、開始後のreturn lossでも
同じworkerの物理帰還を既存AppCloseが待つ。Storage native startの実行後例外も、正のQt
lifecycle evidenceがある場合は元owner/Futureを維持し、例外をphysical closeに変換しない。
再現・製品E2E・default切替の残条件は[製品準備状況](product-readiness.md)を参照する。

保存先は既存Qt OS rootの`PuellaPartner/conversations/conversations.sqlite3`。
user名・drive・checkoutへのfallbackは無い。解決されたpathは読取専用`storage_location`としてUIに表示する。
不明/非READYなら送信・create・openは閉じ、分類と安全な終了/再起動による再試行を案内する。
one-shot storeのin-process再start、repair、DB再生成、migrationは追加しない。

Settingsは`SettingsWorker`の専用Python thread内で構築/利用/破棄するQSettingsを唯一の保存方式とする。
Windows productionは固定`PuellaPartner/PuellaPartner`のNativeFormat/UserScope（HKCU）。
fallbackは無効。テストだけ明示INI pathを注入する。単一`product/settings-v1`レコードをstrict JSONで保存し、
format/version/重複key/identity/QSettings statusを検証する。本文、persona、credential、runtime token、
createの再送payloadを保存しない。不正設定をdefaultで上書きせず、設定write確認前にcreateしない。

単一レコードのread–modify–writeは`QLockFile`のプロセス間排他内で行う。取得後に新しい
QSettings instanceで`sync()`/strict decodeし、目的のfieldだけを更新し、保存後に別instanceで
`sync()`/完全一致確認する。取得前のsnapshotでmain対応表を置換しない。productionのlockは
OS提供user data root直下の固定settings用file、テストINIはcanonical pathのsidecarを使う。
生存processのlockを経過時間で失効させない。lock自体の死んだowner判定はQLockFileに任せ、
DB、設定レコード、main予約のrepair/recoveryは行わない。

設定writeには専用Storeのexact `(store_id, owner_session_id)`を受理時に捕捉する。
READYとownerを受理時、lock待機中、取得後、publication直前に既存Binding guardで検証する。
Storage起動失敗/inspection/非READYのinstanceはloadだけが可能で、起動先menuとworker双方が
writeを拒否する。reserve/rememberの参照も同じStoreへ限定する。異なる専用Storeを持つ
process同士でapp設定を共有しても、他Storeのmain対応を保持する。

shutdown admission closerは設定受付も閉じる。lock待機はworkerのEventで中断可能で、GUIを
停止しない。lock取得後の更新entryとcloseを同じ受付lockで順序付ける。entry前に停止したjobは
未成功のFutureとして回収し、createを開始しない。
開始済み設定処理の結果とthread実帰還、create receiptは回収を続ける。
`chat_quiescent`はStartupのcallback frame、未回収job、Settings threadの実帰還を含む。
既存PersistenceShutdownParticipantのoptional storage close guardにworker実帰還を登録し、
通常/mandatory closeの双方で設定workerが帰還するまでStore所有権の物理解放を開始しない。
さらに、最初の設定writeをqueueへ公開する前に、exact Settings `Thread`とthread-safeな受付closerを
`ConversationStore.register_owner_release_worker`へ登録する。登録とStorage障害/closeはStore lockで
順序付ける。登録済みworkerはStoreが強参照で保持し、受付登録やqueue publicationのreturn lossでも
GUI側のjob/Futureから独立して責任を保持する。初期loadだけのworkerはStoreのwrite責任に属さず、
Storage起動失敗instanceでも設定の読込を続けられる。登録はwrite authorityを与えない。

実読取障害などでStorage QThreadが自律終了する経路も、登録をsealし、必須SQLite rollback/closeを
先に実行する。その後、Store lock外で登録workerの受付を閉じ、同じQThreadが`Thread.is_alive()`で
run frame外から実帰還を観測する。未帰還中はnative排他ownerを保持し、競合StoreはREADYにならない。
50msのEvent待機はStorage QThreadだけに置き、GUIやSQLite transactionを待機に使わない。
worker停止は受付latch/Eventとqueueの期限付き待機で進み、停止sentinelのpublication成功に依存しない。
Future完了、publication、callback開始は帰還証拠にしない。登録済みworker自身からの同期Store closeは
自己帰還待ちになるため、admissionを変える前に拒否する。通常のAppCloseは従来の非GUI close jobで進む。
排他ownerの解放はSQLiteを回収した元のStorage QThread、native QThreadの破棄はGUI owner threadで行う。
専用Storeのclose責任はcompositionへ移譲され、外部callerが並行して直接closeする経路は提供しない。
Storageのphysical closeは既存participant、全native ownerのGUI thread破棄は既存ProductCompositionに任せる。
最終barrierの後にstartup timerをdetachする。late callbackは新規選択・create・送信を再開しない。

## メイン作成と再開

UserSettingsの`mains`はexact `(store_id, CharacterId) → ConversationId`対応表。
会話schemaへroleを追加せず、同じCharacterに別Conversationを持てる構造を維持する。
通常Character選択はこのメインだけをopenする。対応情報が無くDBにもそのCharacterの会話が無ければ、
「メインチャット未作成」と明示作成buttonを表示する。初回Storage bootstrapは会話を作成しない。

create操作は一度だけuuid4 ID/時刻を捕捉し、ID対応をSettingsへ予約・確認してからC1Bへ送る。
二重clickは同じ操作へ合流する。navigationが変わっても受けた明示createのcommand/receiptを保持し、
historical completionは回収する。現在の表示はexact navigationだけに反映する。
確認済みCOMMIT/LIVE receiptの後も、既存Bindingの**別open**を行い、store/session/Character/LIVEを検証する。
create receiptからruntime authorityやselectionを作らない。return lossは保持receiptを回収し再submitしない。

予約後の失敗/途中終了で対応先が不存在の場合は、そのIDを保持したエラーになる。
UNKNOWNを自動write retryしない。次回の独立した検証で既存LIVEを確認できればreopenできる。
main対応情報を失い既存会話だけが残った場合も、任意の会話のmain昇格や追加main作成をしない。
予約解除・main付替え・未確定createの解消は将来の明示policyが必要で、今回の再試行はread/reopenに限る。

「別のConversationを開く…」は明示IDによる別経路で、main対応表を書き換えない。
同一Characterの有効なcurrent Activationへ別Conversationをopenする場合、exact Activation、
Session、Runtime、LoRA、音声設定を再利用する。既存Binding clear/openで旧Chat/Speechの
selection authorityだけを失効させ、cleanup callback後にもcurrent navigation/Activationを
再確認する。読込の明示retryも同じ条件なら再利用する。Characterが違う、またはActivationが
無効なら既存resolve/reactivate契約で準備する。音声/テキストの明示Character選択は従来どおり
そのmodeを準備し、Conversation切替を音声mode変更の代用にしない。
window title/statusでmain/subとexact IDを区別する。履歴はStorage上の検証済み100 Turnページを表示し、
「以前の履歴を読み込む」で以前のページを読める。成功以外の保存済みTurnは状態も表示する。
表示historyはprovider snapshotとは別で、再開後の新規送信も従来のoriginal initial transactionとrecent-pairs-v1を使う。
履歴表示からLLM/Speech/TTSを始めない。

## 起動先とloading

| app全体の設定 | 動作 |
|---|---|
| ホーム画面 | default。Character未選択でホームを表示 |
| 前回キャラクターのメインチャット | 有効な前回Characterの対応mainだけを再開 |
| 前回開いたConversation | 保存したexact store/Character/Conversationを再開。subも対象 |
| キャラクター選択画面 | 未選択で選択画面を表示 |

「画面→起動先」から保存する。成功したopenでlast Character/Conversationを記録する。
前回情報が無ければ選択画面、有効Characterにmain未作成なら明示作成案内へ進む。
不明Character、wrong store/owner、ABSENT/DELETED/stale/failureは送信不可のエラー/選択へ戻す。
別Conversationへfallbackしない。startupの自動Character準備はテキストのみとし、音声は明示選択で準備する。

「起動準備中」「キャラクター準備中」「Conversation読込中」「メインチャット作成中」は
実際のFuture/activation/load/render/settings進捗を表す。時間待ちやsplash演出は無い。
READY、正しいactivation/binding、履歴表示とSettings確認の成立前は実editor送信も不可。
Navigation操作は最終同期notificationの帰還までを含み、modal cancel/失効後も
共通のpresentation復旧で最新BindingとStartup/viewを揃える。clear済みselectionは復活させず、
同じtargetの新規metadata readか、callbackが設置した最新readを用いる。
authority失効時の明示復帰は「画面 → 保持した入力の会話を開き直す」から行う。
有効な同一CharacterのActivation/Sessionは再利用し、失効時だけ既存Orchestratorで準備する。
未保存editorを表示中のmain未作成状態では、「画面 → メインチャットを作成」も同じ明示
create操作に合流する。本文の自動送信、accepted保存先変更、UNKNOWN write retryは行わない。
詳細は[未保存本文保護の状態遷移](unsaved-data-protection.md#終了切替再入)を参照する。
履歴render失敗は同じselection/pageを保持して明示再試行できる。
未保存editorのraw本文/revision、draft/held、accepted保存先、旧Speech/Playback cleanupは既存契約を維持する。

### Navigationのcommit・副作用・表示確認

Navigation intentは世代付きで公開し、段階（Character準備、metadata open、history、render、
Settings確認、ready、read失敗、明示復帰）と実際のjobを別に保持する。最後の確認済み復帰先は
不活性なstore/Character/Conversation参照であり、selectionや実行authorityではない。
共通の復旧はOwnerの最新状態から`_NavigationPlan`を決定し、その観測が有効な場合だけ副作用を実行する。
表示・read開始から戻ったらNavigation世代と実Bindingを再観測する。同期callbackが変更した
最新Bindingや後続intentを古い処理で上書きしない。1 frameの復旧は最大4 stepとし、継続的に
状態を変更するcallbackでも再帰loopを作らず、既存progress timerで次の観測を行う。

Bindingの`open/clear(expected=...)`はOwner lock内で期待状態を照合する。MainWindowは
Input/Speech cleanupが返したclear identityを次のopenに渡す。cleanup中に設置された新しい
Bindingがあれば旧openは拒否し、その最新loadをStartupが採用する。selectionを二重clearしない。
accepted InputやTurnの保存先・停止・回収責任は既存Ownerに残る。
新規Navigationの本文preflightと、受付済みCharacter/createの継続は分ける。Characterの引継ぎが
成立した段階では実Bindingが空の場合だけ、準備処理自身の失効後の状態を次のopenの前提として捕捉する。

`_ViewConfirmation`はNavigation世代、exact Binding/selection/Activation/history、表示revisionを
結び付ける。履歴modelの受理とnative render、Settings確認、chat画面が揃って初めて送信可能になる。
副作用実行中、stackの表示変更中、Bindingと表示確認の不一致時はbuttonとeditor送信入口を閉じる。
editorはcaptureの前後で同じ表示確認を検証する。単なる本文保持やchat画面の可視性はREADY証拠ではない。

表示用readは呼出し前に`ProductReadSubmission`（store/session/read ID、対象、Future）を確保し、
Startup jobに保持する。queue appendが受付境界で、`accepted`を公開してからreturnする。
受付後のreturn lossでは同じFutureを回収し、再submitしない。queue publicationのreturn lossも
同じ受付済みjobをwakeする。受付前の確定失敗は待機を終え、Storage READYなら明示復帰から
新しいsubmissionでretryできる。受付済みの同一submissionの再呼出しはそのFutureへ合流する。
stale結果も回収するが、最新履歴・表示確認・送信許可・Settings記録には反映しない。
Future完了はstorageの物理帰還を証明せず、既存AppClose barrierが実job・Settings帰還・native cleanupを待つ。
shutdown後は新規Navigation/read/reactivationを許可せず、受付済みreadの回収だけを継続する。

### WAIT・FAILED・明示復帰

submission、Future結果、結果identity検証、native renderの失敗は共通のNavigation失敗出口へ集約する。
失敗時は送信許可と表示確認を閉じ、失敗した継続処理（history、render、Settings remember等）と
不活性なexact復帰先を保持する。jobを回収・削除したあと、`history`や`remembering`を待機状態として残さない。
progress境界でもjob待ち段階と登録済みjobを照合し、追跡のない待機を明示FAILEDへ移す。
Character/metadata準備は既存Ownerのcanonical attempt/load、renderは保持した検証済みpageとnative
projection責任を追跡する。呼出し中の副作用は既存callback frameで所有する。C1Bのreturn loss/UNKNOWNは
既存のexact command/result回収責任を保持し、job除去やwrite再試行で解消しない。

本文保持中のFAILEDはeditorを隠さず、「画面 → 保持した入力の会話を開き直す」を可視・有効にする。
本文がない通常エラーではpanelのretryも維持する。初期Settings読込の一時失敗では本文を保持した
read-only設定retryを提供する。Storage READYでない場合やshutdown後は新規復帰を許可しない。
不可逆discardや本文の自動送信は行わない。

明示復帰は通常navigationの本文preflightを繰り返す操作ではなく、同じintentの失敗した処理を継続する。
最新Profile/Store/Conversation/Binding/Activationを確認してから予約を公開し、menu通知より先に
二重retryを閉じる。history実行失敗は新しいread、render失敗は同じpageの冪等projection、remember
失敗は確認済み履歴とexact selectionの再確認後に同じrefのSettings確認を再実行する。
history identity不一致ではページを採用せず、明示操作で現在のmetadata selectionを再検証して新しいreadを行う。
現在のBindingが有効なら同じselectionを維持し、draft/accepted保存先を不要な失効で変更しない。
Bindingやauthorityが変わっていれば、最新Ownerの状態を採用するか、既存の明示metadata/Activation準備へ進む。
stale結果は回収だけを行い、最新画面の失敗・retry・送信許可を変更しない。
失敗後のshutdownは`closing`として表し、受付済みjobの回収と既存physical barrierを継続する。

## 検証・未実装範囲

`test_navigation_state_consistency.py`の隔離実MainWindow/Qt event loop回帰は、最終signal、modal
accept/cancel、cleanup、復旧表示のBinding差替え、A→B→A、history受付前失敗・受付後return loss・
queue return loss、結果到着前後の失効、明示retry中の再入、未完readとのAppClose競合を検証する。
継続可能なケースはfake provider呼出し回数、exact ConversationへのSUCCEEDED保存件数、Settingsの
最新参照まで確認する。保持本文のあるcloseケースの強制teardownはテスト隔離専用で、安全終了保証ではない。

`test_navigation_failure_recovery.py`は隔離実MainWindow/Qt event loop/一時SQLiteで、実
`QSettings.AccessError`、Settings受付失敗・publication後return loss、history identity/type/revision拒否、
read準備失敗、jobのないWAIT、retry再入/Binding差替え/authority失効/close、stale失敗を検証する。
本文/revisionと可視復帰操作を確認し、明示復帰後のprovider増分1・正しいConversationへのSUCCEEDED
1件まで確認する。watchdogは隔離用で、WAIT/job不整合は時間待ちではなく直接検出する。

`test_persistent_startup.py`は実Qt MainWindow、fake provider、temporary SQLite/INIで
4起動先、main/sub、二重create、stale navigation、callback再入、初回保存待ち/draft、
corrupt/unknown-schema/missing-primary証拠保持、設定不正、main対応欠損、create非commit/UNKNOWN/return loss、
履歴render再試行、105 Turn表示と12 pair context、AppClose/GUI owner-thread destructionを検証する。
`test_persistent_startup_exec.py`は隔離した実`app.exec()`の別processで作成・送信・終了・再起動・
同じmainの履歴再開・contextを使った続きの送信、startup中のcloseとlate actionを検証する。
probe watchdogはテスト隔離だけに使い、製品にtimeout終了/discard policyを導入しない。

Astra P1/P2回帰は別processの設定snapshot読取を同期gateで保持し、別Store所有processが
lock待機すること、両mainの対応表・再起動・履歴/context再開を検証する。Storage起動失敗側の
write拒否、受理後のowner失効、別instanceでの保存確認失敗、lock待機中GUI/AppClose、設定
publication後のworker実帰還待ちも検証する。音声probeは隔離processの実Session/TtsServiceと
fake JSONL workerでLoRAを準備し、TTS受理callback内のmain→sub切替、旧Speech callback、
subの音声送信、同じActivationのmain再開、全native ownerのGUI thread回収を検証する。

`test_storage_settings_lifetime.py`と隔離`storage_settings_lifetime_probe.py`は、実SQLite connectionの
読取transaction内で不存在tableへのSELECTを実行し、実`OperationalError`からの自律終了を検証する。
phaseをfakeで変更しない。publication前、publication後、Future callback未帰還、callbackの同期close再入、
受付close/queue publicationのreturn lossで、SQLite回収済み・Settings未帰還の間の別process Store拒否、
GUI/AppClose進行、元QThreadのmutex解放、GUI threadでのnative破棄を確認する。帰還後の別processは
READYとなり、さらに製品を再起動して同じmainの履歴/contextを再開する。登録return lossとworker start
return lossも検証する。既存の待機不安定testのassertionや固定sleepは変更しない。

default保存付き送信、長期記憶、記憶昇格、サバイバル/クリエイティブ、過去からのbranch、
subの新規作成/一覧UI、main付替え、R2/R3/B1/R5、実API/GPU/TTS評価は今回の範囲外。
元native abortの根因は未確定のまま。今回の正常終了・隔離回帰の通過は、その根因確定を意味しない。
