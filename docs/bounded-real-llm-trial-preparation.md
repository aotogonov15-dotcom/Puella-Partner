# Current v2 — Bounded Real LLM Trial Preparation

本基盤は **offline Fake専用**。実API、token counting API、課金、実GPU/TTS、実ユーザーDB移行は
未承認であり、有効化する引数・資格情報読込み・実clientへのfallbackはない。
通常起動のpersistence既定OFFと明示`--persistent`を維持する。

## F1/F2修正後の認可境界

2026-10-21のAstra設計決定（DESIGN_READY）とユーザー承認により、固定の
`C:\onseiAi\PuellaPartner-Trial-Authority\` を追加した。`OfflineAuthority` は
**offline Fake専用**で、`authorization_id=offline-fake:<trial-id>` と
`real_api_authorized=False` を登録する。この保存先をCLI、INI、DB、環境変数で選択する機能はない。
実API認可は発行せず、設定変更・Fake消費・root破棄から実API認可へ昇格する経路もない。

外部ディレクトリの初回作成はTask中の明示的な `OfflineAuthority.provision_new()` 一回だけ。
Launcherはこれを呼ばない。既存物があると作成を拒否し、欠落・破損した台帳の再作成や
自動修復はしない。親・対象のcanonical path、祖先alias、volume/file identityを確認し、
`authority.json` がディレクトリとregistry fileのidentityを固定する。ACLは変更しない。
`registry.sqlite3` のtrial IDとrootはそれぞれ一意で、同じIDやrootへの枠再発行を拒否する。
新しいFake試験の登録は実送信権限と無関係であり、過去の実API枠を増やさない。

各試験の外部 `<trial-id>/` に `preparing.json`、`prepared-root.json`、`registered.json`、
`request-budget.sqlite3` と `quota/0000.json`～`0003.json` を保持する。root側にも同じ登録と
消費世代を残す。本文、instructions、API key、tokenは台帳に入れず、identityと条件だけを保存する。
部分publicationの `.pending` と未知artifactは停止証拠として保持し、cleanupしない。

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
Characterメニューの合成`Smoke Test — 音声`から、初期登録済みのメイン会話を開く。
同じ試験ではroot、ID、モデル、出力上限を変えない。再作成や別rootを予算回復に使わない。
別試験の実API権限をこの初期化操作が与えることはない。

`TrialPaths`は`SmokePaths`のcanonical path、祖先reparse/hardlink拒否、環境配置を再利用する。
新規rootに合成Character（日本語50,000文字のdetailed_prompt）、合成無音reference WAV、
新規INI、Smoke予算DBを作る。外部PREPARINGを先に公開し、隔離子processの既存
`ConversationStore` ownerがfresh schema 2と合成CharacterのConversation一つを作る。
空履歴・schema・bootstrap・filesystem identityを確認し、既存SettingsWorkerでmain参照を保存する。
Store QThreadとSettings threadを物理終了した後、外部とrootへREGISTEREDをexclusive耐久公開し、
readbackと再開検証を完了する。初期inventoryで既存app/INI/DB/control artifactを拒否し、
owner排他後にも新規条件を確認する。途中停止時に既存Storeを採用して登録を補完しない。
両REGISTEREDが耐久成立した後の戻り値喪失だけは、再初期化せず通常reopenで照合できる。
実ユーザーのCharacter/Settings/SQLiteをimport・コピーしない。INI fallbackは無効。
環境はOS位置と専用rootのcache/temp等に置き換え、`.env`を読まない。
Qt/providerのimport前にLauncher環境を設定する。再開では先に静的path/plan検証を行う。

`.puella-bounded-trial.json`、Smoke marker、予算内contract、quota初期記録を照合する。
固定モデル、capacity revision/期限、root、最大3件、出力上限、store/retry等が一致しなければ拒否する。
合成Character/Voice/WAV、INIの既知schema、top-level namespaceも検証する。
**消費0件でも**登録Store/Conversation/Character、root・DB等のfile identity、canonical path、
INI参照、bootstrap、migration metadataを確認する。IDのみコピーした別DBもSQL open前に拒否する。
登録時だけの空履歴条件と、通常再開後の履歴検証を分ける。製品Startupで
通常の履歴検証・Recovery gateを適用する。予算枯渇後も閲覧・Stop・AppCloseは可能。

`compose_persistent_application`、既存Startup、Input/Binding/TurnPersistence/Bridge/Speech/
AppCloseをそのまま使用する。固定Fake worker recipeとFakeMediaを注入し、製品TTS admission
guardを通す。会話保存owner、worker終了owner、migration engineを追加しない。
隔離DB検査は短命のread-only connectionであり、検査後にcloseする。
既存Storeにoptional `startup_guard` を渡し、排他取得直後（discovery/SQLite open前）とREADY直前に
登録を再照合する。通常製品の既定はno-op。worker送信境界ではsnapshotのCharacter/Conversationと
現在ownerのStore IDを登録へ照合する。検査間の敵対的交換を完全防御するhandle-relative IOではない。

## 耐久予算とexact request

`RequestBudget` のslots、trial ledger、exclusive quota publicationとexact readbackを再利用する。
外部側を正本とし、同じ世代・receiptをroot側に残す。外部registryの `BEGIN IMMEDIATE` を
両消費DBのCOMMIT/readbackが終わるまで保持し、別PIDを直列化する。順序は
registry → external budget → root budgetで固定し、Store QThread/Settings/file workerを待たない。

1. 登録・root/Store・INI・双方の全slots/requests/quotaを検証する。不一致は送信前に停止する。
2. 外部quotaへ次世代の消費証拠をexclusive作成、fsync、Windows write-through rename、readback。
3. root quotaへ同じ証拠を耐久公開し、root DBのrequests/slotsをCOMMITする。
4. 外部DBもCOMMITし、外部排他を保持したまま両方のexact rows・hash chain・登録を再確認する。
5. 成功したその実行だけがprovider entryへ進む。receipt再取得による再実行はしない。

外部quotaのdurable publicationが先行するため、その後にSQL COMMITが不明でも枠を再利用しない。
二つのDBと二つのquotaは単一transactionではない。片側だけのpublication/COMMIT、partial、
readback/通知/return lossは、消費済みまたは不整合停止として保持する。推測同期・巻戻しはしない。
古いrootは残枠があっても世代不一致で拒否する。外部記録の保持が上限の前提である。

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

保証は、未変更Launcherのprovider entryと、**外部台帳を保持してrootだけを巻き戻す場合**に限定する。
外部台帳とrootの整合的巻戻し、ソース変更、別経路の直接API、外部台帳自体の完全な改ざん耐性、
ディスク故障・媒体全体の巻戻し、実請求額の絶対上限は保証しない。checksumは認証ではない。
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
公式モデルページの情報はアカウントでの提供可否を証明しない。前回準備TaskではDeprecated表示も
報告された。本F1/F2 Taskでは外部API/モデルページを照会していない。後続Taskでalias提供状況・
利用権限・capacity revisionを再確認する必要がある。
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

## 前回準備Taskの検証と独立レビュー申し送り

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


## F1/F2修正の検証・引継ぎ（2026-10-21）

修正前の独立probeは `C:\onseiAi\bri21\counterexamples.log` にroot巻戻しで3+3=6 entry、
`preseed-valid.log` に予算0の正規metadata付き未登録Store採用を記録している。本Taskはこれらを
変更せず、修正後の独立したFake回帰を追加した。最終件数・local commitは終了報告に記録する。

今回の新規証拠は `outputs/f12-correction/` のJUnit XML・ログ・台帳inventoryで保持する。
専用rootはTask用visualizations内の `f12-*` / `f12t*`。外部台帳は上記固定保存先だけ。
障害注入で欠落/破損させた当該テストの元fileは、隔離rootのdiagnosticsまたは保持snapshotへ
移して残す。既存ログ・backup・cacheは変更しない。実ユーザーDB、HKCU、実LOCALAPPDATAは利用しない。
外部SQLite以外の第二Store ownerや長期稼働サービスは追加していない。

再開は、REGISTEREDが外部/root双方で一致し、外部台帳・root/DB identity・世代・製品Startup /
Recovery gateをすべて通る場合だけ。同じtrial ID/rootの初期化をやり直さず、PREPARING、片側登録、
UNKNOWN、破損の成果は保持して停止する。保持責任は利用者にあり、このTaskでcleanupしない。
実API認可の発行、独立Astraレビュー、main統合、pushは後続の別判断である。

Astra / Highへの重点申し送り:

- rootを保持したまま古い消費世代へ戻すケースと、rootのfile identity自体を交換するケースの両方。
- registry排他が両COMMIT/readbackを跨ぎ、外部quotaだけ成立したUNKNOWNから再認可しないこと。
- 初期inventory後の混入をownerの排他後guardでSQLite open前に拒否し、0消費でも全登録を照合すること。
- 台帳拒否時の未送信本文と既受理terminal保存、Stop/AppClose/worker帰還を既存ownerが維持すること。
- Fake認可を実APIへ昇格できず、保護branch/manifest、v1/v2 Policy、R5契約を変更していないこと。


### F1/F2最終自己検証結果

判定: **F1/F2 Correction Complete / Independent Review Pending / Real API Not Authorized**。
推奨GPT-6.1 Sol / Very High。実際のModel/Effortとのexact一致は取得不可。
開始共有7-day Usageは81%。終了値とlocal commit完全SHAは終了報告および
`outputs/f12-correction/verification-summary.json` に記録し、差分をTask単独使用量と断定しない。

| 検証 | 最終結果 |
|---|---|
| 専用認可・予算・初期登録・障害注入・別PID E2E | **70 PASS**、`bounded-complete.xml` |
| Store / Startup / Settings / Recovery / Input / Bridge / AppClose / Speech | 568 PASS + fixture保存先を是正した1 PASS = **569 PASS** |
| v1/v2、R5 VERIFIED_RETAINED、長文、別PID | **105 PASS**、`v2-r5.xml` |
| 異なるtest node合計 | **744 PASS**。全suite一括PASSではない |
| 実app-dataのpathを照会する既存テスト | **1 DESELECTED**。final SKIP / TIMEOUTは0 |

修正前は独立保存probeの同一path・同一IDで3+3=6 entry、予算0で未登録Store採用。
修正後は1/3消費後の全root交換と、file identityを保持した古い世代への巻戻しの両方で、
別PIDの追加entryが0。残り2枠でも拒否する。6 PIDのFake transport競合は3 entryだけ成功。
同じID/旧rootへの再初期化、別root/台帳指定、重複Turn、root/外部それぞれのpublication前後・
COMMIT UNKNOWN、両記録成立後の通知喪失、外部公開直後kill、予約後killで再発行しない。
外部の欠落・破損・未知世代・PREPARING証拠破損も拒否する。

F2は0消費で、正規schema/control metadata/INIを揃えた別Store、別Character/Conversation、
同じStore IDを持つ別file、bootstrap/INI変更、未知Store artifact、同一pathのroot交換を拒否。
初期inventory後とowner排他後の差替えもSQLite採用前に拒否する。初期化中断や片側REGISTEREDから
既存Storeを採用して補完しない。合法な新規登録と0送信の別PID再開もPASS。

最終E2EはPID 16376 → 35512、Store `e6f9fbf443434d9ab6c1709580425a3c`、
Conversation `fe7ef6c805f94e13852f4446ec8c0d72` を維持。50,000文字全文、履歴0→1→2、
2往復→正常AppClose→別PID1往復を確認した。completed finalだけが各一度Fake Speechへ入り、
Speech中exact Stop、source/WAV、worker、QThread、Settings、executor、native objectの帰還を確認。
4回目拒否時にdraftと既存requestを保護した。
別のPID 36156では台帳拒否後も既受理TurnのFAILED terminal本文を保存し、次の未送信draftを保持。
transport/Speechは0、Store/Settings/runtimeの物理帰還と正常AppCloseが成立した。

途中結果を最終PASSから分離して保持する。

- 33桁IDを使った手動checkは作成前に拒否。初期子processは合成HOME/LOCALAPPDATAがrootの子に
  なる保護判定で停止した。合成bootstrap配置を修正し、正規環境への切替後に作成する。
- 初回テスト収集は編集時のIndentationError。修正後の `bounded-second` は30 PASS / 1 FAIL。
  最小環境にPATHがなく、隔離前の親でPySide6をimportしたことが原因。親での再openを除き、
  子で登録/readbackを完了し、Launcherは環境隔離後にQtをimportする。
- `bounded-third` は57 PASS / 1 FAIL。fixtureの直接Character更新を既存immutable triggerが正しく拒否。
  正規schemaを維持した混入fixtureへ修正した。
- `bounded-fourth` は27 PASS / 1 FAIL / 34 ERROR。子process実行中にソースを変更し版が混在した。
  この回を合格根拠に使わず、コードを固定して66 PASS、その後の自己レビュー補強後に70 PASS。
- coreの1 FAILはR5 fixtureを許可namespace外に置いた条件誤り。同じnodeを所定の新規保存先で
  1 PASS。guard・assertionは緩和していない。
- 故障注入のUNKNOWNは期待される消費/停止結果であり、通信成功・保存成功へ読み替えていない。

外部台帳のdirectory identityは `[3902970910, 49539595901153119]`。
`authority-inventory.json` に306件の**Fake専用**登録、各root、外部作成物2313 entry（directoryを含む）、
file identity、size、SHA-256を保存した。これは実API認可306件を意味せず、実API認可発行は0。
既存の台帳を削除・上書き・再初期化せず、新規登録と当該テスト自身の消費・故障注入だけを行った。
bootstrap調査root `f12-initial*` / `f12debug`、専用 `f12t2`～`f12t6`、
`outputs/f12-core1`、`outputs/long-character-v2/f12-reg1` / `f12-reentry1`、
`outputs/f12-temp1`～`f12-temp3` と検証ログを保持する。試験データのcleanupはしていない。

最終独立レビューでは上記のtrust boundaryと両COMMITを跨ぐ排他を優先確認する。
実API提供/費用/資格情報/請求、実GPU/TTS、全証拠の整合的改変、媒体故障は未検証。
前回からの長path AppClose差異の根因UNKNOWNは継続し、今回の長path E2E PASSだけで解消扱いしない。
独立した最新版開発方針ファイルは特定できず、実在するAGENTS.md、README、architecture、ADR-0009を適用した。
