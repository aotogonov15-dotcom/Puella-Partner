# Product composition / editor wiring

ADR-0001〜0006、Binding/Input/Execution/Bridge/AppClose契約を変更せず、実MainWindowと
ChatPanelから保存対応ownerを使う明示opt-in compositionを提供する。
default `python -m app.main` はlegacy送信のままで、保存付き送信はdisabled。

## 選択と所有権

`app.main.compose_application(app, profile, persistence_store=store)` をQt GUI threadで呼ぶ。
storeは同じGUI owner threadでcallerが明示的に用意・startした専用のConversationStoreであり、このgraphへ終了時の
physical close責任も渡す。factoryはstore start、Conversation create/open/resumeを行わない。
start前、native owner喪失、別threadでstartしたstoreはgraph生成前の入口検査で拒否する。
非READY storeは送信拒否となる。共用store、他の未登録ticketを持つownerの後付けは対象外。
provider/TTS/AudioPlayerも検証用に明示注入できる。通常起動はこの引数を渡さない。

Characterは既存メニューから明示選択する。opt-inだけに現れる「保存する会話を選択…」で
Conversation IDを指定するか、`window.open_conversation(id, character_id=...)` を明示呼出しする。
既存のcreate操作で作成した会話も、create receiptから自動bindingせず別のopenを要する。
READY、exact store/session、LIVE、Character一致をBinding ownerが検証する。
modal選択中のCharacter切替とshutdownも再確認する。会話ID自体はauthorityではない。
初期Conversation、自動create/resume、delete/migration/recovery UXを導入しない。

`MainWindow(..., conversation_store=store)` だけでは従来どおりBinding primitiveのみ。
低水準constructorの `persistence_sending=True` は、同じ専用storeと完全なAppClose/lifetime
compositionの組立時に限る。製品利用には上記factoryを使う。送信途中にlegacyへ切替えるAPIはない。

| Owner | 製品接続 |
|---|---|
| ProductComposition | window、SessionManager、Orchestrator、TTS、AudioPlayer、activation、AppCloseを強参照保持。Qt寿命と明示選択actionを所有 |
| ProductPersistence | 同じBinding/registry/store/gate/runnerにcore、Adapter、Input、Editor、Bridge、Shutdown participantを接続 |
| PersistenceEditor | 実QLineEditの本文/revision、exact submission/intent、canonical receiptの回収、ack/clear、未送信本文の終了責任 |
| Binding/Input | 元保存先とexact request、held/draft、predecessor保存依存、supersede、停止済み未保存本文handoff |
| Core/Adapter/Runner | initial COMMITとoriginal immutable snapshot、provider入口、semantic first-winner、terminal/retry、receipt/physical cleanup |
| Bridge/Speech | canonical final受領/ack、exact view描画再試行、final-only Speech。TTS/source/WAV/Playbackは既存物理owner |
| AppClose | participantと全runtime/実editorのbarrier、generation再確認、quit authority |

## 実editorの契約

opt-inはpanelの独立したsubmit delegateを使い、legacy `message_submitted` signalとlegacy
history追加/strip/clearを経由しない。raw本文、実revision、exact activation/selectionを捕捉し、
送信前にintentを保持する。submitのreturn lossは`intent.receipt`から回収し、progressから再submitしない。
再入送信は外側操作に合流し、その間の新revisionはeditorに残る。

clearはcanonical ACCEPTED receiptをInput ownerにackした後、captured submission/revision/本文と
現在editor値、exact activation/selectionがすべて一致する場合だけ行う。後着ack、同本文への再編集、
ack中の会話切替や新入力は現在値を消さない。native clearのreturn lossは実revisionとcanonical receiptで
再観測する。invalid/oversize/UNBOUND/非READY/rejected/draftはclearしない。

ackのreturn lossは `admission.acknowledged(exact_receipt)` の正のcustody factから回収する。
draft再送は元intentを先に保持し、再入でeditor revisionが変わっても `resubmission` のcanonical
receiptを回収する。新revisionをclearせず、受理ackの責任も取り残さない。

未受理draftの編集は元selection/activationに固定した `draft_only` 更新であり、保存完了やackで
昇格しない。再送は明示sendだけが `resubmit_draft()` に進む。会話切替で旧draftやheld本文を
新会話へ自動転用・discardしない。無効な編集も実editorに保持し、旧ownerの未解決本文は残る。
保存依存、TurnId発行、初回/terminal保存、retry、semantic policyは既存ownerが判断する。

Bridgeの50ms progressは通知喪失後もcanonical final/previewを回収する。描画失敗と本文ackを
同一視せず、exact finalのnative描画完了前にSpeech/presentation ackを進めない。Speechのvoiceは
accepted planからsnapshotを渡し、既存Product Speech/Session/source provenanceが再検証する。

## Qt寿命とshutdown

GUI threadで生成し、parent/強参照を保持する。会話選択modal callbackの実行frameも
Chat barrierに数え、dialog中のshutdownで
Qt ownerを先に破棄しない。shutdown開始時にInput/Bridge/editorのadmissionを
閉鎖する。editorにある未送信、invalid、oversize、未選択本文もwindowのChat barrierに含める。
shutdown時の本文は別に保持し、遅いprogrammatic edit/clearでも消さない。closed editorに
後着した非空値も実revisionとともに保持し、その後のprogrammatic replace/clearで失わない。
draft/未保存recipient/未受領ackが残ればBLOCKEDでownerを維持する。
正常終了のdiscard/追加保存/recovery policyは未実装。

participantはBridge→Input→Adapter→Coreの唯一driverとなり、既存のclose-jobとstorage QThreadの
physical return、executor receipt/observer/pool/runnable、Speech/TTS/Playback/source/WAV、Session/
RuntimeをAppCloseへ合成する。editor ack回収timerは同じreceiptだけを回収し、新しいrequestは作らない。

AppCloseのoptional `finalize_qt(still_ready)` は全barrierとgeneration、authorize/close callbackを
確認した後にだけ呼ぶ。ProductCompositionはexact editor delegate/callbackを解消し、windowと
子panel/Bridge/editor/timer/runner/Speech/participantをowner threadで `deleteLater()` する。
storeの `dispose_qt_resources()` もphysical close/全handoff完了後に、storage owner自身が同じ
Qt owner threadでQThread wrapperを回収する。当該objectのDeferredDeleteだけを配送し、
native destructionを確認する。物理未完ownerの
強制破棄や一般event pumpingには使わない。前後に最新barrierを再確認し、return lossは同じwrapperの
validityから回収する。late blockerならquitしない。描画ownerを破棄した後のbarrierは保持したPython
owner observationで読む。TTSのQProcess等のnative観測対象はこの再確認中まだ保持する。

quit直前の最終再確認後、`aboutToQuit` のowner-thread tailで既に物理終了したTTS/AudioPlayer/
SessionManager/Orchestrator/activation/AppClose/rootもDeferredDeleteし、event loop終了前に破棄を
確認する。AppCloseのQt singleShotはQObject context付きで、native ownerより長くcallbackが残らない。
既存責任によるBLOCKEDではfinalizerへ進まず、native UIと本文を保持する。editorの閉鎖済み
読取monitorはnative破棄callbackまで維持し、その後Qtが自動disconnectする。破棄callbackで
late本文が発生した場合は本文をPython ownerへ保持しquitを撤回する。既に破棄したviewの
再構築やlate本文のdiscardは行わず、安全なBLOCKEDを維持する。

## 検証と有効化の前提

`tests/test_product_composition.py` は実MainWindow/ChatPanel、Qt event loop/専有executor、mock
provider、temporary SQLite、fake TTSで、明示選択からraw入力保存/final描画/Speech、initial前の
worker/snapshot不在、held/draftと明示再送、切替の元保存先、ack/revision再入、通知/return loss、
描画失敗、Qt destruction thread、physical closeとAppClose最終barrier、BLOCKED保持を検証する。
既存Binding/Input/Persistence/Bridge/Speech/AppClose回帰とexact HEAD全件pytestも実施する。

default有効化にはstore配置/startup方針、会話選択/create UX、未保存本文とUNKNOWN/inspectionの
承認済みconsent/recovery/終了方針がなお必要。今回のopt-inはこれらを決定しない。
実OpenAI/GPU/TTS/audio smoke、process death後の復元、永久障害時のbounded exitは検証・保証しない。
