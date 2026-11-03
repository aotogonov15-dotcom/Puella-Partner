# S5 限定実API試験の承認前準備

2026-11-03。基準main: `09e48a4db7962a243983cbf351d7de1368ece0a5`。
[現行開発方針](development-policy-2026-11-02.md)、採用済み仕様補遺・S0と[S4準備](s4-api-trial-prep.md)を適用する。
この文書とコードは実行承認ではない。実POST・実キー取得/使用・S5 gate有効化は未実施。

## 準備した経路

`python -m app.s5 --preview` は固定本文・hash・概算・未承認条件を表示する。
`python -m app.s5 --offline [--gui] --sandbox <未作成の保存先>` は合成registryと合成network backendで、
S5の資格情報所有権→S3 HTTPX/httpcore/h11→ストリーミング→S1保存/停止/終了を一連に検証する。
`--live` は常に拒否する。CLI引数・環境変数・設定ファイル・旧grantで有効化しない。

S4 runnerへ追加したhookはclaim、credential、client/transport、controller、mode/providerの選択だけ。
S4の既定動作、予算予約、完成保存、停止順序、遅延結果排除、未保存判断・終了責任は同じ実装を再利用する。
S5のDB providerは `openai`、summary modeは `s5-offline` / `s5-live` と区別する。
通常Fake/S2/S3入口、旧source/issuer、実TTSには変更しない。

専用の `app.s5.gate.approved_run(record)` は**将来の本人承認後だけ**trusted operatorが入るcontextである。
準備中は実行せず、`_active=None` / `_spent=False` のまま。
これは暗号による本人認証や旧issuerの置換ではなく、同じローカル開発者/操作主体を信頼する限定作業境界である。
任意Pythonコードを実行できる相手から通信を隔離するsandboxとは主張しない。

contextは実行SHA、cleanな実コードworktree、固定計画hash、当日、本人の現況確認、絶対pathの新規保存先を照合する。
symlink/reparseを経由する保存先は拒否する。process内で一回のみ。開始枠は失敗でも返さない。
新保存先の排他的 `s5-trial-claim.json` は実行SHA・計画hash・mode・最大件数だけを記録し、
既存保存先の採用・上書き・再開はしない。別process/別sandboxへの再実行は新たな判断が必要である。

承認後のreview済み入口は `app.s5.operator.run_approved_trial(ApprovedRun(...))`。
context内でGUI・SleepFilter・固定入力のtrialを所有し、finished時の安全なsummaryだけを出す。
S5の権限を閉じてから終了通知する。追加承認前にこの入口を呼ばない。
S3の `live_http_client_factory` / S4 `prepare_live_trial` は引き続きCLOSEDである。

## S4計画参照とS5の資格情報方式

S4計画参照SHA256:
`6b05ed0cb9761268cfd6d8fbfffc19115f8d93391fd95fa29f5dd4e8eb8bcdef`。

これはS4 manifest全体のhashで、本文だけのhashではない。
その歴史的manifestはmasked入力方式とS3の基準SHAを含む。S5の実行SHAとは区別する。
S5はこの参照を改変せず、同じ本文/モデル/上限を利用し、
**資格情報方式だけを、本人が選んだ既存HKCUキーの遅延取得へ明示的に置き換える**。
previewは旧方式を `s4_reference_credential_method`、現在の方式を `credential_method` と表示し、
`plan_sha256_scope` でhashの適用範囲を示す。この方式差分も実行SHAとともに別途承認する。

| 項目 | 限定条件 |
| --- | --- |
| model / endpoint | `gpt-4.1-mini` / `POST https://api.openai.com/v1/responses` |
| 指示 | あなたは接続確認用の合成キャラクターです。日本語の一文で返答してください。 |
| 第1入力 | 接続確認です。確認しました、とだけ返答してください。 |
| 第2入力 | 停止確認用です。短い日本語の文章を返してください。 |
| 文脈 | 独立した2新規合成会話、履歴なし。実会話・実DB・音声等は送らない |
| 上限 | 最大2 POST、各64 output tokens、入力設定1KiB、read10秒/総期限30秒 |
| API flags | stream=true、store=false、background=false、truncation=disabled、tools=[]、tool_choice=none |
| 再送 | 自動retry、redirect、proxy、model fallback、model一覧/認証/token count等の追加APIなし |
| 第2停止 | 初deltaまたは生成開始2秒後。完成受理が先なら保存する |
| 予算目標 | 合計USD0.05。実課金hard capの保証ではない |

第1本文hash: `ae012b78fde37b138978b0fcc25fa3b4d80bf589bc13bc2314e961d4a01a4eac`。
第2本文hash: `f5ad59caa54ff87c7f167c533f1eacb8463253684ed79c8d7ee332472c61dc93`。
完成保存・worker/通信資源終了・active/pendingなしを確認してから第2へ進む。
予約は初回保存後/生成前、HTTP試行計数と本文照合はhandle直前。失敗/取消/UNKNOWNで枠を戻さない。
handle到達数はサーバー受信・課金確定の証拠ではない。

## 既存キーの安全な参照

旧実装 `app/smoke/windows_user_credential.py` と過去の通常GUI試験文書が指定した取得元は、
Windows User scopeの `HKCU\Environment\OPENAI_API_KEY` のREG_SZである。
今回、native `RegQueryValueExW(lpData=NULL)` の存在/型/サイズ照会と正常handle closeだけを行い、
スロットが存在することを確認した。値bufferは渡しておらず、実値を取得・表示・記録・使用していない。
保存値が以前と同一か、有効か、どのProjectか、現在のモデル権限があるかは確認していない。

S5の `WindowsUserSessionCredentials` は承認guard後、初回保存に成功した生成workerから初めて固定値を一回だけ読む。
Process/Machine環境・.env・Credential Manager・別キーへfallbackしない。
REG_EXPAND_SZや不正値は拒否する。handleが正常に閉じる前にcredentialを公開しない。
同じメモリsourceから最大2個のMemoryCredentialを発行し、HTTP側は各コピー/Authorizationを解放、
trialは終了時に所有bufferを消す。値をファイルへ転記せず、Git・通常ログへ出さない。
Python/Qt/Windows/HTTP/callerの全コピーの物理ゼロ化は保証しない。
取得失敗は再取得せず停止。handle close失敗は所有を保ち、本人操作のcleanupで同じhandleだけを再closeする。
旧source seal/Owner/pin/issuerを利用・変更しない。

## 公開情報と実行前の不足

2026-11-03の[公式modelページ](https://developers.openai.com/api/docs/models/gpt-4.1-mini)では、
Responses/streaming対応、標準入力USD0.40・出力USD1.60／100万tokens。
[公式廃止予定](https://developers.openai.com/api/docs/deprecations)は2027-01-14。
公開掲載は対象Projectの利用資格の証拠ではない。提供不可なら停止し、別modelへ代替しない。

S4の入力2048tokens/件という未検証の保守見積では、
`2 × (2048 × 0.40 + 64 × 1.60) / 1000000 = USD0.0018432`。
入力本文+指示は189/186 UTF-8 bytes。実token数・実課金は未測定で、追加token-count POSTはしない。
本人が固定入力に対するこの見積とUSD0.05目標を確認/受容し、現在単価とProject権限を確認する必要がある。
[spend limits](https://developers.openai.com/api/docs/guides/spend-limits)の即時反映・超過防止を独自に保証しない。
account/project設定は読み書きしていない。

## 停止とnative資源の既知制約

401/403/429/5xx、TLS/接続異常、形式不正・incomplete、保存失敗/UNKNOWN、期限超過、
終了未確認、予定外停止/Windows suspend-resumeで残りを止める。失敗後の再送・別sandbox自動再開はない。
未保存完成文のコピー/同じ保存の再試行/破棄、既知handleやstreamの明示cleanupは残す。LLM再試行とは区別する。

標準httpcoreのsocket/DNS・TLS構築は、資源を返す前に例外を起こす場合がある。
S5の `WitnessedNativeBackend` はその場合をstickyな `native_construction_unconfirmed` として保持する。
GC・時間経過・既知の旧streamを閉じたことを、返却されなかった全資源のclose証拠にしない。
残りのPOSTと正常終了判定を止め、このwitnessはcleanup再試行でも解除しない。
GUI/待機JSONに明示し、cleanupだけの無効な再試行を抑制する。保存判断は残す。
安全なclose対象を取得できないため、保存を決着した後に本人による強制終了（異常終了）が必要になり得る。
この保守的な扱いは、無害なDNS失敗でも正常終了を確定できなくする場合がある。

read10秒/総期限30秒/第2停止2秒は停止要求・結果受理の期限であり、物理終了のhard deadlineではない。
OS DNSや複数addressのTCP接続待ちは期限を超え得る。workerは非daemonのまま保持し、
未帰還中にnormal_exitやtrial_passedをtrueにしない。実回線での時間・TLS・停止は未検証。
新しいTLS/ソケット実装へ置き換えず、この不足を承認判断へ引き継ぐ。

## 次の明示承認に必要な項目

1. 最終実行commit SHA、上記S4参照hashとS5資格情報方式差分、当日の確認を指定する。
2. 同じWindows User/HKCUに保存済みの既存キーを一回だけ取得/使用することを承認する。
   本人が同じProject/キーの有効性、Responsesとexact model権限、現在単価を確認する。
   秘密値・キーdigest・Project IDをチャットへ貼る必要はない。新規発行/永続転記/設定変更はしない。
3. 最大2POST、上表本文/設定、USD0.05目標、2048token見積の未検証性、停止条件を承認する。
4. S5専用 `approved_run` の一回有効化とDNS/TCP/TLS/実API通信、
   新規合成保存先を具体的absolute pathで承認する。
   候補: `C:\Users\aotog\.codex\worktrees\puella-s5-api-trial\Puella-Partner\outputs\s5-live-20261103-once`。
5. native構築未確認やOS DNS待ちでは正常終了を保証できないことを確認する。
   試験中に未保存判断/中止/必要な異常終了へ本人が対応できる状態で実行する。
   不明/失敗時の別実行、追加POST、予算/model/保存先変更は再判断する。

Git統合は別承認。merge/push/branch/worktree削除はこのTaskで行わない。
旧CLOSED、RealTTS NO-GO、旧Native READY保留を維持する。

## 検証・レビュー

実registry/キー/socketを使わず、合成source/HTTP応答・native失敗のfakeで検証する。
承認不足/dirty/SHA/日付/保存先拒否、資格情報の一回取得/最大2コピー/close失敗所有、
固定HTTP本文・停止・保存・GUI/CLI・秘匿・CLOSED拒否とS1〜S4回帰を対象とする。
初回pytestはoutputs親directory不足によるsetup ERRORがあり、fixture API/合成HTTP形式の指定も修正した。
製品のassertionを緩めず、正しい既存契約へ合わせた。Astraが指摘した終了通知順序、
資格情報方式表示、native構築時の誤った終了確認を修正・回帰化した。
最終テスト件数・独立レビュー判定・commit SHAはTask報告に記録する。
