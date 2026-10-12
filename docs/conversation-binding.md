# 製品 Conversation binding

`ConversationBindingOwner` は明示 open の検証と、accepted exact Chat request への保存先固定を担う。`MainWindow` は optional な `conversation_store=` 注入時だけこの owner を作る。default composition の通常送信は既存の legacy worker 経路であり、保存付き送信は disabled のままである。

本 slice は ADR-0001〜0006 の identity、authority、semantic winner、物理所有権を維持する実装である。新しい UI 操作方針、自動 create/open/resume、held/draft、WAIT_PREDECESSOR_STORAGE、UI/Speech final 本文 handoff は導入しない。

## 保存先と request の契約

1. `ConversationStore.read_conversation(ConversationId)` は READY の単一 storage owner に metadata read を受理する。所有 QThread の read transaction 内で現在の store metadata と対象 row の domain を検証する。戻り値 `ConversationReadSubmission` と `ConversationRead` は store ID、owner session、read ID、対象 ID を相関する。Conversation 不在と DELETED を区別し、本文・history・runtime handle を渡さない。
2. `ConversationBindingOwner.open(id, character_id=...)` は旧選択と旧 binding の fence を先に失効させ、新しい load 世代を捕捉する。`advance()` は自身が保持した exact Future を nonblocking に回収する。通知 payload を成功の根拠にせず、stale な結果は現在 selection に投影しない。
3. 現世代の完全一致 read、現在 READY の同一 store/session、検証済み LIVE、完全一致 CharacterId からだけ immutable `ConversationSelection` を公開する。不在、DELETED、不一致、非 READY、失敗は selection を公開しない。selection は runtime authority を与えない。
4. registry の `accept(..., conversation_selection=selection)` は選択 token を exact request の受理時に捕捉する。`bind(request, selection)` はその同じ token、registry の exact 登録、captured activation/admission、現在 selection と READY store/session を保護境界で再確認する。coordinator の callback-capable check の後にも再検証する。
5. `ConversationRequestBinding` は exact request（その immutable activation を含む）、exact selection、ConversationId/CharacterId、store object/ID/session、exact `ChatExecutionFence` を固定する。同じ live request/token の duplicate bind は同じ binding を返す。別 token、別 owner、失効後の再 bind は拒否する。binding は request に残るので、選択切替・cancel・registry release 後も同じ request を別保存先へ再利用できない。同じ文字列 request ID の新しい exact request は独立した fence を持つ。

product fence は selection owner と同じ coordination RLock を共有する。adapter の順序は adapter → selection/fence → registry → control/global gate → core → storage → exact admission。registry の受理時 coordinator observation は registry lock の外で行い、pure commit は registry/exact admission により fresh に再検証する。entry callback からの selection 再入で owner/fence/registry lock の逆転を作らない。guard 内では local identity 検証と publication のみを行い、provider、UI callback、create、SQL write を呼ばない。Python private slot の外部書換えに対する security isolation ではない。

## 製品側の入口

| API | 責任 |
|---|---|
| `MainWindow(..., conversation_store=store)` | 明示的に supplied された store に binding owner を接続する。store start/create/close は実行しない。 |
| `window.open_conversation(id, character_id=...)` | 明示 open。owner の fence 後、既存 exact Chat/Speech を既存停止・回収経路へ接続する。50ms Qt progress で load を回収する。 |
| `window.conversation_binding.selection` | 現在の検証済み token。LOADING、不在、DELETED、不一致、非 READY では `None`。 |
| `window.accept_conversation_request(selection, request_id=...)` | 現在の product activation で exact request を受理し、その捕捉済み token に bind するだけ。入力、TurnId、ticket、worker、provider、Speech は作らない。失敗時は自身の exact request 登録だけを release する。 |
| `owner.cancel(binding)` / `cancel_load(load)` / `clear()` | 保存先を変更せず、一方向に失効する。未完 read は回収まで保持する。 |
| `owner.begin_shutdown()` / `observe()` | 新 open/bind を閉鎖し、fence と本文なしの load/binding/generation observation を維持する。 |

binding API の受理は Turn 準備や held request の実装ではない。独立した [Input admission / held-draft](input-admission.md) が入力の正式受理・保存依存・未保存本文を所有する。受理した binding を使わず終了する caller は cancel と exact registry release を行う。adapter へ handoff した request の registry release と物理 retirement は従来どおり adapter が所有する。owner は registry release 後の補助参照を `advance()` で回収する。

create の command/ID/時刻/receipt/retry は既存の明示 create 操作 owner の責任である。binding owner は create を発行せず、create receipt だけで選択を検証済みとしない。create 完了後も独立した明示 open を要する。UNBOUND/孤立 namespace の read 自体は可能だが、active CharacterId に完全一致する exact request がなければ bind は成立しない。

会話変更だけでは `CharacterSession`、Runtime、LoRA、activation を交換しない。character/activation の変更は既存 coordinator に従い、MainWindow は旧 selection を clear する。履歴 read から provider/TTS/Speech/playback を始めない。

MainWindow の会話切替は、Chat record の回収後も Speech owner が保持する旧 exact interaction を停止対象に含める。callback-capable な metadata read の前に `AssistantSpeechPipeline.fence_interactions()` で旧 Speech と開始途中の begin を失効させる。この段階ではサービス呼出しや signal を行わず、TTS request、再生 item、未再生 output の exact cancellation operation を Speech 内に保持する。binding owner の fence 後に捕捉済み旧 Chat の停止と `drive_cancellations()` を進める。read/停止 callback から開始された新 Chat/Speech を、外側の停止対象に追加しない。

TTS 生成待ち、再生待ち、再生中の旧 Speech は同じ既存 cleanup 経路で停止する。後着の旧 TTS output は再生せず exact discard へ送る。handoff 失敗や遅延生成完了で cancellation が残る間は、metadata load 回収後も50ms Qt progress を継続して同じ責任を再駆動する。cancel の再入は実行中の exact operation を再駆動せず保持する。論理停止や cancellation の解消は、TTS 実完了・再生 source/WAV の物理解放を代替しない。それらは既存 Speech/Playback owner と AppClose barrier に残る。

## Adapter への明示 handoff

独立 adapter の `prepare_bound(binding, submission, predecessor_resolved=True, ...)` は caller が保存準備を明示した場合の入口である。binding の現在性と同じ preparation store/registry を確認し、既存 `prepare()` に捕捉済み Conversation/fence を渡す。core の initial 保存、original history/snapshot、provider-entry、semantic claim、terminal 保存、retry は再実装しない。

product binding を持つ request に raw `prepare()` を使っても、別 Conversation object、別 fence、別 store/registry を渡すことはできない。受理時に selection を捕捉したが未 bind の request も拒否する。standalone fixture/caller の従来 API は維持する。

会話切替/cancel の fence は既存 adapter の provider-entry lock と順序付ける。stop が先なら entry 不可、entry が先なら協調停止と従来の物理回収を行う。typed cause は `conversation_switched` / `character_switched` / `user_cancelled`、binding shutdown は `app_shutdown` へ接続する。既決 semantic winner は変えない。後着 storage/provider completion は捕捉済み元 Conversation にだけ適用し、現在選択から保存先を再取得しない。

default `MainWindow` の通常送信から `prepare_bound()` は呼ばない。optional storeだけの注入でも保存送信は有効化しない。[製品opt-in composition](product-composition.md)では、別途明示した構成だけにInput/editor/Bridge/AppCloseを接続する。predecessor、final handoff、保存責任は既存ownerに残す。

## Shutdown と検証範囲

Navigationからの`open/clear`は任意の`expected: BindingNavigationState`を受け付け、Owner lock内で
実generation/load/selection/shutdownとの一致を検証する。MainWindowのopenはcleanup帰還のexact
clear identityを期待値に使い、cleanup callbackで設置された最新Bindingを上書きしない。
このsnapshotは不活性な更新前提であり、request/selection authorityや本文所有権を増やさない。

cancel/clear/shutdown は accepted read Future を cancel/drop せず、stale completion を回収する。MainWindow の Chat quiescence はその pending load を含む。binding observation の settled は metadata の回収と失効だけの証拠であり、storage QThread の実帰還、Chat executor receipt、ticket 解消の代替ではない。

read job は既存 `ConversationStore.observe()` の queue/active physical work に含まれる。store/adapter を使う composition は従来の `PersistenceShutdownParticipant` と AppClose barrier にも接続する必要がある。binding owner と MainWindow は supplied store の physical close を所有しない。shutdown 後の late read から選択や実行を復活させない。

`tests/test_conversation_binding.py` は同一 CharacterId の会話切替、stale/duplicate completion、store/session/read/target identity、不在/DELETED/破損、request ID 再利用、coordinator 再入、cancel/shutdown、実 SQLite の read/physical close、bound adapter の元保存先への terminal、default legacy sending を検証する。実 OpenAI API、GPU/TTS、upstream write は用いない。R2 delete/recovery policy や実 UI の保存付き送信の完成を証明する slice ではない。

[Speech lifecycle 回帰](../tests/test_conversation_speech_lifecycle.py) は Astra の4再現ケースと Chat 回収前の対照、実 MainWindow constructor の遅延 TTS/再生停止、metadata/TTS/Playback callback 再入、開始途中の失効、連続切替、cleanup failure の再駆動、同一 Session/Runtime の維持、TTS/source の物理責任を待つ AppClose を検証する。
