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

製品受付では既存UnsavedDataUXのnavigation checkpointとcallback後の再検証を通る。
未保存入力、Chat／初回・terminal保存待ち、FAILED／UNKNOWN等があれば本文を保持して拒否し、
後で自動renameしない。Binding/historyをclearせず、READY判定、Chat保存先固定、main自動選択を維持する。
編集tokenは表示世代・Navigation・Activationに固定し、別Characterや未掲載行からの変更を拒否する。
保存開始時には旧一覧の操作用snapshotを無効化する。全体で一件のrenameだけを受け付ける。

処理中の画面移動は既存navigation契約に従う。受理済みwriteは元targetだけへ完了し、
stale completionは結果を回収するだけで新しい会話や表示を変えない。同期UI再入もwrite直前と表示直後に再検証する。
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
