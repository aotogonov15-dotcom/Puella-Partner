# 通常GUI初回返答の復旧 — 送信受付の直接検証と実試験ゲート

2026-10-24 JST。Task: Normal GUI — First Real LLM Response Recovery。
開始branch `codex/current-v2-bounded-real-llm-prep`、開始HEAD
`a398eb0daa5e9741ead95247b840905cdc4fbd7d`。
推奨GPT-6.1 Sol / Very High、独立レビュー指定GPT-6 Astra / High。
root agentの実Model/Effortは独立確認不能。review agentは指定model/effortでdispatchし、
backendの独立証明とは区別する。共有7-day Usage開始1%、終了値/commitは最終報告に記録する。

AGENTS、Downloadsの2026-10-17開発運用方針(4)、architecture、ADR-0001/0002/0003/0006/0007/0009、
[通常Chat統合](normal-chat-llm-integration.md)、[draft処理](normal-gui-draft-settlement.md)、
[前回実試験準備](normal-gui-first-real-llm.md)を参照。
既存統合の独立PASS、draft P2修正後の独立PASSは履歴として維持する。

## 未受理原因と現在の経路

旧trial `50b74cb4da814185ae86c749c68d6ec5`の未受理原因は**UNKNOWNを継続**する。
保存済み`stopped-state-verification.json`はGUIボタン操作1回、内外台帳request0/消費0、Turn0、
完成応答なしを示す。どのgateで止まったかの同時観測がなく、今回のFake成功から過去の原因は推定しない。
旧GUIは保全後の限定異常終了済みであり、正常AppClose/製品owner cleanupの成功へ読み替えない。
`C:\onseiAi\PuellaPartner-LegacyGui-Recovery-20261024-22988`には介入しない。

現在のボタンは`ChatPanel._connect_signals`から`submit_current_message`へ接続される。
panel受付が閉じていれば`submission_refused`、開いていれば既存`PersistenceEditor.submit`へ進む。
editorはclosed/settlement/building/Recovery/Startupを確認し、exact editor revision・原文・activation・
selectionをInput ownerへ渡す。`InputAdmissionOwner`のcanonical receiptが受付の正本である。
provider/content/capacity/現在性/保存admissionが成立するとexact request、adapter preparation、
Turn lifecycle、initial attemptを作る。initial COMMITとimmutable snapshotを確認した後、
provider-entryのexact handoffを通り、Chat Serviceへ入る。completed finalの意味上の成功と
terminal COMMIT、executor/Store/Settings/Speech/Qtの物理帰還はそれぞれ別に照合する。

- READYとsend button enabledだけでは認可/受付/通信を証明しない。
- 通常の無認可`OpenAIChatService`はInput検証で`REJECTED/not_ready`となり、request/Turnを作らずdraftを保持する。
- syntheticに組み立てたsealed transportはローカル受付・initial保存後にsource entryで拒否される。
  これは`FAILED/provider_error`の受理済みTurnであり、受付前の拒否とは区別する。実credential/SDK/APIへは進まない。
- Stopは既存exact accepted requestへ作用する。Character切替/旧callback/再入は現在性とfenceを再確認する。
- AppCloseは新規受付を閉じる。未送信Input draftと凍結editorは別々のexact同意で保存/取下げし、
  受理済み責任、保存失敗、UNKNOWN、未完cleanupをその操作で解放しない。

現行送信経路の製品不具合は再現していないため、製品owner・拒否条件・schema・source sealは変更しない。
変更は直接GUI E2E、非実行準備とその検証、保全先へのtest guard追加である。

## Windows実Qtの直接E2E

`tests/normal_gui_send_probe.py`を専用processの実`app.exec()`で動かす。
新規root、合成Character、通常のpersistent composition、SQLite/INI、固定Fake Responses、
隔離Fake TTS/Mediaを使用する。Windows backendの可視widgetへ`QTest.keyClicks/mouseClick`を配送し、
send buttonのMouseButtonPress/MouseButtonRelease/clickedを観測する。
OSのSendInput/人間の物理マウス/IMEやWindows shellの保存dialogまでを検証したとは主張しない。
file dialogと取下げ確認はMock、保存worker/readback/receipt/終了ownerは実装を通す。

| シナリオ | 照合する結果 |
| --- | --- |
| Fake成功 | 1クリック→canonical ACCEPTED→同一request→initial COMMITTED→provider entry→completed final→SUCCEEDED/terminal COMMITTED。画面・Storeの原文一致、暫定deltaと異なるfinalだけのSpeech配送、Fake WAV生成/再生/回収。 |
| 無認可Real・保存 | REJECTED/not_ready、受付理由表示、draft原文保持、request/Turn/Provider0。AppClose後の再送拒否、正式な別file保存/readback後だけ解決。 |
| 無認可Real・取下げ | 同じ受付前拒否、既定Noの確認を通じたexact draft取下げ、正常AppClose。 |
| sealed transport | ローカルACCEPTED後のFAILED/provider_errorをcore decision・terminal receipt・Storeで照合。credential Mock未呼出し、wire/Speech0。 |

成功経路ではprovider呼出し直前に、snapshotがexact workerへ結合され、provider-entryのacceptance/
responsibility/invocationが同じexecutionを指し、initial receiptがCOMMITTEDであることも観測する。
profilingの呼出し順だけで成功判定しない。quit直前/aboutToQuit/実event loop帰還後の全predicate、
Store/Settings/executor/file/Speech/TTS/Media/WAV/activation/Qt破棄とdestroyedのowner threadを照合する。
強制GC、`app.exit`、正常条件の書換え、未完ownerの強制disposeを成功経路に使わない。

### 隔離の証拠範囲

既存`run_native_isolated_tests.py`が新規evidence/CWD/HOME/cache/tempと別fixture rootを設定する。
`-I -S -B`でcollection/app/native import前にNativeTestGuardを成立させ、拒否を自己検証する。
今回、旧保全先のPython read拒否と、実ファイルを開かないaudit-only probeを追加した。
credential/network/SDK/SID/ACL/protected-read/範囲外write/unguarded Python child拒否は緩和しない。

最終GUIのguard ready/finished5/5はpytest親とGUI4 processの証拠である。
QProcessの固定Fake TTSはこのaudit件数へ含めない。こちらは既存recipeがdispatch直前に
exact interpreter/entrypoint/`-I -B -S`/clean-env/CWDを照合し、bootstrapがcacheを新規root内へ限定する。
固定stdlib-only sourceにはSID/ACL/credential/network/API/GPU呼出しがなく、TTS ownerとhost Jobの
物理帰還を確認する。任意のnative codeに対するOS sandboxや全子で同じaudit拒否を証明したとは言わない。

### 検証履歴

| evidence（outputs/send-recovery-以下） | 結果 |
| --- | --- |
| focus-01 | 4 FAIL、ERROR/SKIP0。テストrootをrepository内に置いたため既存SmokePathsが起動前に拒否。 |
| focus-02 | 4 FAIL（各childの28秒TimeoutExpired）、ERROR/SKIP0。Fakeとsealedは受付・terminal保存まで到達したが、probeが終了前にshutdown専用predicateを待った。無認可2件は存在しないprovider_labelを観測したテスト側AttributeError。hostは帰還したが、子のfinished不足で完全guard PASSとはしない。 |
| focus-03 | 4 PASS。上記probe前提を是正。guard valid、自然帰還。 |
| draft-01 | 64 PASS、FAIL/ERROR/SKIP0。draft/P2/Provider表示の関連回帰。 |
| final-gui-01 | 6 PASS、FAIL/ERROR/SKIP0。sealedのexact FAILED/provider_errorとsemantic/receipt照合を追加した4 GUI + 2非実行準備。 |
| related-01 | 68 PASS、FAIL/ERROR/SKIP0。通常Chat、product composition、Stop、UNKNOWN保存、native privacyの関連回帰。 |
| final-gui-02 | 5 PASS / 2 FAIL、ERROR/SKIP0。新observerが受付後にclearされたeditor intentだけを見て、canonical requestをFalseとした観測不備をFake/sealed2件で検出。GUI本体の保存/正常終了は成立しており、診断のオラクルでFAIL。 |
| final-gui-03 | 7 PASS、FAIL/ERROR/SKIP0。canonical receiptをexactに渡して本文なしfactsだけコピーし、非観測はNone/UNKNOWNへ分離。observer1件を追加。 |
| final-gui-04 | 5 PASS / 2 FAIL（各28秒TimeoutExpired）、ERROR/SKIP0。実wrapperと同じ_publish return観測に揃え、診断がStoreの非再入lock内からstore.phaseを再照会する停止をFake/sealedで検出。完全guard PASSとはしない。 |
| final-gui-05 | 最終8 PASS、FAIL/ERROR/SKIP0。callbackをplain receipt factsだけのleafへ分離。4 GUI + 最終準備2 + observer2。wrapperと同じprofile経路で正常受付/保存/AppCloseを確認。 |

最終対象はfinal-gui-05の8 + draft-01の64 + related-01の68 = **重複なし140 PASS**。
final-gui-05のhostは33.734秒、exit0、physical_return=true、job_active0、guard valid、違反0。
draft-01/related-01もexit0/physical_return=true/job_active0/guard valid。
これは3 runの限定集合で、単一continuous full suite完走とは数えない。
故障系のtest fixture teardownを製品の正常AppCloseへ読み替えない。新4 GUIは各実app.exec帰還まで確認した。
合成応答のterminal.pngも目視し、画面にfinal全文が表示され入力欄が空であることを確認した。
過去のFAIL/ERROR/TIMEOUT、Qt native異常、強制GC、AppClose不安定性、continuous full suite未確認、
実ACL1件/意図的crash9件の未検証は解消扱いしない。今回も実SID/ACLケースは実行しない。
旧3ターン実LLM成功は専用trialの歴史的証拠であり、通常GUIでの実API成功には数えない。

## 次の実試験の一括承認候補

次の成果は**通常GUIから実LLM送信通算最大1回→表示→保存→正常AppClose**。
以下は非実行の提案であり、今回のTaskから実行許可は得ていない。

| 対象 | 固定する条件 |
| --- | --- |
| コード | 本Taskの最終local commitとそのSHAからの製品有効化差分は2定数のみ。専用observer wrapperは下記の非実行候補を固定し、既存の認可/保存/終了ownerを変更しない。 |
| 新trial/root | `ef41901802e24a428f1eab65feac2660` / `C:\onseiAi\PuellaPartner-NormalGui-20261024-Response01`。提案時不存在。承認後もnon-reparse/不存在確認し、新規作成1回。旧50b...とd33d...のgrant/枠/window/rootは使わない。 |
| 登録/発行 | 既存bootstrapでStore1/main Conversation1/Turn0をinitialize最大1回、issue最大1回、1送信枠。contract認可ID=`candidate:ef41901802e24a428f1eab65feac2660`、正式record外側ID=`real-api:ef41901802e24a428f1eab65feac2660`。生成StoreId/ConversationIdを登録readback後に固定し、既存外部台帳へ新trial行だけ追加する。 |
| identity | 開発Windowsユーザーaotog。既存独立metadata `outputs/normal-gui-first-real-20261023-01/trusted-identity.local.json`（SHA-256 `F594418CDF8808135524DDC05C5BBFA0349F2BD7EC11BA970F46B504331BBFF5`）を読取り専用の候補根拠とする。raw keyを含まないSID/Project/key selection/digestだけを再利用可能とし、旧scope全体は転用しない。今回内容の複製・実取得・ACL検査はしていない。変更有無の本人確認と、現Platform管理情報のexact所属/active/権限/モデル利用資格を承認後に照合する。不一致/確認不能は停止。 |
| Project/credential | 既存Default project候補fileのhash `60BD345F48E98286EF8463E48223492963539993FC33BF9391876118095323AA`を保持。同一Windows User scope HKCU\\Environment\\OPENAI_API_KEYの既存keyのみ。新規発行、Process/Machine/.env/別key fallbackは禁止。registration lease最大1回と最初のsend lease最大1回の既存経路のみで取得し、raw値は一時メモリだけ。 |
| source pin | 新trial/root/認可ID/configuration/wire、独立SID/Project/key ID/digest、`PIN_REVISION=live-trial-offline-identity-pin-20261022-r1`、全instructions SHA-256 `a925b628862460b82808e5b64ce637c6e5ce94692e14bc9e32d5c6920ac59fa8`、同一windowへ完全pin。空欄をcandidate/CLI/env/Registryの推測で補わない。 |
| 入力/API | Character=`smoke-test`、TrialPathsの合成50,000文字、履歴0。合成入力1件/UTF-8 1,024 bytes以内。exact `gpt-5-mini`、api.openai.com/v1/responses、text-only stream、reasoning minimal、store=False/truncation disabled、wire output4096、timeout60秒、SDK retry0/trust_env=False/redirect無効。別model/endpoint/toolなし。 |
| 期限 | 承認後にT0 UTCを一度だけ固定。not_before=T0、expires_at=min(T0+2時間,capacity期限2026-11-19T00:00:00Z)。延長/再発行なし。期限内の登録/発行/送信だけ。 |
| 費用 | 1送信の計画予算上限USD1。公式input $0.25/output $2.00 per 1Mにより、入力を400,000 tokensと過大評価してもUSD0.108192、余裕を丸めUSD0.11。税/確定請求のhard capではない。実行直前に再確認しUSD1超の見込みなら停止。 |
| SID/ACL/write | 新root・新private evidence・新trial authority artifactsだけに本人/SYSTEM限定DACLを新規作成/検査し、既存WindowsPrivacyと既存native identity getterで照合。既存ACLの修復/変更は禁止。共有Registryは既存issuerの当該新trial行だけの正式更新を許可対象とする。 |
| 起動/操作 | initialize/issue/resume各最大1起動。各phase前にmarkerを排他作成し、不明でも再起動しない。操作集合をそのphase1種だけへ限定し、phase後に再閉鎖。resume --windows-guiのclean-env専用processで通常GUIを1回だけ操作。 |
| 終了 | completed非空final/GUI一致/SUCCEEDED/内外台帳1消費/Fake Speech/正常AppClose/全物理帰還を別々に確認。sourceを元bytesへ再閉鎖。未完なら新規I/Oを既存admission/Stop/AppCloseで閉じ、責任と証拠を保持。強制終了は承認対象外。 |

2026-10-24に[公式モデル頁](https://developers.openai.com/api/docs/models/gpt-5-mini)と
[公式料金頁](https://developers.openai.com/api/docs/pricing)を取得して価格/容量を確認した。
Deprecated表示を維持し、公開掲載を当該Projectの利用可能性の証明にしない。

### 未実行source差分と残るゲート

`scripts/prepare_gui_response_recovery.py`は現sourceがNone/空集合であることをASTで確認し、
`initialize` / `issue` / `resume`それぞれ1操作だけの`.patch.in`を新規outputsへ生成する。
2定数以外のAST不変を検証し、対象sourceをimport/exec/上書き/適用しない。
`outputs/send-recovery-activation-final/manifest.json`に元sourceと3 templateのhashを固定した。
instructions digestは合成値で確定し、SID/Project/key ID/digest/T0は未充足placeholderである。
無充足templateは現validatorを通らない。Mockの完全scopeだけで既存1枠/configuration/pin検査を検証する。
metadataを新しい未保護directoryへ複製せず、旧source差分を新trialへ丸ごと再利用しない。

承認後、まず新private evidence、既存metadataの整合/不変確認、T0固定を行い、完全literalの
3差分を作る。同一完全pin・同一window・操作1種・2定数以外不変・hash/commit固定をAstraで
再確認してから各実phaseへ進む。未充足templateのレビューPASSは、実pin/sourceの適用承認や
実認可発行の代替ではない。これらの条件付き準備と実行は同じ成果目標の途中ゲートで扱う。

`scripts/normal_gui_send_observer.py`を既存wrapperのcomposition後へ接続する非実行候補を、
`outputs/send-recovery-runtime-candidate/run_normal_gui.py.in`と`wrapper.patch`へ保存した。
旧wrapper正本のhashと新candidate hashは同directoryのmanifestに固定し、AST parseのみ実施した。
既存source gate/clean-env/SDK/model/budget/本文一致/cleanup観測は維持し、新実行evidence
`outputs/send-recovery-real-run-01`は未作成である。旧evidenceは変更しない。

observerはsend buttonの入力イベント、enabled/READY/closing/固定Provider種別、
editorの固定disposition/reasonと、canonical request/execution/ticketの存在boolを本文なしで記録する。
InputAdmissionのexact `_publish` returnを既存profilingで観測し、同じInput ownerのcanonical receipt
だけを`record_receipt`へ渡す。このcallbackはplain receipt slotをコピーするleafであり、
UI/Startup/Recovery/Storeの観測を一切呼ばない。receipt/intent/本文の参照は診断に保存しない。
receipt非観測時にhas_request等をFalseへ正規化せずNoneとし、全snapshotをatomic=falseとする。
これは診断であり実行権限/保存証拠ではない。worker件数とSUCCEEDED/本文一致/Store件数は既存wrapperの
独立観測が担当し、observer moduleがattempt件数まで記録するとは主張しない。
既存timerは変化したsnapshotだけを新evidenceへ保存する。pollはlatest1件、実入力/receiptは別枠128件、
超過数を明記し、長いREADY待ちで初回クリックの記録枠を消費しない。
前回のように「押下したがどのgateか不明」のまま再送しない。
Fake専用`normal_gui_send_probe.py`を実送信driverへ流用しない。
本文一致はメモリ/専用Store内で評価し、証拠にはboolean/件数/usageだけを残す。
認証/権限/容量/期限/保存/credential release/通信/incomplete/空final/帰還に失敗・UNKNOWN・TIMEOUTが
生じたら停止し、自動再送・送信枠返却・grant再発行・期限延長はしない。

## 保護と独立レビューへの申し送り

開始時tracked差分0、HEAD一致、remoteは承認済みoriginのみ。origin/main差は想定内。
保護scriptはuntrackedでSHA-256
`CB72D09DFCC8F69AD0EEBD0C559BCDE2BD473AA885E67A631B8B8CB9787F5604`、
保留branch tip=`1278bf7f7a8dd61453b483dec698794e6b3e1a09`。
既知UNKNOWN DB4件は存在だけ許容し、内容/handle/ACLを調べず編集・削除・stageしない。
外部台帳/identity candidate/旧root/保全先/旧証拠/upstreamを変更しない。

Astraにはexact GUI受付とinitial-before-provider、Store/semantic/receipt照合、final-only Speech、
quit直前と物理帰還、test guardの証拠範囲、templateの権限非付与と実pinの後続gateを重点に渡す。
以前の非blocking P3「通知対象の曖昧さ」は継続記録とし、今回追加修正しない。
元findingの所在と細部は今回特定できずUNKNOWNで、内容を推測して解消扱いしない。
実API via Normal GUIは**NOT_AUTHORIZED / NOT_TESTED**のまま。

今回のAstraはobserverのpoll128件による入力記録枯渇をP2として指摘した。
pollをlatestへ分離し、200 poll後の実QTestクリックとreceipt観測を回帰化した。
受付後editor clearの観測問題もexact receiptをその場でコピーする方式へ修正し、
本文なしのUNKNOWN保持・foreign receipt拒否を確認した。
final-gui-04の停止は新しい診断hookの不具合であり、旧GUIの未受理原因とは区別する。
Inputの_admission_guardはStore.conversation_binding_guardで非再入Lockを保有する。
この中の_publish returnからStartup.sending_ready→Store.phaseを読んだことが停止原因だった。
製品lockは変更せず、上記leaf分離と最終profile E2Eで修正を検証した。

Astra / High独立Review Handoffは**PASS、未解消blocking 0**。
最終templateの独立2 PASS、poll修正時点のobserver独立1 PASS、最終8件と64/68件の保存証拠・
guard/hostの独立照合、実コード/ADR、wrapperの静的レビューから判定した。
最終leaf/profile経路の実行はSolの8件であり、独立実行と混同しない。
runtime wrapper全体は今回未実行で、同profile経路のFake4 GUIが実行範囲である。
実pin充足後の完全差分レビューと明示承認、旧UNKNOWN/P3を後続へ申し送る。
