# Response06 — 通常GUI Real LLM＋Fake Speech統合試験の一括承認案

2026-10-24 JST。基準commit `15ee9af8d9f12de4b5385801307aee70bd884a3e`。
本書は非実行の準備計画であり、実操作の承認ではない。本書と固定先templateを含む最終local commitの完全SHAを
Task終了報告で指定する。**そのSHAと本書の固定対象への新たな明示承認を待つ。**
HEAD placeholder、現在の本人管理確認、GUI対応記録は未充填のままとする。

## 固定候補

| 項目 | 対象 |
|---|---|
| Repository / branch | `C:\onseiAi\Puella-Partner` / `codex/current-v2-bounded-real-llm-prep` |
| Trial | `2ea1aa2a5e17463c80f6675b4001f3aa` |
| 新Root | `C:\onseiAi\PuellaPartner-NormalGui-20261024-Response06` |
| 新private Evidence | `C:\onseiAi\Puella-Partner\outputs\send-recovery-real-run-06` |
| Authority当該追加先 | `C:\onseiAi\PuellaPartner-Trial-Authority\2ea1aa2a5e17463c80f6675b4001f3aa` |
| credential | 独立trusted metadataと同じ既存Userキー。取得元は`HKCU\Environment\OPENAI_API_KEY` REG_SZのみ |
| Model / API | exact `gpt-5-mini` / OpenAI Responses API |

候補生成時、Root/Evidence/Authority当該directory不存在、Registryの当該trialまたはrootは0行、quick_check正常、
sidecarなしをimmutable read-onlyで確認した。Registryのbytes/size/mtimeは読取前後一致。
これは予約・登録ではない。実行直前にも照合し、衝突や不一致なら停止して別trialへ自動切替しない。

Response05は実LLM返答・表示・SUCCEEDED保存・正常AppCloseが成功したが、Fake Speechは未配送で原因UNKNOWN。
旧trialのT0/grant/枠/Store/証拠は再利用・延長・上書きしない。旧4件DBや保護manifestも採用しない。

## 今回再利用する成果・限定差分

- Secure Fresh Root、正式registration/send lease、独立identity、source seal、完全pin、内外予算、保存、
  Stop/切替・一度限り配送・AppClose/physical ownerを維持する。`15ee9af...`の197 selected PASSと実Astra/high
  PASS、先行の実LLM保存成功を再利用し、無変更の基盤を理由なく再実装・大規模再審査しない。
- helper/Evidence driver/launcher/observerの固定候補先と合成fixtureをResponse06へ追従する。
  Evidence driverの保全baselineも現在のRegistry・旧証拠へ更新する。旧実行済みdriverは実行しない。
- 追加済み`SpeechDeliveryObservation`を既存poll/input診断にも記録する。最終responseが未発行・cleanup待ちでも
  配送段階を確認できるようにする。current activationのtext-onlyとSpeech READYもboolで観測する。
  receipt publicationはpure leafのままとし、そこでUI/READY/Storeを照会しない。
  診断は新たなauthority/送信許可/再試行機構ではなく、既存の実authority照合を代替しない。

## 承認後の順序・本人準備・最終レビュー

1. 最終commit/branch/保護対象/候補未登録・未発行・不存在をread-only照合する。旧本人肯定を現在へ転記しない。
2. 本人が公式Platformで、同じProject/既存キー、キー有効・Responses権限、同Projectのexact model資格、
   Windows/HKCU/Project変更なしの4項目と確認日時を申告する。秘密値・ID/digestをチャットへ要求しない。
   公開model掲載だけでProject資格をPASSとしない。Browser構築やComputer Useの安全停止回避は行わない。
3. 本人が今PC前にいて、準備・最終レビューを含む最大2時間のGUI操作へ対応できることを確認する。
   **無回答・離席・5分経過ならhelper/T0前に再確認し、待機中はT0を開始しない。**
   原申告時刻と記録時刻を区別する。管理JSONは秒単位UTCのcanonical形式とし、原申告が分/概算なら
   原記録・精度・UTC正規化の注記を保全し、秒00を独立観測と偽らない。旧記録を書き換えて使わない。
4. 承認HEADと新本人記録だけをEvidence driverへ充填して差分を照合し、指定fresh Evidence作成を最大1回行う。
   native SIDを独立metadataへ比較し、本人/SYSTEM限定private DACLを作成時に成立・検査してから証拠を書く。
   既存ACLの修復、既存directoryの採用は禁止。部分失敗/UNKNOWNなら再実行しない。
5. helper直前に本人対応・freshness・料金/容量・Gitを再確認する。5分超なら再確認まで停止する。
   修正済みhelper最大1回、T0最大1回。exclusive marker/fsync/readback→UTC clock1回→同一window永続公開/readback。
   T0は`min(T0+2時間, 2026-11-19T00:00:00Z)`まで。レビュー/本人待ちもこの時間に含み、延長・再T0しない。
6. helperは新SID観測とtrusted metadata由来の期待Project/key selection/digestから完全pin・HEAD/blob・
   operation singleton差分・reseal差分を非実行状態で作成する。
   **実サブエージェント`gpt-6-astra`/`high`へ充填済み一式を適用前に最終独立レビューする。**
   本Taskの未充填計画PASSで代用しない。blocking0・全条件一致の場合だけ操作別にsourceを限定適用する。
7. 実キーの機械照合は既存の正式initialize singleton内registration leaseで行う。
   完全pinレビュー時点では期待credentialであり、実キー照合は未完了と明記する。
   現在SID前後/HKCU値/owner/digestを照合して正常release後だけfresh Root/Store/mainを作成する。
   任意getter、事前追加lease、Process/Machine/.env fallbackや新キー発行を追加しない。
8. initializeの直接exitcode・同じ子帰還・正式registrationを確認後resealし、issue singletonで枠1を耐久発行/readback。
   reseal後、resume singletonで通常Windows Qt GUIを1回起動する。各phase後の元bytes再閉鎖を維持する。

## 必要な実操作・上限

| 操作 | 承認案の上限・条件 |
|---|---|
| 新規private Evidence driver | 最大1回。指定Evidenceだけ。DACL成立後に書込、既存ACL変更なし |
| SID/親path/reparse/sharing/DACL観測 | 指定対象に必要最小限。native資源のstrict release/UNKNOWN保持を維持 |
| 新規private Root/Authority当該directory | 正式initialize内だけ。不存在から本人/SYSTEM限定DACL付き作成・検査 |
| helper / T0 | 各最大1回。途中失敗・T0未開始でもhelper枠を自動復活させない |
| credential lease | registration最大1、send最大1。既存User scope限定、本文保存/表示なし |
| initialize / 新trial正式登録 | 最大1回。新Store/mainだけ、他trialの台帳変更なし |
| issue / 送信枠 | 最大1回、内外1枠。耐久readback。再発行・補充・refundなし |
| source activation/reseal | review済みinitialize/issue/resume singletonだけ、各phase終了後元bytesへ閉鎖 |
| 通常Windows Qt GUI起動 | 最大1回。Fake TTS/Fake Mediaのみ |
| 本人の送信操作 / 実Responses送信 | 各最大1回。Enter/二重押し/自動再送・SDK retryなし |
| 表示/保存/Speech/終了の照合 | read-only証拠保存と既存ownerの通常cleanup。強制GC/再起動で補わない |

## GUI実行・合格条件

本人へは一操作ずつ案内する。音声選択、入力、送信、表示確認、通常Closeを一括指示しない。

1. 本人が「Smoke Test — 音声」を1回選択して登録済みmainを開き、完了を報告する。
   agentは最新診断のobserved、startup READY、input/send/UI受付、Real bounded provider、closing false、
   request0、内外未消費1、期限内を照合する。さらに**activation_text_only=false、speech_start_ready=true、
   既存speech_deliveryなし**を機械的に確認する。UNKNOWN/falseなら入力・送信を案内しない。
   READYは非原子的な読取であり、実受付時の既存authority検証は引き続き必須。
2. 指定の既存合成接続確認文を本人が入力し報告する。agentは上記条件と入力上限1024 UTF-8 bytesを再確認後、
   送信ボタン1回だけを案内する。二度押し/Enter/再送はしない。本文を通常logやGitへ記録しない。
3. mouse press/release、clicked、canonical accepted receipt、request/attempt/API entryを別に照合する。
   本人の「押した」だけで受理・消費と推定しない。60秒経過だけでAPI TIMEOUTと判定しない。
4. Completed非空final1、exact GUI表示、登録されたStore/Character/mainのTurn1 SUCCEEDEDと本文一致を確認する。
   UI表示、semantic winner、terminal耐久保存は別々の証拠である。
5. accepted requestのspeech_delivery.text_only=false、voice_resolved=true、begin_owned=true、
   final feed1かつcanonical final全文一致、finishの正常帰還を確認する。
   Fake TTS accepted/result/WAV生成とFake Media開始は**同数N>=1**、全finalはfeed1のfinal-only配送であること。
   finish_returnedやspeech_sentだけで配送・生成・再生成功としない。Fake WAVは合成無音で実音響出力ではない。
6. 上記照合後、本人が右上×で通常AppCloseする。未保存draftがあれば正式保存/取下げだけで解決する。
   copy/export/Backupだけで受理済み保存責任を解消しない。dialog時は本人に追加操作を待ってもらう。
7. Qt loop0、quit boundary/physical cleanup全16項目、Store/Settings、client/lease、Speech/queue/player、
   Fake worker、WAV/source、activation/Qt nativeの回収、同じGUI子processの直接exitcode/帰還、resealを照合する。
   **全項目が揃った場合だけ統合試験VERIFIED**。LLM保存成功でもSpeech0やcleanup不明なら全体は未成立。

## 再び未配送・異常があった場合

追加送信/再配送/新trial作成へ進む前に、既存の`gui-send-state-*`最新pollとresponse/final診断を保全・評価する。

| 診断 | 調べる位置 |
|---|---|
| accepted planがtext-only、voice未解決 | 選択/plan/voice callback。表示名・本人申告だけで原因断定しない |
| not_live_before_* | Stop/selection/fence/AppCloseとcallback後の現在性 |
| begin_call/例外、begin_unowned | beginとownership確認。READY/authorityの内部拒否条件は別途照合 |
| feed_call/finish_callの例外・帰還不明 | 既存所有回収を維持。Noneを不受理とせず再実行しない |
| feed1でも生成0／生成>0でも再生0 | pipeline/TTS受理/結果/queue/Fake Mediaを段階別に照合 |
| 配送・再生済みでもcleanup未完 | 同じownerの回収証拠。正常quitとみなさず責任を保持 |

開始拒否のstageは橋の境界を示すもので、begin内部のすべての拒否predicateを特定する診断ではない。
時点が違うREADYやNoneから因果を推測せず、証拠不足ならUNKNOWNを維持して隔離調査へ戻る。
TIMEOUT/HTTP結果不明/保存失敗/認可不一致/cleanup未完/source異常では新しい操作を止め、既存保全/終了契約を使う。
T0再設定、認可再発行、枠補充、新processや新trialへの自動切替を行わない。

## API・費用・期限

- 合成50,000文字Character、text-only Responses、exact `gpt-5-mini`、minimal、toolsなし。
- store=False、truncation disabled、SDK retry0、wire出力4096 tokens、I/O timeout60秒。
- capacity revision `gpt-5-mini-text-responses-20261020-r1`、context400,000、model最大output128,000、
  product reservation32,768/margin8,192、容量期限2026-11-19T00:00:00Zを維持する。
- 2026-10-24の[公式model資料](https://developers.openai.com/api/docs/models/gpt-5-mini)でinput USD0.25 /
  output USD2.00（各1M tokens）、容量を再確認。context全量と4096 outputの保守的計画額は**USD0.108192**。
  **計画総額USD1以内**。1枠/retry0/入力容量・出力上限/toolsなしで抑制する。請求hard cap保証ではない。
  実行直前に料金とProject資格を再確認し、計画外・提供停止・不明ならモデルを置換せず停止する。
- [公式廃止予定](https://developers.openai.com/api/docs/deprecations)は2026-12-11、現modelはDeprecated。
  公開掲載からProjectアクセスや将来の稼働を保証しない。確定請求は別確認。

## 一括承認へ提示する文言

最終Task報告の完全commit SHAと、本書のtrial/root/Evidence/Authority当該追加先、既存HKCU User credential、
exact modelを固定し、上記の新規private作成、必要最小限SID/ACL観測、正式lease、helper/T0/initialize/issue/GUI各1、
1送信枠・実API最大1、operation singleton activation/reseal、必要な証拠保存と通常cleanupを承認する。
本人管理確認4項目と確認日時を添え、T0直前5分以内のGUI対応確認を必須とする。
充填済み完全pin/activation/reseal差分の適用前Astra/highレビューPASSを条件とする。

この承認が来るまで実操作0を維持する。無変更197件の全面再実行はせず、今回の候補・診断・materializationの
focused結果と実Astra重点レビューの証拠をTask報告へ保存する。過去のFAIL/ERROR/TIMEOUT/Qt native異常/
強制GC/13 Git fixture ERROR/continuous full suite未確認/P3、Response05の未配送原因UNKNOWNは継続する。
保護manifest/candidate/trusted metadata/旧trial・証拠/外部Authority他trial/旧GUI保全/DB4/保留branchを維持し、
Irodori-TTS/Aratako upstreamはSTRICT READ-ONLY。merge/push/branch削除/force/reset/cleanは認めない。

## 成功後、実TTS統合へ進むために残る課題

本試験の成功はFake protocolと保存/GUI/cleanup接続の証明であり、実TTS/GPU/実audio deviceの認可や互換性証明ではない。
既存[製品TTS admission](product-tts-admission.md)は実workerを拒否し、[Stage C隔離worker](stage-c-worker.md)もFake専用である。
成功後はこの実行証拠を再利用して、以下の差分に絞って別途判断する。

- SilentCipher/checkpoint等の利用許諾UNKNOWN、対象モデル/参照音声の利用権限、依存関係/固定versionと実GPU資源。
- 実workerを許可する承認済み限定経路が必要かの設計判断。Fake判定の緩和やupstream書換えで通さない。
- preload/claim/neutral prepareから製品Session READYへの正規binding、実Runtime/protocol互換性、生成品質/遅延/timeout。
- 実Media/deviceとWAV/source解放、失敗/取消/終了時の物理所有権、費用/資源・操作上限、適用前独立レビューと新承認。

今回はこれらの実調査・GPU起動・TTS有効化を行わず、成功を自動的な次段階実行許可にしない。
