# Current v2 — Live Trial Approved Configuration Wiring

2026-10-21 JST。Scoped Activationへの合意済み設定とWindows User取得元のオフライン接続。
**Approved Configuration Wiring Complete / Independent Review Pending / Real API Not Authorized**。
実認可発行・実枠発行・実キーの存在照会/読取り・実client・実通信は許可されていない。

## 合意済み候補と未確定identity

`scoped_activation.APPROVED_CONFIGURATION`は不変の`ApprovedTrialConfiguration`。
設定候補であり、`_APPROVED_SCOPE`への実identity登録、認可、送信許可ではない。

| 項目 | 固定候補 |
|---|---|
| Provider / API / endpoint | OpenAI / text-only Responses / `https://api.openai.com/v1/responses` |
| model / reasoning / truncation | exact `gpt-5-mini` / `minimal` / `disabled` |
| store / SDK retry / 通算上限 | false / 0 / 3送信 |
| wire上限 / timeout | 4,096 tokens（reasoningを含む）/ 60秒のSDK I/O timeout |
| Character / Conversation | 合成詳細prompt 50,000文字 / 同じ登録済みConversation |
| restart / Speech | 2送信→正常AppClose→別PIDの3送信目 / Fake TTS・Fake Media |
| 計画予算 / project表示名 | 合計USD 1以内が目標 / Default project |
| 資格情報取得元 | Windows User環境変数`OPENAI_API_KEY`のみ |
| 候補revision | `approved-trial-configuration-20261021-r1` |

50,000文字は合成Characterの詳細promptであり、製品`CharacterProfile.build_instructions()`の
headerを含むinstructions全体は別の長さである。将来pinのinstructions digestはその全文から
純粋に構築して照合する。request snapshot、contract、Transportは同じ不変wireとdigestを使う。

`ScopedTrialConditions`のstrict parserに`configuration_revision`と`credential_source`を追加した。
全fieldの欠落を拒否し、実pinの選択時に候補のwire・形式・3枠・全文digest・revision・取得元と照合する。
その後も既存認可/台帳/Store/Conversation/Characterのexact照合と実entry sealが必要。
CLI・INI・環境変数・rootの変更ではpinや二つのsealを変更できない。

**未設定:** 実trial ID、認可ID、real root、Store/Conversationの登録identity、実行期間、
実Project ID、credential selection identity、独立enrollmentした実credential digest。
`_APPROVED_SCOPE=None`を維持する。架空値、Default projectという表示名、MockのIDで補完しない。
型としてreal grantを構築しても正規実発行/台帳/二つのsealを通過しない。

## Windows User adapterと秘密の寿命

専用entryの`selected_credential_source()`は`windows_user_credential_source()`へ接続した。
先頭の実entry sealと未設定pinで拒否するため、通常呼出しでmetadata選択にも到達しない。
将来の正規経路でも、取得callbackは既存`ExecutionGate`による認可・owner・期限・identity検査、
耐久消費/readback後に作ったexact leaseをtransport attemptが保持してから一度だけ実行する。
取得後・constructor後・network entry前にも既存gateを再検証し、取得元IDも照合する。

`windows_user_credential._read_windows_user_value(lease)`は遅延importした`winreg`で
`HKEY_CURRENT_USER\Environment`を`KEY_QUERY_VALUE`だけで開き、`QueryValueEx`で
`OPENAI_API_KEY`を取得する実装である。実getterの直接呼出しもsource sealで拒否する。
registry操作のprimitiveへMock accessorを明示注入して検証し、実winregは呼び出さない。
HKCUは実行ユーザーのUser scopeであり、`os.environ`のProcess継承値とは区別する。
Process/Machine、`.env`、資格情報file、別サービスへのfallbackはない。
`REG_SZ`の非空文字列だけを受理し、Process値を参照し得る`REG_EXPAND_SZ`展開は拒否する。

取得済みhandleはQuery前に既存leaseへ保持する。正常なCloseKey帰還を確認してから値をSDKへ
返す。Query失敗時もlease.releaseがhandleを回収する。close例外/return lossでは同じhandleを
lease内に保持し、再closeしない。lease解放失敗として既存pending attemptとAppClose barrierへ残す。
新しいcleanup ownerや終了状態機械は作らない。SDK/HTTPの既存部分constructor/close責任も維持する。
正常応答、terminal保存、client/handle回収、Stop、AppCloseの成功を別に評価する。

lease/accessor/constructor例外は固定の型付きエラーに変換し、表示traceback chainへ秘密を出さない。
秘密はINI/SQLite/台帳/logに保存しない。releaseは参照解放であり、Python文字列/SDK内部copyの
zeroizationや任意debug dumpへの耐性は保証しない。実アクセス下のhandle/HTTP物理回収は未実証。

## Credential identityと認可の境界

取得元IDは`windows-user-environment:OPENAI_API_KEY`。project/key選択IDと秘密値は別物で、
`scope.verify_credential`が選択一致と秘密値のSHA-256をconstant-time比較する既存方式を使う。
digestを権限として使わず、API側のProject所属やキーの有効性を発見する機能とも扱わない。
別project/credential/trial、値の不一致/欠落/改変を拒否する。実digestは今回登録していない。

ユーザーのProcess/User設定あり・Machine設定なし・専用キー登録ありという事前確認は、
有効性/同一性の検証結果ではない。本Taskはその存在・長さ・一部文字列・digestも取得していない。
Default projectと実Project ID、実credential→digestの独立対応、実行ユーザーの一致は後続確認事項。
同一ユーザーによるPython/private methodや全媒体の整合的改変に対するsandbox保証は追加しない。

## 最大入力とUSD 1目標

容量revisionは`gpt-5-mini-text-responses-20261020-r1`、期限は2026-11-19 00:00 UTC
（09:00 JST）のまま。実行時の期限切れ・clock異常は既存`AdmissionClock/CapacityClock`で拒否する。
製品生成予約32,768、試験wire上限4,096、v2本文予算327,680 units、margin 8,192は別々に維持する。
persona最大262,144 UTF-8 bytes、current user最大16,384 bytes、履歴最大12成功pairの既存制約も維持。
今回の2+1手順では成功履歴0→1→2で、各immutable snapshotの全文を照合する。

2026-10-21に取得した[公式モデルページ](https://developers.openai.com/api/docs/models/gpt-5-mini)は
入力USD 0.25 / cached入力USD 0.025 / 出力USD 2.00（各1M tokens）、context 400,000、
最大出力128,000を掲載している。Deprecated表示は継続しているがモデルは置換しない。
[公式料金ページ](https://developers.openai.com/api/docs/pricing)の取得本文には当該model行を確認できず、
単価はモデルページを根拠とする。実projectの利用資格/alias実体/実行時単価はUNKNOWN。

従前の計画入力枠`327680 + 8192 = 335872`を維持し、cache割引を仮定しない見積りは
`3 × (335872 × 0.25 + 4096 × 2.00) / 1000000 = USD 0.276480`。
さらに公表context全体を各回の入力と見なす余裕評価でも`3 × (400000 × 0.25 + 4096 × 2) /
1000000 = USD 0.324576`となる。どちらも料金とtoken仮定からの計画値で、請求停止の保証ではない。
ローカルUTF-8 unitsとprovider tokensは同一ではない。framing/reasoning、税・為替、処理tier、
料金変更、project課金制御、並行する他の利用は未確認。timeoutも全streamの絶対60秒期限ではない。
実token counting APIやmodels API、課金操作は行わず、実行前に最大入力/3回通算費用を再確認する。

## 検証と残作業

新規testは不変候補/strict parser/将来pin照合、Mock HKCUの正確な引数・型・欠落・例外・close、
ダミーdigest/identity、owned lease後のcallback、例外の秘密保護、SDK生成拒否、未完cleanupを確認する。
同じ4,096/60候補をHTTP Mock製品E2Eへ渡し、別PIDの2+1会話、4回目draft保持、final-only Fake Speech、
正常AppClose/物理帰還と無認可のcredential/client/network entry 0を検証する。
二つのsource sealは変更しない。新規登録/認可はFake型だけで、有効実認可・実枠は0。
通常OpenAI経路、persistence既定OFF、v1/v2、R5 VERIFIED_RETAINED、Recovery/Startupは維持する。

分割runのargv/終了コード/最終node/stack/Windows Job観測は
`outputs/approved-configuration-20261021/`へ保存する。各run上限180秒、25秒間隔のstack採取。
実キーを継承しない子環境、Python auditによるwinreg/network/.env/GPU/TTS拒否、専用の新規fixtureを使う。
SDK platform headerのOS情報はMockに固定し、HKCU呼出しを行わない。
Python auditはnative DLL全I/Oを監査するOS sandboxではない。
最終件数・途中ERROR・保護比較は同directoryのtask-report.txtへ記録する。

最終自己検証は重複除外**132 unique PASS**。新規候補/取得元/identity/lease/E2Eは32 node、
既存Scoped 18、Execution 16、Cleanup 21、root/Store 11、UNKNOWN/競合9、Speech 18、
容量/v1/R5/Recovery 7 node。新規TIMEOUT、最終未解決FAIL/ERROR、pytest SKIPは0。
途中のsandbox書込み拒否6 setup ERRORとR5 fixture配置誤り2 FAILはlogを保持し、
許可範囲の新規Fake fixture/固定R5 scopeへ検証配置を直した該当runで全件PASSを確認した。
条件/timeout/製品隔離境界は緩和していない。自己レビュー後のlease再検証13件などの重複は加算しない。
9 Python filesのAST parse、二つのsealの開始時ASTとの一致、空の実pin、git diff --checkもPASS。
全runのWindows Jobはphysical_return=True、active=0、host/observation error=0。
Python auditのwinreg/network/.env/GPU/TTS試行記録は0。Mock primitiveへの呼出しとは区別する。

2+1製品probeはPID 40948→41668、同じStore/Conversation、履歴[0,1]→[2]、
client/lease/Speech回収2→1、正常AppClose/物理帰還、4回目draft保持を確認した。
無認可probe PID 28160はcredential/client/network/Speech entry 0でterminal/draftと正常終了を保持。
外部台帳の既存2,036行/12,190 files（registry込み）は、既存行、非registry fileのidentity/size/SHA256、
registry identityが不変。追加99 Fake行/650 filesは全てoffline-fake/real_api_authorized=Falseである。

既知UNKNOWN（旧600秒TIMEOUT、長path FAIL/teardown ERROR、Startup watchdog、native異常、
clipboard/Qt app-data、junction/hardlink、長文Editor性能、continuous full suite）は解決扱いにしない。
独立した2026-10-17開発方針/Trust Boundary Decision原文も未特定。既存architecture/ADRと保存済み境界を維持。

| 区分 | 実API実証前の残作業 |
|---|---|
| コード変更 | 独立enrollmentを経た実identity/digest/window/rootの完全source pinと、二つのsealの限定有効化差分。最終差分のoffline回帰・Astra独立レビュー。通常経路へ迂回しない |
| ユーザー承認 | 実Project/credential対応、trial/認可/root/Store/実行期間、最大入出力/費用・料金条件、対象commit、有効実認可発行・実キー取得/使用・実client/通信・最大3送信 |
| 実行時操作 | Git/保護/固定台帳/容量期限を確認、新規real bootstrapと正規identity照合、一度だけの発行/readback、2送信→全owner正常AppClose→別PIDの同一登録load→3送信目→4回目拒否/draft/terminal/全物理帰還を記録 |

UNKNOWN/kill/COMMIT不明/return loss/close不明では停止し、再発行・root巻戻し・自動再送・枠返却をしない。
Astraは候補とscope/contract/Transportの一致、source_id照合、Mockのみのaccessor、handle close不明時の
lease/attempt/barrier保持、digest対応の未確認範囲、seal/未設定identity、耐久3枠と2+1を重点確認する。
