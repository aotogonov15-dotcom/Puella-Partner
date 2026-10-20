# 起動先設定とタイトル画面

タイトルはキャラクターの世界へ入る表紙として扱う。初期設定はタイトルON・ホーム。
タイトルに操作メニューは表示せず、クリック・タップ・Enter・Spaceによる明示操作で一度だけ進む。
時間経過による遷移、イラスト、BGM、演出は追加しない。

## 操作

通常起動・明示`--persistent`起動の両方で、ホームの「アプリ設定」または「画面 → アプリ設定…」を開く。
「起動時にタイトル画面を表示」と「タイトル通過後の起動先」を選んで「保存」を押す。
保存確認を画面に表示し、変更は次回起動から適用する。現在のCharacter/Conversationは切り替えない。
従来の明示永続経路の「画面 → 起動先」も利用できる。

| 起動先 | 明示永続モード | 通常モード |
|---|---|---|
| ホーム画面（初期値） | 既存ホーム | 最小ホーム |
| 前回キャラクターのメインチャット | 最後に開いたCharacterの登録済みmain | 保存・復元OFFの説明付きホーム |
| 前回開いたチャット | exact Character/Conversation。main/sub両対応 | 保存・復元OFFの説明付きホーム |
| キャラクター選択画面 | 既存選択画面。通常選択はmain | テキスト選択画面。音声選択は既存Characterメニュー |

前回参照がなければ説明付きの選択画面へ進む。不明Character、wrong Store、削除済み・不在会話は
既存の送信不可エラーと明示的な選択画面への復帰を使う。main未作成なら明示作成を案内する。
自動create、別会話への暗黙置換、UNKNOWN writeの自動再送は行わない。
Storageや設定の安全性を確認できない場合はエラーに留まり、既存の再確認・復旧・終了経路を使う。

通常モードで会話中にホームへ戻る際は、未送信入力・Chat・Speech・Playbackの処理が残っていれば
本文と処理を表示中のまま保持して説明する。「アプリ設定…」は会話から直接開ける。
会話DBは`--persistent`の明示opt-inのままで、起動先設定では有効化しない。

## 実装と安全境界

- `PersistentStartup`は既存のNavigation checkpoint、Binding、履歴read/render、Settings worker、
  Input/Bridge/AppCloseを再利用する。タイトルはその準備がREADYになってから提示し、
  通過後も履歴表示とSettings確認・exact view confirmationが揃うまで送信を閉じる。
- タイトルにはUI側の一回限りのlatchとcontroller側の通過予約を置く。Qt通知前に予約を消費する。
  menu表示とstack変更からの帰還後に世代・終了状態を再確認し、後続navigationを上書きしない。
- 前回IDの記録は、exact Binding/履歴の検証、native render、chat viewへの切替が戻り、
  同期callback後も同じnavigation/selection/viewであることを確認した時点で受け付ける。
  表示が取り消された会話は記録しない。記録確認が戻るまでは送信を開かない。
  記録済みの歴史的openと、その後の新しいnavigationは区別する。
- 通常起動用の`ApplicationStartup`は表紙・ホーム・設定の表示と非同期Settings jobだけを扱う。
  ConversationStoreを構築せず、Character authorityは既存Orchestrator/Sessionへ渡す。
  Character切替の開始時に既存画面世代を進め、対象activation参照を空にしてから、入力UI更新・
  plan解決・stack切替・Orchestrator呼出しへ進む。帰還後も同じ画面世代なら返却されたexact attemptを保持し、
  chat画面・current・Chat binding・work admissionの一致で送信を許す。失敗・取消・終了時に旧attemptを復活させない。
  `MainWindow.accepts_new_interactions`と既存submission captureもこの条件を読むため、古いenabled表示や
  ボタン・Enter・遅延送信でも未受理入力をclearしない。新しいauthority/ownerは作らない。
  再利用panelの全actionは生成時のpanel・page・既存画面世代を捕捉する。Characterのprofileも生成時の対象を保持し、
  画面離脱・再表示・選択開始・終了で失効したcallbackはno-opとする。常設Characterメニューの明示選択は維持する。
  選択画面でplan解決に失敗した場合は、送信を閉じたまま新しい世代の選択画面を提示し、明示的な再選択を可能にする。
  新規送信の準備状態と、受理済みrequestへのStop受付は分ける。Bの準備失敗で送信を閉じた場合も、
  既存registryで有効なexact A requestを停止できる。UI capture・API・停止可否表示は同じ終了/activation条件を使い、
  配送時にも捕捉済みrequestを照合する。再試行でBが成立しても、古いStopをBへ取り直さない。
  panel描画にも既存画面世代の現在性を渡し、native呼出しの前後で検証する。旧buttonsのlistを先に切り離して
  cleanupを保持し、同期再入後は新しいtitle/detail/buttonsを上書きしない。新buttonはlayoutへの追加前に保持し、
  追加中に失効した場合はそのbuttonだけを回収する。永続側は既存Navigation effectの現在性を同じ描画へ渡す。
  Settings thread開始前にMainWindowへ保持し、既存Chat終了barrierにjob回収・callback帰還・
  Settings thread実帰還を含める。Future完了だけでquitしない。
- `UserSettings.show_title`は既存単一QSettings recordのoptional bool。旧recordはONとして読む。
  不正bool・未知format・重複keyは拒否し、保存先、KEY、既存main/last参照を移行しない。
- 通常モードは`SettingsWorker(preferences_only=True)`を明示し、`load`と二つのUI設定を一括保存する
  `preferences`だけを許す。`remember`、`reserve_main`、従来の`destination` writeは専用Store権限が必須。
  Storeを渡す既存workerのwrite権限・owner-release guardは維持する。
  [ADR-0008](decisions/0008-character-profile-storage.md)のCharacter明示保存は独立したprivate JSON権限であり、
  このSettingsWorker権限を広げず、ConversationStoreも暗黙構築しない。
- 両モードとも既存のprocess間QLockFileで排他し、lock取得後の再読込→変更→sync→別instanceでのreadbackを使う。
  通常モードの設定writeも、main/last情報を変更せず最新recordを保存する。
  保存結果不明では現在会話を切り替えず、設定を開き直した際にread-onlyで再確認する。
- Chat Stopのexact request identity、accepted Turn/入力保存先、必須settlement、AppCloseの終了責任は変更しない。
  実API・実TTS/GPU・ユーザーSQLite/HKCUを検証に使わない。

## 自己検証とレビュー入口

追加の`test_startup_destination_title.py`は既定値、旧設定、mouse/touch/key、一度だけの通過、
4起動先、main/subの区別、設定UI、保存失敗・publication後return loss、取消表示のID非記録、
通常モードの送信・本文保持・設定不正・起動前終了・worker実帰還barrierを検証する。
`test_startup_destination_exec.py`は5つの別PID/実Qt event loopで、main/sub保存→正常終了→
タイトルOFFのsub復元→main復元→タイトル中終了→通常モードでDB非起動を検証する。
全データは合成本文と一時SQLite/INIで、Fake providerだけを使う。

自己検証ログ・JUnit・UI画像はignored `outputs/startup-destination/`に保持する。
既存probeには、追加された表紙を明示クリックする操作だけを加える。
表示取消の記録問題は修正前の失敗を`remember-before.xml`に保持する。
Qt ComboBoxの値をtyped Enumへ戻す保存修正も、最初のFAILと修正後PASSを保持する。
独立レビューを実施したとは扱わない。

| 検証 | 結果 |
|---|---|
| 変更前の永続起動・別PID (`baseline2.xml`) | 46 PASS |
| 最終のタイトル・設定・通常モード・5 PID (`final-entry.xml`) | 24 PASS |
| 表示取消の記録修正後、focused/永続起動/navigation (`final-navigation.xml`) | 133 PASS |
| navigation/一覧/sub/rename/Stop/AppClose (`regression.xml`) | 398 PASS。記録修正後のnavigationは上行で再検証 |
| startup custody/Settings lifetime/製品経路等 (`lifetime.xml`) | 67 PASS |
| 最終の製品readiness・一覧/sub/renameの別PID群 (`final-product.xml`の該当4 module) | 17 PASS |
| Smoke (`smoke-external.xml`, `smoke-links.xml`) | 25 PASS＋sandbox link作成拒否2件。限定再実行で2 PASS |
| copy/未保存本文 (`additional.xml`の該当2 module) | 38 PASS / `copy_windows` 1 FAIL。基点でも再現 |

この表は重複する検証を含み、単純合算をunique test数とはしない。実行した検証のSKIPは0。
最初のbaselineはbasetemp親の未作成で45 setup ERROR（修正後46 PASS）、
最初のSmokeはrepository内rootを安全機構が拒否して18 setup ERRORだった。
`final-product.xml`全体では、通知数を1回と仮定した追加testが1 FAIL / 他40 PASS。
内側homeと外側entryの2通知を許し、再帰的な通知連鎖を検出するassertionに修正した後、
`final-entry.xml`の24 PASSで再確認した。これらを既知製品FAILへ分類しない。

既知のQt app-data layout FAIL、clipboard原因UNKNOWN、native abort/`0xC0000409`原因UNKNOWN、
continuous full suite未確認は継続管理する。今回の`copy_windows` FAILは基点`a4ada80`の隔離snapshotでも
再現した（`baseline-clipboard.xml`）。この再現は根因の特定ではない。
Smokeのrepository内basetempによるsetup error、sandboxのlink作成拒否は検証配置・権限の問題として
別ログに残し、外部の隔離rootと限定した再実行で確認する。

Astraへの申し送りは、通常モードの限定Settings capabilityとthread帰還、タイトル/menu/stackの同期再入、
chat表示が戻ってからのID記録、UNKNOWN設定の再読込、既存Navigation/Stop/AppClose回帰を重点とする。
判定は **Implementation Complete / Independent Review Pending**。main統合・pushは行わない。

## P1/P2 correction（2026-10-19）

Astraの独立レビューで、通常モードのA→HOME→Bにおける同期再入でAへの送信が受理されるP1と、
古い選択ボタンから現在のCharacterを戻せるP2を確認した。元の3 failing probesを変更せず再実行し、
修正前の3 FAIL / 4 PASSを`outputs/startup-destination-correction/before-probes.xml`へ保存した。
レビュー時の`outputs/startup-destination-review/`と既存実装時ログは保持する。

修正は上記の通常モードgateとpanel世代照合に限定する。
`test_startup_destination_corrections.py`は、Qt stack通知・native EnabledChange・plan解決・activation帰還中の
再入、古いenabled表示による送信、READY前拒否と本文保全、READY後送信、失敗・中断・新選択、
同一Characterの別attempt、古いcallback・連続クリック・HOME再表示・native button破棄後の配送を検証する。
`test_startup_destination_correction_exec.py`は別PID/実Qt event loopで通常モードの同じ遷移を検証し、
Settings worker実帰還と既存終了barrierを確認してから、テストが保持する8 native objectをGUI threadで破棄する。
通常製品closeが全nativeを自動破棄した証拠とは区別する。

最終focusedは`verified.xml`、関連回帰は`regression-final.xml`へ記録する。
最終focusedは96 PASS、関連回帰は718 PASS。いずれもFAIL/ERROR/SKIPは0、外側process exit 0。
この選択した検証の成功をcontinuous full suite全件PASSや既知native abortの解決とは扱わない。
回帰の初回コマンドは誤ったtest pathにより実行前終了（exit 4）したため、`regression.log/xml`として保持する。
修正前の製品FAIL、検証準備の失敗、修正後の結果を混同しない。
既存clipboard FAIL・Qt app-data layout FAIL・native abort原因UNKNOWN・continuous full suite未確認は継続管理する。
修正後の判定は **Correction Complete / Independent Re-Review Pending**。main統合・pushは行わない。

## P2 follow-up correction（2026-10-20）

Astra再レビューの新規P2は、BのVoiceProfile解決失敗で旧AのStopまで閉じる問題と、
旧HOME buttonのnative EnabledChange中に新しい選択画面を描画した後、外側presentが表示を上書きする問題。
保存probeを変更せず、開始HEAD `fa6a7316` の隔離sourceで3 FAILを再現した。
修正と検証の証拠はignored `outputs/startup-destination-p2-followup/`へ保存し、既存FAILログは保持する。

`test_startup_destination_followup.py`は実resolver失敗、送信gate閉鎖中Stop、本文保持、
同期/queued Stop中のB再試行とexact target拒否、AppClose、旧描画のdisable/title/detail/layout追加中の
同期再入、HOME復帰、最新buttonの操作と旧buttonのnative破棄を検証する。
`test_startup_destination_followup_exec.py`は別PID/実app.exec()で同じ製品経路を通し、
通常AppCloseとSettings/Chat/Activationの帰還後、テストが保持する8 nativeをGUI threadで破棄する。
検証結果、watchdog 6件のbase比較、既知UNKNOWNと再レビューへの申し送りは同領域のreport.txtを参照する。
