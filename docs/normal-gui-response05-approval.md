# 通常GUI初回Real LLM再実証 — Response05一括承認案

2026-10-24 JST。開始commit `a4850baa1aaa92f5229e88e222b0588d34915c9e`。
本書は承認前の計画。実操作の承認を表さない。固定先templateと本書を含む最終local commitの完全SHAを
Task終了報告で指定し、そのSHAへの新たな明示承認を待つ。HEAD placeholderは承認後だけ充填する。

## 固定対象と現状

| 項目 | 候補 |
|---|---|
| Repository | `C:\onseiAi\Puella-Partner` |
| Branch | `codex/current-v2-bounded-real-llm-prep` |
| Trial | `bc2c8c5fcc07467988fbd9c782a1400d` |
| 新Root | `C:\onseiAi\PuellaPartner-NormalGui-20261024-Response05` |
| 新private Evidence | `C:\onseiAi\Puella-Partner\outputs\send-recovery-real-run-05` |
| Authority追加先 | `C:\onseiAi\PuellaPartner-Trial-Authority\bc2c8c5fcc07467988fbd9c782a1400d` |
| credential | 独立metadataと同じ既存Userキー。`HKCU\Environment\OPENAI_API_KEY` REG_SZのみ |
| Model / API | exact `gpt-5-mini` / OpenAI Responses API |

候補生成後、Root/Evidence/Authority当該directory不存在、sidecarなしのimmutable read-only Registry該当0行と
integrityを確認。Registry前後のbytes hash/size/mtime一致。T0未生成、未登録・未発行・未消費。
これは候補の確認であり、予約・正式登録ではない。実行直前にも再確認し、衝突なら停止して自動置換しない。

Response04はGUI/helper/T0/initialize/issue各1、API0で終了済み。draft正式保存、AppClose/物理回収、source閉鎖済み。
旧trialの未消費枠・grant・T0・証拠を再利用・延長・上書きしない。

## 再利用する証拠と今回の変更

- Secure Fresh Root、registration lease/identity、Registry/予算/期限、保存/cleanup契約を再利用する。
  Response04の実private作成成功はその3対象に限定した証拠で、新Rootの成功や全Windows ABIの保証ではない。
- `a4850baa...`の同一view no-op修正、mouse button/down/inside診断、最終118 selected PASSと
  実Astra/highレビューPASSを引き継ぐ。過去Response04の原因はUNKNOWNのまま。
- 今回の実装差分はhelper/launcher/observerの固定trial/root/evidence先と直接の合成fixture追従。
  完成済み製品コード・認可・source seal・予算・ownerを変更しない。
- Evidence作成driverは前回の実行済みcopyを直接再実行しない。旧trial登録前のRegistry基準値が固定されているため、
  `scripts/new_gui_evidence_preparation.py.in`へ非実行templateを準備する。
  対象3値・承認HEAD placeholder・現在の保全baseline場所を差し替え、旧固定の本人肯定/日時を削除する。
  HEAD/current-management/operator-readyは未充填。欠落・false・別trialはnative観測前に拒否する。
  新承認の原申告だけを後で充填し、元の本人確認を転記しない。native/DACL/owner処理は同じ。
  `evidence-driver-derivation.json`で原本hashと限定差分を照合し、計画レビュー入力へ含める。
  承認後だけHEADと本人記録を限定充填し、差分照合後に実行最大1回。UNKNOWNなら再実行・既存ACL修復をしない。
- 実observer wrapperを合成Windows Qtで動かし、180ms保持したpress/releaseから
  clicked/canonical receipt/Completed/SUCCEEDED/final-only Fake Speech/AppCloseまで接続を確認する。
  無変更のDACL・権限基盤や118件を形式的に再審査・再実行しない。

## T0前の本人操作準備ゲート

1. 新たな一括承認だけで直ちにT0を始めない。読み取り専用Git/候補/保護確認を先に行う。
2. 本人からこのチャットで「今からGUI操作に対応できる・PC前で待機する・準備と最終レビューを含む
   最大2時間の範囲で操作可能」と明示確認を得る。併せて現在の公式Platform確認4項目と確認日時を受け取る。
   承認文にこれらが含まれ、直前5分以内なら同じ返答を使える。無回答・離席・5分超過ならhelper前に確認し直す。
   経過時間を同意に置換しない。これは本人操作の運用確認であり、認可/期限を変更する新基盤ではない。
3. 承認と本人準備が成立した後だけ、許可されたSID/親path観測とfresh private Evidence作成・検査を行う。
   本人確認の原申告時刻と記録時刻を区別し、body-free `operator-readiness.json` を新規保存する。
  管理情報の時刻が分単位・概算なら精度とUTC正規化の注記を別に残し、秒00を独立観測と主張しない。
   helperはこの運用記録を機械的に強制しないため、agentは未成立なら起動しない。
4. helper起動直前に本人準備・管理情報・Git・freshness・料金/容量を再確認する。
   ここまでに必要な確認が揃わなければT0未開始のまま停止する。helper枠を使って確認不足を試行しない。
5. T0後のレビュー待ち・本人待ちは2時間に含める。離席/期限不足/UNKNOWNを理由に時計を止めず、
   新T0・延長・枠補充・trial置換をしない。送信せず既存の保全/終了契約へ進む。

## 現在資格の確認方法と最終レビューの順序

信頼元は保護済みtrusted metadataと以前の3ターン成功時の独立provenance。
今回の準備ではhash一致だけを確認し、実SID/キーを観測しない。
承認時は本人が公式Platformで、同Project/既存キー、キー有効・Responses権限、同Projectのexact model資格、
Windows/HKCU/Project変更なしの4項目を現在日時付きで確認する。旧肯定を現在確認へ自動更新しない。
Browser構築やComputer Useの安全停止の回避はしない。公開model掲載だけでProject資格を推定しない。

承認後のhelperはnative SIDをtrusted metadataへ比較し、metadata由来Project/selection/期待credential digestと
新trial/windowを完全pinへ充填する。キー本文はpinに含めない。この**充填済み完全pin・HEAD/blob・操作別差分・
reseal差分・本人準備記録を別gpt-6-astra/highに適用前レビュー**する。今回の計画PASSを代用しない。

現行の正規経路では、現在キーの機械照合はreview済みinitialize singleton適用後の正式registration lease内で行う。
最終pinレビュー時点ではkey lease未取得と明記する。実SID前後・HKCU値digest・ownerを照合し、正常解放後にだけ
Root/Store作成へ進む。この既存順序を維持し、レビュー前に任意getterや追加leaseを作らない。
「実キー照合をsource適用前に済ませる」ことが必須の承認なら現行契約では成立せず停止する。
registration lease最大1、send lease最大1。本文保存・表示、Process/Machine/.env fallback、新キー発行なし。

## 承認する操作・上限の案

| 操作 | 上限・条件 |
|---|---|
| SID/親path/reparse/sharing/private DACL観測 | 必要最小限、指定新規対象のみ。既存ACLの修復・変更なし |
| 新規private作成 | Evidenceは承認後、RootとAuthority当該directoryは正式initialize内だけ。本人/SYSTEM限定 |
| 実helper / T0 | 各最大1。起動attempt、phase、直接exitcode、子帰還を保存。不明なら再実行しない |
| initialize / 正式trial追加 | 最大1。fresh private作成時DACL、Store/main登録、解放・bootstrap帰還をreadback |
| issue | 最大1、内外送信枠1、grant/Registry耐久readback。再発行なし |
| source activation | レビュー済みinitialize/issue/resume singletonを操作別に限定適用。各終了後reseal |
| GUI起動 | 最大1。Windows Qt、通常GUI、Fake TTS/Mediaのみ |
| 本人の送信ボタン操作 / 実Responses送信 | 各最大1。Enter/二重クリック/自動再送を使わない |

T0は既存exclusive marker公開/fsync/readback→UTC clock1回→同一window永続公開/readbackの順序。
期限は `min(T0+2時間, 2026-11-19T00:00:00Z)`。範囲外の本人管理確認や途中失敗で新T0を作らない。
helper作成物は非実行候補に留め、最終pinレビューblocking0・全条件一致後だけ操作別sourceを適用する。

## 本人GUI操作・送信・終了

1. GUI起動をagentが観測したら、本人が「Smoke Test — 音声」を選び、登録済みmainを開く。
   音声はFake。新規ConversationやCharacterを作らない。選択完了をチャットで報告する。
2. agentは最新diagnosticでREADY/input/send/UI受付/Real provider、期限、未消費枠、request0を照合する。
   待機・離席後はこのread-only確認を再度行う。確認できなければ送信を案内しない。
3. agentが指定する既存の合成接続確認文（90 UTF-8 bytes、上限1024）を本人が入力し、送信を1回操作する。
   本文を通常ログやGitへ記録しない。Qtのpressed/down/inside診断は受付証明と別に扱い、clickedとcanonical receiptを照合する。
4. 応答なし・拒否・UNKNOWN・60秒待機では追加操作しない。mouse eventsだけなら原因を推測せず停止する。
   API TIMEOUTと本人の待機時間を混同しない。枠0でも再送しない。
5. Completed/画面/Store SUCCEEDED/内外消費1/final-only Fake Speechを照合後、本人が通常AppCloseを行う。
   未受理draftは正式保存・取下げだけで解決する。単なるcopy/export/Backupを責任解消と扱わない。
6. Store/Settings/client/WAV/worker/Qtと同じGUI子processの物理帰還までownerを保持し、sourceを再閉鎖する。
   cleanup不明・未帰還を正常終了としない。強制終了/GC/新processで補わない。

## API・費用

- 合成50,000文字Character、text-only Responses streaming、exact `gpt-5-mini`、reasoning minimal。
- `store=False`、truncation disabled、SDK retry0、wire最大4096 output tokens、I/O timeout60秒、toolsなし。
- capacity revision `gpt-5-mini-text-responses-20261020-r1`、400,000 context、128,000 model最大output、
  product reservation32,768 / margin8,192、有効期限2026-11-19T00:00:00Zを維持する。
- 2026-10-24の[公式model情報](https://developers.openai.com/api/docs/models/gpt-5-mini)は
  input USD0.25 / output USD2.00（各1M tokens）。context全量400,000とoutput4096の保守的計画額USD0.108192。
  計画総額USD1以内。1枠、retry0、入力容量/出力上限、toolsなしで抑制し、実行直前に単価を再確認する。
  provider請求のhard cap保証ではなく、請求確定は別確認。hard capが必須なら停止する。
- [公式廃止予定](https://developers.openai.com/api/docs/deprecations)の終了予定2026-12-11/Deprecated表示を維持し、
  容量期限内でも実行直前に確認する。Project資格不明・提供停止・単価が計画外なら停止し、モデルを置換しない。

## 一括承認に含める文言

最終報告の完全commit SHA、上記trial/root/evidence/Authority追加先、既存HKCU User credential、exact modelを固定し、
指定した新規private作成・最小SID/ACL観測・正式lease・helper/T0/initialize/issue/GUI各最大1・送信枠1・API最大1・
操作別activation/reseal・必要な証拠保存を承認する。期限・費用・停止/保護条件も本書のままとする。
本人管理確認4項目とその確認日時、直前のGUI操作対応可否を添える。
実資格充填済み最終pinの適用前Astra/highレビューを必須とし、全条件が一致した場合だけ実行する。

今回の準備・計画レビューは実操作を承認しない。承認が未供給ならこのゲートで停止する。
承認前の限定検証は新候補/合成helper/固定Git環境/実observer wrapperの26 PASSと、
Evidence driverの本人記録欠落・false・別trial・正常preflight境界8 PASS。native guardは両runともvalid、
違反0、自然帰還。前Taskの118件や独立15件は今回の件数に重複加算しない。
UNKNOWN/不一致/TIMEOUT/保存失敗/cleanup未完/料金・容量不成立では後続停止、保全、既存責任を保持。
旧trial/認可/枠/証拠、外部Authority他trial、manifest/candidate/trusted metadata、DB4、旧GUI保全、
保留branch、upstreamを維持。merge/push/branch削除/force/reset/cleanなし。
旧実GUI原因UNKNOWN、過去FAIL/ERROR/TIMEOUT/Qt異常/GC、13 Git fixture ERROR、continuous full suite未確認、P3は残す。
