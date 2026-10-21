# Current v2 — Bounded Real LLM Live Admission Preparation

後続の[Live Execution Enablement準備](bounded-real-llm-live-execution-preparation.md)で
発行処理・ledger結合・owner観測・SDK接続のオフライン実装を追加した。以下は本段階の記録であり、
現行でも実発行/実entryのsource sealは閉鎖、実キー取得・実通信は未認可である。

2026-10-21。**Live Admission Preparation Complete / Independent Review Pending / Real API Not Authorized**。
今回の対象は実装、offline検証、文書、local commitまで。実API認可発行、実キー読取り、
実SDK client有効化、API/token counting通信、課金、実GPU/TTSは未承認。

## 条件値・疑似認可・実権限

`app/smoke/live_admission.py` の `LiveAdmissionContract` はimmutableな**承認候補条件**であり、
認可証ではない。`candidate:<id>` は将来の認可IDを結び付ける候補identityで、発行済みIDではない。
実認可の型、署名/検証主体、発行/再発行、保存形式は実装していない。

| 固定条件 | 保持先 |
|---|---|
| 候補認可ID・条件revision・利用開始/期限 | `LiveAdmissionContract` |
| 試験ID・canonical root・Store/Conversation/Character・通算最大3件 | 既存 `TrialTransportBinding` |
| 合成Character instructionsの全文digest | `instructions_sha256`。本文は既存snapshotのみ |
| exact model・endpoint・wire上限・timeout・store/retry・reasoning/truncation・容量revision/期限 | 既存 `ResponsesWirePlan` |
| Provider request形式 | `text-only-responses` 固定 |
| 対象project・key選択identity | `CredentialSelection`。秘密値とは別 |
| 耐久消費証拠 | `OfflineConsumptionEvidence` のFake台帳ID、slot、request/Turn、quota digest |

候補条件の期限は容量情報期限を超えられない。`AcceptedAdmissionRequest` が候補条件と
immutableな `AcceptedResponsesRequest` / v2 snapshotを捕捉する。環境、INI、CLIから送信中に
条件を読み直さない。requestの試験/登録identity・wire・instructions digestが違えば拒否する。
`AdmissionClock` は既存 `CapacityClock` のwall/monotonic逆行・乖離latchを再利用する。
開始前、期限ちょうど、容量失効、時計異常を通さない。外部信頼時刻や別PID間の時計保証は追加しない。

`OfflineRehearsalAuthorization` は `offline-admission-rehearsal-v1` /
`real_api_authorized=False` の別型。既存 `OfflineAuthority` のJSON登録とは型も用途も異なる。
既存Fake登録を実認可へ変換・昇格する処理はない。疑似認可の構築/コピーで実API枠は発行されない。
新しい候補条件に既存Fake消費receiptを添えても、実認可を発生させる検証器は存在しない。

## 通信前の検査と接続点

`PreparedLiveAdmissionTransport` は既存 `PreparedResponsesTransport` を継承する。
`_acquire_client()` / `_create_client()` の無条件拒否を維持する。
`check_real_authorization()` はNone、候補条件、疑似認可、Fake登録、real風dictのすべてを拒否し、
渡された資格情報callbackも呼ばない。client/factory/実認可のconstructor注入や解除flagはない。
通常製品の汎用 `OpenAIChatService` や起動compositionを、この新classへ切り替える変更もない。

`OfflineAdmissionGate` はオフラインだけで次の順序を検証する。

1. exact疑似認可種別、受理済み条件一致、開始/期限。
2. 既存 `OfflineAuthority.registration()` によるcanonical root/file identityとStore/Conversation/合成Character登録一致。
3. exact model、容量revision/期限、wire条件、instructions、snapshot容量。
4. 既存外部台帳を照合し、通算残枠の存在。
5. Conversation＋Turn由来request keyの重複不在。
6. READY、initial COMMIT済み、Recovery解消、AppClose未開始、current requestの既存owner観測。
7. project/key選択identity一致。

`ProductAdmissionObservation` は既存ownerが判断する事実の受渡し値であり、ownerや実行権限の
代替ではない。Fake ledgerの状態からREADY/initial COMMITを推定しない。
現時点でこの値を渡すテスト専用adapterがあるだけで、実製品gateから実clientへ通す接続はない。
将来は正規Execution/Startup/Recovery/AppClose ownerのexact観測と再入・取消の再照合を必要とする。

`consume()` は上記検査後に既存 `RequestBudget.reserve_trial()` を呼ぶ。
既存registry→external→rootの排他・耐久publication・COMMIT/readbackを変更しない。
競合はこの耐久確保で再判定する。成功slotとquota digestをreceiptに捕捉し、期限/容量を再確認する。
途中失敗・期限失効・receipt戻り値喪失でも枠を返さず、receiptを再実行許可にしない。
本receiptはFake消費の証拠だけで、将来の実認可と実消費の耐久結合を証明しない。

`acquire_dummy()` はexact `DummyCredentialSource` だけを受け取り、耐久消費後にleaseを得る。
実clientを構築するコードはない。SDK Mockへの接続は `tests/test_bounded_live_admission.py` 内で
明示的にclient境界を置換して行う。CLI、INI、環境、候補/疑似認可の差替えでは置換できない。
任意Pythonソース/private method変更に対するsecurity sandboxとは異なる境界である。

dummy受渡し後も、Mock entry直前の `validate_consumed()` で同じrequest/条件/消費quota digest、
登録/世代、期限/容量、owner観測と選択identityを再照合する。ここでの失敗でも枠を返さない。
これは再実行を認めない読み取り検査であり、消費receiptだけで送信できるAPIではない。

## 資格情報の所有責任

本Taskでは環境、Windows資格情報、ファイルから実キーを取得せず、存在確認もしない。
`CredentialSelection` は非秘密metadataであり、key値を渡す欄を持たない。
`DummyCredentialSource` が返せるのは固定 `dummy-offline-only` だけ。
INI、SQLite、外部台帳、manifest、ログへこの値や実キーを保存する実装はない。

`CredentialLease` は将来の解放契約を示す小さなProtocolだけ。常駐サービスや認証frameworkは追加しない。
client実行ownerがleaseを短期所有し、stream/clientのclose後、成功、失敗、Stop、AppCloseの全経路で
`release()`する必要がある。ダミーleaseはreprをredactし、解放後の利用を拒否する。
Python文字列やSDK内のコピーの完全zeroizationは保証できない。実装時にはSDK/HTTPの参照破棄、
constructor失敗時を含むcleanupとAppCloseの物理帰還を別途検証する。

既存Transportに、SDK例外と取消が競合する経路の表示chain抑制を追加した。
`OpenAIChatServiceCancelled` の型とtimingは保ち、SDK原因を表示用tracebackへ連鎖させない。
Pythonの非表示 `__context__` 自体の消去や、debugger/任意dumpの秘匿までは保証しない。
実キーを保持する実clientを今回作成したという意味ではない。

後続の選択候補は、(a)ユーザーが承認したAPI projectの専用制限keyを、既存安全pickerと
承認済みの一時受渡しへ結び付ける、(b)project専用service account/keyの非秘密選択IDを固定し、
承認済みローカル取得adapterへ解決する、の二案。どちらも現版では未実装。
project/keyの選択主体、取得元、利用権限、保存有無/保存先、期限、解放ownerの承認が必要。
新たな永続保存先やWindows権限変更を、この候補から推定承認しない。

## Wireと容量

固定候補はResponses / `https://api.openai.com/v1/responses` / exact `gpt-5-mini` /
text-only / reasoning minimal / truncation disabled / store=False / SDK retry=0 / 通算最大3送信。
Mockのtimeout 30秒、wire 4,096 tokensは**テスト値**。実試験の値や最大費用は未承認。
製品生成予約32,768とPolicy v1/v2を変更しない。
受理・容量評価・SDK kwargsは同じfrozen wire capを使い、既存のより厳しい製品予約も確認する。
SDK timeoutは各I/O待機であり、全streamの絶対期限ではない。

現行bundled容量revisionは `gpt-5-mini-text-responses-20261020-r1`、
期限は2026-11-19 09:00 JST。公式情報の再取得、実モデル提供、実単価、資格情報利用権限は
今回 **UNKNOWN**。既存文書の過去確認値を現在の提供/費用承認へ読み替えない。

## 台帳・保存・検証

外部正本は既存 `C:\onseiAi\PuellaPartner-Trial-Authority\` のまま。
schema、既存行、登録手順、root巻戻し検出、消費0件Store照合、3枠、失敗時の枠非返却を変更しない。
今回の追加は一意の新規Fake fixtureだけ。外部/root台帳の複製や再初期化を行わない。
認可発行/保持責任は将来の実issuerに独立して残す。

initial COMMIT前provider禁止、UNKNOWN blind retry禁止、terminal保存、exact Stop、
Character A/B・main/sub分離、AppClose物理帰還、default persistence OFF、R5 VERIFIED_RETAINEDと
正式backup、Recovery/Startup再入場は既存ownerが所有し、変更しない。
直近Astra Transport PASSの無変更範囲を尊重し、今回は追加契約、変更した取消経路、
直接関連するMock/台帳/保存/終了と別PID E2Eに検証を絞る。

実行log/JUnit、途中失敗、台帳before/after、別PIDの本文なし診断と詳細終了報告は
`outputs/live-admission-prep/`。通常fixtureは同directory、Smoke rootは当Taskのvisualizations内
`la/`。既存ログ、cache、正式backupを変更/削除しない。

## 後続実装と独立レビューへの申し送り

- 独立した実issuerと承認証跡、実認可の型/保存/検証、期限と候補条件全体の真正性検証。
- Fakeから独立した実認可と耐久最大3枠の結合。現Fake receiptの流用禁止、再発行/巻戻し防止。
- 正規ownerのREADY/initial COMMIT/Recovery/current/Stop/AppCloseの観測と資格情報前の再照合。
- 明示承認されたproject/keyの選択/取得adapter、scoped lease、client構築/解放。
- 上記成立後にのみ、閉鎖中のclient境界をソース変更で実装し、独立レビューする。
- exactモデル提供、容量情報revision再確認、日付付き単価、最大費用、wire上限、timeout、
  最大3回と実行そのものへのユーザー承認。

これらを別Taskで完了するまで実API試験はNOT_READY / NOT_AUTHORIZED。
本TaskでAstra独立レビューは実施していない。

## 自己検証結果

| 最終選択群 | 結果 |
|---|---|
| 新規admission / 資格情報 / 再照合 / 別PID SDK Mock / 実認可拒否後の本文保護 | 46 PASS |
| 既存SDK HTTP Mock / wire / final / エラー / 取消 | 31 PASS |
| 台帳 / 3枠 / UNKNOWN / 巻戻し / 登録 / 別PID | 分割70 PASS（69＋競合1） |
| OpenAI service / Execution / Bridge / Input-AppClose / v2 Speech | 228 PASS |
| 容量 / R5正式保管 / v1-v2継続 / Recovery別PID再入場 | 選択12 PASS |

重複を除く **387 PASS**。continuous full suiteではない。最終選択nodeに未解消FAIL/ERROR/SKIPなし。
途中結果は消去しない。最初のadmissionはsandboxによる外部新規fixture作成拒否で34 setup ERROR。
承認済み新規Fake追加を許す実行で解消し、拒否条件を緩めていない。
台帳群の最初の6 PID競合は `1,7,7,32,32,32`（期待 `7,7,7,32,32,32`）で1 FAIL / 69 PASS。
子stderrをassert診断へ残すよう補強した単独再実行はPASS。初回exit 1の原因はUNKNOWN。
初回fixtureは一意3件の消費と双方の台帳整合を別途確認した。初回のstderrは旧testが破棄したため
確定診断はできず、並行実行中だったという観測だけから環境起因とは断定しない。
消費確認probeの初回は短縮fixture名の誤指定によるStopIteration。正しいpathの次回はPASS。

最終admission E2EはPID **39252 → 27768**、同一Store/Conversation、履歴0→1→2、
50,000文字全文、canonical finalだけ2＋1回Speech、4回目draft保持、Speech中Stop、
WAV/source/worker/QThread/Settings/Store帰還、SDK client closeとdummy lease解放を確認した。
exact PID/identityは `outputs/live-admission-prep/verification-summary.json` を正本とする。
実認可拒否E2Eはclient/lease/HTTP/Speech 0、accepted terminalと次draftを保持し正常終了した。

外部台帳の既存 **705行 / 4,001ファイル** はlogical rows・identity・size・SHA256が不変。
追加 **218 Fake登録 / 1,207ファイル**、実認可/実枠発行0。故障注入partialも保持した。
実API/token counting通信、実キー取得/存在確認、実GPU/TTS起動は0。
共有7-day Usageは開始90%→終了91%（Task単独消費量とは断定しない）。
推奨GPT-6.1 Sol / Very Highと実設定のexact一致は取得不可。
実remote mainはread-only再照会で指定SHAに一致。初回sandbox内照会はネットワークエラーだった。

独立レビューでは特に、疑似認可/条件値/消費receiptが実権限にならないこと、
owner観測を渡すだけでは実製品のauthorityを検証したことにならないこと、
受渡し後の再照合と取消例外の表示chain抑制、6 PID競合の初回未分類exit 1を確認する。
過去のnative異常・長path・clipboard・Qt layout・watchdog・長文Editor性能と、
全native I/O/packet trace・実ネットワークは今回のPASSで解決済みとしない。
