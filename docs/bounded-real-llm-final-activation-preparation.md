# Current v2 — Live Trial Final Activation Preparation

現時点の接続判断と承認後の具体的手順は後続の
[Final Activation Wiring](bounded-real-llm-final-activation-wiring.md)を参照する。
既存offline接続を再利用し、実identityの登録方法・完全pin・二つのsealの限定変更は後続承認対象。
本書の準備時点UNKNOWNは履歴であり、wire4096/60等の確定条件とは分ける。

後続の[Approved Configuration Wiring](bounded-real-llm-approved-configuration-wiring.md)で、wire上限
4,096 tokens、timeout 60秒、Windows User取得元、USD 1計画目標等を候補として固定した。
以下の該当UNKNOWNは準備時点の履歴である。実Project/credential identity・digest・試験/root/認可ID・
実行期間は未確定で、実認可/実キー/実通信の未承認と二つのseal閉鎖は継続する。

2026-10-21 JST。対象の開始commitは`25e6766abe2a5ece117cc256bc99e1e6b766bb65`。
**Final Activation Preparation Complete / Independent Review Pending / Real API Not Authorized**。
今回の成果は、既存コードの残存差分の確定、オフライン検証、有効化前の条件・手順の明文化である。
実認可発行・実資格情報取得・実SDK通信経路の実行は許可しない。

後続の[Scoped Activation Wiring](bounded-real-llm-scoped-activation-wiring.md)では、Astra Final Auditが
実試験前に必要とした限定bootstrap・承認条件固定・credential identity照合の接続を追加した。
以下の「今回offline追加なし」はこの文書作成時のscopeを指す。実APIは引き続き未承認である。

## 残存差分の判定

既存の[設計入口](architecture.md)、[Trial](bounded-real-llm-trial-preparation.md)、
[Transport](bounded-real-llm-transport-preparation.md)、[Admission](bounded-real-llm-live-admission-preparation.md)、
[Execution](bounded-real-llm-live-execution-preparation.md)、[Cleanup](bounded-real-llm-cleanup-ownership-correction.md)、
`outputs/cr22-review/review-report.txt`と実コードを照合した。
CR22の判定はPASS_WITH_NONBLOCKING_FINDINGS、cleanup P2 RESOLVED、限定offline READY、実API NOT_AUTHORIZED。
独立した「2026-10-17最新版開発方針」の原文は今回も特定できず、出典UNKNOWN。

| 分類 | 現状・根拠 | 今回の扱い |
|---|---|---|
| A 実装・独立レビュー済み | `ResponsesWirePlan`、immutable v2 snapshot、Admission、`ExecutionIssuer`／`ExecutionGate`、外部3枠台帳、`ProductExecutionObserver`、短期lease、SDK構築、exact cleanup、既存AppClose接続。上記文書とCR22にレビューの範囲を記録 | 再実装せず再利用。独立PASSを実API検証と解釈しない |
| B 実装済み・実経路では未接続 | `PreparedRealTrialPaths`／`PreparedRealAuthority`のbootstrap準備、`issue_real`／`load_real`、`SelectedCredentialSource`／`SelectedCredentialLease`、`_acquire_execution`内の実factory分岐 | source sealを維持。実domainを選ぶ専用compositionと取得元接続は将来の有効化差分 |
| C 今回必要な未実装offlineコード | **なし**。条件結合・発行・消費後handoff・factory・cleanupの共通アルゴリズムは既存Mockで実行可能 | 製品／testコードの追加・変更なし。汎用認可・cleanup ownerも追加しない |
| D 別途承認 | exact条件、実domainの新規登録、取得元とproject／credential identity、有効実認可発行、実キー使用、通信、費用、実行 | 未承認。実資格情報adapterを推測実装しない |

「offlineコードの不足なし」は実試験READYを意味しない。Bの具体的接続、二つのsealの変更、
それらの独立確認が必要であり、現commitの環境・CLI・INI・root・疑似認可の操作からは解除できない。
通常製品の汎用OpenAI経路の存在は、本限定trialの認可・枠・実行権限を与えない。

## 論理順序と既存実装の対応

| 順序 | 既存境界／将来の作業 |
|---|---|
| 1 条件承認 | 後述のUNKNOWNを埋め、承認証跡と`conditions_revision`、candidate ID、試験IDを対応させる。値の構築だけでは権限にならない |
| 2 認可／identity検証 | `ExecutionIssuer`の一度限りの発行、耐久artifactのexact readback、domain分離。現`issue_real`／`load_real`はsealで拒否 |
| 3 Character／Conversation／Store／root | `TrialTransportBinding`、REGISTERED bytes、file identity、INI、schema、genesis、固定外部台帳の登録を照合。消費0件でも省略しない |
| 4 model／endpoint／容量／wire／期限 | `LiveAdmissionContract`、`AcceptedAdmissionRequest.validate`、`ResponsesWirePlan`、`AdmissionClock`。request snapshotのinstructions digestとも一致が必要 |
| 5 READY／Recovery／AppClose／cleanup | exact `ProductExecutionObserver`が既存adapter/core/Storeの同一snapshotを観測。pending attemptがあれば新規送信拒否 |
| 6 耐久消費／readback | `ExecutionGate.consume` → `RequestBudget.reserve_trial`。registry → external → root排他、外部quota先行、両DB COMMITとreadback。UNKNOWNをrefundやretryへ変換しない |
| 7 credential取得 | `SelectedCredentialSource.acquire(proof)`。取得前後に認可・消費・owner・取消・期限・selectionを再検証。実取得adapterは未接続 |
| 8 SDK構築 | `_acquire_execution`／`_construct_owned`。取得済みleaseのselectionを照合し、transport／HTTP／SDKをconstructor副作用前に同じattemptへ保持。現実entry sealで到達拒否 |
| 9 Transport送信 | immutable `AcceptedResponsesRequest.create_kwargs`。Responses entry直前にもledger readback後のfresh owner・期限・selection・Stop/AppCloseを再検証 |
| 10 terminal／close／AppClose | 既存terminal保存とfirst winnerを継続。正常client close帰還 → lease release正常帰還 → attempt解放 → worker帰還 → executor外側receipt → 既存AppClose barrier |

この表は一つの巨大transactionを追加する設計ではない。既存のowner・排他・再検証を維持する。
SDK timeoutは各I/Oの待機上限であり、stream全体の絶対終了期限ではない。
停止・期限切れ後もaccepted terminal保存とcleanup責任は残る。

## 固定候補と未承認条件

候補はtext-only Responses、endpoint `https://api.openai.com/v1/responses`、exact `gpt-5-mini`、
reasoning `minimal`、truncation `disabled`、`store=False`、SDK retry 0、通算最大3送信。
合成Characterの50,000文字を全文投入し、同じConversationで2送信 → 正常AppClose → 別PIDで3送信目。
Fake Speech／Mediaのみを使用する。

| 必須項目 | 確認状態／有効化前の決定 |
|---|---|
| 実際の提供可否 | **UNKNOWN**。公式掲載とDeprecated表示は確認できるが、project利用資格・実成功・alias実体を証明しない。モデルを無断置換しない |
| capacity revision／期限 | 現コード`gpt-5-mini-text-responses-20261020-r1`、失効2026-11-19 09:00 JST。今回延長なし。期限内の実行と再確認が必要 |
| 公開最大context／output | 400,000／128,000 tokens。製品生成予約32,768、v2本文枠327,680 units、margin 8,192を別に維持 |
| 最大入力／出力評価 | 実試験のprovider token数は**UNKNOWN**。50,000文字をtoken数と同一視しない。0／1／2履歴を含むexact requestの評価と承認が必要 |
| 実wire上限O | **UNKNOWN**。明示必須、既存契約内16～32,768。Mock 4,096も製品予約32,768も承認値ではない。reasoningを含む |
| 実timeout | **UNKNOWN**。明示必須、Mock 30秒を流用しない。I/O timeoutと試験実行期限を区別 |
| project／credential identity | **UNKNOWN**。`CredentialSelection.project_id`／`key_selection_id`、取得元が保証するidentityの照合方式、lease解放責任を承認する。自己申告IDだけを認証証明にしない |
| 資格情報受渡し元 | **UNKNOWN**。env／ファイル／Credential Manager／サービスを暗黙選択しない。実キーの存在照会も未実施 |
| 費用上限 | **UNKNOWN**。下記の公開単価・入力評価・O・料金条件を用い、ユーザーが明示承認する |
| 実行開始／失効 | **UNKNOWN**。`not_before`／`expires_at`をcapacity期限内に固定し、条件revisionと結合 |
| 試験／認可ID・root・保存先 | **UNKNOWN**。新規専用real domain、root、登録後のexact Store／Conversation、認可IDを確定する。既存Fake記録を移行しない。固定外部台帳以外の新規永続保存先は未承認 |

認可の`authorization_id=candidate:<id>`は条件候補のidentityである。実artifactの
`real-api:<trial-id>`、real grant kind、registryのdomain、exact ledger bindingの一致が別に必要。
発行ID・条件ID・試験IDを同義にしない。期限・値の一致だけでは実認可は成立しない。

## 費用評価の根拠と限界

2026-10-21 JSTに取得した[公式モデルページ](https://developers.openai.com/api/docs/models/gpt-5-mini)は
標準text単価を1M tokens当たり入力USD 0.25、cached入力USD 0.025、出力USD 2.00と掲載する。
[公式料金ページ](https://developers.openai.com/api/docs/pricing)も参照したが、取得本文には
`gpt-5-mini`の行がなく、当該単価の根拠はモデルページである。実行時に再確認する。

実wire上限をOとし、既存の保守的な計画入力枠`327680 + 8192 = 335872`を用いると、
cache割引を仮定しない3送信の計画見積りは
`3 × (335872 × 0.25 + O × 2.00) / 1000000 = 0.251904 + 0.000006 × O USD`。
これは実token計測・承認済み費用上限・請求額の絶対保証ではない。
byte-based unitsとprovider token数の差、reasoning、API framing、料金／alias変更、税・為替、
project課金制御・処理tierを確認する。text以外・tool・追加API・retryは試験対象に追加しない。
token counting API／models API／実キー照会は今回行わない。

## 未承認時の遮断とcleanup不変条件

- `_require_real_issuance()`と`_require_real_entry()`は入力を評価せず型付き拒否する。
  実登録・実発行・実source property・実SDK構築前に停止する。偽real型、dict、candidate、
  Fake登録、疑似認可、環境・INI・CLI変更から実権限に昇格しない。
- 共通factoryのoffline実行は、test source overrideとexact `DummyCredentialSource`＋
  exact `httpx.MockTransport`に限定する。実SDKライブラリのMock client構築と実client構築を区別する。
- close失敗・return loss・部分constructor失敗では、既存transportがexact資源・lease・attempt・
  spend proofを保持する。ContextVar reset、worker帰還、registry退役、HTTP `is_closed`を回収証拠にしない。
- 新規送信を閉じ、adapterの`pending_cleanup`／generation → `persistence.execution` blockerへ接続する。
  完成済み応答／terminal保存とcleanup結果を混同せず、Stop/AppCloseのwinnerを後着で置換しない。
  不明closeの自動retry・枠返却・自動再送・責任解除を導入しない。

## 後続作業を分けた手順

| 区分 | 必要作業 |
|---|---|
| ユーザー承認：条件 | 上記UNKNOWN、exact model提供、容量期限、最大入出力、wire O、timeout、総費用、期間、試験／認可ID、root／保存先、project／credential identity・取得元・保存有無を確定 |
| コード変更 | 既存`PreparedRealTrialPaths`を選ぶ限定bootstrap／compositionを接続。正規Store ownerを再利用し、初期登録後にexact bindingを確定。承認された取得元adapterを`SelectedCredentialSource`へ接続し、identity保証とlease解放を検証 |
| コード変更と独立確認 | 二つのsource sealを変更する具体的差分を作り、承認条件に限定した認可発行・entryへ接続。Fake domain／artifactを受理しない。未知条件を許す汎用flagへ置換しない。オフライン回帰・独立レビューを完了 |
| ユーザー承認：実行 | 当該commitと条件に対して、有効実認可発行、資格情報取得・使用、実SDK／HTTP通信、最大3送信と費用を明示承認。コードレビューのPASSだけで実行しない |
| 実行時操作 | 開始Git／保護対象／固定台帳／期限を確認し、新規専用real domainをbootstrap。ユーザー承認条件とのexact照合後に一度だけ発行。2送信と正常AppCloseの証拠を取得し、別PIDで同じroot／Store／Conversation／認可・残枠を照合して3送信目。4回目拒否・draft保持・terminal・client／lease／Store／executorの物理帰還を確認 |
| UNKNOWN時 | 発行戻り値喪失、COMMIT不明、partial、kill、close不明から再発行・再送・root再作成・残枠補充をしない。証拠・未完責任を保持し停止。cleanup故障は正常AppClose成功に数えない |

現commitにはreal launcher、実credential取得adapter、解除用の設定／CLIはない。
将来の有効化変更でも通常製品のpersistence既定OFF、v1/v2、R5 VERIFIED_RETAINED、
Recovery／Startup、exact Stop、terminal保存、AppCloseの契約を維持する。

## 検証と独立レビューへの申し送り

今回の実行記録は`outputs/final-activation-prep/`に保持する。既存log・cache・backup・
外部登録は変更／削除せず、新規Fake fixtureだけを使用する。結果は同directoryの報告に記録する。

最終の分割focusedはcleanup全21件、実seal、正常／拒否の別PID製品E2E、長文exact wireを
選び、**25 PASS**。先行の146件まとめ実行は132 PASS表示後にrunnerの600秒上限でTIMEOUTし、
完了PASS群には数えない。収集順のLive Execution48件、Admission／Transport77件を通過して
cleanup途中で上限に達したことをcollection logと照合した。初回のpytest log handler初期化時の
guard拒否（INTERNALERROR）も別に保持する。保存先を新規logへ明示して解消し、判定条件は緩めていない。
今回のTIMEOUTを、原因UNKNOWNの過去Startup watchdogと同一視しない。

台帳の関連回帰はroot巻戻し、両側publication／COMMIT UNKNOWN、消費0件での未登録Store、
戻り値喪失、同一snapshot再入、外部／root publication間のkillを選び、**16 PASS**。
完了した分割runは計41 PASS、FAIL／ERROR／SKIPなし。先行TIMEOUTの132 PASS表示は合算しない。
外部台帳の既存1,701行／10,079ファイルはlogical rows・file identity・size・SHA256が不変。
新規160 Fake登録／995ファイルだけを追加し、registryの新規preparationはすべて
`puella-offline-fake-authority-v1`／`offline-fake:<id>`／`real_api_authorized=False`を確認した。
有効実認可発行、実credential操作、本物の通信transportを持つSDK client生成、実API entryは0。

長fixture pathの保存／終了FAIL・teardown ERROR（base／feature双方で既存再現）、Startup watchdog原因、
過去native異常、clipboard／Qt app-data layout、Windows junction／hardlink権限、長文Editor性能、
continuous full suiteは未解決／未確認のまま。短pathや今回のfocused PASSで解消済みにしない。

Astraでは、C=不足なしの判定とB/Dの境界、実sealが全entryより先であること、承認条件と
発行artifact／snapshot／wireの一致、実sourceのidentity保証が依然未接続であること、
同じ外部台帳・Storeを別PIDで継続する3枠制約、cleanup P2契約の非変更を重点確認する。
実試験の承認・有効化差分への独立レビューは別途必要である。
