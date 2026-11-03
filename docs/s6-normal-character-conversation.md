# S6 通常のキャラクター会話

> 以下はS6実装時（限定実API試験前）の契約記録。後日の同SHAで限定4 POST試験は成功3・取消1、正常終了した。現在の通常GUIでのsession有効化は [S7](s7-normal-gui.md) を参照する。既存Runtimeの標準CLOSEDは維持している。

2026-11-03。基準main: `9c770536fd3f2a54bd590e345a04de330334ee4e`。
製品仕様補遺（2026-11-02）、PUELLA-S0-20261102、[現行開発方針](development-policy-2026-11-02.md)に沿う新経路。
S6実装完了時点では実API試験は未実施。標準の実通信入口は **CLOSED** のまま。

## 起動と操作

既存のPython環境で実行する。新規作成には、親directoryが存在する未作成の子pathを明示する。

```powershell
# 初回。ここでは合成会話だけを扱う保存先を例示する
.\.venv\Scripts\python.exe -m app.normal --data-dir C:\PuellaScratch\normal-synthetic --create
# 終了後の再起動。--createを外す
.\.venv\Scripts\python.exe -m app.normal --data-dir C:\PuellaScratch\normal-synthetic
# 同じ保存経路と実HTTP処理を使う、外部通信なしの模擬応答
.\.venv\Scripts\python.exe -m app.normal --data-dir C:\PuellaScratch\normal-synthetic --mode http-offline
```

GUIからキャラクター選択、新規作成・編集、送信、停止、切替、終了、再起動を行える。
FakeとHTTP模擬は固定2要求の試験ではなく、任意のテキストを繰り返し送信できる。
HTTP模擬のusageは合成値として明示し、実providerの利用量とは合算しない。
モデル・期限・上限は全キャラクター共通の設定パネルで変更する。
処理中の設定変更は閉じ、次の要求へ不変の設定snapshotを渡す。

`--mode openai` は現buildでは保存先作成・資格情報取得より前に終了する。
GUIでOpenAIを選び「有料送信」を確認しても、CLOSEDを解除できず、拒否理由を表示する。
送信内容はキャラクター指示、現在の入力、同じ会話の成功履歴であることを画面に示す。

## 保存と責任境界

入口は `app.normal`。旧 `app.main`、Owner群、issuer、trialの認可発行を構築しない。
S1のConversationController、StorageWorker、Storeとschema 2、同一DBの共通書込み排他を再利用する。
新しい会話の保存責任者や、別の履歴DBを並立させない。

保存先には専用marker `normal-chat.json`、`conversations/conversations.sqlite3`、
`characters/<id>.json`、非秘密の `settings.json`、本文を含まない `usage/<generation>.json` を置く。
AppDataの自動選択、旧DB/S1試験保存先の採用、実ユーザーデータの移行は実装しない。
再起動にはmarkerとDBの両方が必要。既存pathを `--create` で置き換えない。

入力の初期保存を確認してから生成を開始する。完成本文だけをassistant成功履歴に保存し、
部分deltaは表示専用とする。停止・切替・sleep/resume・終了はS1の保存と物理帰還の順序に従う。
遅延結果を次の会話へ混ぜず、保存結果不明時は書込みをfenceして確認する。
完成返答の保存失敗時は本文を保持し、コピー・保存再試行・明示破棄で決着できる。
API要求の自動再送・fallbackはしない。

キャラクターは独立したCharacterProfileとして保存し、要求ごとにinstructionsを構築する。
同会話の直近成功履歴を最大8往復、入力byte上限内で古いものから除いて送る。
失敗・停止・未保存finalを履歴として送らない。音声、LoRA、検索memoryは対象外。
新規IDは独立した通常用IDを使い、編集では変更しないfieldや追加JSON fieldを保持する。
同じIDの破損・衝突はそのキャラクターだけを無効化し、同梱設定へ黙ってfallbackしない。
自動会話タイトルのみ制御文字を除き80文字以内に整形し、元の表示名・設定は保持する。
NUL等の不正な送信本文・指示は初期保存前に拒否する。

## HTTP・資格情報と実通信の境界

S2の要求/Responses streamingとS3のHTTPX/httpcoreを再利用する。
endpointは `https://api.openai.com/v1/responses`。通常GUI、環境変数、設定JSONだけで実通信を開かない。
`app.normal.runtime.require_live_approval` の標準guardは必ず拒否する。
別途承認された実行のcompositionがreview済みguardを供給できる接続点を用意したが、
S6ではそのguardも実backendも有効化していない。

将来の承認済み実行では、その外側の実行条件と、GUIの起動中だけの有料送信確認を両方要求する。
毎turnの再承認、永続の単回issuer、S5の固定2枠を通常会話へ持ち込まない。
provider変更や設定保存時には有料送信確認を解除する。

資格情報の下位部品だけはS5のWindowsUserSessionCredentialsを再利用する。
承認後の各要求でのみ `HKCU\\Environment\\OPENAI_API_KEY` を取得する構成で、
環境変数・ファイル・CLI引数からのfallbackはない。
S6では実キーの取得・使用・出力を一度も行っていない。
キーは設定・会話・usage・ログへ保存せず、clientとsourceの終了責任をまとめて扱う。
資格情報handleや通信のclose失敗は保持して報告し、純粋な終了再試行だけを許す。
新たなPOSTやキーの再取得をcleanupの代わりにはしない。
S3/S5のgate、旧source・本番issuerのCLOSEDは変更しない。

read/総期限と停止要求をHTTP処理へ渡すが、同期DNSやnative stream構築前の処理が
指定時刻までに物理帰還する保証はない。構築前例外では下位資源の終了を証明できず、
UNKNOWNを保持する。UIは正常終了を偽らず、通常のcleanup再試行も提供しない。
この場合は手動の異常終了が必要になり得る。OSレベルのnative期限・実機終了は未実証。
PythonのGCや例外が返っただけでは物理終了の証明にしない。

## モデル・利用上限・費用

既定モデルはS5で限定試験した `gpt-4.1-mini` を維持する。
2026-11-03確認の標準text単価は100万tokensあたり入力USD0.40、出力USD1.60、
cached input USD0.10。[公式モデル情報](https://developers.openai.com/api/docs/models/gpt-4.1-mini)
[公式廃止予定](https://developers.openai.com/api/docs/deprecations)では2027-01-14に停止予定であり、
GUIに注意を表示する。モデルの自動置換はしない。
Project個別の利用権限やその時点の提供状況をこの情報だけで確認済みとはしない。

モデル名、出力tokens、入力bytes、read/総期限、対応モデルのreasoning設定、起動中の要求数上限を持つ。
既定値は出力1024 tokens、入力262144 bytes、read 10秒、総期限60秒、起動中20要求。
要求数は初期保存後のLLM生成開始時に消費し、失敗・停止でも返却せず、mode切替でも戻さない。
FakeはこのLLM上限を消費しない。再起動では数が戻る。実POST回数や永続予算とは別の上限である。

入力bytesをtoken数と仮定した事前参考額は保守的な目安であり、測定値・請求額・強制課金上限ではない。
価格情報は確認日を示し、7日を超えれば注意を表示する。
価格不明モデルも利用量は記録できるが、料金は不明と表示する。
古い価格・廃止予定は警告とし、Fake送信を妨げる期限認可には使わない。
S6は実費上限を保証する仕組みではない。provider側の課金管理の効力も別途確認する必要があり、S6では設定変更を行わない。

## usageの記録と表示

[公式streaming形式](https://developers.openai.com/api/reference/resources/responses/streaming-events)の
terminal responseからinput/output/total/cached/reasoning tokensを取得する。
response ID・sequence・型・整合性を検査し、本文をusage台帳へ保存しない。
Turnの終端結果（成功時は完成本文）の保存とworkerの物理帰還が確認された後に、結果と参考単価を別receiptへ記録する。
usage台帳の保存失敗は警告してメモリ内に保持し、正しく保存された会話を失敗扱いにしない。

provider実測とHTTP模擬を分け、既知分の参考料金小計、未取得・不正receiptの件数、
永続化警告を表示する。receipt directory自体が読めない場合は件数も不明とする。
停止・失敗・切断でusageが来ない場合はUNKNOWNであり、0 tokens/USD0ではない。
再起動時の未決着receiptもUNKNOWNとして扱い、生成は再送しない。
この金額は請求書の確定額ではない。S5が保存しなかったusageを遡及復元したとは扱わず、
S5の実行成果物も変更していない。

## オフライン検証とレビュー

最終コードで新規138件PASS（23.48秒）、既存S1〜S5回帰505件PASS（109.94秒）、計643件を確認した。
新規と既存回帰は別のPythonプロセスで実行した。
新規検証にはキャラクター破損・競合、設定の保持、ストリーミング・usage整合性、
初期/完成保存の不明、停止競合、遅延結果、切替、終了、native構築失敗を含む。
fresh CLI processのQt操作から複数送信・履歴・作成編集・再起動を確認し、
実Registry/advapi32、socket/DNS、実資格情報の探索、旧Owner/TTSのimportは監視して0件を確認する。

別コンテキストAstra / Very Highが実コードと独立probeで確認する。
レビュー指摘の長い名前によるDB起動障害、読めないusageの誤ったゼロ表示、
CLOSED拒否理由の非表示を修正した。
作業中のQtテストでaccess violationが1回発生したため、単なる再実行で処理せず調査した。
独立probeで、親のないQObjectとself-bound callbackの循環参照がworker側GCで破棄される
危険条件を確認した。normal controllerの親をQCoreApplicationへ固定し、
GUI threadでのみ破棄される回帰検証を追加した。
元のaccess violationの発生命令まで再現・特定したという意味ではない。

最終の実施結果、Git SHA、Astra判定はS6完了報告と組み合わせて扱う。
実API、実キー、実GPU/TTS、実データ、依存追加・更新は本Taskの検証に含めない。
旧Native READY保留、RealTTS NO-GO、その他のCLOSEDも維持する。

## 次回の限定実API検証に必要な承認

S6 local commitと一致する実行コードについて、別途、次を確定して承認を受ける必要がある。

- 実行SHA、専用の合成保存先、実行時だけのguardと終了後CLOSED確認方法。
- 提供中モデル・単価・Project/Organization/課金先の継続性と、既存HKCUキーの参照許可。
  追加の確認APIを送るなら、その種類と回数も別途明示する。
- 合成CharacterProfile、入力、同会話の成功履歴を次の要求へ送る範囲。
  実会話・実ユーザー情報を送らない。
- 最大POST数、出力tokens、入力bytes、期限、費用上限/目標、停止タイミング。
  例として同キャラクター2回・別キャラクター1回・停止1回の最大4 POST、各64出力tokens、
  入力8192 bytes、read 10秒/総30秒、総予算目標USD0.05を候補とする。
  bytesからの事前参考額は実課金保証ではなく、実行前に計画を再計算する。
- 各要求は保存・usage記録・物理終了を確認してから次へ進む。
  認証・権限・予算・保存・終了の失敗/不明や想定外の課金先があれば残りを中止する。
  再送、fallback、モデル変更、予定外要求は認めない。
- 正常終了後のキー/source/client終了確認、gate CLOSED、実usageと不明分の区別を記録する。

上記は次回計画の候補であり、現Taskの実通信承認やS5の承認の流用ではない。
