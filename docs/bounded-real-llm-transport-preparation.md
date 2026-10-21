# Current v2 — Bounded Real LLM Transport Preparation

状態: **Transport Preparation Complete / Independent Review Pending / Real API Not Authorized**。
2026-10-21。実装・offline検証・文書・local commitの範囲。

## 構成と閉じた実認可境界

`app/smoke/responses_transport.py` は既存 `OpenAIChatService` のResponses streaming、
完成判定、取消、client解放を再利用する。worker、executor、callback owner、Store ownerは追加しない。
`PreparedResponsesTransport` の `_acquire_client()` と `_create_client()` は常に
型付き `real_api_not_authorized` を返す。SDK client/factory/key/認可を渡すpublic引数、
issuer、実認可保存形式、解除flagは実装しない。`_client` に値を代入しても実境界は拒否する。
既存通常製品の通信経路を拡張せず、Fake Launcherの引数・INI・環境切替も追加しない。

`TrialTransportBinding` は将来の独立認可が照合すべき**条件の値**であり、認可証ではない。
試験ID、canonical root、Store、Character、Conversation、wire plan、最大3枠を固定する。
構築・コピー・Fake登録のbool変更から実権限は発生しない。認可欠落・不一致・失効を含む
すべての実送信は、現版ではSDK構築・資格情報アクセス・台帳消費前に拒否される。
将来は別Taskで、承認証跡・有効期間・登録・消費と資格情報受渡しを実装・審査する必要がある。
この条件値を受け取っただけで認可成立にしてはならない。

`BoundedTrialService` は同adapterの固定Fake派生である。既存F1/F2外部台帳、登録、排他、
耐久消費を使い、初期登録からbindingを一度だけ捕捉する。`AcceptedResponsesRequest` が
immutable v2 snapshotとbindingを保持し、wire本文を組み立てる。送信直前にroot内設定から
出力上限を読み直して差し替えない。root/Store/試験ID/上限の変更は送信前に拒否する。

Pythonの任意ソース変更、private methodの置換、別経路からの直接API呼出しに対する
security isolationではない。テスト専用の派生はこの明示的なコード置換に属し、
将来の実権限として扱わない。

## Wire契約

| 項目 | 固定条件 |
|---|---|
| API / endpoint | text-only Responses / `https://api.openai.com/v1/responses` |
| model | exact `gpt-5-mini`。容量評価IDも同じ。fallbackなし |
| reasoning / truncation | `minimal` / `disabled` |
| store / SDK retry | 明示 `False` / 0 |
| SDK base URL | `https://api.openai.com/v1/`。任意overrideを受けない |
| HTTP | `trust_env=False`、`follow_redirects=False`。proxy環境とredirectを採用しない |
| timeout | planに必須。Mock/Fake検証値30秒。実試験の承認値ではない |
| wire出力上限 | planに必須、16～32,768。Mock/Fake値4,096を実承認へ流用しない |
| 製品生成予約 | 32,768を維持。wire capとは独立 |
| capacity | `gpt-5-mini-text-responses-20261020-r1`、2026-11-19 09:00 JST失効 |

`ResponsesWirePlan` はfrozenで、未対応設定、容量revision/期限の差替え、retry、endpoint変更、
非有限/非正timeoutを拒否する。SDK/HTTP constructor向けの設定値を返すが、clientを作らず
権限も与えない。受理snapshotと送信前に同じ容量・期限・model・出力予約を検証する。
wire capは予約を超えず、既存Policy、容量、reasoning予算を緩和しない。
SDK timeoutはI/O待機の設定であり、stream全体の厳密な終了時間上限ではない。
Stopは既存の協調取消とexact ownerによる後着結果拒否を使い、AppCloseは物理帰還を待つ。

2026-10-21に[公式モデル情報](https://developers.openai.com/api/docs/models/gpt-5-mini)で
400,000 context / 128,000 max outputとDeprecated表示を確認した。提供資格・aliasの実体・
projectでの利用可否は未確認。[Responses reference](https://developers.openai.com/api/reference/python/resources/responses/methods/create)
ではmax_output_tokensはreasoningと可視出力を含む。小さなcapから十分な完成応答を保証しない。
本Taskでは価格・費用・実出力上限・実timeoutを承認していない。

## 外部台帳と既存保存責任

固定 `C:\onseiAi\PuellaPartner-Trial-Authority\` の既存 `OfflineAuthority` はFake専用のまま。
`offline-fake:<trial-id>` / `real_api_authorized=False` を維持し、実issuerを追加しない。
台帳schema、保存先、F1/F2の登録/消費順序は変更しない。詳しくは
[既存契約](bounded-real-llm-trial-preparation.md)とTrust Boundary Decisionを参照する。

- 外部registry→external budget→root budgetの排他と両COMMIT/readbackを維持する。
- provider前に耐久枠を消費し、同一Conversation/Turnを再実行しない。
- 別PID競合、取消、kill、publication/COMMIT UNKNOWN、通知/return lossで返却しない。
- 外部台帳を保持したroot巻戻しをidentity/世代で拒否し、rootから再構成しない。
- 予算0件でも登録済みStore/Character/Conversationを照合する。

将来の実認可はFake記録を昇格させず、独立したユーザー承認と認可主体が必要。
現在の台帳receiptを実client実行権限に読み替える経路はない。新しい保存先・OS権限・サービスは追加しない。
同権限による外部/root両方の整合的改変、媒体全体の巻戻し、全native I/Oは保証範囲外。

initial COMMIT前のprovider禁止、initial UNKNOWNのblind retry禁止、terminal保存、
exact Stop、AppClose物理帰還、default persistence OFFを維持する。
v1/v2 Policy/Context、R5 VERIFIED_RETAINEDと正式backup、Recovery/Startupは変更しない。

## オフライン検証の境界

`tests/test_bounded_responses_transport.py` 内だけの `OfflineSdkProbe` がclient境界を置換する。
実SDKを既存依存の `httpx.MockTransport` へ接続し、固定ダミー資格情報を明示する。
新規依存やvenv変更はない。CLIや製品factoryからこのprobeを選択する経路はない。
socket/DNS spyとPython auditで通信を拒否し、環境はOS位置と合成home/LOCALAPPDATA/tempだけに
置換する。SDKに渡すkeyは固定dummyのみで、実環境のキー存在確認も行わない。
SDKのkey/admin/webhook環境参照をspyで拒否する。外部台帳の既存行/ファイルは検証前後に比較する。

HTTP Mockで実POST body、URL、timeoutを検査し、3送信の50,000文字原文一回と履歴0→1→2を確認する。
deltaとcanonical final、不完全/失敗/status欠落、timeout/401/403/容量/429/500/接続/redirect相当、
通知喪失、取消、重複とquota拒否、SDK clientのcloseを検証する。
型付きエラーはSDK本文を利用者向けexception chainへ公開しない。
token counting、retrieve、追加API、retryは使わず、Mock handlerへの回数を照合する。

既存 `bounded_trial_probe.py` は固定Fake provider/Speechで、2往復→正常AppClose→別PID1往復、
4回目本文保持、final一回配送、Speech中Stop、WAV/source/worker/QThread帰還を検証する。
新規合成fixtureと新規Fake登録だけを使い、既存登録・backup・ログは上書きしない。

## 検証記録とレビュー申し送り

新規証拠は `outputs/transport-prep/`。実行別log、JUnit XML、exit、台帳before/afterを保持する。
専用Smoke rootは現在Taskのvisualizations内 `tp/`、通常fixtureは同outputs、R5は
許可namespace `outputs/long-character-v2/transport-prep/`。途中FAIL/ERRORを削除しない。
最終件数・PID・追加台帳・Usage・完全commit SHAは検証summaryと終了報告に記録する。

初回はpytestの既定log保存先をauditが拒否し、収集前INTERNALERROR。専用log先を指定した
次回はsandbox外台帳への新規directory作成がWinError 5で13 PASS / 17 ERROR。
承認済み外部Fake記録だけを書ける実行で23 PASS / 7 FAIL。
MockのSSEにoutput_item/content_part追加eventが欠けていたため、SDKがdeltaを組み立てられなかった。
fixtureを修正し30 PASS。拒否条件や完成判定を緩和していない。単一node診断の1 FAILも保持する。

実際の `response.incomplete` / `response.failed` eventへfixtureを補強した回は29 PASS / 2 FAIL。
SDK 2.52.0の `get_final_response()` はcompleted eventだけを完成responseとして保持するため、
実際の両eventは既存の型付き `provider_failed` になる。成功resultを返す期待を修正し、
exactな型/理由、1枠消費、1 HTTP Mock entry、client解放を検証する。実装の成功判定は変更しない。
payloadのstatus欠落はINVALID、completed内のincomplete_detailsもINVALIDとして別に確認する。

R5/Recovery初回は親fixture directory不足による50 PASS / 59 setup ERROR。
新規の許可namespaceを作成した再実行で109 PASS。既存fixture/backupは変更しない。

### 最終自己検証結果

| 対象 | 結果 / 証拠 |
|---|---|
| SDK HTTP Mock / wire / 実認可拒否 | 31 PASS、`transport-complete.xml` |
| F1/F2直接回帰 / 別PID Fake E2E | 70 PASS、`bounded-final.xml` |
| OpenAI service / Input / Bridge / execution / AppClose / Stop / Speech | 348 PASS、`core-final.xml` |
| v1/v2 / 容量 / R5正式保管 / Recovery再入場別PID | 109 PASS、`capacity-recovery-second.xml` |
| 合計 | **558 PASS**。最終選択群にFAIL/ERROR/SKIPなし。continuous full suiteではない |

E2EはPID **27596 → 13988**、同一Store `c500cdf18eaf43dfbf8f1afe37786542`、
Conversation `b33825eb22ad4a70bcac33d37c844be8`。履歴0→1→2、50,000文字原文、
final一回配送（2+1）、4回目本文保持、Speech中Stop、WAV/source回収、正常AppCloseと物理帰還が成立した。
認可拒否E2Eも、受理済みterminal保存と次の未送信本文を保持し、provider/Speech entry 0で正常終了した。

外部台帳の既存**466行 / 2,614ファイル**は内容・identity・size/hashが不変。
**Fake登録145件 / 846ファイル**を追加し、root、故障注入artifact、partial preparationも保持する。
registry全体のfile hashは追加に伴い変わるが、既存logical rowsは完全一致。
exact ID/root/file情報は `outputs/transport-prep/authority-final.json` に記録した。
実API認可0、実API/token counting通信0、実キー読取り0、実GPU/TTS起動0。

推奨設定はGPT-6.1 Sol / Very High。実際のModel/Effortとのexact一致は取得不可。
共有7-day Usageは開始84%→終了86%（Task単独消費量とは断定しない）。
完全local commit SHA、最終Git状態は終了報告と `outputs/transport-prep/verification-summary.json` に記録する。
branchは `codex/current-v2-bounded-real-llm-prep`、main/origin/mainは
`09bc549267a33dda074665cae6e58fb34c9d8365`。実remote mainもread-only `git ls-remote`で一致確認。
最初のsandbox内DNS失敗、GitHub connectorのrepository未検出は未確認結果として保持し、
同じGit照会の許可範囲内実行で確認できた。remote設定変更・fetch/pushはしていない。
保護manifestの指定hashとuntracked状態、保留branch tipは開始時と同じ。

10月18日の限定実API記録は旧mainの生成1回と通信なしの別PID履歴復元の証拠である。
今回の長文v2・複数送信・Speech連動の実通信成功へ読み替えない。
独立した最新版開発方針ファイルは特定できず、実在AGENTS/README/architecture/ADR-0009を適用した。

Astraの重点:

1. 条件値・Fake台帳・Mock注入が実API認可に昇格しないこと。SDK/資格情報前の恒久拒否。
2. 受理済みcap、exact model/endpoint、expiry、store=False、timeout/retry/redirect/proxyの実SDK serialization。
3. F1/F2台帳を変更せず、枠消費とStore/Character/Conversation照合、二重送信禁止を維持したこと。
4. final-only Speech、late final/Stop/切替/AppClose、initial/terminalと物理帰還の回帰。
5. 実通信adapterとしての有効化は未完であり、SDK constructorの実資格情報受渡しや認可gateは別審査となること。

実API試験前には、実認可の発行/有効期間/検証主体、最大3枠との接続、独立レビュー、
exact modelの提供資格、project/key選択と秘密受渡し、wire上限、timeout、日付付き単価と最大費用、
実行そのものへの明示承認が必要。キーをINI/SQLite/manifest/logへ保存しない。
既知のnative異常、長path、clipboard、Qt app-data layout、hardlink/junction、watchdog、
長文Editor性能、continuous full suite未確認は引き継ぐ。
