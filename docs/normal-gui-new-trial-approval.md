# 通常GUI初回実LLM — 新trialの一括承認案

後続のa3 trial実helperはCANDIDATE_READERで停止し、T0未開始・helper1回消費済みとなった。
この対象への実行承認は再利用しない。[原因修正と次回候補](candidate-reader-failure-correction.md)を参照。

2026-10-24 JST。Stage Cを継続する。これはオフライン準備の報告と承認案であり、実行承認ではない。
開始HEADは`b639a9840ce7e0edc8ef99ea92419950187a071f`、branchは
`codex/current-v2-bounded-real-llm-prep`。**実行対象HEADは本書を含む最終local commitのSHAを
最終報告で明記し、そのSHAへの新しい明示承認で固定する。** 別HEADの過去承認は使用しない。

## 対象と旧trialの扱い

| 項目 | 新候補 |
| --- | --- |
| Repository | `C:\onseiAi\Puella-Partner` |
| Trial | `a3cdc7b08abe47c8a083815a6ba72f5e` |
| 試験root | `C:\onseiAi\PuellaPartner-NormalGui-20261024-Response02` |
| Private evidence | `C:\onseiAi\Puella-Partner\outputs\send-recovery-real-run-02` |
| 固定外部Authority | `C:\onseiAi\PuellaPartner-Trial-Authority` の新trialだけ |
| 現状 | root/evidence/Authority trial directory未作成、Registry該当0行、T0未生成、未承認 |

旧trial `ef41901802e24a428f1eab65feac2660` はT0 **UNKNOWNのまま不使用**とする。
root/Authority directoryなし、Registry該当0行をimmutable read-only接続で確認した。
これはメモリ内T0がなかった証拠ではない。旧T0の再設定・延長・再利用、旧grant/枠の転用をしない。
旧証拠・台帳への失効書込みも今回行わない。新候補のUUID生成は登録・時刻開始ではない。

## 再利用するもの

製品の受付・保存・draft・Stop・AppClose・cleanup owner、source seal、既存正式bootstrap/issuer、
一送信configuration、SDK wire、合成50,000文字Character、既存Native Isolationを変更しない。
[送信復旧検証](normal-gui-response-recovery.md)とDraft SettlementのAstra PASSを再利用する。
旧GUI未受理原因、過去FAIL/ERROR/TIMEOUT、Qt native異常/強制GC、continuous full suite未確認、
非blocking P3通知対象の曖昧さを解消済みへ読み替えない。

独立3ターン試験のmetadataの4項目（Windows identity、Project、key selection、credential digest）と
独立provenanceだけを再利用する。旧trial identity、window、grant、枠、Store/Conversation IDは転用しない。
保護candidate/trusted metadataの既知hash一致を確認したが、今回は実SIDやキー本文を取得していない。
秘密値、SID、Project ID、credential digestは本書/Git/通常ログへ載せない。

現在の管理情報は、ユーザーによる公式Platformの4項目全確認という既存の直接回答を利用できる
（前回Astraの`ACCEPTABLE_AS_USER_VERIFIED_MANAGEMENT`判定）。実際の確認日時は未供給のためnullを維持し、
証拠記録日時を代用しない。新しい一括承認では同じProject/既存キーが有効でResponses権限あり、
同Projectでexact `gpt-5-mini`が利用可能、Windows/HKCU/Projectに変更なし、を改めて肯定する。
Browser構築やComputer Use URL検証の反復は不要。本人の確認は、実行時のnative identity/lease/DACL/
正式readback/期限照合を代替しない。相違・UNKNOWNなら実行しない。

## オフラインで準備した差分と検証範囲

`scripts/new_gui_pin_preparation.py.in`は前回修正済みhelperの公開templateである。
新trial/root/evidenceへ固定し、HEADは`<NEW_EXECUTION_APPROVAL_HEAD>`の未充填値にした。
Registry/Authority freshnessとcandidate照合をT0 clockより前に置く。既存4種類の固定read-only Git
allowlistを再利用し、任意subprocess、Git write/config/fetch/push/checkoutを許可しない。
旧helper/evidenceは変更しない。

`scripts/normal_gui_trial_observer.py`は前回レビュー済みwrapperを同じ内容で引き継ぎ、証拠先を変更し、
固定Authority pathを定数へ移した。`scripts/launch_new_gui_trial.ps1.in`も既存launcherのpath/CWD差分だけ。
新しい認可loader/基盤、製品owner、無認可fallbackは追加しない。
template/wrapper/launcher/observerは最終commitとblob/hashで固定し、実行前tracked cleanを確認する。
helperはT0前にwrapper/launcher/observer bytesを捕捉し、公開物のhashをmanifestへ記録し、終了前に再照合する。
完全pinレビューではHEAD、materialized helper、公開物hash、元blobとの対応も独立照合する。

合成通し検証はhelper main全体を通す。Git process、WindowsPrivacy、時刻はMock、identity/Registry/rootは合成。
成功・登録済み・candidate破損/不一致・clock失敗・window公開失敗を確認する。
Native Isolationはpytest/製品import前に成立し、実credential/network/SID/ACL/GPU/SDK/保護先へのアクセスを拒否する。
実Git childのconfig/fsmonitor等をこのMock試験が隔離したとは主張しない。将来の実行前にはlocal/system/global
Git configと環境の安全性をread-onlyで確認し、任意childの可能性や未確認設定が残ればT0前に停止する。

wrapper全体は別childのWindows実Qt、通常composition、Fake service/TTS/Media、実SQLite/Settings、
QTest送信ボタン1クリック、実app.exec、保存readback、全owner/AppClose/物理帰還を通す。
testだけでscope/native directory observerをMockし、隔離合成Authority registrationを置く。
wrapperのReal表示判定用titleもtest専用で供給する。Fake結果を実認可・実API成功とは扱わない。
実wrapperのnative directory観測、正式Registry/credential/Responses entryとPowerShell新path起動は未実行である。

## 新T0の一度だけの確定手順

1. この最終HEAD・新trial・root・証拠先・操作回数をユーザーが新たに明示承認する。
2. native安全確認後、新evidence directoryだけを本人/SYSTEM private DACLで新規作成・検証する。
   親の正規化/reparse/junction、未作成、同一Windows user、DACL/readback成立が必要。
   既存directory/ACLを修復・変更しない。rootは正式initializeまで作らない。
3. 公開helper templateのHEAD placeholderだけを承認SHAへ充填したprivate copyを作り、hash/差分を確認する。
   ソースの別箇所変更や実行中の追補はしない。source sealは閉鎖、credential取得0のまま。
4. helperを最大1回だけ起動する。HEAD、metadata provenance、privacy、root/Authority/Registry、source、
   Character、candidate、Git安全性、公開候補をT0前に照合する。
5. `pin-progress-t0_generation_entered.json`をexclusive作成→flush/fsync→readbackしてからUTC clockを1回呼ぶ。
   このmarkerだけではclock生成成功を証明しない。clock開始前から再試行禁止責任を保持する。
6. メモリ内でT0を秒単位へ固定し、期限を`min(T0+2h, capacity expiry)`とする。
   `pin-progress-t0_observed.json`へ同じT0/期限をexclusive公開→flush/fsync→exact readbackする。
   正常return後だけ同一frameの状態を`STARTED_CONFIRMED`にする。公開/return喪失はUNKNOWN。
7. 同じwindowでscope検証→完全pin→initialize/issue/resume個別source候補と再seal差分→manifestを公開する。
   全private fileのDACLとsource bytesを再照合する。この段階は権限を発行しない。
8. **充填済み完全pin・source activation/reseal全差分・hashをGPT-6 Astra / Highで適用前独立レビュー**する。
   blocking 0、残時間/容量/資格成立の場合だけ次段階へ進む。レビュー待ちもT0からの期限内に含む。

T0後の失敗、missing/partial marker、公開/永続化/returnのUNKNOWN、プロセス状態不明では停止する。
新しいT0を自動生成しない。helper/phaseの再起動、window reset/延長、trial自動置換をしない。
観測journalは権限でも復旧loaderでもなく、別プロセスでwindowを自動再利用しない。

## 承認する操作・回数とAPI条件の案

新承認は上記2つの未作成pathの必要最小限native SID/DACL観測とprivate directory作成、
指定metadataの照合、helper最大1回とT0生成最大1回、完全pin独立レビューを含める。
実キーは既存`HKCU\Environment\OPENAI_API_KEY`のUser REG_SZだけ。新キー/環境変数fallbackは使わない。
既存正式adapterによるregistration lease最大1、send lease最大1の取得・digest照合・解放だけを許可し、
先行の任意credential getterやログ出力をしない。

| 操作 | 上限/条件 |
| --- | --- |
| initialize | 新trialの正式登録最大1回、新root内の必要なprivate directoryのみ。生成Store/Conversation IDを正式readback |
| issue | 正式発行最大1回、送信枠1、認可/Registry/内外台帳readback完全一致 |
| resume | 通常Windows Qt GUI起動最大1回。通常のCharacter/main Conversation選択と送信ボタン操作 |
| API | OpenAI Responsesへ実送信最大1回。自動再送/枠返却/補充なし |
| source | 当該完全pinのinitialize singleton→再閉鎖→issue singleton→再閉鎖→resume singleton→再閉鎖。2定数だけ |

Exact model `gpt-5-mini`、合成50,000文字Character、合成入力最大1,024 bytes、text-only streaming、
reasoning minimal、`store=False`、truncation disabled、SDK retry 0、出力最大4,096 tokens、I/O timeout 60秒。
Fake TTS/Mediaのみ。実GPU/TTS Workerは使用しない。完了返答をGUIで表示しSUCCEEDED保存、final-only
Fake Speech、正常AppClose、Store/Settings/Qt/client/WAV/process等の物理回収を確認する。

容量revision `gpt-5-mini-text-responses-20261020-r1`、期限`2026-11-19T00:00:00Z`以内、context 400,000、
モデル最大出力128,000、製品reservation 32,768/margin 8,192の既存契約を維持する。
2026-10-24に[公式モデル情報](https://developers.openai.com/api/docs/models/gpt-5-mini)でResponses/容量/料金を確認。
標準料金は入力USD0.25、出力USD2.00/1M tokens。context全部を入力へ保守的に計上しても
`400000*0.25/1000000 + 4096*2/1000000 = USD0.108192`。計画総費用USD1以内で、請求額の絶対上限ではない。
公式ページはDeprecated表示もあるため実行直前にexact aliasと対象Projectの資格・料金を再確認し、
不一致/利用不可なら停止する。公開掲載はProject資格の証明ではない。無断モデル置換はしない。

TIMEOUT、結果不明、認可/identity/pin/Registry/枠/期限/容量の相違やUNKNOWN、保存失敗、cleanup未完で停止する。
initialize/issue再実行、再認可、送信枠補充、自動再送、強制終了による正常quit扱いは禁止。
Source再閉鎖は必須だが、未帰還ownerを捨てて後片付け完了とはしない。
旧trial/evidence/他trial台帳、DB4（存在確認のみ）、保護manifest/candidate/metadata、旧GUI保全、保留branch、
Irodori-TTS/Aratako upstreamを保護する。merge/push/branch削除は禁止。

## 今回の判定・記録

最終focused回帰`outputs/new-trial-prep-focused-03`は**52 PASS / FAIL0 / ERROR0 / SKIP0**。
guard ready/finished 2/2、child1、違反0、valid=true、host exit0、physical return=true、Job active0。
Windows Qt wrapper全体で1クリック/1Fake request/1Completed/1SUCCEEDED Turn、GUI/Store本文一致、
final-only Speech、Fake WAV/request/playback各2、正常AppClose、全物理cleanup条件成立を照合した。
旧wrapperとのAST比較はpath/固定Authority定数差分だけでownerロジック同一、launcherのPowerShell構文検査もPASS。

`focused-01`の6 PASS / 1 FAIL（fixtureをrepo内へ置きSmokePathsが拒否）を保持する。
`focused-02`は51 PASS、最終helperのhash補強前の証拠として保持する。
Astra独立probeの`outputs/new-trial-astra-helper-01`は相対test pathによるcollection exit4/0件、
`-02`は当時のhelper/guard 50 PASSである。親の最終52件を独立再実行したと主張しない。
今回TIMEOUTはなく、過去の異常/continuous full suite未確認をこのfocused PASSで解消扱いしない。

GPT-6 Astra / Highの最終独立Review Handoffは**PASS、未解消blocking findings 0**。
認可/期限境界、T0順序、最終52件の保存証拠、Fake wrapper全体の終了照合、最終hashを確認した。
独立実行50件とSol実行52件を区別し、実Git native config等の未検証条件は上記のまま維持する。

この候補は**新承認待ち**。実T0/native identity/credential/新private directory/登録/発行/送信は0。
開始共有7-day Usage 9%。終了値、local commit、最終テスト/Astra判定は最終報告と準備evidenceに記録する。
推奨GPT-6.1 Sol / Very High、rootの実Model/Effortは独立確認不能。
独立レビューはGPT-6 Astra / Highを明示dispatchし、backendの独立証明とは区別する。
