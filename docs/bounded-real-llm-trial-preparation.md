# Current v2 — Bounded Real LLM Trial Preparation

本基盤は **offline Fake専用**。実API、token counting API、課金、実GPU/TTS、実ユーザーDB移行は
未承認であり、有効化する引数・資格情報読込み・実clientへのfallbackはない。
通常起動のpersistence既定OFFと明示`--persistent`を維持する。

## 起動と再開

```powershell
# 存在しない専用rootと、試験で継続使用する32桁小文字hex IDを明示する。
.\.venv\Scripts\python.exe -B -m scripts.bounded_real_llm_trial `
  --root C:\onseiAi\Puella-Trials\current-v2-001 `
  --trial-id 00000000000000000000000000000001 --model gpt-5-mini `
  --max-output-tokens 4096 --persistent --initialize --check

# 同じ全引数から --initialize と --check を外すとoffline GUIを起動する。
# --initialize なしではrootを作らない。既存rootへのinitializeは空でも拒否する。
```

4096は今回のFake検証値であり、実APIの承認値・推奨値ではない。`--check`もAPIを使わない。
Characterメニューの合成`Smoke Test — 音声`とメイン会話作成を使用する。
同じ試験ではroot、ID、モデル、出力上限を変えない。再作成や別rootを予算回復に使わない。
別試験の実API権限をこの初期化操作が与えることはない。

`TrialPaths`は`SmokePaths`のcanonical path、祖先reparse/hardlink拒否、環境配置を再利用する。
新規rootに合成Character（日本語50,000文字のdetailed_prompt）、合成無音reference WAV、
新規INI、Smoke予算DBを作る。会話SQLiteは既存`ConversationStore`のfresh schema 2として作る。
実ユーザーのCharacter/Settings/SQLiteをimport・コピーしない。INI fallbackは無効。
環境はOS位置と専用rootのcache/temp等に置き換え、`.env`を読まない。
Qt/providerのimport前にLauncher環境を設定する。再開では先に静的path/plan検証を行う。

`.puella-bounded-trial.json`、Smoke marker、予算内contract、quota初期記録を照合する。
固定モデル、capacity revision/期限、root、最大3件、出力上限、store/retry等が一致しなければ拒否する。
合成Character/Voice/WAV、INIの既知schema、top-level namespaceも検証する。
消費後の再開はStore/Conversation/Settings参照の一致とfresh schema 2を確認し、製品Startupで
通常の履歴検証・Recovery gateを適用する。予算枯渇後も閲覧・Stop・AppCloseは可能。

`compose_persistent_application`、既存Startup、Input/Binding/TurnPersistence/Bridge/Speech/
AppCloseをそのまま使用する。固定Fake worker recipeとFakeMediaを注入し、製品TTS admission
guardを通す。会話保存owner、worker終了owner、migration engineを追加しない。
起動前の隔離DB検査は短命のread-only connectionであり、製品Store起動前にcloseする。

## 耐久予算とexact request

`RequestBudget`を拡張した。既存Smokeのslotsを保持し、独立したtrial contractと、
slot/request/Conversation/Storeだけを持つ3件以下のledgerを追加する。本文・キーを保存しない。

1. worker側で再検証し、SQLite `mode=rw`、`synchronous=FULL`、`BEGIN IMMEDIATE`で直列化する。
2. 全slots、ledger、contract、quota世代を照合する。同じConversation/Storeだけを許す。
3. slotとexact Turn identityを含む不変quota世代をexclusive作成、fsync、Windows write-through
   rename、exact readbackで公開する。世代は前世代のSHA-256を含む。
4. ledgerとslotsを同じtransactionでCOMMITしてからprovider transportへ進む。

accepted v2 snapshotのConversation＋Turnから本文を含まないrequest keyを得る。
同じrequest keyは別通知・再入・別PIDでも拒否する。receiptの再取得を再実行権限にしない。
取消・失敗・timeoutで返す操作はない。COMMIT return loss後に整合した記録が残れば消費済み。
quota公開後にDBがrollbackした場合、partial/publication不明、世代欠落、DBだけのreset等は
自動修復せず試験を閉じる。古い正常世代へのfallback、missing DBの再作成は行わない。

quotaの`provider_outcome=UNVERIFIED`は枠取得だけの証拠であり、API到達や通信成功ではない。
枠取得後・provider前に終了した場合も枠は消費済み、または不整合で停止のまま保持する。
今回のFake E2Eは別にtransport call数、completed保存数、Speech数を照合する。

GUIの事前確認は起動時およびworkerが得た単調な消費数だけを読む。SQL/fsyncをGUIのsendで
待たない。別PIDによる消費をまだ知らない場合も、worker側の耐久確保がproviderを拒否し、
既に製品へ受理された本文は既存Turn/terminal保存責任に残る。既知の枯渇は入力受理前に拒否。
Input ownerは明確な事前`OpenAIChatServiceError`を`NOT_READY`の正式拒否receiptにし、
Editorの未確定ack責任を作らず、未送信本文を保持する。

同権限の外部主体によるDB・manifest・全世代の整合した巻戻し、敵対的path交換、電源断後の
媒体完全保全を認証する仕組みではない。root全体の外部restoreは禁止。checksumは認証ではない。
Python auditはnative Qt/DLLの全I/OやOS全体を監査するsandboxではない。

## モデル・上限・費用の後続承認

| 項目 | 固定／未決 |
|---|---|
| model / API / endpoint候補 | exact `gpt-5-mini` / text-only Responses / `https://api.openai.com/v1/responses` |
| reasoning / truncation | `minimal` / `disabled` |
| store / SDK retry | `False` / 0 |
| 総送信数 | 最大3（失敗・取消・別PID通算、過去10月18日の1回とは独立） |
| capacity | `gpt-5-mini-text-responses-20261020-r1`、2026-11-19 09:00 JST失効 |
| 製品の生成予約 | 32,768を維持。context/policy上限を緩和しない |
| 実際のwire出力上限 | 明示16～32,768。専用serviceで予約以下に狭め、product既定値は変更しない |
| availability / project / key / 費用承認 | すべて実試験前に別Taskで必要。現版はReal API Not Authorized |

容量は受理時とprovider境界の既存Clockでも検証し、失効/不明モデルでfallbackしない。
公式モデルページの情報はアカウントでの提供可否を証明しない。今回の閲覧ではDeprecated表示も
観測しており、後続Taskでalias提供状況・利用権限・capacity revisionを再確認する必要がある。
[公式モデル情報](https://developers.openai.com/api/docs/models/gpt-5-mini)を参照。

`BoundedTrialService.estimate()`は、別途確認した入力/出力単価を引数で受け、
`3 × ((327680 + 8192) × 入力単価 + wire出力上限 × 出力単価) / 1000000`
の未承認見積もりを返す。単価の単位はUSD/1M tokens。cached割引は仮定しない。
byte-based local unitsはproviderのexact tokens/請求の保証ではない。単価出典・確認日・対象plan、
入力token上限の根拠、最大費用USD、ユーザー承認額を後続Taskで提示する。
この見積もりだけでは承認済みにできない。今回、単価や費用を固定して実行する機能はない。

`max_output_tokens`はreasoningと可視出力を含む。過去の256を流用せず、長文設定とreasoningに
必要な量を後続で判断する。incompleteは成功保存・発声へ昇格しない。
[公式reasoningガイド](https://developers.openai.com/api/docs/guides/reasoning)を参照。

後続Taskでは回数（失敗も通算）、exact model、提供確認、project/key選択、公式送信先、
実出力上限、timeout、単価情報と最大費用を明示承認する。キーはINI/SQLite/manifest/logへ
保存しない。承認に加え、独立レビュー済みの通信実装が必要であり、現版のflagでは解除できない。

## 検証と独立レビュー申し送り

実装者の自己検証。推奨GPT-6.1 Sol / Very High、実行Model/Effortとのexact一致は取得手段がなく未確認。
開始共有7-day Usageは72%。差分をTask単独消費量としない。終了値・commit SHAは最終報告に記録。

`tests/test_bounded_trial.py`と`bounded_trial_probe.py`は実Qt event loop・永続製品graphで、
日本語50,000文字の全文、履歴0→1→2、同一Store/Conversation、別PID、completed finalだけの
Speech、Fake Speech中Stop、WAV/source/worker帰還、正常AppCloseを検証する。
4回目の本文保持を確認した後、テスト自身が合成draftを明示編集して終了する。
診断JSONはPID・identity・件数・boolのみ。本文・delta・キーを診断に出さない。

認証相当、timeout、incomplete/failed/status欠落、取消、容量不足/期限切れ、quota枯渇、
publication失敗/return loss、COMMIT不明、6 PID競合、外部kill、exact snapshot再入、改変/欠落を
Fakeで検証する。通常製品の保存UNKNOWN・古いcallback・切替・AppClose競合は既存回帰で確認する。
初回E2EのAppClose watchdog FAILは事前拒否receipt欠落を検出したもので、修正後PASSと区別する。

過去2026-10-18のread-only `verification-summary.json`/`trial.py`は旧mainの実API1回、保存、
終了、別PID復元の証拠。今回のv2複数送信・長文・Fake TTSの実API検証へ読み替えない。

Astra / Highでは、quota公開とCOMMITの順序、同時PID・戻り値喪失時の拒否、request keyの一意性、
出力予約とwire capの関係、環境bootstrap、root/Settings/Store照合、既存Input拒否receipt変更、
final-only Speechと物理帰還を実コードから独立評価する。保留branch、保護manifest、
Recovery再入場、R5 VERIFIED_RETAINED、v1 canonical bytesを変更していないことも確認する。
本Taskで独立レビュー自体は実施していない。

### 最終自己検証結果（2026-10-21）

| 対象 | 結果 |
|---|---|
| Bounded専用＋Input admission＋Persistence Bridge | 162 PASS（専用31件を含む）、exit 0 |
| 長文v2／corrections／Speech／別PID／Stop／TTS admission | 171 PASS、exit 0 |
| Recovery Startup再入場／別PID／Recovery Completion／TurnPersistence／Chat Execution | 1188 PASSの後、環境起因21件を条件是正して21 PASS。分割1209 PASS |
| Input/AppClose | 短い新規rootで37 PASS、exit 0 |
| 既存Smoke/path | 78 PASS / 1 SKIP / 1 DESELECTED、exit 0 |

合計1657 PASS（分割実行。全suite一括PASSではない）。`outputs/bounded-prep-baseline/`に
各JUnit XML、main SHAのread-only archiveを新規保存した。専用試験rootはTask用visualizationsの
`b13/`、R5は許可された`outputs/long-character-v2/bprep1/`。既存診断を上書きしない。
`b13/test_50000_history_distinct_pi0/trial/diagnostics/bounded-{first,resume}.json`は本文を含まない
PID・identity・件数・終了証拠。実通信・実TTS・実音声デバイスの検証件数は0。

途中の失敗を以下のとおり区別する。

- 初回専用E2Eは4回目拒否後の未確定Editor dutyでwatchdog終了。Inputの正式拒否receiptへ修正。
- 実Launcherテストの初回は、テストの最小環境にHOME/USERPROFILEがなくpath保護判定前に拒否。
  テスト専用homeを明示した後にPASS。実キーや実homeの設定をコピーしていない。
- v2初回53 FAILとRecoveryの1 FAILはfixture許可外rootに対する正しい隔離拒否。
  所定のfixture rootで再実行してPASS。guardとassertionを緩和していない。
- TurnPersistenceの20 subprocess FAILは既定sandbox TEMPでStore作成/cleanup権限に失敗。
  新規`outputs/bprep-temp1/`を当該processのTEMP/TMP/TMPDIRに指定して20 PASS。
  OS/ACL/venvを恒久変更していない。
- Input/AppCloseの1 FAIL＋teardown ERRORは長いvisualizations rootで再現し、未変更main
  `09bc549267a33dda074665cae6e58fb34c9d8365`のコードでも同じ未retired／result delivery pendingを確認。
  短い新規rootでは全37件PASS。path条件に依存する根因はUNKNOWNのまま引き継ぐ。
- hardlink/junction作成はsandboxでWinError 5。専用root内だけの権限付き再実行でPASS。
- 旧Smoke short-name起動テストは旧synthetic model/37出力の期待がv2契約と不一致だったため、
  exact gpt-5-mini/32768へ追従させた。製品容量判定は維持。
- SKIPは別volume/SUBST条件のaliasテスト。旧Smokeの`fake_product_multi_process`は実HKCUと
  LOCALAPPDATAのmetadataを検査するため除外し、今回の別PID E2Eで直接の隔離検証を行った。

実API品質・token実測・請求・project/key対応・モデルの実提供、実GPU/TTS、電源断や同権限の
整合した全証拠改変、native DLLの全I/O、独立Astraレビューは未検証。実行していない検証を
過去ログやFake結果からPASSとしない。
