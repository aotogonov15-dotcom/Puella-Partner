# Conversationタイトルの手動変更

明示`--persistent`の「画面 → 保存済みConversation一覧…」で対象行を選び、
「タイトルを変更…」を押す。一覧内の入力欄を編集し、「タイトルを保存」またはEnterで確定する。
キャンセル・一覧を閉じる・別一覧を読むだけでは書き込まない。編集中に別行を選んでも、
保存先は編集開始時の行に固定する。main/subの両方、現在開いていない会話も変更できる。
現在会話のタイトルは履歴の上にも表示し、別processでの再開時は保存metadataから読む。

## 入力とmetadata

- 既存v1 schemaのUnicode空白集合で前後をtrimした1〜80 Unicode code points。
  Unicode正規化や大文字小文字変換はしない。日本語・絵文字を扱える。
  元入力中のC0/C1制御文字、NUL、U+2028/U+2029、UTF-8へ符号化できないsurrogateは拒否する。
  巨大入力の受付上限はtrim前4,096 code points。超過は切詰めて保存せず、エラーとして拒否する。
- 同名を許容する。完全なConversation IDで区別する。タイトルは長期記憶の正規識別子にも使わない。
- 一覧が読んだ`title_revision`をexpected値として固定する。transaction内でexact Character／Conversation、
  LIVE、expected revisionを検証し、競合は`CONFLICT`。再読み込み後にユーザーが再編集する。
- 更新はtitle、`title_revision + 1`、`revision + 1`、`last_rename_op_id`、
  `updated_at_us = max(previous, now_utc_us)`のみ。ID、Character、main/sub対応表、Turn、context、
  Settings、created時刻、next sequenceを変更しない。schemaや既存データのmigrationは不要。
- 同一operation ID／payloadの確定済み更新は変更せず`EXACT_PRIOR_COMMIT`。
  後続rename後の古いcommandは競合とし、新タイトルを上書きしない。
  同一session内では受理済みoperationとpayloadの対応をStorageに保持し、別target/payloadへの再利用を拒否する。

## 保存・非同期・終了

保存owner、thread、独立した終了barrierは増やさない。既存ConversationStoreの専用queue/QThreadで
metadata transactionを実行し、既存Startup `_jobs`が受付前からexact submissionを保持する。
Storageはqueue append時に受付を公開し、resultと処理帰還を保持する。受付済みのreturn lossは同じ結果を回収する。
Future cancellationやGUI通知の有無で受理済みwriteを消さない。

`collect_rename()`はexact submission／ownerのimmutable resultを非破壊で取得する。
Startupが`_Job.rename_result`へ保持した後、`acknowledge_rename()`が同一resultのobject identityを
照合してhandoffを終了する。取得のreturn lossは再取得し、ackのreturn lossは既に保持した結果と
canonical acknowledged bitから回収する。jobはUI適用前に一度だけ外すので二重表示・二重cleanupをしない。
取得とackはwrite再送ではなく、COMMITやUNKNOWNの解釈を変えない。
登録からsubmitまでのUI表示・現在性確認も例外境界に含め、queueのcanonical `accepted is False`で
未受付を証明できるjobだけを外す。受付が確認できない場合はexact jobと終了責任を保持する。

製品受付では既存UnsavedDataUXのnavigation checkpointとcallback後の再検証を通る。
未保存入力、Chat／初回・terminal保存待ち、FAILED／UNKNOWN等があれば本文を保持して拒否し、
後で自動renameしない。Binding/historyをclearせず、READY判定、Chat保存先固定、main自動選択を維持する。
編集tokenは表示世代・Navigation・Activationに固定し、別Characterや未掲載行からの変更を拒否する。
保存開始時には旧一覧の操作用snapshotを無効化する。全体で一件のrenameだけを受け付ける。

処理中の画面移動は既存navigation契約に従う。受理済みwriteは元targetだけへ完了し、
stale completionは結果を回収するだけで新しい会話や表示を変えない。同期UI再入もwrite直前と表示直後に再検証する。
renameは受付時の`view_revision`も保持する。成功・CONFLICT・FAILED・UNKNOWN・検証表示失敗の
各通知は同じNavigation世代、Binding、Activation、Character、一覧token、表示revisionを照合する。
現在画面のFAILED／UNKNOWN通知にはStore READYを要求しないが、read/write admissionは従来どおりREADY必須。
現在会話のタイトル表示もrevisionをUI refresh後に再確認し、同じ会話への画面往復で古い表示を適用しない。
StopはChatの既存停止先だけを扱い、metadata更新は取り消さない。

成功表示はexact resultの`COMMITTED / CONFIRMED`または非変更の`EXACT_PRIOR_COMMIT`確認後だけ。
その後、現在会話のタイトルと一覧を更新する。行の表示順は既存updated時刻順に従う。
非commit失敗は成功表示しない。Storage incident時は既存fail-closedと必須物理回収へ進む。
COMMIT呼出しの結果不明は`UNKNOWN`を維持し、原結果をStorageに残して再送しない。
正常終了後の新processで一覧を確認する案内を出す。旧操作の成功を推定して通知しない。

結果handoffとStorage QThread全体の物理終了は別の事実である。
UNKNOWN観測の受領は保存成功／元connectionの終了証明ではない。Storageの既存observationは
未回収result・queue/active work・physical closeを追跡し、AppCloseは既存Startup／Settings／
Store／Chat/Speech/Playbackの最終barrierを待つ。終了中のcallbackでREADYを復活させない。
通常の引数なし起動、persistence既定OFF、実API/GPU/TTSの許可境界は変更しない。

## 検証・独立レビュー

`tests/test_conversation_rename.py`は実Qt＋一時SQLite/INI、Fake providerでmain/sub、日本語、
入力domain、Character分離、expected revision競合、冪等性、古い再送、二重操作、return loss、
非commit/UNKNOWN/COMMIT後障害、選択・context復元、UI再入、切替、Stop、AppCloseを確認する。
`tests/test_conversation_rename_exec.py`と既存`sub_conversation_exec_probe.py`のrenameモードで、
実`app.exec()`による保存→正常AppClose→別PID再起動→main/subタイトル・履歴・context復元を確認する。
SDK/model importとnetworkは禁止し、実ユーザーDB/HKCUや実Playbackを使わない。

Astraにはexact owner/result、title revisionとoperation冪等性、旧一覧tokenの無効化、
metadata handoffと物理終了の分離、callback中のnavigation、既存READY/Stop/AppCloseの維持を重点に依頼する。
clipboard FAIL/UNKNOWN、Qt native abortの根因UNKNOWN、continuous full suite未確認は継続管理する。
個々の実行結果と失敗ログはTask記録に追記する。独立レビュー・main統合・pushはこの実装Taskで行わない。

## 2026-10-19 Task記録

Task: Conversation Rename — Implementation。推奨指定はGPT-6.1 Sol / High。
実行Model/Effortのexact設定metadataは取得できず未確認。重要なowner／安全契約の再設計は不要だった。
開始HEAD/main/origin/mainと実remote mainは`67fc11071faf02ede2e8bac139d4548fd3d8245f`。
開始helperはPASS、tracked差分なし、untrackedは保護manifestのみ。
専用branch `codex/conversation-rename`のlocal作成以外にbranch切替・統合・削除・pushを行わない。

検証は既存Windows VerificationHost、専用basetemp、既存`outputs/cl-temp`を使った。
全runの証拠はignored `outputs/stage-c-p2-correction/conversation-rename-<run>/`の
`pytest.log`、XML、test events、host/observer記録に保存する。run間でlogを上書き・削除していない。
集計とlog SHA-256は`outputs/conversation-rename-20261019/run-summary.json`。
以下は重複実行を含み、合計をunique coverageとしない。途中版のPASSを最終版の証明へ読み替えない。

| run suffix | pytest結果 | 補足 |
|---|---|---|
| focused1 | 31 PASS / 2 FAIL | UNKNOWN handoffをStorage全体のcloseに依存させた新規不具合。handoffと物理終了を分けて修正。 |
| focused2 | 95 PASS | 中間版の新規／一覧／サブ作成と別PID E2E。 |
| focused3 | 42 PASS | 中間版の新規＋E2E。 |
| focused4 | 105 PASS | expected revision、冪等性、callback再入の補強後。 |
| focused5 | 46 PASS | UNKNOWN物理終了待ち、保存中Stopを追加。 |
| focused6 | 106 PASS / 2 FAIL / 1 ERROR | Enterの暗黙default動作と、初回保存前Stopのテスト位相未固定。teardown ERRORも保持。process終了時native異常は下記。 |
| enter-fix | 1 PASS | QDialogの暗黙defaultを無効化後のEnter・キャンセル回帰。 |
| stop-probe | 1 PASS | 初回Stop失敗の単独再実行。ただしこのPASSだけで原因解消とはしない。 |
| focused7 | 108 PASS | 最終製品コードで新機能／一覧／サブ作成＋各別PID E2E。Stop testの位相補強前。 |
| focused8 | 46 PASS / 1 FAIL / 1 ERROR | Stop testの待機条件がcoreの遅延physical snapshotを使い、gateを開放できなかった。製品成功の証拠にしない。 |
| stop-queued | 0 PASS / 1 FAIL / 1 ERROR | 同じ不適切な待機条件の単独確認。 |
| stop-queued2 | 1 PASS | Storeのcanonical QUEUED recordで初回受付を確認してStop。 |
| focused9 | 47 PASS | 最終テストコードの新機能全件＋別PID E2E。55.67秒。 |
| navigation-copy | 22 PASS / 1 deselected | `copy_windows`のみ未実行。既存clipboard FAIL/UNKNOWNは維持。 |
| related1 | 2,267 PASS / 1 FAIL / 5 SKIP | Storage／Binding／ownership／Turn／Startup／Navigation／Stop／AppClose／composition／Widgets／Bridge等。 |
| input-related | 172 PASS | Input admissionとChat execution adapter。 |

related1の唯一のFAILは`test_production_root_has_fixed_identity_across_qt_organization_change`の
`unexpected Qt app-data layout`。対象root判定はbaseと変更なしで、今回も実ユーザーDBを開く前の拒否である。
ユーザーが前Taskで確認済みとしたbase同一性の範囲で既存環境問題として扱い、失敗を消さない。
SKIPはjunction作成WinError 5が2件、initial-only parameter対象外が3件。
clipboardの元症状とbaselineの同一性は依然UNKNOWN。continuous full suiteはNOT RUN。

focused6のEnter失敗ではDB上は1回だけ保存されていた。native Returnがinline保存とQDialogの
暗黙default動作を続けて起こすため、関連buttonのautoDefaultを無効化した。
その後のStop失敗では、初回保存受付前の停止を含むのに無条件にCANCELLED行・無保護状態を期待していた。
失敗artifactのTurnは0行で、既存Inputは準備前Stopの本文をNOT_MATERIALIZEDとして保持する。
元失敗の完全なvolatile stateは記録されておらず、この位相説明は実コードと残存DBからの推定を含む。
最終testは既存Storeのexact Conversationに対するcanonical `QUEUED` recordを確認してから停止し、
metadata確定・元会話のCANCELLED保存・provider未実行・後続会話を厳密に検証する。
assertionやtimeoutを緩めず、本文破棄によるcleanupも追加しない。

**focused6はpytest集計後にprocess exit `3221226505`（`0xC0000409`）を観測した。**
新しく観測したnative異常であり、既知のQt native abortと同一原因とは認定しない。根因UNKNOWNとして残す。
teardownが失敗したgraphについて正常AppCloseを確認したとは主張しない。
外側Jobのroot物理帰還とactive process 0は確認できたが、それは正常AppCloseの代替ではない。
他の失敗runも同様にpytestのFAIL/ERRORとOS回収を区別する。host/observation/observer errorはいずれも0。

最終製品コードのfocused7ではcreate PID 772 → resume PID 42876で、同じmain/subタイトル、
保存履歴、original contextを復元した。両processでapp.exec帰還0、Store/Settings physical close、
全graph native破棄を確認。空subの非変更、Character通常選択のmain再開も確認した。
`outputs/cr-f7/test_rename_survives_normal_ap0/rename/`の一覧・編集画像を目視確認した。
最終focused9も正常AppCloseと別PID再起動を再確認し、Job root物理帰還・active process 0、
host/observation/observer error 0で終了した。最終テストのPASSは過去native異常の原因解明を意味しない。

変更ファイルは12件。

- 実装: `app/models/conversation_rename.py`、`app/models/conversation_binding.py`、
  `app/services/conversation_store.py`、`app/services/persistent_startup.py`、
  `app/widgets/conversation_list.py`、`app/widgets/chat_panel.py`
- 検証: `tests/test_conversation_rename.py`、`tests/test_conversation_rename_exec.py`、
  `tests/sub_conversation_exec_probe.py`
- 文書: `README.md`、`docs/architecture.md`、本書

保護manifestはuntrackedを維持し、SHA-256は
`CB72D09DFCC8F69AD0EEBD0C559BCDE2BD473AA885E67A631B8B8CB9787F5604`で開始時と一致。
保留branchは`1278bf7f7a8dd61453b483dec698794e6b3e1a09`で不変。
main/origin/main／実remote mainは開始SHAで一致し、remote destinationもPuellaのみ。
既存ログ、ACL制約cache、モデル・notice、upstream、実ユーザーSQLite/HKCU、依存・venvを変更しない。
実GPU/TTS/APIは0/0/0。正常終了と別PID再起動はFakeと一時SQLite/INIのみで検証した。
Start Usageは共有7-day 46%使用、完了時End Usageは47%使用。
この差は共有枠の変化であり、Task単独の消費量ではない。local commit SHAと最終Git状態は終了報告に記す。

**Review Handoff:** 製品実装は完了、独立レビュー待ち。検証全体はPARTIAL。
exact identityとtitle revision／operation冪等性、queue受理とhandoff／物理終了、stale表示と同期再入、
Stopの初回受付前後、focused6の新native異常の根因・base同一性未確認を重点に審査すること。
既存clipboard／Qt native／通し全件の未解決を解消済みとしない。main統合可否はユーザー判断に残す。

## 2026-10-19 P2 Correction & Shutdown Evidence

TaskはConversation Rename — P2 Correction & Shutdown Evidence。
推奨指定はGPT-6.1 Sol / Very High。実行Model/Effortのexact設定metadataは取得できず未確認。
開始HEADは`e9e801bb0f7a8e06d45c2206bb87b09c96a47483`、branchは`codex/conversation-rename`。
main/origin/mainは`67fc11071faf02ede2e8bac139d4548fd3d8245f`で一致し、開始tracked差分なし。
helperのWARNINGは期待したfeature HEADとorigin/mainの差だけ。
別途git statusが報告した既存cache 2箇所のACL警告はそのまま保持した。

Astraの保存済みprobeとログはignored `outputs/independent-rename-review-20261019/`で確認した。
同じprobeを変更前に再実行し、post-collect return loss、submit前UI例外、HOME後CONFLICTの
3 FAIL / 1 PASSを再現した。元の失敗条件を`tests/test_conversation_rename_corrections.py`へ移し、
取得／ackの前後、exact ownerとresult、同じ結果の適用一回、受付済みUI例外、現在操作と旧画面の
成功・失敗通知、Character／Conversation／表示revision切替、同期UI再入を恒久回帰にした。
旧probeの直接Storage呼出しと既存テストは、非破壊取得後に明示ackする新しいhandoff契約へ合わせる。

製品差分はStoreとStartupに限定。新owner・thread・独立barrier・schemaは追加していない。
UNKNOWNは原結果のままStorageへ保持し、handoff受領と元connection／QThreadの物理終了を分離する。
受付済みwriteは元targetへ一度だけ進め、Stopや旧UI通知を理由に再送・取消・成功推定をしない。

### 初回保存受付前Stopと正常終了の証拠

`tests/rename_shutdown_exec_probe.py`をpytestとは別PIDで起動し、実`app.exec()`を使う。
metadata保存を既存hookで待たせ、Inputの既存GUI schedulerを受付直後で保留する。
canonical Input receiptは成立している一方、preparation handoff／ticket／初回attempt／QUEUEDはまだない。
この位相をassertして実Stop buttonを押し、exact対象のUSER_CANCELLED、NOT_MATERIALIZED、
元本文のexact retention、Turn 0件、provider未実行を確認してからschedulerとmetadata gateを戻す。

未保存Inputの保持中は製品の終了preflightがAppClose latchを拒否し、本文とStore／Settingsを保持する。
その後、合成テスト上の明示的な復旧断念を既存ADR-0007の製品APIで行う。
通常DBへの保存成功や本文の自動破棄とは扱わず、原文のdurable emergency copyを読戻し、
断念後・正常終了後にも同じ原文が存在することを確認する。test専用のowner解除は使わない。
この同意なしで未保存Inputが正常終了を許可した、とは主張しない。

正常経路では`aboutToQuit`、Store／Settings終了、Startup／persistence barrierのsettled、
graph rootsと全追跡Qt objectのowner thread上の破棄、`app.exec()`帰還0を記録する。
初回専用runでは149/149 objectが破棄され、各root破棄前のphysical factsもすべて成立した。
外側Windows VerificationHostはprocessの物理帰還とJob active process 0を別に確認する。
pytest fixtureのcleanup、OSによるcontainment、製品本来の正常AppCloseは区別する。

stage順序と非機密の状態は各test rootの`shutdown-events.jsonl`／`shutdown-facts.json`へ追記保存し、
stderrにはfaulthandlerのnative/thread traceを有効にした。20秒のprobe watchdogと30秒の親timeoutは
既存別PID検証と同じ予算で、正常終了の代用にしない。過去`0xC0000409`は原因・因果関係UNKNOWN。
後続PASSは過去native異常の解消証明ではない。新たなbase対照runは不要と判断した。

### 検証記録

今回の全runはignored `outputs/rename-correction-20261019/<label>/`に保存する。
`pytest.log`、XML、test events、host/observer記録をrun間で上書き・削除しない。
最初のfocused実装にはackの二重Lock取得があり、途中runの停止・未完了を記録する。
非再入Lock内で再度collectを呼ばないよう修正した。これは今回導入して直したPython側の不備であり、
過去native異常や既知baseline FAILへ分類しない。

最終結果、ログSHA-256、PID、終了状態は同directoryの`summary.json`と終了報告に記録する。
重複実行をunique coverageの合計としない。

| label | 結果 | 扱い |
|---|---|---|
| baseline-probes | 1 PASS / 3 FAIL | 変更前にAstraの3件を再現。 |
| focused1 | pytest集計なし、600秒timeout／exit 124 | 途中実装の二重Lock。外側Jobの回収は正常AppCloseの証拠にしない。 |
| focused2 | 74 PASS / 1 FAIL | 新テストの属性名`obligation_generation`誤用を`generation`へ修正。新規FAILとして保持。 |
| shutdown1 | 1 PASS | 初回受付前Stopの独立別PID probe。 |
| focused3 | 137 PASS | 表示revisionの追加補強前の途中版。 |
| focused4 | 148 PASS | 最終製品コード。rename／corrections／list／sub作成と各別PID E2E。 |
| storage-input | 1,804 PASS / 1 FAIL / 5 SKIP | Store initial/terminal、admission/dequeue/retirement、Binding、Input、Turn、保存終了。 |
| navigation-close | 624 PASS / 1 deselected | Startup／Navigation／Stop／AppClose／Settings lifetime／composition／Bridge／execution。`copy_windows`のみ除外。 |

最終focused4のrename E2Eはcreate PID 37252 → resume PID 39908。
main/subタイトル、履歴、元context、通常main選択、空subの維持、各processの正常終了を確認した。
初回受付前Stopの最終PID 44664では148/148の追跡nativeが破棄され、原文copyも残った。
focused4は175.87秒で全件PASS、host exit 0／Job active 0、host/observation/observer error 0。
navigation-closeは428.95秒で全件PASS、同じく正常process帰還・Job active 0、各observer error 0。
今回の正常終了runで`0xC0000409`の再現はないが、過去の原因・base同一性は未確定のまま。

既存Qt app-data layout FAILはAstraの同環境base/head対照で同じ拒否を確認済み。
storage-inputの唯一のFAILも同じ`unexpected Qt app-data layout`。
5 SKIPはjunction作成WinError 5が2件、initial-only parameter対象外が3件。
clipboard原因UNKNOWN、Qt native abort原因UNKNOWN、continuous full suite未確認は継続する。
今回新しいFAILは個別に原因と修正・再検証を記録し、既知問題へ読み替えない。

変更ファイルは7件。

- 製品: `app/services/conversation_store.py`、`app/services/persistent_startup.py`
- 検証: `tests/test_conversation_rename.py`、`tests/test_conversation_rename_corrections.py`、
  `tests/test_conversation_rename_exec.py`、`tests/rename_shutdown_exec_probe.py`
- 文書: 本書

開始／終了の共有7-day Usageは48%／49%使用。この差をTask単独の消費量と断定しない。
保護manifestはuntrackedを維持し、SHA-256は
`CB72D09DFCC8F69AD0EEBD0C559BCDE2BD473AA885E67A631B8B8CB9787F5604`。
保留branchは`1278bf7f7a8dd61453b483dec698794e6b3e1a09`、main/origin/mainとremote設定も開始時のまま。
実API／GPU／TTSは実行せず、一時SQLite／INI／Fakeだけを使った。依存、実ユーザーDB/HKCU、
model、notice、upstream、既存log、ACL制約cacheは変更しない。local commit SHAと終了Git状態は最終報告に記す。

独立再レビューでは取得→保持→ackの失敗境界、queueのcanonical admission bitによる責任分離、
FAILED時も含む通知の現在性、callback内のrevision変化、未保存Inputが終了を拒否すること、
明示dispositionと原文copy保全、正常Qt破棄とOS回収の区別を重点に確認する。
main統合・push・branch削除は行わず、Correction Complete / Independent Re-Review Pendingとする。

## 2026-10-19 Shutdown Probe Long Path P3 Correction

Task: Rename Shutdown Probe — Long Path P3 Correction。推奨指定はGPT-6.1 Sol / High。
実行Model/Effortのexact設定metadataは取得できず未確認。
開始branchは`codex/conversation-rename`、HEADは`9595c1e71241f1beb7f06ca0a479ed4b01a26f63`。
main/origin/mainは`67fc11071faf02ede2e8bac139d4548fd3d8245f`、tracked差分なし。
helperのWARNINGは期待したfeature HEADとorigin/mainの差だけ。既存cache 2箇所のACL警告は保持した。

### 原因と修正

Astraの最新記録`outputs/rename-rereview-20261019/summary.json`と保存ログを確認し、
記録済み42ファイルのSHA-256に不一致がないことを確認した。
同レビューの271文字のcheckpointでの誤失敗を、変更前probeの別PID実行で再現した。
今回の長いbasetempでは270文字となり、`saved_copy.exists()`がfalse、通常`stat()`が
FileNotFoundError / WinError 3となる一方、同じファイルのextended-path存在確認と
`EmergencyFiles.read()`は成功した。元input本文は完全一致で残り、製品のcopy喪失ではなかった。
失敗はdisposition後の通常`Path.exists()`に限定され、`checked=False`と`failed` stageを記録した。
例外handler経由のcloseは、要求した正常preflight→AppCloseの証明には扱わない。

製品は既存`_native_path()`でWindowsのextended path namespaceを使用している。
probeも同じ元checkpointを`EmergencyFiles.read()`でdisposition後に再読込し、
input種別と元本文の完全一致をassertするよう修正した。読込失敗は従来どおりFAILになる。
単なる存在確認から、製品のpath・ACL・schema・digest検査を通る本文保全確認へ置き換える。
短い出力先への移動、assertion緩和、SKIP追加、例外の握りつぶし、timeout延長は行わない。

恒久回帰では既存終了testをroot条件とlong条件にparameterizeする。
long条件は専用root配下のdirectoryをpaddingし、実際のcheckpoint絶対path長が260超であることを
子processの観測値からassertする。SQLite/INIは従来どおり専用rootに置く。
root条件の既存検査とlong条件の全終了検査は共通である。

### 検証記録

新規証拠はignored `outputs/rename-p3-correction-20261019/`に保存する。
各runの`pytest.log`、XML、test events、host/observer記録、変更前probeのcopy、path診断、
集計`summary.json`を保持し、変更前後のrunを上書きしない。
basetempは同directory配下、または短いignored `outputs/p3-*`を使い、既存環境を変更しない。

| label | 結果 | checkpointと扱い |
|---|---|---|
| before-long | 1 PASS / 1 FAIL | 270文字で元P3を再現。Rename別PID E2EはPASS。 |
| before-short | 2 PASS | 未変更probeの短いroot対照。 |
| after-short | 3 PASS | root 229文字、long 283文字。Rename別PID E2EもPASS。 |
| after-long | 3 PASS | root 270文字、long 283文字。Rename別PID E2EもPASS。 |
| negative-control | 1 PASS | 故障注入した子probeのexit 94を既存親assertionが拒否したことを確認。 |
| focused | 320 PASS / 0 FAIL / 0 SKIP | Rename/corrections、Stop UI、Input AppClose、AppCloseCoordinator、persistence shutdown、Storage/Settings lifetime。187.45秒。 |

after-shortのroot条件は149/149、それ以外の終了probe 3件は148/148の追跡Qt objectが
owner thread上で破棄された。各probeで原文copy保持、Turn 0件、provider呼出し0件、
未保存本文によるclose preflight拒否、明示disposition後のclose latch、aboutToQuit、
Store/Settings physical close、Startup/終了barrier settled、破棄時physical facts、
全root無効化、`app.exec()`帰還0を確認した。親assertionはすべて維持している。
各正常runで外側Jobのroot物理帰還、active process 0、host/observation/observer error 0を確認した。
Rename別PID E2Eは短いrootがcreate PID 31644 → resume PID 41040、長いrootが41528 → 36364。
両rootでmain/subタイトル・履歴・元contextの復元と各processの正常終了を確認した。
上記は重複実行を含むため合計をunique coverageにはしない。

negative controlはignored wrapperだけで`close._finalize_qt`をfalse固定にし、製品コードは変更しない。
実Stop・本文保護・明示disposition・AppClose latchまでは進むがQt破棄とevent loop帰還が
完了しない故障を注入した。既存20秒watchdogは`closing`、`close_latched=True`、
`qt_disposed=False`を記録しexit 94。既存30秒親timeoutと全assertionは無変更である。
期待どおりの拒否を1 PASSとし、子probeを正常AppClose成功には数えない。
外側Jobのactive process 0とOS回収も正常終了の代用にはしない。

補助的な既存ログhash確認scriptの初回読込はWindows既定encodingでUnicodeDecodeErrorとなった。
UTF-8明示で再実行し42件一致を確認した。pytestの失敗や製品不具合へ分類しない。

変更は`tests/rename_shutdown_exec_probe.py`、`tests/test_conversation_rename_exec.py`と本書だけ。
製品コード、保存schema、Stop/AppClose/UNKNOWNの責任、persistence既定OFF、明示`--persistent`
opt-inを変更しない。実API/GPU/TTS、checkpoint取得・モデルloadは実行しない。
検証の合成emergency checkpointと一時SQLite/INIだけを新規ignored出力へ作る。
既存ユーザーデータ、HKCU、モデル、依存環境、upstream、既存ログ、ACL制約cacheは保護する。

既知Qt app-data layout FAIL、clipboard原因UNKNOWN、Qt native abort / `0xC0000409`原因UNKNOWN、
continuous full suite未確認は継続する。今回のPASSをそれらの解決証明にはしない。

開始／終了段階の共有7-day Usageは51%／51%使用。Task単独の消費量とは断定しない。
保護manifestはuntrackedのまま、SHA-256は
`CB72D09DFCC8F69AD0EEBD0C559BCDE2BD473AA885E67A631B8B8CB9787F5604`で不変。
保留branchは`1278bf7f7a8dd61453b483dec698794e6b3e1a09`、main/origin/mainとorigin URLも不変。
local commit SHAとcommit後の最終Git状態は終了報告およびignored集計に記録する。

**Astra Review Handoff:** P3 Correction Complete / Independent Verification Pending。
変更前270文字のFAILと同じ長さの変更後PASS、短いrootで強制した283文字の恒久回帰、
disposition前後と正常終了後の同じ元copyの本文保全、negative controlのexit 94拒否を確認すること。
製品の所有権・最終barrier・UNKNOWNの契約は変更していない。main統合・push・branch削除は行わない。
