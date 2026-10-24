# UI / Speech adapter bridge

`PersistenceChatBridge` は明示 composition 用の独立実装である。default `MainWindow` / `app.main` の通常送信は legacy path を維持し、**default persistence sending は disabled**。ADR-0001〜0006 のauthority、semantic first-winner、保存、physical return、AppClose契約を変更しない。

実MainWindow/ChatPanel、実editor、既存Speech/AppCloseとQt lifetimeへのopt-in接続は
[製品composition](product-composition.md)で実装済み。以降のdefault非統合の記述は維持し、
製品接続・検証範囲と有効化前提は同契約を参照する。

## Composition / API

明示open済みの `ConversationBindingOwner`、同じregistry/storeの新規専用 `PersistenceChatExecutionAdapter` と `InputAdmissionOwner`、`ChatPanel` を用意し、preparation前に `PersistenceChatBridge(admission, panel, ...)` を作る。constructorはadapterの唯一のresult recipientを登録する。既存executionへの後付け・recipient交換を拒否する。bridgeはstoreのstart/create/open、activationの選択、入力受理、editor clear、discardを行わず、panelのlegacy send signalに接続しない。

Speechを利用するcompositionは `AssistantSpeechPipeline` と `voice_for_request(exact_request) -> VoiceSnapshot | None` を注入する。voiceは既存Product Speech readiness / Session / source provenanceで再検証する。callbackの返したvoiceや保存IDからauthorityを与えない。voice不在やbegin failureはテキスト表示で完了できる。

mutationとobservationはconstructorのevent-loop threadに限る。`advance()` はcanonical admission/adapter/coreを進めて保持済み本文を回収する。再入したadvanceは外側driverに合流する。既定の50ms Qt timerが通知喪失後にもprogressを続ける。独立テストでは `automatic_progress=False` として明示駆動できる。timer callbackの機械的例外は責任を保持し、次回に再駆動する。本文やraw exceptionをログに出さない。

optional [AppClose participant](persistence-shutdown.md)へexact admission/bridgeを明示登録できる。
`latch_shutdown()` はcallback前にInput/Binding/adapter/core/runnerのadmissionを閉じる。
participantが `use_shutdown_progress()` で通常timerを停止し、callback/render/受領とSpeech停止の
進捗をsingle-shot backoffへ移す。空のprogressと冪等shutdownはgenerationを進めない。
bridgeのSpeechはAppCloseのexact pipelineと一致させ、そのphysical barrierも別に待つ。

`cancel(accepted)` はInput admissionのexact stopを使う。`selection_changed(cause)` はopen / character switch **前**に呼び、Input/Bindingの旧selection/request fenceとexact Speech cleanupを進める。callback-capableなInput停止配送より前に、対象の旧Speechを `fence_chat_interaction()` でpure fenceし、物理cleanupは後から再駆動する。その後callerが既存binding APIで新Conversationを明示openする。同一Conversationのreopenも別selectionである。`begin_shutdown()` はInput/adapter/runner/coreの新admissionを閉じ、既存保存・handoff・Speech cleanupを継続する。bridgeの破棄やtimer停止は責任解消ではない。

## 本文と責任の受け渡し

| Owner / データ | 責任・handoff |
|---|---|
| Input admission | canonical accepted input、held/draft、predecessor依存、未保存inputのhandoff、ack。bridgeから別request/Turnを作らない。 |
| Persistence owner | initial COMMIT/original immutable snapshot、provider-entry evidence、semantic winner、凍結terminal command、retry/UNKNOWN/保存。optional final recipientはprepare登録時に固定。 |
| Core final holder | SUCCEEDED claimのpure leafでcommand/decisionと一体に `AcceptedFinalReply` / body-free `FinalReplyReceipt` を公開。exact ticket/request/decision/本文を保持し、通知と独立に `final_reply_for(ticket, recipient)` で再取得。 |
| Bridge recipient | envelopeを保持し、ticket/request/decision、本文byte数、元snapshot digestを検証して `acknowledge_final_reply()`。return lossは `final_reply_acknowledged()` とcanonical receiptで回収。複製envelope/receiptや別recipientは初回ackに使えない。 |
| UI | exact selection/requestキーの `ChatPresentation` をmodelへ適用し、native render完了を別に確認する。同一projection再配送は同じ2行へ合流し、dirtyなら描画を再試行する。render再入/return lossでもmodelと未完描画責任を保持。 |
| Speech | exact Chat request/activation/interaction、既存Session/voice provenanceで実行。TTS request/artifact/playback/source/WAV、取消・physical cleanupは既存pipeline/TTS/Playback ownerに残る。 |
| Adapter presentation duty | 本文ackとpresentation完了は別。UIの適用または旧viewへの配送停止、Speechのlogical terminalまでexact registry requestをreleaseしない。`acknowledge_presentation()` のreturn lossはcanonical executionから回収。executor receipt/cleanupは独立必須。 |

terminal callbackの `TerminalDecision` に本文はない。callback帰還、`execution.notified`、worker SUCCESS、terminal COMMITから本文受領を推定しない。coreは未ack finalがある間retirementを禁止し、`pending_handoffs`へ含める。ack後も保存用terminal commandの寿命は別である。bridgeはUI/Speechへ渡した本文を、Speech logical terminal待ちだけのために保持しない。表示中本文はUI view ownerが保持する。

UIの明示受領がfalseなら同じfinal/projectionを保持して再駆動する。adapterはholderの不在をack証明にせず、coreの正の `final_handoff_completed()` を確認する。Speechの観測がNone/不明ならterminalと推定せずpresentation/requestを保持する。観測不能が継続すれば安全にblockedとなり得る。

`ChatPanel` はmodel受領とnative描画完了を分離する。`setPlainText()` / cursor更新の例外ではdirty状態を保持し、同一projection・同一selectionでも再駆動する。再入中のrenderは完了ackにならない。`apply_bridge_presentation()` / `select_bridge_view()` の成功は、現在のexact viewで描画が完了し未完renderがない場合だけ返す。会話消去が失敗しても次回progressが最新modelの消去を再試行し、後着旧projectionで古い本文を戻さない。Coreの本文ackはrecipientへの移管でありGUI描画完了ではないため、bridgeはその後の描画責任と本文を保持する。UI完了前のSpeech試行・presentation ackは行わない。

## Streaming / final / failure

opt-in workerは最新の `(version, cumulative_prefix)` をevent lock内で保持する。raw Qt delta signalは本文handoff証拠にしない。progressが最新prefixを再取得して**暫定**表示する。個別delta再送queueを作らず、最新版へ置換する。semantic mailboxとpreviewは別であり、worker retirement時にpreviewを解放する。

bridgeのSpeechは **final-only**。initial COMMITとimmutable snapshot確定はworker/provider開始の既存必須条件のまま。Speechはさらにcoreが正式受理したfinalを待つ。streamとfinalが違ってもpreviewを成功本文へ昇格させず、UIをcanonical final全文で置換し、Speechへその全文を一回だけfeed/finishする。INCOMPLETE/INVALID/EMPTY/UNVERIFIEDやstreamだけでは発声しない。通常モードも[Long Character Prompt v2](long-character-prompt-v2.md)でfinal-only Speechへ変更した。

Speech begin/feed/finishの試行責任はvoice/Qt/TTS callbackより前に予約する。begin return lossは `owns_interaction(id, exact_request)` で受理事実を観測するが、ambiguousな操作を再実行しない。feed/finish failure・return lossはinteractionを停止し、UI finalとsemantic SUCCEEDEDを維持する。cleanupは既存の冪等な取消ownerで再駆動する。二重TTS submissionで回復しない。

Conversation fenceをSpeech beginの最終registry/gate/admission leafで再確認する。pipelineのfeed/refill/enqueue/playback eligibilityとqueued TTS contextにも同じexact requestの不可逆vetoを渡す。新authorityや別selectionへの再bindingは導入しない。beginのlock順序はfence → registry → ProductSpeechStartGate → exact admission。下流vetoはcallback-freeな読取であり、gateからConversation lockへの逆順取得を加えない。

cancel/switch/shutdownがfinal claimより先なら後着finalは既決winnerを置換せずenvelopeを作らない。SUCCEEDED後のstopもwinnerを維持し、旧Speechを止める。現在selectionと異なる結果は元ticketの保存とackだけに適用し、新viewへ表示・発声しない。renderer/voice/Speech/cleanupの再入後にも現在性を再確認する。late Qt callback、通知不在から新request、再prepare/dispatch、provider再実行を行わない。

同一selectionで次の有効入力が正式受理された場合も、Input ownerが保存依存とは別に旧accepted requestのexact fenceを先に失効させる。bridgeは未配送旧finalのSpeech開始を拒否し、TTS待ち・再生待ち・再生中の旧interactionをexact取消ownerへ接続する。描画例外が続いても旧Speechのcleanupを先に駆動する。旧TurnのSUCCEEDED/保存済み本文は保持し、新Speechを全件取消で巻き込まない。旧TTSのphysical completion、artifact/source/WAV releaseはpipeline/TTS/Playback ownerに残る。

## 終了 / 製品有効化の前提

### 本文なしの配送診断

`speech_delivery_observation` は最後のSUCCEEDED final配送試行1件だけを持つ不変の診断値である。
attempt数、accepted requestの`text_only`、固定stage、voice解決、beginの正常帰還値と直後の所有確認、
feed/finishの正常帰還、例外観測のboolだけを保持する。本文、request ID、voice設定、path、例外本文は保持しない。
`voice_resolved`/`begin_owned`/`begin_returned`のNoneは未観測であり、拒否や責任ゼロの証明ではない。
begin受理後のreturn lossは`begin_call`/例外として残り、finallyの既存所有確認・取消責任を維持する。
診断はauthority、再試行許可、generation/playback成功、保存完了、AppClose barrierには使用しない。

`normal_gui_trial_observer`はこれを既存response証拠の`speech_delivery`へ追加する。
finalはsemantic SUCCEEDEDのcanonical handoffから渡し、terminal保存の耐久完了は別に照合する。
`speech_sent`は橋の試行完了フラグであり配送成功を意味しない。`finish_returned`も下流成功の証明ではなく、
feed profile、TTS accepted/result、player start、WAV release、Store readback、physical cleanupを個別に確認する。
過去証拠へ診断を後付けせず、診断なしの無配送原因はUNKNOWNを維持する。

`ChatBridgeObservation` は本文なしのlocal presentation/final/Speech duty、`pending_render` とgenerationを返す。読取はadvance/ack/closeしない。未完消去描画もlocal settledを禁止する。adapterの `pending_presentations` は既存shutdown observationのsettled/progress predicateへ含める。bridge/core完了はSpeech/TTS/source/WAVのphysical completionを証明しない。bridgeはstore close、window close、quitのauthorityを持たず、既存AppCloseの最終predicate/generation再確認を代替しない。

Inputの最終AppClose barrierはoptional participantへ統合済みで、binding/bridge/adapter/core/
executor、既存runtime owner、storage physical closeと最新generationをquit直前に再確認する。
検証は `tests/test_input_app_close.py` を参照する。保存付き通常送信の有効化には別途次が必要である。

- 実editorとcanonical Input receipt/revision、明示Conversation open、opt-in wiringと製品integrationは実装済み。default有効化にはstore配置/startupとConversation create UXの判断が必要。legacy panelのsend signalは転用しない。
- 未保存input/draft、UNKNOWN、inspection-only/PENDINGのblocked状態を扱う承認済みdiscard/consent/recovery policy。timeout/cancel/closeは破棄同意にならず、本sliceは新policyやrecovery mutationを追加しない。

## 検証

`tests/test_persistence_chat_bridge.py` はfake provider/TTS/Playbackと実owner、一時SQLiteを使い、initial保存待ち、stream/final差分、formal body handoff、通知/claim/render/ack/Speech return loss、停止前後のfirst winner、切替/reopen、最終guard再入、queued TTS veto、Speech cleanup、timer、read-only observation、thread制約を検証する。実OpenAI/GPU/TTSやupstream writeは行わない。既存Binding/Admission/Persistence/Speech/AppClose/executor回帰とexact HEAD全件pytestを維持する。

`tests/test_persistence_chat_bridge_review.py` はAstraで再現した旧Speechの3状態・未配送final・final描画失敗・会話消去失敗の6ケースを回帰化する。無効入力、受理publication再入、重複/連続送信、描画中の偽ack、遅延projection、旧active TTSのphysical責任保持、実Qt executorのstream/final/owner-thread renderingも検証する。

## Qt寿命管理の確認範囲と製品composition

`3975923` の変更はtest fixtureの明示破棄であり、本番compositionのcleanup実装ではない。Astraの隔離probeでは、従来の `QWidget.close()` のみの循環参照がworker-thread GCで回収され、QWidgetがそのthreadで破棄された。明示 `deleteLater()` / owner-threadのDeferredDelete配送では先にGUI threadで破棄された。ただし旧方式のprobeでも元のnative abortは再現していない。全件pytestの完走とこの寿命hazardの除去から、元abortの根因や因果関係が確定したとは主張しない。

opt-in製品compositionは次の責任を持つ。

- GUI event-loop threadがpanel/bridge/timer等のQt ownerを生成し、composition rootが強参照と適切なQObject parentを保持する。循環参照のGC、`close()`、timer停止だけにnative破棄を任せない。
- `begin_shutdown()` 後もprogressとownerを維持する。Input/final/UI render、core/storage、executor receipt/observer/pool/runnable、Speech/TTS/Playback/source/WAV、Session/Runtime、callback frameと各physical returnを最新predicateで確認する。bridgeのlocal settledやSpeechのlogical CANCELLEDだけではQt ownerを破棄しない。
- 各責任が解消された後、対象Qt object自身のowner threadで `deleteLater()` とそのthreadのevent loopによるDeferredDeleteを完了させる。event loop終了前にdestructionを確認し、storage/thread専用resourceは各既存ownerが回収する。fixtureの強制DeferredDelete処理を未完physical dutyがある製品経路へ流用しない。

default appはbridgeを生成しない。実Qt executor＋synthetic providerの検証はevent-loop rendering、executor drainとoptional Input AppCloseの範囲であり、実GPU/TTS/audio backend、default有効化、元native abortの完全再現は未検証である。opt-in製品compositionの検証は製品接続契約を参照する。
