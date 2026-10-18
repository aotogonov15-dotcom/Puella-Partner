# チャット停止UI

ChatPanelの「停止」buttonは、現在のaccepted interactionだけを停止する。
入力欄の編集・未受理draft・別Character・旧Conversationのrequestから対象を推測しない。
通常起動はlegacy送信、保存付き送信は明示opt-inのまま。default persistenceはOFF。

## 接続と責任

- legacy: `MainWindow.request_chat_stop()` → 既存`_cancel_chat_record()`。
  Chat terminal回収後も現在のexact requestがSpeechを所有していれば、既存pipelineの
  `cancel_interaction()`へ接続する。成功済み本文は変更しない。
- persistent: `InputAdmissionOwner.current_accepted(activation)`が、現在のexact selectionと
  activationに属するcanonical accepted inputを読み取りで返す。新しいheldを優先し、
  stopped recordを理由に古いrequestへ戻らない。draftは候補に含めない。
  MainWindowは現在性を再確認し、既存`PersistenceChatBridge.cancel(accepted)`へ渡す。
  Bridgeはexact Speech fence → Input stop → exact Speech cleanupの既存順序を維持する。
  最新acceptedへの参照はInput ownerの正式受理leafで更新し、元recordのretirement/
  未保存handoffで解放する。新応答が完了して旧providerだけが未帰還でも、旧requestへ戻らない。
- UIは停止可否と「停止処理中…」を投影する。buttonの同期dispatch frameだけをguardし、
  stop cause・semantic winner・保存状態はChat/Input/Coreに残す。連打やcallback再入で
  別requestを停止しない。legacyの重複API呼出しも既存terminalへ合流する。
- Bridgeの既存progressとeditor/activation/Speech通知から状態を更新する。
  新しいpolling timer・保存owner・cancel managerは追加しない。
  Qt slotで機械的例外が起きても既存ownerの責任を保持し、raw例外を表示せず再観測する。
  Bridgeのprogress通知中も既存drive guardを維持し、同期advanceを外側frameへ合流させる。

「停止処理中…」は現在requestの停止・回収進捗の表示であり、provider/workerやTTS、
Playback/source、WAV、storageの物理帰還証明ではない。buttonが無効になったことや
Chat/Input recordのretirementも他ownerの完了証明にはしない。音声の未完責任は
既存pipeline/TTS/queue/playerに残り、切替とAppCloseは従来のbarrierを待つ。

停止がfinal claimより先なら遅延finalを成功へ昇格しない。既決SUCCEEDED/FAILEDと本文は維持し、
UNKNOWNの無条件再送や保存retryは追加しない。初回保存待ちの停止も元requestの
Conversation/Session/ticketを保持して既存ownerに回収させる。

停止後の送信は既存Input admissionを通る。同じConversationを維持し、保存依存や
未保存責任が残れば既存条件どおりheld/draft/拒否となる。自動再送はしない。

## GPU-free検証

`tests/test_chat_stop_ui.py`は実button、Fake provider/TTS、Qt event loop、一時SQLiteを使う。
stream・initial/terminal保存待ち・音声処理中、連打・同期再入・遅延delta/final、
Character/Conversation切替・AppClose、draft・保存済み本文・UNKNOWN/保存FAILEDを検証する。
実SDK/モデルimport・外部通信は既存verification entryで禁止する。

`tests/product_readiness_probe.py`の`stop_create`/`stop_resume`と
`test_stop_click_continue_save_close_then_resume_same_conversation_in_new_process`は、
実`app.exec()`とMainWindow、temporary SQLite/INI、text-onlyの製品compositionで次を確認する。

1. 送信 → streaming中に停止buttonを操作 → provider帰還前の停止状態を確認。
2. 元TurnをCANCELLEDとして保存 → 同じConversationへ継続送信 → SUCCEEDED保存。
3. 通常window closeからAppClose全barrier・Qt owner-thread破棄・Storage/Settings帰還を確認。
4. 別PIDで同じ保存先とConversationを再開。履歴表示だけではproviderを呼ばず、
   CANCELLEDをcontextへ含めず、成功pairを使って追加送信・保存・正常終了。

停止接続を外すnegative controlは同じstop oracleの失敗を捕捉する。
その失敗と、再接続・Fake gate解放後の正常回収は区別する。
既存`unsaved_data_ux_probe.py`の追加stop操作はUNKNOWN/FAILED fault injectionを再利用し、
本文・winner・ticket identityと試行件数を確認する。故障時の強制teardownは隔離検証専用である。

外側は既存`observe_worker_verification`のWindows Jobを使い、pytest結果と別にroot帰還、
active process 0、host/observation error 0を確認する。既存timeout/除外/assertionは変更しない。
既知Qt native abortの根因未確定、過去TIMEOUT/歴史的FAILは今回のPASSで取り消さない。
実OpenAI/GPU/TTS/Playback、実ユーザーDB/HKCU、Native Worker製品採用は対象外。

## Astra HighへのReview Handoff

停止対象のcanonical選択、停止frame中の再入と新入力、legacy Chat回収後のSpeech停止、
既決winner/UNKNOWNの保護、progress通知のQt寿命、初回保存待ちの遅延帰還を重点確認する。
上記focusedと既存Input/Bridge/Chat/Speech/Persistence/AppClose回帰を入口とする。
独立レビュー・main統合・実backend有効化はこの実装Taskに含めない。

## 実行記録（2026-10-19）

開始branchは`main`、HEAD/main/origin/mainは`2bba875431d71a0a612e8fb5cdebfd298c3afd7a`。
実装branchは`codex/chat-stop-ui-integration`。
実行Model/Effortの設定値はこのセッションの取得可能なmetadataにないため未確認。
推奨指定はGPT-6.1 Sol / High。開始の共有7-day Usageは34%使用であり、Task単独の消費量ではない。

変更対象は以下の13ファイル。

- UI/owner接続: `app/widgets/chat_panel.py`、`app/main_window.py`、
  `app/services/input_admission.py`、`app/services/persistence_chat_bridge.py`、
  `app/services/persistence_editor.py`、`app/services/product_persistence.py`、
  `app/services/assistant_speech_pipeline.py`。
- 検証: `tests/test_chat_stop_ui.py`、`tests/test_product_readiness.py`、
  `tests/product_readiness_probe.py`、`tests/unsaved_data_ux_probe.py`。
- 文書: `README.md`、`docs/chat-stop-ui.md`。

診断はignored `outputs/stage-c-p2-correction/stop-*`、一時rootは`outputs/st*`に分離した。
初回focusedの4 FAILは新規テストのAPI名と期待違い、次runの1 FAILは同一planのactivation再利用を
別Character切替と誤認したもの。修正後focused4は75 PASS、focused3のE2E群は19 PASS。
最初の最終focusedは159 PASS（191.68秒）、幅調整後のruntime関連は968 PASS / 3 SKIP
（188.22秒）。SKIPは既存WAVテストのjunction/hardlink権限制約であり、追加除外ではない。
各runは外側Jobのroot帰還・active process 0・host/observation error 0を確認した。

自己レビューでは、新応答完了後に未帰還の旧停止requestへUI観測が戻る欠陥を追加回帰でRED再現した。
この1 FAIL（`stop-selfreview-red`）も保持し、Fake gate解放後の物理帰還を確認した。
Input ownerの最新accepted参照とretirement時解放へ修正し、別のcancel stateは導入していない。
Bridge進捗通知中の同期advanceも既存guardで抑止する回帰を加えた。
最終候補の再検証結果は以下のとおり。

最終保存関連batchは2,611 PASS / 20 FAIL（484.75秒）。20件は既存
`test_final_freshness_never_calls_reentrant_future_accessors`のsubprocessがsandboxの既定TEMPで
`Store.start().ready`に到達せず、TemporaryDirectory cleanupもWinError 5になったもの。
対象テストとStorage/Coreに差分はない。root帰還・Job active 0・host/observation error 0を確認した。
このFAILを保持し、追加除外・timeout/assertion変更は行わず、再検証processのTEMP/TMPだけを
新しい専用`outputs/stop-owned-temp`へ向けて同じ20件を再実行した。
環境変数は子process内だけで、HKCU・ACL・Git config・dependencyは変更しない。

`stop-final-confirm`は180 PASS（211.00秒）。最終UI/ownerのfocused 160件と、
同じstorage probe全20件を含む。実stop→継続→保存→通常close→別PID再開、
既存Product ReadinessのCharacter切替/source・Storage終了順序、実Qt寿命/終了fault、
旧requestへのfallback防止、同期progress再入、UNKNOWN/FAILED、active TTS回収を検証した。
外側Jobはroot物理帰還・active process 0・host/observation error 0。最終UIの停止可/停止中をPNGでも確認した。

保存関連の2,611 PASSと再確認20 PASS、最終focusedの180 PASSはrun単位の件数であり、
重複を除いたcoverage件数ではない。runtime関連は最終のInput参照/Bridge通知guard修正前のrunだが、
両修正の影響するInput/Bridge/製品接続は最終保存batchとfocusedで再検証した。
通し全件はNOT RUN。既存3 SKIP、環境20 FAIL、自己レビューRED、旧native abort/TIMEOUT/
歴史的FAILを保持し、連続全件PASSとは報告しない。

自己レビュー判定: 独立Astra Highレビューへ提出可。新しいblocking findingなし。
重点回帰は`test_completed_new_request_never_falls_back_to_old_stopping_request`、
legacy/persistent active TTS停止、initial/terminal保存待ち停止、UNKNOWN/FAILEDのstop操作、
別PID再開E2E。必要なら同じ専用TEMPと既存Windows verification Jobで再実行する。
未解決は既知Qt native abortの根因、環境依存の3 SKIP、通し全件未実施と実backend未検証。
実GPU/TTS/OpenAI requestは0/0/0、実Playbackも未使用。default persistenceはOFF、real worker拒否を維持した。
