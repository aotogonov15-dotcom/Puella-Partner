# 新しいサブConversationの明示作成

明示`--persistent`の「画面 → 新しいサブConversationを作成」と、保存済みConversation一覧の
同名ボタンから、現在Characterの独立した会話を作成する。初回main作成と通常Character選択後のmain再開は維持する。
会話がREADYになる前や、Character準備・metadata/history・表示・Settings確認・終了の途中では作成を受け付けない。
一覧の古い表示tokenから別Characterへ作成を転用しない。ID入力による既存openも維持する。
一覧から作成を受け付けた場合は一覧を閉じる。未保存内容などで拒否した場合は一覧と現在の会話を保持する。

## 保存と選択

- 空で未送信のConversationも明示作成の時点でC1Bの独立transactionへ保存する。初回送信まで遅延しない。
  `uuid4`の正規ConversationId、現在のexact CharacterId、作成時刻を一度だけ捕捉し、既存初期title「新しい会話」を使う。
  空会話にはTurn、ticket、provider/Speech/TTS実行を作らない。
- main対応表の予約・更新はしない。main、各sub、別Characterの履歴とcontextは既存identityで分離する。
  role/memory mode/創作会話のschemaや抽象化は追加しない。同名の行は完全なIDとtooltipで区別できる。
  main対応を失った既存会話を一覧から開いた場合も、sub作成によるmain昇格・main自動作成はしない。
- COMMITTED/CONFIRMED/LIVEとexact store/session/attempt/commandのreceiptを確認した後も、通常のmetadata open、
  history read、native表示、Settings remember、view confirmationが揃うまでREADYにしない。
  成功時のlast Conversationだけは既存rememberで保存する。起動先「前回開いたConversation」もsubを扱える。
- 保存された空会話は正常AppClose・別process起動後にも一覧から開ける。Characterの通常選択ではmainに戻る。

## 拒否、失敗、非同期

`create_sub`は既存UnsavedDataUXのnavigation checkpoint、clear後の再検証、exact Activation再利用を通す。
未保存editor/draft/held、Chat/初回・terminal保存中、FAILED/UNKNOWN等の責任があれば作成・切替を拒否し、
本文とrevisionを保持する。拒否時はIDやDB行を作らず、責任解消後の自動作成・切替も予約しない。
clear callback中の入力変更・別navigation・終了もwrite前に検出する。

受付後は既存Startup `_jobs`がcommand/Future/receiptを所有する。`creating`中の重複操作は新しいIDや
physical writeを作らない。API return loss時は保持済み結果を回収し、writeを再submitしない。
受付を確定できず結果も未回収なら、既存createと同じくcommandと終了責任を保持し、成功・noncommit・安全終了を推定しない。
これは自動retryやtimeoutによる破棄を導入するものではない。

確定noncommit・receipt不一致・UNKNOWNでは自動作成・別会話へのfallbackをしない。元IDを保持し、
既存の明示復帰は同じIDへのread/openだけとする。不在はエラーとなる。別の保存済み会話は一覧から明示選択できる。
UNKNOWNではStoreの既存fail-closed／物理settlementに従い、新しいwriteを行わない。

COMMIT済みの行は、後続open/render/rememberの失敗や画面移動で削除しない。明示作成した空のLIVE会話として
一覧に残り、再検証して開ける。作成中にhome／別Characterへ移動した場合も受けたwriteは回収するが、
stale completionから旧会話へ切り替えない。作成中に新たな未保存入力が現れた場合は、open前のcheckpointで
誤切替を止め、元会話と入力の既存復帰経路へ戻す。自動送信や本文の別会話への付替えはしない。

新しい保存owner/thread/barrierは追加しない。AppCloseは既存Startup job、Store queue/active work、
Settings worker、Chat/Speech/Playbackの各物理責任を待つ。close後のcreateやlate callbackからREADYを復活させない。
Chat Stop、受理時の保存先固定、stale provider/Speech callbackのfence、default persistence OFFは維持する。

## 検証と独立レビューへの入口

`tests/test_sub_conversation.py`は実MainWindow/Qtと一時SQLite/INI、Fake providerで、UIの両入口、
空会話、独立context、main維持、他Character分離、二重操作、未保存入力・Chat/保存中の拒否とStop、
clear再入、create中のnavigation/input/AppClose、return loss、noncommit/UNKNOWN、receipt不一致、
READYの各段階、COMMIT後の表示失敗からの一覧再開を確認する。

`tests/test_sub_conversation_exec.py`と`sub_conversation_exec_probe.py`は実`app.exec()`で、
UIからmain＋空sub＋送信済みsubを作り、保存→正常AppClose→別PID起動→両subの一覧再開→
original contextを使った追加送信→main再選択→正常終了を確認する。全graph native破棄とStore/Settingsの
物理closeを観測する。SDK/model importとnetworkを禁止し、実ユーザーSQLite/HKCU、実TTS/GPU/APIは使わない。

独立レビューでは、作成前checkpoint、stale一覧token、COMMIT後の別open、結果のexact identity、
未保存入力の発生時点、stale create completionとAppCloseの責任回収を重点に読むこと。
既存の[一覧選択の検証限界](conversation-list-selection.md)にあるclipboard FAIL/UNKNOWN、
Qt native abortの原因UNKNOWN、continuous full suite未確認、実TTS未検証は解消済みとしない。

## 2026-10-19 Task記録

Task: New Sub-Conversation Creation。基点HEAD/main/origin/mainは
`c2ec7ebdf27c94e4dc7bad6ad32b0525e97623bb`。専用branchは`codex/new-sub-conversation`。
開始helperはPASS、tracked差分なし、untrackedは保護manifestのみ。
推奨Model/EffortはGPT-6.1 Sol / High、実行設定のexact metadataは取得できず未確認。
開始共有7-day Usageは43%使用。Task単独の消費量を示す値ではない。

保護manifestのSHA-256は`CB72D09DFCC8F69AD0EEBD0C559BCDE2BD473AA885E67A631B8B8CB9787F5604`。
保留branch `codex/stage-c-native-worker-feasibility`は`1278bf7f7a8dd61453b483dec698794e6b3e1a09`。
既存ログ・ACL/cache・モデル資産・upstream・依存環境・実ユーザーDB/HKCUは変更しない。
検証は既存Windows VerificationHostを使い、各runに専用basetemp、TEMP/TMPは
`outputs/sub-conversation-20261019/temp`。ログはignored `outputs/stage-c-p2-correction/sub-conversation-*`に残す。

変更ファイルは10件。

- 実装: `app/services/persistent_startup.py`、`app/widgets/conversation_list.py`
- 検証: `tests/test_sub_conversation.py`、`tests/test_sub_conversation_exec.py`、
  `tests/sub_conversation_exec_probe.py`、`tests/test_conversation_list.py`
- 文書: `README.md`、`docs/architecture.md`、`docs/conversation-list-selection.md`、本書

### 実行結果

| run（ログdirectory末尾） | 結果 |
|---|---|
| `sub-conversation-focused1` | 初回新規20 PASS、26.19秒。 |
| `sub-conversation-focused2` | 広い回帰186 PASS / 2 FAIL、306.25秒。失敗は既存一覧のrender fault wrapperが新しい`can_create`引数を転送しないため。 |
| `sub-conversation-focused3` | wrapper補正・receipt/READY検証補強後の新規29件＋別PID E2E＋一覧30件、60 PASS、73.96秒。 |
| `sub-conversation-related1` | 1,209 PASS / 5 SKIP / 1 FAIL、234.42秒。下記の既知Qt root症状を再観測。 |
| `sub-conversation-focused4` | 最終コード。作成受付後の一覧close UXも含む上記60件がPASS、76.53秒。 |

focused2のwrapperは`*args, **kwargs`をそのまま元関数へ渡すよう修正した。
再入・return loss・最新一覧維持・実際の選択に関するassertion、timeoutは弱めていない。
focused3/4で同じ2 caseが通過した。失敗runのログもそのまま保持する。各runは重複を含み、合算してunique coverageとはしない。

related1はStorage create/initial/terminalとadmission/dequeue/retirement、Binding/Speech lifecycle、
AppClose、Input/held-draftとshutdown、Bridge/Product composition/実exec、MainWindow/Widgets、
未保存本文UXを対象とした。最後の一覧close UX補正前に起動したrunであり、その補正はfocused4で確認した。
FAILは`test_production_root_has_fixed_identity_across_qt_organization_change`の
`unexpected Qt app-data layout`。既存一覧Taskでも同じtest／原因が記録されており、今回はrootの
validationやtestを変更していない。環境修正で回避せずFAILを残すため、関連回帰判定はPARTIAL。
SKIPはjunction作成WinError 5が2件、initial-only reservation/historyに該当しないparameterが3件。
Windows clipboardは今回実行していない。元FAILのbaseline分類UNKNOWNは維持し、免責や解消を主張しない。

全5 runでhostのroot physical return、Job active process 0、host errorなし、observation error 0、
observer error 0を確認した。失敗runのOS帰還を製品正常終了と読み替えない。
focused4の製品E2EはPID 240 → 6308。同じ3 IDを復元し、空subのTurn 0件、送信済みsubの
SUCCEEDED 1件→2件、mainへの混入なし、両processで`app.exec()`帰還と全native破棄、
Store/Settings物理closeを確認した。完全なIDが見える一覧画像も目視確認した。

完了前の共有7-day Usageは44%使用（開始43%）。共有枠の変化でありTask単独消費量とは断定しない。
End Usageは最終回答でも取得値を報告する。実行Model/Effortのexact設定は未確認。
Outcome: 実装・自己検証完了、local commit対象。新機能focusedはPASS、関連回帰PARTIAL、独立レビュー待ち。
`git diff --check`はPASS。merge/push/branch削除、実OpenAI API/GPU/TTS、依存環境変更は行っていない。
Continuous full suiteはNOT RUN。既知native abortの原因UNKNOWNと過去失敗履歴は維持する。

**Review Handoff（Astra / High）:** 新機能は自己レビュー上提出可。独立レビュー・統合可否の判定は未実施。
今回の新しいblocking findingは自己検証で未検出。既知環境FAIL/clipboard UNKNOWNは残る。
重点は`create_sub`のcheckpointとclear再入、一覧tokenの再検証、C1B command/receiptのexact identity、
空行のCOMMITとREADYの分離、create中の新しい入力・別Character・AppClose、結果回収と物理責任である。
必要な回帰は新規29件＋別process E2E、既存一覧30件に加え、変更に応じてStartup/Navigation/Stopと
Storage/Binding/Input/AppCloseを選ぶこと。owner変更やrace/state-machineの追加は不要だった。
