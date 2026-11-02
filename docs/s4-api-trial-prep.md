# S4 限定実API試験の準備

2026-11-03。基準mainは `2e92608b7c1d8b509e236fd8dd2dec58b111ef44`。
[現行開発方針](development-policy-2026-11-02.md)、2026-11-02製品仕様補遺、`PUELLA-S0-20261102`、[S1](s1-fake-text.md)・[S2](s2-llm-offline.md)・[S3](s3-http-offline.md)を適用する。

## 準備した機能と使い方

```powershell
$python = 'C:\onseiAi\Puella-Partner\.venv\Scripts\python.exe'
& $python -m app.s4 --preview
# 親が存在する未作成の合成保存先を指定する。再使用・resumeはしない。
$sandbox = Join-Path $env:TEMP 'PuellaPartner-S4-synthetic-trial'
& $python -m app.s4 --offline --gui --sandbox $sandbox
# --guiを省略したオフラインCLIも利用できる。
```

previewは送信する2件の完全JSON本文、本文hash、plan hash、モデル・出力・期限・価格の仮定と実試験の未承認条件を表示する。previewだけでは保存先作成・資格情報取得・HTTP構築をしない。計画と本文に秘密は含まない。

固定計画のSHA256: `6b05ed0cb9761268cfd6d8fbfffc19115f8d93391fd95fa29f5dd4e8eb8bcdef`。
これは送信計画の照合値であり、承認tokenや実通信許可ではない。実試験の承認には、最終実行commit SHA・このplan hash・具体的sandbox・下記条件を合わせて指定する必要がある。

オフライン試験はS1会話/保存ownerとS3 HTTPX→httpcore→h11を利用し、NetworkBackendだけをメモリ内合成実装にする。通常のFake/S2/S3入口、実通信factory、旧Owner、旧source sealは変更しない。`--live`と実資格情報dialog入口はS3の既存CLOSED gateが先に拒否する。環境変数・JSON・CLIによる有効化、旧trial認可の流用、実socket backendの生成はない。

試験画面は固定入力・会話・追加送信を変更できない。未保存完成文の表示/コピー、同じ保存操作の再試行、明示破棄、cleanup再試行、中止・終了はS1 GUIを再利用する。GUIのWindows suspend/resume通知は試験全体を中断し、旧結果を再開しない。実OS sleepは未実施。

## 固定した送信範囲と上限

| 項目 | 計画 |
| --- | --- |
| model | `gpt-4.1-mini`。無断で別modelへfallbackしない |
| endpoint | `POST https://api.openai.com/v1/responses`のみ |
| 指示 | あなたは接続確認用の合成キャラクターです。日本語の一文で返答してください。 |
| 第1入力 | 接続確認です。確認しました、とだけ返答してください。 |
| 第2入力 | 停止確認用です。短い日本語の文章を返してください。 |
| 文脈 | 各要求は別の新規合成会話。履歴なし。実会話・記憶・ファイル・画像・音声は送らない |
| 入力量 | 指示＋入力はそれぞれUTF-8 189/186 bytes。設定上限1KiB |
| 出力/期限 | 各64 output tokens、reasoning指定なし、read10秒・総期限30秒 |
| 通信回数 | 一つのtrial/sandboxで最大2 HTTP試行、並行なし。redirect/proxy/retry/fallbackなし。model一覧/資格情報確認等の追加APIなし |
| 第2停止 | 最初のdeltaまたは生成開始2秒後。同じownerの順序で裁定し、完成が先なら保存する |
| 費用候補上限 | 合計USD0.05。下記の概算・仮定・未検証事項を確認した後に別途承認 |

初回DB保存確定後、生成を始める前に枠を予約する。実HTTP handle前に同じ予約と本文hashを照合する。重複・3件目・設定/persona/未知履歴/本文変更を拒否し、失敗・停止・結果不明でも予約を返却しない。HTTP試行数はhandleへの到達数であり、サーバー受信や課金確定の証拠ではない。

第1要求のSUCCEEDED・完成保存・worker/通信資源の物理終了・active/pendingなしを確認した場合だけ第2要求へ進む。保存失敗・UNKNOWN・cleanup未確認・予定外中断では残りを止める。予定外取消を、後から2秒timerが来たことで予定停止へ読み替えない。第2がHTTP開始前に取消された場合も、2件の接続試験が成功したとは扱わない。

新sandbox内へplan hashだけのclaimを排他的に作成し、同じ初回target object・別instance・再起動でも再試行を拒否する。claimを自動削除・上書きしない。別sandboxでの別trialが承認されたことにはならず、将来の実試験では一回の承認と対象sandboxを束縛する必要がある。これは旧認可/issuerの実装や解放ではない。

## 公開情報・費用と有効期限

2026-11-03に[公式modelページ](https://developers.openai.com/api/docs/models/gpt-4.1-mini)を確認。標準text価格は入力USD0.40・出力USD1.60／100万tokens。cached入力の割引を前提にしない。候補はDeprecatedで、[公式廃止予定](https://developers.openai.com/api/docs/deprecations)では2027-01-14にAPI停止予定。利用projectでの提供・権限は確認していない。

入力2048 tokens/件という保守的な**未検証の見積**を使い、Decimalで `2 × (2048 × 0.40 + 64 × 1.60) / 1000000 = USD0.0018432` と算定する。予算枠の50%（USD0.025）以下を事前条件とし、2件分を事前見積し、実行時に要求ごとの枠を予約する。予約済みの枠は失敗/停止でも返却しない。実token数・実課金は測定していない。APIによるtoken count確認も追加POSTになるため、今回は行わない。

previewは常にlive_ready=falseとし、実通信未承認、資格情報取得未承認、project利用権限、入力token見積、廃止予定modelの確認をblockerとして示す。確認後7日を超えた価格/model情報は再確認事項、2027-01-14以後の当計画は拒否する。価格・payloadが変われば再計画・再承認が必要。

USD0.05はこの試験に提案する費用上限であり、本準備で実請求をhard capにできたという保証ではない。[公式spend limits](https://developers.openai.com/api/docs/guides/spend-limits)も、hard limitの反映が即時ではなく僅かな超過があり得るとしている。account/project設定は読み書きしていない。実行前に固定payloadのtoken見積と現在単価・利用projectを確認できなければ、実試験を開始しない。

## 資格情報取得の準備

今回使ったのは固定合成credentialだけで、実キー・環境変数・env file・Windows秘密保管を探索/使用していない。

将来は本人が既存キー再利用/新規作成を選び、承認後の専用ローカルPassword dialogへ明示入力して、このtrialだけのSessionCredentialsへ渡す方式を候補にする。masked部品は合成値で検証済みだが、現在のlive wrapperはdialog生成前にCLOSED拒否する。チャット・shell引数・通常ログへキーを貼らない。新規発行・保存が必要なら安全な発行方法/保存先も別途確認し、通常設定JSONや会話DBへ保存しない。

session sourceは最大2個のMemoryCredentialを発行し、HTTP clientは各コピーを終了時に解放、trialも正常な資源終了後にsourceを閉じる。dialogは受理/取消/不正入力後に入力欄とUndo履歴を消し、sourceは一回だけ移管する。Python/Qt/HTTP/OSやcaller側に残る全コピーのゼロ化は保証しない。

## 停止・結果・本人操作

401/403/429/5xx、redirect/TLS/接続エラー、想定外本文/要求、保存失敗・UNKNOWN、期限超過、終了未確認、予定外停止/復帰で以降を中止する。再送して成功を採用する処理はない。

summaryのtrial_passedとnormal_exitは別である。試験で失敗/未確認を一度観測したら、手動再保存・cleanupでnormal_exit=trueになってもtrial_passed=falseを保つ。生成帰還、DB閉鎖、全資源終了は別fieldで表示する。CLIは最終結果をstdout、構造化待機通知をstderrへ出し、失敗した試験はexit2とする。保存中を本人の未保存判断待ちと誤表示せず、UNKNOWN・DBclose待ちも表示する。

未保存返答や終了未確認ではfinishedを出して正常終了に偽装しない。画面のコピー/再保存/破棄/cleanup再試行で決着させる。CLI-onlyで保留した場合は同じownerの開発API（controller.retry等）を使うか、本人がプロセスを強制終了するなら異常終了として扱う。再起動で試験は再開せず、claimを残す。本人操作のcleanup retryはLLM再呼出しではなく、POST枠も戻さない。

## 検証とレビュー

既存Python/SDK/HTTPX/PySide6を使用し、依存定義/lockfile/導入は変更していない。実API・実socket/loopback・実キー・実GPU/TTS・実データは使っていない。初期8worktree、元repoの保護7件、047fの既存3件を維持する。

```powershell
New-Item -ItemType Directory -Path outputs -Force | Out-Null
& $python -m pytest tests/test_s4_plan.py tests/test_s4_runner.py tests/test_s4_entry.py tests/test_s4_window.py -q -p no:cacheprovider --basetemp outputs/s4-current
```

固定計画/本文hash、予約の重複/並行/非返却、初回保存前POST0、保存/UNKNOWN/cleanup前の第2禁止、停止/完成競合、history変更、同じ保存先再実行拒否、masked入力、秘密非露出、CLI/GUIと合成Windows通知を検証する。fresh processは固定合成環境でsocket/DNS・credential/proxy/SSL環境・credential file・旧Owner/SDK importを禁止し、参照/試行0を確認する。

内部/独立レビューで、正常保存中の未保存判断誤表示、DBclose待ちの表示欠落、未確認後の成功読み替え、通知とpoll間での保存失敗取りこぼし、予定外取消/遅延timer、GUI送信前中止、SleepFilter接続を修正・回帰化した。途中fixtureのgenerator扱い/fake-clock時点・stderr通知仕様との不整合も訂正した。最終件数・独立レビュー判定・commit SHAはTask完了報告に記録する。

## 実試験へ進むための具体的承認事項

1. 最終実行commit SHA・plan hash・新しい合成sandboxと、上表2POST/送信内容/設定/USD0.05/停止条件を明示する。
2. Deprecated候補を2027-01-14より前に使うこと、project利用権限、現在単価、固定入力のtoken見積を確認する。確認不能・model使用不可なら停止し、別modelへ無断変更しない。
3. 新しい限定試験入口だけのgate/実NetworkBackend/資格情報dialogの接続差分と外部DNS/TLS/API通信を別途承認し、その差分を検証・レビューする。現在のCLOSED gateはこのTaskでは変更していない。
4. 本人が既存キー再利用/新規発行を選び、安全な取得方法を承認する。永続保存・project設定変更は別承認がない限り行わない。
5. 失敗時は以降を止め、再実行を自動承認しない。追加API/再試行/別sandbox/予算変更には改めて判断が必要。

Git統合も別承認。旧source/issuer CLOSED、RealTTS NO-GO、旧Windows/Native READY保留を維持する。実TLS証明書検証、実回線の停止時間、実model/実課金、実credential取得/保管は未検証である。
