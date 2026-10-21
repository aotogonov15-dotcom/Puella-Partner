# Current v2 — Bounded Real LLM Live Execution Enablement

後続の[Approved Configuration Wiring](bounded-real-llm-approved-configuration-wiring.md)でWindows User
adapterと合意済み設定候補を接続した。以下の「実取得adapter未導入」は本準備時点の記録である。
現在も実identity pin未設定・二つのseal閉鎖を維持し、実取得元へのアクセスはMockでのみ検証する。

2026-10-21。実認可発行処理・資格情報受渡し・SDK接続の**オフライン実装**。
**Live Execution Enablement Prepared / Independent Review Pending / Real API Not Authorized**。
実認可発行、実キー取得・存在確認、実API/token counting通信、課金、実GPU/TTSは行わない。
従来の[Live Admission準備](bounded-real-llm-live-admission-preparation.md)を拡張する。

## 実権限の閉鎖と分離

`app/smoke/live_execution.py` の `_require_real_issuance()` と `_require_real_entry()` は
無条件の型付き拒否であり、入力値を評価しない。環境、INI、CLI、root、API keyの存在、
candidate、Fake登録、疑似認可、real風dictや`RealExecutionAuthorization`の構築では解除できない。
従来の`PreparedResponsesTransport`／`PreparedLiveAdmissionTransport`も閉鎖を維持する。
通常製品の汎用OpenAIChatServiceや起動経路を実clientへ変更する作業は含まない。

| 対象 | 役割と権限 |
|---|---|
| `LiveAdmissionContract` | candidate ID、試験/root/Store/Conversation/Character、instructions digest、wire、容量revision/期限、project/key選択ID、条件revision、開始/失効時刻。値だけでは認可にならない |
| 既存`OfflineAuthority` | `puella-offline-fake-authority-v1`。既存Fake登録・消費のみ |
| 既存`OfflineRehearsalAuthorization` | in-memoryのAdmission疑似認可。実grantとして受理しない |
| `OfflineExecutionAuthorization` | `offline-execution-rehearsal-v1`、`real_api_authorized=False`。今回発行する唯一の新規疑似認可 |
| `PreparedRealTrialPaths`／`PreparedRealAuthority` | 別domainの新規登録・同じ3枠アルゴリズムの準備。登録時点は不活性。beginとreserveは実権限sealで拒否。今回の実登録・実枠発行は0 |
| `RealExecutionAuthorization` | 実grant用データ型。構築だけでは無効。正規の別domain登録、耐久発行記録、検証と実entry sealをすべて必要とする。今回の有効な発行は0 |

実用domainは`puella-sealed-real-trial-v1`／`sealed-real-responses-v1`で、Fakeの登録・消費とは
互換性を持たない。Fakeのroot/台帳を編集・移行して実用domainへ昇格させない。
同じ固定保存先とregistry schema・既存排他順序を再利用し、新しい認証service、保存先、
第二のexecution/DB/終了ownerは追加しない。registryの既存行や既存trialを変更しない。

## 一度限りの発行と耐久結合

`ExecutionIssuer.issue_real()`は最初にsealで拒否する。その先の発行処理を共有する
`issue_offline()`だけを新規Fake fixtureで実行する。発行前に登録済みの正規Store・canonical root・
Conversation・Character、同じwire/model/容量条件、有効期間、消費0件を確認する。
登録・枠の照合と発行は既存のregistry→external→root排他内で行う。

発行先は承認済み固定台帳の新規`<trial-id>/execution-authorization.json`だけ。
認可IDはdomain別prefix＋trial IDで一意、root/IDの再使用は既存registryが拒否する。
以下をimmutableに結び付け、既存`RequestBudget._publish`でexclusive作成、fsync、
write-through publication、exact readbackを行う。

- 条件全体、request形式、通算3件、wire出力上限、timeout/retry/store。
- 固定外部directory、registry/directory/external budget/root budgetのfile identity。
- 正規REGISTERED bytesのdigestとquota genesis digest。

既発行・消費済み・`.pending`・不明記録から再発行、補完、refundを行わない。
発行戻り値を失っても再発行は拒否する。完全公開済みの同じ記録のread-only照合は可能だが、
それだけで送信・自動再送しない。partialは元のFake entry／Store起動でも安全停止する。
新しいrecognized artifactにもcanonical構造・domain・登録identity・ledger digest検証を要求し、
既存の未知artifact拒否を緩和しない。時刻失効は送信gateで検査し、閲覧/terminal cleanupの
権限を期限切れgrantから取得する構造にしない。

`ExecutionGate`は発行記録の再照合→immutable request→既存owner観測→選択ID一致を確認し、
既存`RequestBudget.reserve_trial()`で耐久消費する。その成功した呼出しだけが続行する。
receiptはrequest/Turn、slot、quota digest、exact認可を保持するが、retry tokenにはならない。
quota publication／COMMIT UNKNOWN、通知/戻り値喪失、kill、同一Turn再入、別PIDでも返却しない。
rootだけの巻戻しは外部世代/identity照合で拒否する。
新transport自身が既存と同じ単調な消費数でUI事前拒否し、4回目や確定拒否後のdraftを保持する。
UIのsendでSQL/fsyncを待たず、競合の再判定はworkerの耐久消費が行う。
registryの排他検証失敗は既存の型付きprovider拒否へ分類し、5秒待機の延長・自動retryは追加しない。

checksumやfile identityを、同一ユーザー権限による全記録の整合的な改ざんに対する認証とは
表現しない。任意のPythonソース/private method置換、媒体全体の巻戻し、非協調path交換は
security sandboxの保証範囲外である。

## Owner接続と短期資格情報

`ProductExecutionObserver`は正規`PersistenceChatExecutionAdapter`内の**同一snapshot object**を
一意に照合し、既存coreのinitial materialization確認・entry証拠、Store write admission、
registry/current/Stop/fence、adapter shutdownを読む。新規のREADYやruntime authorityは発行しない。
実経路ではこのobserverのexact型を要求し、呼出し元が作ったbooleanだけを採用しない。
実製品を使うオフラインE2Eもこのobserverを使う。

`PreparedLiveExecutionTransport`は既存OpenAIChatServiceとTransportを継承する。
leaseの取得前、取得後、client構築後、SDKのResponses entry直前に、認可・期限・登録・
quota・model/wire・owner・選択identityと協調取消を再確認する。
時間を要するledger readbackの**後**にも正規ownerを新しく観測し、直前のRecovery/AppClose変化を
古い観測値で通さない。最後に新規admission閉鎖とexact取消を再確認する。
同じ境界で期限/容量と選択identityも再検証し、ledger待機中の失効を資格情報やHTTPへ通さない。
client/credentialを扱うのは既存workerの同じ呼出しframeであり、新規workerを起動しない。

`SelectedCredentialSource`は後続の承認済み取得元に対する小さな契約だけ。
実取得adapterは未導入で、env、`.env`、Windows Credential Manager、外部サービスを読まない。
`CredentialSelection`はproject/keyの非秘密選択ID、`SelectedCredentialLease`は短期の秘密値を
別に持つ。実経路では選択一致するexact leaseを要求する。実値をrequest/INI/SQLite/台帳/ログへ
保存しない。reprはredactし、leaseの参照をrelease、SDKに渡す一時参照もfinallyで解放する。

所有順序は既存worker→stream/client closeの正常帰還確認→lease release→worker帰還→既存executorの
外側post-return receipt→既存AppClose barrier。HTTP/SDK objectはconstructorの副作用前に既存transportの
exact attemptへ保持し、部分構築時もtransportへの責任を残す。close例外・return loss・lease解放失敗では
attempt/資源/lease/消費証拠を保持し、新規admissionを閉じる。ContextVarのresetは所有権解消ではない。
既存adapterのpending_cleanupとgenerationを通じてAppCloseへ合成し、worker帰還/registry retirementを
client回収の証拠にしない。httpxのis_closedはtransport closeより先に立つため証拠に採用しない。
不明なcloseの再実行・自動回復・再送・枠返却は追加しない。正常な遅延close帰還だけがlease解放へ進む。
未完cleanupでも完成応答/保存済みterminalと既決Stop/AppClose winnerは置換しない。
source/constructor/cleanup例外の表示chainに秘密を出さない。詳細は[cleanup修正記録](bounded-real-llm-cleanup-ownership-correction.md)。
SDK内部コピー、非表示`__context__`、任意debug dump、Python文字列の完全zeroizationは保証しない。
SDK closeのOS資源解放は実通信では未検証である。

オフラインSDK接続はテスト内の明示的なソース置換だけ。exact `DummyCredentialSource`と
exact `httpx.MockTransport`の組合せ以外を受け付けず、Dummyを本物のHTTPへ渡さない。
実getter、SDKの暗黙キー取得、token counting、retrieve、retry、redirect、proxy fallbackはない。

## モデル・費用と後続の承認

固定候補はexact `gpt-5-mini`、text-only Responses、
`https://api.openai.com/v1/responses`、reasoning `minimal`、truncation `disabled`、
store `False`、SDK retry `0`、通算最大3送信。
wire上限とtimeoutは引数必須。Mockの4,096／30秒を実承認として採用しない。
製品の生成予約32,768は独立して維持する。timeoutは各I/Oの待機上限で、stream全体の絶対期限ではない。

2026-10-21 JSTに[公式モデルページ](https://developers.openai.com/api/docs/models/gpt-5-mini)を
取得し、掲載・Deprecated表示・400,000 context／128,000 max outputを確認した。
掲載は現在のproject利用資格や実提供成功の証明ではなく、これらは**UNKNOWN**。
モデルを置換せず、実証前にexact modelの提供・project資格・最小reasoning対応を再確認する。
既存容量revision `gpt-5-mini-text-responses-20261020-r1`、期限2026-11-19 09:00 JSTを維持し、
失効・未対応model・不一致ではfail-closedとする。今回のWeb確認で期限を延長しない。

同公式ページの表示単価は1M tokens当たり入力USD 0.25、cached入力USD 0.025、出力USD 2.00。
実試験の価格・費用上限承認ではない。予算算出時はcache割引を仮定せず、text以外の入力・tool・
追加APIを使わず、出力にはreasoningを含める。承認wire上限をOとすると、既存の保守的な入力枠
`327,680 + 8,192 = 335,872`を用いた通算3回の計画見積りは
`3 × (335872 × 0.25 + O × 2.00) / 1000000 USD`。
byte-based costとprovider token数の差、料金/alias変更、税・為替、projectの課金制御は別条件であり、
この見積りは請求額の絶対上限保証ではない。wire上限・timeout・最大入力/出力予算・通算費用を
日付付き単価で別途承認する必要がある。

後続の最小作業は以下を一つのレビュー可能な有効化変更へまとめること。

1. exact試験/root/登録identity、条件revision、有効期間、project/credential選択・取得元・
   保存有無と解放責任、モデル提供、wire上限、timeout、通算3回と費用に対する明示承認を得る。
2. 実domainを新規に登録する承認済みcompositionを接続する。Fake root/記録は移行しない。
   `PreparedRealTrialPaths`のbootstrapは既存Store ownerを再利用する準備コードで、実domain実行は未検証。
3. 承認済み取得元を`SelectedCredentialSource`へ接続する。新しい保存先やキー移動を推定承認しない。
4. 上記を固定・再審査してから二つのsource sealを最小限変更する。現commitから値の変更だけで通せない。
5. 実認可発行・実キー使用・実通信を実行すること自体への別承認後にのみ、最大3送信を行う。

## 検証と独立レビュー申し送り

`tests/test_bounded_live_execution.py`と二つのprobeが発行、消費、secret順序、constructor失敗、
再入、取消、6 PID競合、kill、実Qtの2往復→正常AppClose→別PIDで1往復と4回目draft保持を検証する。
合成Character50,000文字、履歴0→1→2、completed finalのみFake Speechへ各1回、Speech中exact Stop、
WAV/source回収、Store/Settings/thread/QThread/Qt ownerとexecutor物理帰還を既存probeで確認する。
既存Admission/SDK/台帳/保存/終了/容量/R5/Recovery回帰も対象にする。
実行log、JUnit、途中結果、外部台帳before/after、本文なしE2E証拠と詳細報告は
`outputs/live-execution-prep/`。continuous full suiteではない。

Astraでは、実grant型の構築が認可にならないこと、二つのsealと別domain、発行のexact ledger結合、
未知artifactの非緩和、publication/COMMIT UNKNOWN、正規ownerのsnapshot/current照合、
client生成失敗を含むcleanup、同一request再入・別PID、停止とaccepted terminal責任を重点確認する。
旧レビューU1（過去6 PID競合の未分類exit 1）は、今回再現しなくても原因解明扱いにしない。
今回の競合初回でもexit 1を記録し、保持したstderrからreopen時のregistry `BEGIN IMMEDIATE`での
`sqlite3.OperationalError: database is locked`と確定した。型付きの安全拒否へ修正したが、
stderrのない過去U1も同じ原因だったとは断定しない。競合は最大3枠を要求し、排他timeout時の
安全拒否で3回すべて配送できないことは許す。単独の正常経路では3回と4回目拒否を別に確認する。

## 最終自己検証結果

| 最終選択群 | 結果 |
|---|---|
| 新規issuer / source seal / secret順序 / fresh owner・期限 / 6 PID・kill / 別PID製品E2E | 48 PASS |
| 既存Live Admission / SDK HTTP Mock / wire / 取消 / 拒否 | 77 PASS |
| 台帳 / 登録 / 巻戻し / publication・COMMIT UNKNOWN / 別PID | 70 PASS |
| OpenAI service / Execution / Bridge / Input-AppClose / v2 Speech | 228 PASS |
| 容量 / v1-v2継続 / R5正式保管 / Recovery別PID | 11 PASS |

重複を除く**434 PASS**。最終選択群にFAIL/ERROR/SKIPなし。continuous full suiteではない。
途中のpartial拒否・入力前拒否に対するテスト期待更新漏れ、競合初回の未分類lock例外、
他群も実行中のconstructorでの型付きlock拒否を区別してlog/JUnitへ保持した。
長いfixture pathの保存/終了群では各227 PASS / 1 FAIL / 1 teardown ERRORを2回記録した。
同じ群が短い新規pathでは228 PASS。長pathの根因解消を主張せず、独立レビューへ引き継ぐ。
timeoutや既存保存/終了条件を緩和していない。

外部台帳の開始時**1,067行 / 6,025ファイル**はlogical rows・identity・size・SHA256が不変。
新規追加は**387 Fake登録 / 2,390ファイル**で、疑似認可と不正・partial故障fixtureも保持する。
全新規registry登録は`offline-fake:<id>` / `real_api_authorized=False`。
実API認可発行、実キー操作、実API/token counting通信、実GPU/TTSは0。
