# 保存済みConversation一覧と選択

明示`--persistent`製品経路の「画面 → 保存済みConversation一覧…」から、選択中Characterの
保存済み会話を開ける。一覧は非modalの読み取り専用dialogで、タイトル、メインチャット／現在の会話、
更新日時、完全なConversation IDを表示する。同名の会話もIDで区別でき、IDのtooltipも利用できる。
従来のID入力は「Conversation IDで開く…」として維持する。

Character選択後は従来どおり対応するメインチャットへ進む。初回mainは明示作成する。
main対応を失った既存会話を一覧から開くことはできるが、main昇格やmain対応表の更新はしない。
アプリ全体の起動先設定とdefault persistence OFFは変更しない。

## 読み取りと表示

既存`ConversationStore`の専用QThread／product read queueを再利用する。
`read_product_conversation_list`は同じread transactionでstore metadataと各行のdomainを検証し、
exact CharacterIdのLIVE行だけを`updated_at_us DESC, created_at_us DESC, conversation_id ASC (binary)`で返す。
`ConversationListRead`はstore/session/read/Characterの照合情報と、本文を含まないimmutable summaryを持つ。
既存のtombstone込みcatalogue APIと履歴APIは維持する。schema、write、Storage ownerは追加しない。

`ProductReadSubmission`のread種別も受理時に照合する。Futureはsubmit前に既存Startup jobへ保持し、
受付後のreturn lossでも同じreadを回収する。read失敗は一覧内で表示し、明示再読み込みが可能。
現在のChat/history/editor/selection/READYを一覧readの失敗だけで破棄しない。
一覧表示・更新・閉じる操作からConversationやSettingsへ書き込まない。

表示tokenは既存Navigation世代、Binding状態、exact Activationに固定する。
Character準備・metadata/history読込中は一覧を開かない。Character／会話変更、close、dialogを閉じた後の
stale結果は回収だけ行う。古い表示の選択通知はtokenで拒否し、新しい一覧も上書きしない。
読込中・空一覧・エラーでは会話を選択できず、不正／未掲載IDも拒否する。
Conversationを開く処理が失敗した後も、Store/Settingsと現在CharacterのActivationが有効なら
一覧を開き直して別の保存済み会話を選択できる。Character切替・読込・終了の途中は受付を閉じる。

## 選択と既存安全契約

選択は既存`open_saved(ConversationRef)`へ接続する。rowはauthorityではない。
既存UnsavedDataUXのnavigation checkpointと、その後の再検証を通るため、進行中Chat、
保存待ち、未保存editor/draft/held、FAILED/UNKNOWN等の責任が残れば切替を拒否して本文を保持する。
拒否した切替の自動予約・後続実行はしない。責任解消後、ユーザーが再び選択する。

安全な選択後も、既存Binding metadata open、LIVE/Character/store/session検証、履歴read、
native render、Settings remember確認と既存view confirmationが揃うまでREADYにならない。
一覧の後に対象が利用不能になっていれば、そのopenが失敗し別会話へfallbackしない。
same CharacterのActivation/Session/Runtime再利用、accepted interactionの保存先固定、旧callback fence、
Stop、SUCCEEDED/COMMITTED・FAILED・UNKNOWN、AppCloseの契約は既存ownerが継続して所有する。

一覧readもStartupの既存`_jobs`とStoreのqueue/active workへ入り、AppCloseは受付済みreadと
Settings/Chat/Speech/Playback等の物理責任を待つ。dialogはwindowのQt childとして既存compositionが破棄する。
新しい保存owner、thread、終了barrierは追加しない。

## 検証と引継ぎ

恒久回帰は`tests/test_conversation_list.py`、実`app.exec()`の別process再開は
`tests/test_conversation_list_exec.py`と`conversation_list_exec_probe.py`。
一時SQLite/INI、Fake provider、出力を持たないAudioPlayerを使い、実SDK/model importとnetworkを禁止する。
実ユーザーDB/HKCU、GPU、実TTS、実Playbackは使用しない。

独立レビュー対象はlist readのexact identity／順序／非変更性、Startupのstale tokenとjob回収、
native表示完了前の選択拒否、既存navigation barrierへの接続、close中のread回収である。
重要な保存・所有権・終了契約の改訂は不要だった。独立レビュー・main統合・pushはこのTaskで実施しない。

## 2026-10-19 Task記録

Task: Conversation List & Selection。基点main/HEAD/origin/mainは
`6d7a4c834d26549946c315cd94c96b5b0547f42e`、feature branchは
`codex/conversation-list-selection`。開始helperはPASS、tracked差分なし、
untrackedは保護manifestのみ。開始共有7-day Usageは38%使用。
推奨指定はGPT-6.1 Sol / High。実行Model/Effortの設定値は取得可能なmetadataに無く未確認。
2026-10-17方針の独立した原文は本Taskの添付・repository内に無く、ユーザーが明示した
品質・安定性・保守性・拡張性、AGENTS.mdと現在承認済みarchitecture/ADRに従った。

実行証拠はignored `outputs/stage-c-p2-correction/conversation-list-*`。
既存cache/ACLは変更せず、各runに新規basetemp、subprocessのTEMP/TMPに
`outputs/cl-temp`を指定した。既存Windows VerificationHostのJobでSDK/model importとnetworkを禁止し、
rootの実帰還とJob active process数を観測する。最初の23件だけは通常pytestで実行した。

| run | 結果 |
|---|---|
| 新規初回 `focused1.log` | 23 PASS、27.28秒。実Qt fixtureの正式AppClose/worker/native回収を確認。 |
| `conversation-list-focused1` | 181 PASS / 2 FAIL、271.74秒。新規E2Eの行順の誤期待と既存Windows clipboard検証。 |
| `conversation-list-focused2` | 補強後の新規30件＋別PID E2Eが31 PASS、39.74秒。 |
| `conversation-list-baseline` | main基点の隔離archiveで既存2 FAILを再現、4.67秒。Windows clipboardとQt production app-data root。 |
| `conversation-list-related1` | 1,099 PASS / 5 SKIP / 1 FAIL、198.63秒。Storage/Binding/ownership/create/initial/terminal、AppClose/Input shutdown、Conversation Speech、Product composition/exec、Widgets/MainWindow/legacy、Bridge。FAILは基点と同じQt app-data root。 |
| `conversation-list-focused3` | 189 PASS / 1 FAIL、275.08秒。新規＋Persistent startup/exec、Navigation state/failure/copy、Stop UI/reentry。FAILは基点と同じWindows clipboard。 |
| `conversation-list-focused4` | 最終コードの新規30件＋別PID E2Eが31 PASS、37.28秒。open失敗後に一覧から別会話を選ぶ入口も補強・確認。 |

初回E2Eの誤期待は、追加入力で更新日時が進んだ会話も同じ行順のままだと要求したもの。
表示集合の一致と、再開時には更新されたsubが先頭になることを確認するassertionへ修正した。
製品の並び順は承認済みarchitectureどおりで、製品側の変更でtestへ合わせていない。
既存Windows clipboardの原文UTF-8転送検証、sandbox内Qt GenericDataLocationの
production layout検証は基点でも失敗する。assertion/timeout/skipを弱めず記録を保持する。
relatedのSKIPはjunction作成のWinError 5が2件と、既存のinitial-only reservation/historyに
該当しないparameterが3件。従来報告のjunction 2件・hardlink 1件の「既存3 SKIP」と同じ集合ではなく、
今回のrunで実際に観測した5件として区別する。

focused4のcreate PID 42388 → resume PID 35472で、同じsubを一覧から選択し、保存履歴と
original contextを復元して追加入力した。subのSUCCEEDEDが1件→2件になり、main／別Characterへの
保存混入なし。両processでapp.exec()帰還、Store/Settingsの物理close、全graph nativeの破棄を確認した。
会話の表示だけではFake providerも音声も開始せず、Character再選択はmainへ戻った。
最終一覧の画像も目視確認した。

上記VerificationHostの全run（失敗runを含む）はroot物理帰還、Job active process 0、
host errorなし、observation error 0。observer自身もerror 0。各runの件数は重複を含み、
unique coverage件数として加算しない。完了前の共有7-day Usageは40%使用。
開始38%との差は共有枠の変化であり、Task単独の消費量ではない。

保護manifestのSHA-256は開始時と同じ
`CB72D09DFCC8F69AD0EEBD0C559BCDE2BD473AA885E67A631B8B8CB9787F5604`で、untrackedを維持する。
Native Worker保留branchは`1278bf7f7a8dd61453b483dec698794e6b3e1a09`。
既存診断ログ、モデル資産、notice、アクセス不可cache/ACL、upstream、依存環境、実ユーザーDB/HKCUは変更しない。

変更ファイルは次の10件。

- 実装: `app/models/conversation_binding.py`、`app/services/conversation_store.py`、
  `app/services/persistent_startup.py`、`app/widgets/conversation_list.py`
- 検証: `tests/test_conversation_list.py`、`tests/test_conversation_list_exec.py`、
  `tests/conversation_list_exec_probe.py`
- 文書: `README.md`、`docs/architecture.md`、`docs/conversation-list-selection.md`

自己レビュー判定: 新規blocking問題なし、独立レビューへ提出可。関連回帰は既存の2 failureと
SKIPを残すためPARTIALとする。独立レビューでは前述のread identity、stale UI token、
既存preflightへの接続、read/close物理回収を実コードと回帰から評価すること。

既知Qt native abortの根因UNKNOWN、過去FAIL/TIMEOUT、既存3 SKIP、通し全件未確認の履歴は維持する。
本Taskで実SDK/modelをimportする全件実行は行わず、Continuous full suiteはNOT RUN。
実GPU/TTS/OpenAIは0/0/0、実Playbackも未使用。default persistence OFFを維持する。
