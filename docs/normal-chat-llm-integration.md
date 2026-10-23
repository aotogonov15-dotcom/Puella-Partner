# 通常Chat LLM統合（オフライン）

2026-10-23。推奨GPT-6.1 Sol / Very High。実agent model/effortは独立確認できていない。
開始HEAD `91589d89216495cd9318384678f873b99163bc3f`、branch `codex/current-v2-bounded-real-llm-prep`。
AGENTS、2026-10-17開発運用方針(4)原文、architecture、ADR-0001/0002/0003/0006/0009、
Stage C初回・会話継続報告と最新独立レビューを参照する。過去の実操作承認は引き継がない。

## 既存接続の分類

| 分類 | 確認結果 |
| --- | --- |
| A: 製品で再利用 | Character選択、main明示作成、PersistentStartup、Input/Binding、immutable v2 snapshot、ChatWorker/Runner、completed final確定、terminal保存、履歴復元、Stop、切替、Recovery、AppClose。保存は明示opt-inのみ。 |
| B: 試験だけの接続 | PreparedLiveExecutionTransportのProductExecutionObserverを専用launcherのfactory帰還後に私有fieldへ結合していた。Responses用固定FakeもSmokeだけの場所にあった。 |
| C: 今回の最小差分 | 固定Fakeの境界を共通serviceへ移動し元importは再公開。通常CLIでFakeを明示選択。同じResponses parser/serializerを使用。製品factoryが終了graph成立後・Startup開始前にtransportをexact adapterへ結合。通常serviceの旧SDK生成を閉鎖し、GUI入力を保持して未認可拒否。 |
| D: 個別承認が必要 | 正式な新しい製品用認可、完全pinと適用scope、Project/credential/Windows identityの独立確認、実取得・登録、予算・期限、source有効化、実API、実TTS/GPU、実ユーザーDBの検証。今回全て未実施。 |

新しいChat基盤、認可方式、台帳、owner、adapter、state machine、schemaは追加しない。
既存trialの固定root/Character/Conversation/指示digest/3枠は通常製品の任意Characterへ拡張しない。

## 製品導線

`python -m app.main --chat-provider fake`で非保存の通常GUI、`--persistent`併用で既存保存導線。
タイトルは`Fake / Offline`。Character選択→初回mainの明示作成→送信→暫定delta→completed final→
SUCCEEDED保存→二回目以降の正しい履歴→正常AppClose→別PIDの同main再開を既存ownerが扱う。
保存履歴の表示はProviderやSpeechを起動しない。Fakeは固定合成応答であり実LLM成功ではない。

`OpenAIChatService.offline_fake()`は固定FakeClientを同じserviceへ注入する。
`client=`によるPython注入は信頼されたオフライン検証境界で、実利用の認可APIではない。
通常GUIではbase serviceへの任意client注入を資源構築前に拒否し、固定FakeClientだけを許す。
構築済みSDK clientを渡してもsealed transportを迂回できない。Pythonの私有field改変等の
任意コード実行をsandbox化する契約ではない。
`api_key=`互換引数は実通信を許可せず、通常serviceのSDK生成は無条件拒否する。
Provider preflightの拒否はInputのcanonical REJECTED/NOT_READYとなり、Turnを作らずdraftを保持する。
legacy GUIも同じ拒否をstatusへ表示し、入力をclearしない。

`PreparedLiveExecutionTransport.bind_product_execution(adapter)`は同じserviceのexact製品adapterだけを
既存ProductExecutionObserverへ結合する。同じ結合は冪等で、別adapterへの付替えを拒否する。
`compose_application`は既存終了graphを確保してから結合し、失敗は同じfactory abort custodyへ戻す。
非保存compositionはこのtransportを資源構築前に拒否する。専用trialもこの同じ接続を利用する。
結合自体は認可ではなく、既存source seal／grant／耐久消費／snapshot／attempt／lease／entry guardが
実client生成と通信の必須条件のままである。新しい実sourceは発行・登録・有効化していない。

## 安全契約と承認残件

default persistence OFF、identity分離、accepted canonical request、stale隔離、exact Stop、保存待ち、
COMMIT UNKNOWNの再送禁止、release UNKNOWNの二重release禁止、未完cleanupの新規受付/正常終了拒否、
Store/Settings/Qt/Speechの終了責任、R5 VERIFIED_RETAINED/Recovery/Startup契約を変更しない。
旧trialの3枠は全消費済み。期限延長・補充・再利用をしない。実sourceの空pin/空操作集合は維持する。

通常GUIで本物のLLMを使う前に、対象Character/Conversation/Storeと許可する継続・切替範囲、
モデル/容量/出力上限/費用/期限/送信予算、credential取得元とProject/Windows identityを別途承認する。
固定trial機構の再利用は可能だが、任意Characterや新Conversationを許す汎用認可は現行scopeにない。
その範囲拡張は別の設計判断・独立レビューが必要であり、今回の結合を解除権限に読み替えない。
正式認可・source有効化・実取得/登録・実GUI API試験は各々の個別承認後に実施する。

## 検証記録

新しいoutputs／専用fixtureに限定し、起動前Native guardでcredential/network/SDK/SID/ACLを拒否。
Smoke/source fixtureはrepository外、R5 fixtureは既存の`outputs/long-character-v2/`内の新規専用root。
runnerは専用evidence root配下のfixtureも許し、既存rootの再利用と範囲外repository書込みを拒否する。
通常Qt GUIのResponses Fakeシナリオは既存product_readiness_probeを拡張し、serializerへ渡る実inputと
instructionsを履歴・Characterごとに比較する。別PIDのactual `os.getpid()`同士を比較する。
Fake TTS/Mediaのcompleted final配送、要求の回収、Store/Settings/Qtの物理帰還を別々に確認する。
全guarded PIDのcomposition前にroot限定の合成privacyを供給する。SID/ACL/native/library/credential/
network/SDKの拒否監査は維持する。既存probeの`-X faulthandler`だけを固定bootstrapへ正規化し、
他の未知引数・非Python・guardなし子processは引き続き拒否する。

試験の前提も実装・ADRへ揃えた。default real serviceを暗黙に使っていたSpeech試験はFakeを明示する。
draft再送の待機はAdapterの空きに加えてStore/coreの論理・物理settlementを要求する。
R5の合成privacyが置換fileを拒否しBLOCKED記録も安全に公開できない場合は、既存の
unknown-publication契約どおり再起動非READY・backup不変・physical closeを検証する。
共通mutexのpeerは既存2秒待機がbusyで終わる場合を記録し、元workerの物理settlement後にだけ
新しい読取り観測を許す。製品のtimeout、READY条件、保存／再送／release契約は変更しない。

通常ResponsesのGUIシナリオは開始・終了境界でfull GCを行う。従来のfixture journeyは
同時full-GC stressを維持し、通常E2Eの合格からstress安定性を推定しない。
以下に最終検証と途中失敗・既知UNKNOWNを記録する。

### 最終の検証範囲

| 検証 | 結果とlocal evidence |
| --- | --- |
| 通常Responses/GUI focused | `normal-chat-integration-gui-final`は59 PASS / 1 FAIL。GUI journey自体はPASS。新規wire観測のActivationRequestResult参照ミスを直し、同じ対象を`normal-chat-integration-wire-final`で1 PASS。計60ケースを確認。 |
| 保存・Startup・Stop・同期再入・privacy | `normal-chat-integration-regression-final`: 100 PASS、対象4 guarded PIDのready/finished一致、違反0。 |
| 認可・source seal・release UNKNOWN・final pin race | `normal-chat-integration-source-final`: 113 PASS、対象9 guarded PIDのready/finished一致、違反0。 |
| 長文v2・R5・final-only Speech | `long-character-v2/nci01`: 114 PASS / mutex試験1 FAIL。上記bounded peer観測を修正し、`nci02`で当該試験とbackup置換の2 PASS。重複を除く115ケースを確認。 |
| 静的検査 | 変更Python 18ファイルのAST、空source pin/空操作集合をアプリimportなしで確認。`normal-chat-integration-wire-final/static-final.json`。`git diff --check`もPASS。 |

上記の最終対象は重複を除いて388ケース。R5とwireの修正は該当focusedで確認しており、
全388件を一つの最終runで実行したという意味ではない。全件suiteは未実施（SKIP）。
実SID/credential/外部台帳登録/SDK/通信を必要とする既存fixtureを起動せず、関連契約に限定した。
preflightの意図した拒否probeは合格条件であり、対象runの違反0と区別する。

Windows実Qt backend（`windows`、window visible）で、既存タイトル/Characterメニュー/main作成button/
入力/send/closeを操作した。actual Python PIDは35992→28000で異なる。
初回3送信のwire履歴は0/1/2 pair、別PIDのA→B→Aは3/0/4 pair。
合成Characterの実build_instructionsとwire instructions、履歴の順序/本文、保存されたSUCCEEDEDを照合した。
再開時の履歴表示だけではProvider/TTSを起動せず、完成finalだけを各PIDで3回Fake Speechへ配送した。
古いChat/Speech/TTS callbackは2境界で隔離し、切替・closeはFake Media sourceの物理releaseを待った。
両PIDでStore/Settings/Qt破棄、Fake worker帰還、WAV責任解消と生成物不在、正式AppCloseの最終barrierを確認した。
当該GUIのguard証拠は`normal-chat-integration-gui-final/gui-target-validation-v2.json`。初版のphysical-return配列集計ミスも保持した。
スクリーンショットも確認した。実API/実Speech音質/実GPUの確認ではない。

### 保持した途中失敗

すべて今回新設のignored outputs内に保持し、後のPASSで上書きしない。
以下のpathは`outputs/`からの相対path。

| run | 保持した結果／対処 |
| --- | --- |
| `normal-chat-integration-focus-01` | 44 PASS / 4 ERROR。sandbox TEMP内fixture作成不可。許可された別の新規隔離先へ変更。ACL変更なし。 |
| `normal-chat-integration-focus-02` | 46 PASS / 2 FAIL。厳密budget型のMock不足と旧子process引数形式を修正。 |
| `normal-chat-integration-focus-03` | 47 PASS / 1 FAIL。観測spyが意図したstale Speech callbackにもfinal一致を要求した誤りを修正。 |
| `normal-chat-integration-gui-04` / `normal-chat-integration-gui-05` / `normal-chat-integration-gc-diagnostic` | 18秒watchdog TIMEOUT。診断では368回full GCが約16.06秒を占有。通常E2Eと反復GC stressを区別し、既存stressは維持。timeout延長なし。 |
| `normal-chat-integration-regression-01` | 97 PASS / 44 FAIL。旧probeへのprivacy注入と固定bootstrap形式の不足を是正。拒否guardは解除していない。 |
| `normal-chat-integration-regression-02` | 99 PASS / 1 FAIL / 1 teardown ERROR、終了code `0xC0000409`。draft再送の誤ったsettlement前提を修正。単独実行1 PASSと後続100 PASSを区別。異常終了のnative根因はUNKNOWN。 |
| `normal-chat-integration-source-r5` | 172 PASS / 56 FAIL。R5固定namespaceと暗黙real serviceを使う旧Speech試験の前提を修正。 |
| `normal-chat-integration-source-r5-02` | 116 PASS / 91 FAIL / 21 ERROR。repository外必須のSmoke系とR5固定namespaceを分離。製品root検査は変更なし。 |
| `long-character-v2/normal-chat-integration-r5-final` | 107 PASS / 8 FAIL。長いWindows fixture pathを短縮。合成privacyの置換拒否/unknown publicationとmutexのbounded waitを現在契約へ揃えた。 |
| `long-character-v2/nci01` | 114 PASS / 1 FAIL。peerが既存2秒mutex待機でbusyとなる前提を修正し、`nci02` focused 2 PASS。 |
| `normal-chat-integration-gui-final` | 59 PASS / 1 FAIL。新規観測のwrapper型参照ミス。修正後wire focused 1 PASS。 |

静的seal確認helperの初回はAnnAssign未考慮でKeyError。修正版で空sealを確認し、原文は変更していない。
watchdog/異常終了runは正常AppClose合格と扱わない。外側hostのprocess tree帰還はcontainmentの証拠である。
強制GC下の安定性、過去のQt異常終了、既存実試験の歴史的UNKNOWNを解消済みとは扱わない。

### Git・Usage・変更一覧

共有7-day Usageは開始23%、検証終了時28%（10080分窓）。共有枠のためTask単独消費を示さない。
実agent model/effortは確認不能。branchは開始時と同じ。local commit SHAと最終statusは
最終応答および`outputs/normal-chat-integration-task-report.json`に記録する。
main/origin/mainは`09bc549267a33dda074665cae6e58fb34c9d8365`、保護branch tipは
`1278bf7f7a8dd61453b483dec698794e6b3e1a09`を保持。保護manifestの指定SHAと候補fileの開始hashも一致。
旧trial/authorityへの取得・登録・更新は行わず、その全内容の再監査はしていない。
実ユーザーDB/backup/cache/venv/依存/ACL/upstream、既存診断ログを変更していない。
merge/push/branch削除/force/reset/clean/stash/config変更なし。既存cache 2箇所のGit読取警告は保持する。

変更21ファイル:

- Entry/service: `app/main.py`, `app/main_window.py`, `app/services/openai_chat_service.py`, `app/services/offline_responses.py`
- 既存transport/Fake接続: `app/smoke/fakes.py`, `app/smoke/live_execution.py`, `app/smoke/responses_transport.py`, `app/smoke/scoped_activation.py`
- 検証入口: `scripts/native_test_guard.py`, `scripts/run_native_isolated_tests.py`
- 回帰: `tests/test_normal_chat_integration.py`, `tests/product_readiness_probe.py`, `tests/test_product_readiness.py`, `tests/test_openai_chat_service.py`, `tests/test_scoped_activation.py`, `tests/test_persistent_startup.py`, `tests/test_long_character_v2_speech.py`, `tests/test_long_character_v2_corrections.py`
- 文書: `README.md`, `docs/architecture.md`, 本書

### Review Handoff — Astra

自己レビューの判定はオフライン接続READY。独立レビューは未実施・Pending。
重点は、任意SDK clientの通常GUI注入拒否、既存factory custody内のobserver結合と結合失敗時の
started/unstarted Store回収、別adapter再結合拒否、既存source/attempt/lease/cleanupの唯一性。
新しいauth方式や一般Character用grantを追加していないことも確認する。
回帰は上記388ケースとWindows GUIの実input/history/physical-return証拠を再確認する。
試験前提の修正（Store settlement、合成privacyのunknown publication、bounded mutex peer）と
残るGC stress/Qt異常終了UNKNOWNも重点確認する。統合・push・real source有効化の承認は含まない。

Normal Chat Integration: READY（オフライン）。Real LLM Product Path: READY（接続実装）。
Real API via Normal GUI: NOT_AUTHORIZED / NOT_TESTED。

**Normal Chat LLM Integration Complete / Independent Review Pending / Real API Not Authorized**

## P2 Fake Provider Visibility Correction（2026-10-23）

対象Taskの開始HEADは`4d334200a41a5b09406a3cbcda93618f7589a50c`、同じfeature branch。
推奨GPT-6.1 Sol / High。実行Model/Effortは独立確認不能。
共有7-day Usageは開始32%（10080分窓）。終了値とlocal commit SHAは最終応答と
`outputs/p2-provider-task-report.json`へ記録する。共有枠の差分をTask単独消費とは扱わない。
AGENTS、2026-10-17方針原文、architecture、ADR-0001/0002/0003/0006/0009と本書を再確認した。
直近Astra「通常チャットLLM統合を独立レビュー」はP2表示欠落でBLOCKED、
Real LLM Product PathはREADYとした。そのfindingだけを今回の修正対象とする。

### 最小修正と責任

`MainWindow.set_chat_window_title`へbaseタイトルとProvider表示の組立てを集約した。
初期表示とPersistentStartupのREADY表示は同じ関数を使い、毎回そのwindowに結合済みの
`_chat_service.provider_label`を読む。現在タイトルへの追記や別のProvider状態cacheを作らない。
factoryの一回限りのタイトル装飾を削除し、未認可status通知とtransport結合は維持する。
READY更新は従来どおり`_run_effect`内に置き、Navigation／bindingの現在性を前後に確認する。
遅延した旧remember callbackと、title通知から再入した新Navigationを既存の検査で隔離する。

製品変更は`app/main_window.py`、`app/main.py`、`app/services/persistent_startup.py`。
通常の`Puella Partner — Character名 — メインチャット／サブConversation`を維持し、
明示Fakeだけに`[Fake / Offline]`を一回付ける。非Fake再開では付かない。
保存済みConversationの正式title／title_revision、Character／Conversation／Store identityは変更しない。
Provider選択、認可、保存、Stop、release UNKNOWN、cleanup、AppCloseには新しい経路を追加しない。

### GUI・回帰証拠

新しい専用outputs rootとその配下fixtureだけを使い、全PIDのimport／collection前に既存
Native Isolationを実行した。SID／ACL、credential、SDK、network、保護path、範囲外write、
guardなしchildを拒否するpreflightは23 PIDで成立。composition前のprivacyはroot限定の合成値。
Windowsの実SID／ACL・OpenAI credential・実API・GPU／real TTS・外部台帳は使用しない。

- `outputs/p2-provider-red`: 修正前の実Windows Qtで1 FAIL。main READYによる表示欠落を再現。
- `outputs/p2-provider-gui-final`: **6 PASS**、exit 0。`windows` backend／visible windowで、
  初期title、main／sub READY、main↔sub、A→B→A、保存sub再開、旧callback、同期再入、
  非Fake再開時の非付与、重複防止、Stop／FAILED／正式AppCloseを確認した。
  QMainWindowとplatform側QWindowのtitleが一致することも直接照合した。
  保存metadataが不変で、履歴表示だけでTurn／Provider／Speechが始まらないことを確認した。
  変更テストは`tests/test_provider_visibility.py`、既存Startup fixtureには任意catalogue注入だけを追加。
- 同じrunで、既存Responses GUI probeをREADY／通知／closing titleの観測へ拡張した。
  actual PID **436→17008**、wire履歴pair **0/1/2→3/0/4**、各PIDでfinal-only Fake Speech **3回**。
  Aのmain identity、Bとの履歴分離、stale callback拒否、sourceの物理release待ち、
  Store／Settings／Qt破棄、Fake worker帰還、WAV解消、正式AppCloseの各barrierが成立した。
  target guardはready/finished **3/3**、children **2**、違反 **0**。
  `tests/product_readiness_probe.py`と`tests/test_product_readiness.py`の既存シナリオを利用した。
- `outputs/p2-provider-regression`: **136 PASS**、exit 0。通常service／未認可拒否、
  PersistentStartup、sub、一覧切替、Stop再入、factoryと既定タイトル。target guardは
  ready/finished **1/1**、children **0**、違反 **0**。対象は`runs.json`へ記録した。
- 最終対象は重複なしの**142ケース**。7 PythonファイルのASTと空の実source scope／操作集合を
  アプリimportなしで確認し、`p2-provider-gui-final/static-review.json`にsource SHA-256を記録した。
  `git diff --check`もPASS。

widget screenshotでsub再開画面とBの履歴画面を目視確認した。widget captureはOS title barの
pixelを含まないため、Fake識別の証拠は上記の実Qt title値・通知・QWindowの照合と区別する。

### 途中失敗と限界

`p2-provider-gui-01`は追加assertionの配置誤りによるcollection ERROR（exit 4）。修正してASTを再確認した。
`p2-provider-gui-02`は5 PASS／1 FAIL／1 teardown ERROR（exit 1）。表示の全条件とGUI journeyは成立したが、
新規テストがpersistent拒否にlegacyのstatus表示を要求した。既存の正本はcanonical receiptの
REJECTED／NOT_READYであり、製品の拒否契約は変更していない。テストをreceipt照合へ修正した。
失敗したassertionがdraftを残したため、同runの正式close待ちは15秒でERRORになった。
新規テストのdraft消去をfinallyへ置き、最終runでは正式AppCloseまで検証した。
旧runのartifact／exit／失敗内容は保持し、そのcloseを成功とは数えない。

今回のTIMEOUTはなし。既存の反復強制GC、watchdog TIMEOUT、`0xC0000409`、過去AppCloseの
UNKNOWNは上記の後続PASSで解消済みとしない。今回も通常GUI probeは境界でのGCのみで、
従来の同時full-GC stressは変更していない。continuous full suiteは未実施（SKIP）。
実API／実TTS／実ユーザーDBは未認可・未検証。

### Git・保護・再レビュー申し送り

main／origin/mainは`09bc549267a33dda074665cae6e58fb34c9d8365`。
read-only `git ls-remote --refs`でも実remote mainの同SHAを確認し、今回featureと保留branchのremote refsはなかった。
初回sandbox照会はDNSエラー、GitHub connectorは404だったため、同じread-only Git照会で確認した。
fetch／push／merge／branch削除／remote設定変更は行わない。
保留branch tipとuntracked保護manifestの指定SHA、identity-candidateの開始hashは維持する。
authority本文・candidate本文・upstreamにはアクセスせず、既存ログ／DB／backup／依存／OS／ACLを変更しない。
並列の構成監査へは介入していない。

Astraのfocused再レビューでは、共通title関数へ渡すbase文字列、結合済みservice起点の表示、
旧remember／title通知再入時の既存effect検査、保存metadataの不変性、非Fake再開の非付与を重点確認する。
上記Windows GUIの各READY／closing titleと正式帰還を再確認し、過去UNKNOWNを区別する。
独立再レビューはPending。実APIの新規認可、source有効化、旧trialの再利用は今回も許可しない。

自己検証判定: Fake Provider Visibility **READY**、Normal Chat Integration **READY（オフライン範囲）**、
Real LLM Product Path **READY（既存接続実装の判定を維持）**。
Real API via Normal GUI **NOT_AUTHORIZED / NOT_TESTED**。

**Fake Provider Visibility Corrected / Focused Independent Re-Review Pending / Real API Not Authorized**
