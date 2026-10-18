# 製品TTS admission 検証・Astra High Review Handoff

2026-10-18。baseline `a89dcec6b9eb5e9894f38d104f1bfac626ba331e`、
branch `codex/stage-c-product-tts-admission-guard`。
実装契約と全入口の一覧は[製品TTS admission](product-tts-admission.md)を参照する。

## 開始条件・調査範囲

開始時の`verify_repo_state.ps1`はPASS。`main = origin/main = HEAD = merge-base`はbaselineに一致。
tracked/staged差分なし。untrackedは保護manifestだけ。候補branchの衝突なし。
Git管理領域のsandbox拒否を確認し、指定branchの作成だけに限定した正規のescalationで作成した。
ACL、所有者、Git config、remoteは変更していない。

現行AGENTS、architectureのPhase C/Dと所有権契約、ADR-0001/0002/0004、Stage B/C検証記録、
既存chat「設計 Stage C実worker統合」の最終報告を参照した。
「2026-10-17の開発運用方針」という独立文書はrepository内で確認できず、出典はUNKNOWN。
先行調査も同じ留保を報告している。現行AGENTSの実装／独立審査／設計変更前の相談規則を適用した。

TtsServiceの全start、preload/cold generate、再利用、再起動、wire dispatch、Session activation、
error/cancel後の再入、AppClose、明示Fake compositionを静的に確認した。
製品の実`QProcess.start()`は一箇所。危険なupstream module／constructorを実行して調査していない。

## 実装・自己レビュー

- TtsServiceの入口で、出力directory、Registry/WAV予約、起動、READYより前に拒否する。
- 固定Fake recipeの明示注入とlaunch構成一致が必須。Python環境／引数／command文字列だけでFakeと判定しない。
- recipeが実interpreter／任意sourceを指定するAPIは持たず、既存の二つのstdlib Fakeだけを選択する。
  Pythonは現在の実行Python、flagsは`-I -B -S`。標準list/str以外の比較偽装も拒否する。
- 同期callback後と最終QProcess構成、exact process-start/wire-send commitで再確認する。
  許可結果をキャッシュせず、shutdown／switch後の古い判定を再利用しない。
- 拒否は既存typed failureとcanonical receiptへ帰還する。デフォルト拒否ではgeneration=0、
  workerなし、未割当receiptを返す。既存workerのpending receiptは消さない。
- 許可されたFakeのallocation後に失効した場合は、既存denied-start finalizerを使用する。
  started/finishedの架空通知は追加していない。既存processがあるdispatch拒否ではforce-stopと物理帰還責任を保持する。
- SessionManagerとOrchestratorの既存failure handoffを維持し、READY／claim／prepare／Playbackを開始しない。
- MainWindowはcallback後の最新coordinator snapshotから固定拒否理由を表示する。
  旧failure／古いsnapshotで新activationを上書きしない。例外本文や内部pathを表示しない。
- text-only、正常なassistant本文、default persistence OFFを維持する。

Fake recipeはRuntime facade／Adapter／protocol複製ではなく、任意commandからFake認定を分離するための
限定launch構成である。Session、Runtime、Registry、Playback、AppCloseのownerを置換していない。

## GPU-free実行条件と記録

新規記録はignored `outputs/product-tts-admission/`。既存logは上書きしていない。
既存`VerificationHost`の外側Job、`worker_verification_entry.py`のimport/network拒否、
既存observer、`-B`、`-p no:cacheprovider`、run専用basetempを使用した。
envは既存allowlistから構成し、CUDA非表示／offline条件を維持。
実SDK importを要する既存1 nodeの禁止deselectをそのまま使用し、追加除外はない。
各runの上限は開始前に90/120/300秒とし、到達時はJob停止・exact host帰還を要求する。
既存test自身のtimeout／assertionは変更していない。

| run | 結果 |
|---|---|
| red | **修正前14 FAIL、1.42秒**。process spyで実起動を阻止したまま、出力作成、起動attempt、未割当receipt欠落を検出。 |
| focused-1 | 14 PASS、初期gate。 |
| focused-2 | 32 PASS。構成偽装、例外、最終境界、同期再入を追加。 |
| focused-3 | **35 PASS / 1 FAIL、2.96秒**。UI通知の接続位置の誤りを検出。MainWindowのactivation変更handlerへ移して修正。 |
| focused-4 | 36 PASS、2.42秒。Session/UIと旧failure隔離を確認。 |
| tts-1 | **300秒TIMEOUT / exit 124**。途中295 PASS / 7 FAIL。path failure code互換性の途中版を読み込んだrun。7件のfunction名は下記参照。 |
| tts-final | **300秒TIMEOUT / exit 124**。path互換修正後、途中301 PASS / FAIL 0。summary/JUnitなし。最終の不正引数型／path例外保護より前の候補。 |
| focused-final | **40 PASS、2.60秒**。不正比較、path判定例外、READY再利用、dispatchでの再判定も検証。 |
| tts-part-1 | **176 PASS、75.15秒**。第1群。後続のpath例外保護／final authority再確認前。通常Fake/既存failure codeの条件は同じ。 |
| tts-part-2 | **93 PASS、131.40秒**。 |
| tts-part-3 | **300秒TIMEOUT / exit 124**。途中55 PASS / FAIL 0。Job/host帰還。 |
| collect-tts | 416 node / 212 function。collectorと完了nodeのhashを照合し、未完92 nodeを明示選択した。 |
| tts-remaining-1 | **46 PASS、73.78秒**。 |
| tts-remaining-2 | **46 PASS、16.88秒**。1000回のFailedToStart lifecycleを含む。 |
| tts-part-1-final | **176 PASS、73.74秒**。最終sourceで第1群を再確認。 |
| related-workers | **87 PASS / 1 SKIP / 59 FAIL / 38 ERROR、14.27秒**。runnerがbasetempをrepository内に置いた設定ミス。Smoke guardによる正当な拒否。元logを保存し、guard／製品コードは変更せず専用rootをrepository外へ訂正。 |
| related-workers-corrected | **181 PASS / 1 SKIP / 3 FAIL、172.85秒**。Stage B/C、Fake製品往復はPASS。hardlink/junction作成3件がsandboxのWinError 5で失敗。 |
| link-permission-check | **3 PASS、0.37秒**。その3 nodeだけを正規の限定escalation、新規専用root `pw2` で実行。ACL/assertion変更なし。 |
| related-ui | **260 PASS / 1 FAIL、24.60秒**。A16 matrixの旧fixtureがデフォルト構成の受理を仮定していた。固定Fake recipeとinert QProcess設定へ接続し、assertionは維持。 |
| related-ui-corrected | **261 PASS、29.97秒**。A16の1600通りを含む。 |
| related-owners | **468 PASS / 1 FAIL、30.16秒**。fixture整理時に`sys` importを誤って削除し、excepthook設定でNameError。importを復元。早期失敗後のQProcess破棄callback RuntimeErrorも元logに保持。 |
| related-owners-corrected | **469 PASS、28.82秒**。終了後のQt callback tracebackなし。 |
| related-composition | **300秒TIMEOUT / exit 124**。途中191 PASS / 27 FAIL。PermissionError 1、pathlib FileNotFoundError 22、子process確認assertion 4。最終traceback/JUnitなし。長いroot／sandbox条件の影響を限定検証へ回す。 |
| related-composition-corrected | **223 PASS、265.32秒**。既存検証と同じ短い領域の新規root `C:/onseiAi/Puella-Smoke/runs/pa-admission-comp-1018-01`、正規の限定escalation。製品コード・既存timeout・assertionの変更なし。 |

`tts-1`の7 FAILは`test_missing_paths_fail_without_starting_process`、
`test_manager_pre_registration_rejection_settles_and_legacy_retry_recovers`の2 case、
`test_manager_pre_registration_rejection_reentrant_close_settles_and_retries`の4 case。
明示Fakeのread-only path不備で既存の`tts_root_not_found`／`executable_not_found`を返す契約を復元した。
その判定で例外が起きた場合にも固定のadmission failureへ帰還するfocused反例を追加した。

隔離workerの訂正runは、もう一つの許可済みworkspace内の新規専用root
`C:/Users/aotog/.codex/visualizations/2026/10/18/01a14ce0-d544-7e81-bc24-51260d6f24bd/pw1`を使用する。
以前の専用root／診断logは変更しない。path guard、timeout、assertionを緩和していない。

TtsServiceはASTから全212 test functionを71/71/70に分割し、各functionの全parameterを選択した。
第3群の未完92 nodeは、collectした全416 nodeと実行済みnodeのhashから特定し、46/46へ分割した。
`tts-partitions.json`／`tts-remaining.json`で選択と完了を照合する。分割coverageを連続したTtsService suiteのPASS、
またはrepository全件PASSへ読み替えない。各群の外側上限も300秒で、TIMEOUTの延長ではない。
最終sourceの第1群176、第2群93、第3群の完了55、未完分46/46で、全416 nodeを検証した。

最終coverageはfocused **40 PASS**、TtsService **416 PASS（分割）**、関連 **1137 PASS / 1 SKIP**。
関連workerは181 PASSに、権限で失敗した3 nodeの限定実行3 PASSを合わせたcoverageである。
SKIPは既存Windows symlink privilege不足。通しのworker群をPASSへ書き換えない。
各完走runのobserver errors=0、全runの外側host errors/observation errors=0、
physical_return=True、Job active=0を確認した。TIMEOUTの未生成JUnit/observer最終reportは未取得のまま。

compositionの訂正ではrootの長さとsandbox条件を同時に変更した。
先の27 FAILがどちらの条件にどの程度依存したかは個別に断定しない。
短いroot／限定escalationの選択した全223 nodeが同じ製品source・assertionでPASSしたことを証拠とする。
既存のEmergency旧FAILや全件順序の根因が解決したという意味ではない。

repository全件の通し実行は**NOT RUN**。
既存の1200秒全件TIMEOUT／途中FAILとQt native abort／cross-process問題が未解決であり、
本変更に必要な全入口／failure／Fake所有権をfocusedと関連群で確認する方が有益と判断した。
通し完走や長い先行順序、全collection/GC履歴の安全性は未検証としてAstraへ渡す。

## 保護対象・残存Risk

保護manifestはuntrackedのまま。期待SHA-256:
`CB72D09DFCC8F69AD0EEBD0C559BCDE2BD473AA885E67A631B8B8CB9787F5604`。
変更／stage／削除／上書きしていない。アクセス不可の
`.pytest_cache_n1_n2/`、`.pytest_cache_owner_correction/`はUNVERIFIED、内容／ACLは未変更。
既存診断記録は保存し、追加の188 fileハッシュ照合をtask専用outputに記録する。
これらのhash採取は最初のread-only preflight後であり、開始時点の完全snapshotと主張しない。

以下は解決済みとしない:

- Stage Bの`python_exit`期待に対する`timeout`分類FAIL。
- Emergency Recovery旧FAILの具体的assertion／原因UNKNOWN。
- 過去の1200秒全件TIMEOUT、途中4351 PASS / 5 SKIP / 1 FAILと、foundationの分割coverage。
- Qt native abortの歴史的根因UNKNOWN、cross-process timeoutの歴史的writer未同定。
- path／TOCTOU、device path、native I/Oの完全隔離、悪意あるinterpreter／source差替え。
- 製品QProcessの直接帰還と全descendantのexact帰還は別の契約。
- SilentCipher checkpoint許諾UNKNOWN、実Runtime／モデル互換性、GPU/TTS/Playback/APIは未検証。

実GPU load attempt、実TTS、実Playback、実OpenAI request、実LocalWorker起動は各0。
upstream／model資産／license notice／dependency／venv／Driver／FFmpeg／実ユーザーDB／HKCUを変更していない。

## local commit判断・Git・Usage

focused、全TtsService node、Session/UI、Fake process所有権、関連worker/owner/compositionの検証が成立したため、
この差分は**local commit可、Astra High独立レビューへ提出可**と判断した。
通し未完了、環境条件による失敗履歴、historical FAILの総合判断はAstraへ委ねる。
統合・実worker有効化の承認は含まない。最終local commit SHAと終了時Git/Usageは最終回答および
ignored `outputs/product-tts-admission/end-state.json`に記録する。
共有7-day Usage開始 **0%使用**。Task単独の消費量は取得できず、共有枠の表示差から推定しない。

変更ファイルは13件:

- `app/services/tts_service.py`、`app/main_window.py`、`app/smoke/worker_launch.py`。
- `tests/test_tts_worker_admission.py`（新focused）、`tests/test_tts_service.py`、
  `tests/test_a16_appclose_tts_admission.py`、`tests/test_app_close_coordinator.py`。
- `tests/persistent_startup_exec_probe.py`、`tests/product_readiness_probe.py`。
- `README.md`、`docs/architecture.md`、`docs/product-tts-admission.md`、本記録。

既存assertion、timeout、除外設定、dependency、persistence既定値は変更していない。
最終`git diff --check`とPython sourceのAST parseを実施する。

| 最終判定 | 結果 |
|---|---|
| Product real worker blocked before side effects? | YES |
| All product start paths covered? | YES |
| Untrusted Fake spoofing rejected? | YES |
| Explicit Fake path preserved? | YES |
| Typed failure and canonical receipts preserved? | YES |
| Session and UI failure propagation correct? | YES |
| Stale activation failure isolated? | YES |
| Shutdown / switch reentry safe? | YES |
| Text-only and default persistence OFF preserved? | YES |
| Existing Stage B/C safety contracts preserved? | UNVERIFIED（対象Fake回帰はPASS。歴史的FAIL／全件未完走の総合保証は未確定） |
| Focused / related regressions passed? | YES（上記の環境訂正・分割coverageとして） |
| Continuous full suite passed? | NOT RUN |
| Actual GPU load attempts | 0 |
| Actual TTS / OpenAI requests | 0 |
| Real worker enabled? | NO |
| Ready for Astra independent review? | YES |

## Astra High 独立Review Handoff

判定: **独立レビュー提出可。新規blocking findingは自己レビューで未検出。**
local commit可の根拠は上記coverageと副作用／Fake認定／exact receiptの反例検証。
通し完走は主張せず、歴史的FAILと環境依存の初回失敗、未検証の実Runtimeを残す。
自動で審査・main統合・実worker有効化へ進まない。

重点確認:

1. Fake recipeが固定first-party source／現在Python／isolated flagsに限定され、任意設定がreal起動許可にならないこと。
2. preloadのpending/READY fast path、cold generate、reference通知、directory／Registry/WAV、restart／dispatch、
   最終QProcess設定とexact authority commitに抜けがないこと。
3. 判定例外と同期再入でtyped failure／receiptがexactに帰還し、未割当と既存worker pendingを混同しないこと。
4. final-start直前のshutdown／switch、設定変更、既存Fakeの部分起動／start return loss／cleanup失敗で責任が消えないこと。
5. Session failureの最新UI表示、遅延・重複failure、text-only再選択と正常なassistant本文、default persistence OFF。
6. 未完了の通し検証、歴史的FAIL／TIMEOUTと現在の分割回帰の証拠を分離してcommit候補を評価すること。

必要な回帰は新focused、TtsService全function群、Session/activation/UI、AppClose、Speech/WAV/Fake Playback、
隔離Smoke、Stage C worker/cleanup、Stage B exact return/partial process、product composition。
