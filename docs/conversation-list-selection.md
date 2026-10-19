# 保存済みConversation一覧と選択

明示`--persistent`製品経路の「画面 → 保存済みConversation一覧…」から、選択中Characterの
保存済み会話を開ける。一覧は非modalのdialogで、タイトル、メインチャット／サブConversation／現在の会話、
更新日時、完全なConversation IDを表示する。同名の会話もIDで区別でき、IDのtooltipも利用できる。
従来のID入力は「Conversation IDで開く…」として維持する。
READYの会話からは[新しいサブConversationの明示作成](new-sub-conversation.md)も要求できる。
表示tokenは作成権限ではなく、既存navigation preflightとC1B createを通る。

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

focused／relatedの実行証拠はignored `outputs/stage-c-p2-correction/conversation-list-*`。
初回23件は`outputs/conversation-list-20261019/focused1.log`、元baselineは
`outputs/conversation-list-20261019/main-baseline/outputs/stage-c-p2-correction/conversation-list-baseline/`。
baselineは隔離archiveをcwdとして実行したため、repository直下の同名pathには存在しない。
既存cache/ACLは変更せず、各runに新規basetemp、subprocessのTEMP/TMPに
`outputs/cl-temp`を指定した。既存Windows VerificationHostのJobでSDK/model importとnetworkを禁止し、
rootの実帰還とJob active process数を観測する。最初の23件だけは通常pytestで実行した。

| run | 結果 |
|---|---|
| 新規初回 `focused1.log` | 23 PASS、27.28秒。実Qt fixtureの正式AppClose/worker/native回収を確認。 |
| `conversation-list-focused1` | 181 PASS / 2 FAIL、271.74秒。新規E2Eの行順の誤期待とWindows clipboard検証。clipboardのbaseline分類はUNKNOWN（下記訂正参照）。 |
| `conversation-list-focused2` | 補強後の新規30件＋別PID E2Eが31 PASS、39.74秒。 |
| `conversation-list-baseline` | main基点の隔離archiveで2 FAIL、4.67秒。同じclipboard testとQt production app-data rootが失敗。clipboardの内部tracebackは省略されており、元focusedと同一症状の再現とは認定しない。正しい証拠pathは上記。 |
| `conversation-list-related1` | 1,099 PASS / 5 SKIP / 1 FAIL、198.63秒。Storage/Binding/ownership/create/initial/terminal、AppClose/Input shutdown、Conversation Speech、Product composition/exec、Widgets/MainWindow/legacy、Bridge。FAILは基点と同じQt app-data root。 |
| `conversation-list-focused3` | 189 PASS / 1 FAIL、275.08秒。新規＋Persistent startup/exec、Navigation state/failure/copy、Stop UI/reentry。Windows clipboardがFAIL。元症状のbaseline分類はUNKNOWN。 |
| `conversation-list-focused4` | 最終コードの新規30件＋別PID E2Eが31 PASS、37.28秒。open失敗後に一覧から別会話を選ぶ入口も補強・確認。 |

初回E2Eの誤期待は、追加入力で更新日時が進んだ会話も同じ行順のままだと要求したもの。
表示集合の一致と、再開時には更新されたsubが先頭になることを確認するassertionへ修正した。
製品の並び順は承認済みarchitectureどおりで、製品側の変更でtestへ合わせていない。
Windows clipboardは同じtest名が基点でも失敗したが、元focusedと同じ失敗症状かは未証明。
sandbox内Qt GenericDataLocationのproduction layout検証は基点でも同じ原因で失敗する。
clipboardの標準text比較と、その後の原文UTF-8／native text転送検証を混同しない。
assertion/timeout/skipを弱めず記録を保持する。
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

実装時の自己レビュー判定は独立レビューへ提出可だったが、後続Astraの証拠P2は
BLOCKED / NOT_READY。clipboardを既存failureとした分類は取り下げ、UNKNOWNへ訂正する。
関連回帰はFAILとSKIPを残すためPARTIALとする。独立レビューでは前述のread identity、stale UI token、
既存preflightへの接続、read/close物理回収を実コードと回帰から評価すること。

既知Qt native abortの根因UNKNOWN、過去FAIL/TIMEOUT、既存3 SKIP、通し全件未確認の履歴は維持する。
本Taskで実SDK/modelをimportする全件実行は行わず、Continuous full suiteはNOT RUN。
実GPU/TTS/OpenAIは0/0/0、実Playbackも未使用。default persistence OFFを維持する。

## 2026-10-19 Clipboard Baseline Evidence Correction

最終分類: **UNKNOWN**。元FAILがbaselineでも成立することも、feature固有であることも未証明。
Astraの**BLOCKED / NOT_READY**を維持する。本訂正は証拠の所在と主張の範囲を正すもので、
P2解消やREADYを宣言しない。製品コード・テスト・assertionは変更していない。

対象featureは`codex/conversation-list-selection`、調査開始HEADは
`9df33f133891d6fc2d196b7f76810320b976b630`、base/main/origin/mainは
`6d7a4c834d26549946c315cd94c96b5b0547f42e`で一致した。
AGENTS.mdと現在承認済みarchitecture／ADRを適用した。
2026-10-17開発方針の独立した原文は、本Task添付・repository文書から参照できず、所在は**UNKNOWN**。
本指示とAGENTS.mdの明示条件を維持した。

### 回収できた証拠と限界

以下のpathはrepository rootからの相対pathであり、すべて実在を確認した。
各run directoryには`pytest.log`、`pytest.xml`、`test-events.jsonl`、`host.json`、
`host-events.jsonl`、`observer.json`がある。既存ログの移動・改変・削除はしていない。

| 証拠 | 所在／確認結果 |
|---|---|
| 元feature focused1／3 | `outputs/stage-c-p2-correction/conversation-list-focused1/`、`conversation-list-focused3/`。各`pytest.log`で`copy_windows`のproducer returncode 91を確認。内部tracebackはpytestにより省略。XMLも同じ省略表現で、observerのassertionは`UNKNOWN`。元の完全なstdoutは回収できていない。 |
| 元base | `outputs/conversation-list-20261019/main-baseline/outputs/stage-c-p2-correction/conversation-list-baseline/`。`pytest.log`でclipboardとapp-dataの2 FAILを確認。clipboard内部tracebackは省略されており、その詳細症状は**UNKNOWN**。ログ不在ではなく、path誤記と内部診断の不足。 |
| Astra base詳細 | `outputs/independent-list-review-20261019/base-comparison-details/pytest.log`。producer line 342でreader exit 1、reader `clipboard_read_probe.py:33`の`ctypes.wstring_at(pointer)`でNULL access。1 FAIL、3.20秒。 |
| Astra feature詳細 | `outputs/independent-list-review-20261019/head-comparison-details/pytest.log`。同じreader line 33のNULL access。1 FAIL、3.03秒。対象commitは上記feature HEAD。 |
| Astra通常比較 | `outputs/independent-list-review-20261019/base-comparison/`、`head-comparison/`。各2 FAIL。app-dataは双方`unexpected Qt app-data layout`。clipboardの詳細は上記の詳細比較を根拠とする。 |

元症状`canonical draft copy changed`は本Task指示とAstra Review Handoffの報告値として保持する。
回収した元focusedログの省略末尾`hanged`は整合するが、完全な診断文字列をログから独立復元したとは主張しない。
元baseログにも完全な内部診断は無いため、元baseがNULL accessだったと推測して補わない。

### 症状と実行条件の照合

`tests/test_navigation_copy_review.py::test_navigation_and_canonical_copy_in_real_event_loop[copy_windows]`
は、producer `navigation_copy_review_probe.py`のline 321で
`app.clipboard().text() == EXACT`を確認する。ここでの失敗メッセージが
`canonical draft copy changed`であり、標準textの比較段階の症状である。
その後に独自UTF-8 MIMEを比較し、line 325以降でexpected fileと別process readerを作る。
AstraのNULL accessはreader起動後のnative CF_UNICODETEXT読取段階であり、前段の症状とは異なる。
同じtest名・producer exit 91・外側assertion line 24だけでは、同一症状を証明できない。

元実行コマンドは実装chat「Conversation一覧と安全な再開を実装」
（ID `01a151e0-9435-7823-b63f-48c47c474948`）の保存済みcommand metadataで確認した。
会話本文を転記せず、該当4コマンドのcwd・command・exit codeのみを
`outputs/clipboard-baseline-evidence-20261019/original-command-metadata.json`へ記録した。

- Pythonは共通の`C:/onseiAi/Puella-Partner/.venv/Scripts/python.exe -B`。
  `-m scripts.observe_worker_verification --label <run> --root <new basetemp>`を使用した。
- focused1／3のcwdはrepository root、basetempは`outputs/cl-f1`／`outputs/cl-f3`。
  テスト順は`test_conversation_list.py`、`test_conversation_list_exec.py`、
  `test_persistent_startup.py`、`test_persistent_startup_exec.py`、
  `test_navigation_state_consistency.py`、`test_navigation_failure_recovery.py`、
  `test_navigation_copy_review.py`、`test_chat_stop_ui.py`、`test_chat_stop_reentrancy.py`。
- 元baseのcwdは`outputs/conversation-list-20261019/main-baseline`、basetempは`outputs/cl-b1`。
  対象は上記`copy_windows` node、続いてproduction app-data rootの1 nodeのみ。
  したがってfocusedと同じテスト前歴ではない。
- 元3 runのTEMP/TMPはrepository内`outputs/cl-temp`。host／entryのsourceではplugin autoload停止、
  `PYTHONDONTWRITEBYTECODE=1`、親Qt `offscreen`、offline設定、GPU非公開を指定する。
  producerは`copy_windows`に限りQtを`windows`へ上書きする。継承した全環境値の当時snapshot、
  clipboard／desktop状態、当時の依存version一式は保存されておらず**UNKNOWN**。
- Astra比較は保存済み`outputs/independent-list-review-20261019/run_comparison.py`を使用。
  Python 3.10.20／pytest 9.1.1／Windows。base／HEADの詳細比較は同じexecutableと環境fingerprint
  `be94a7d82bbebb9aa4b0a1ec4be232df4c170e97b47c75034ab80891d0120eb3`、
  共通TEMP/TMP `comparison-system-temp-details`、別basetemp、`-vvv --tb=long`、Job timeout 90秒。
  保存されたsourceとhost metadataは比較条件の根拠だが、元focusedとの全環境同一性は示さない。

両base archiveのcommit commentを確認し、Sol archiveの251ファイルとAstra archiveの290ファイルを
指定baseのGit blobへ照合した（CRLF exportはLFへ正規化）。展開済みfileとarchiveはbyte一致。
clipboard test／producer／reader、検証entry／observer／host、`unsaved_data_ux.py`は
baseとfeatureのGit blobが一致する。ただし、これだけで他の変更の影響や環境依存を排除できない。

### 今回の安全確認と再レビューへの引継ぎ

追加のclipboard実行は**0回**。producerは実Windows clipboardへ`setMimeData`するため、
今回のclipboard内容変更禁止条件では元条件に近い再実行を行えない。
readerはNULL handle／pointerの検査なしでnative accessするため、既存の詳細証拠を再利用し、再実行しない。
原文の回収を目的に既存probeを変更したり、clipboardを保存・復元したりしていない。

元focused1／3／baseとAstra通常・詳細比較の計7 Jobは、保存済みhost記録でroot物理帰還、
active process 0、host errorなし、observation error 0、observer error 0を確認した。
root PIDは順に40164／43036／46040、Astra通常base／HEADは41700／13992、
詳細base／HEADは45968／44652。Qtの`app-close barrier`未完了警告もログに残っているため、
OS process帰還の確認を正常AppCloseの合格と読み替えない。
今回新しい検証Job・Qt processは起動していない。読み取り専用audit processは帰還済み。

`outputs/clipboard-baseline-evidence-20261019/audit.py`と`audit.json`に、
既存証拠・archive・保護manifestのSHA-256、source比較、Job記録、診断欠落の有無を保存した。
`python -B .../audit.py --check`で既存証拠のbyte不変性を再確認する。これは製品テストではない。

**Review Handoff:** 元baselineの正しいpathは回収済み。同一症状のbaseline証明は未回収。
NULL accessのbase／HEAD共通再現は独立証拠があるが、元の標準text比較FAILの免責には使わない。
元症状の完全なbase／feature証拠、またはclipboardを保護できる承認済み実行環境が得られるまで
分類はUNKNOWN、統合判定はNOT_READY。製品修正を要求する新規回帰の証拠も得ていない。
独立再レビュー・main統合・pushへは進まない。

Task: Clipboard Baseline Evidence Correction。推奨Model/EffortはGPT-6.1 Sol / High、
実行Model/Effortの正確な設定metadataは取得できず**UNKNOWN**。
開始共有7-day Usageは41%、完了前取得は42%。共有枠の変化でありTask単独消費とはしない。
成果は本書の証拠path／baseline主張の訂正とignored audit資料のみ。
保護manifestは期待SHA-256一致・untrackedを維持し、Native Worker保留branch、remote、
既存cache/ACL、モデル資産、notice、実ユーザーDB/HKCU、upstreamは変更していない。
実GPU/TTS/Playback/OpenAIは未実行、SilentCipher checkpoint未使用、default persistence OFFを維持する。
