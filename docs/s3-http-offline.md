# S3 実LLM HTTP接続処理 — オフライン実装

2026-11-03。基準main: `1f37aff6953c4b4cfa3182ac758fd0c68069218d`。
[開発運用方針](development-policy-2026-11-02.md)、2026-11-02製品仕様補遺、`PUELLA-S0-20261102`、[S1](s1-fake-text.md)・[S2](s2-llm-offline.md)を適用する。

## 利用範囲と起動

```powershell
$python = 'C:\onseiAi\Puella-Partner\.venv\Scripts\python.exe'
$sandbox = Join-Path $env:TEMP 'PuellaPartner-S3-synthetic-demo'
# 初回は、既存の親配下にある未作成の保存先を指定
& $python -m app.s3 --sandbox $sandbox --create --provider http-offline
# 再起動（--createなし）
& $python -m app.s3 --sandbox $sandbox --provider http-offline
# 既存の模擬経路も同じ入口から利用可能
& $python -m app.s3 --sandbox $sandbox --provider fake
& $python -m app.s3 --sandbox $sandbox --provider openai-offline
```

`http-offline`はHTTPX→httpcore→h11→メモリ内NetworkBackend→HTTP/1.1 chunked SSE→完成判定→SQLiteまでの経路を使う。実socket、DNS、loopback、OpenAI APIは使わない。GUIにOfflineを表示し、合成キャラクター・合成入力・試験保存先だけを扱う。通常AppDataや実DBへの切替・実データ移行を行わない。S1/S2入口も維持する。

`--provider openai`はimport・sandbox作成・資格情報取得・HTTP client生成より先に拒否する。`live_http_client_factory`も常にCLOSEDを返し、資格情報sourceを評価しない。環境変数、JSON、CLI、旧trial認可による解放手段はない。実NetworkBackendの生成・接続は未実行で、実利用の有効化には別承認が必要。

GUIのモデル名、出力tokens、read timeout、総期限、reasoning effortはアプリ全体の非秘密設定である。confirmed idle時だけ適用し、送信時にS2の不変Requestへ固定する。進行中・未保存完成文・cleanup未確認・終了中は変更を適用しない。現段階では起動中だけ保持し、再起動時はCLI/defaultから構成する。モデル一覧取得、提供可否・料金の自動確認、実設定の取込みは行わない。

## HTTP・資格情報・保存の境界

- endpointは `POST https://api.openai.com/v1/responses` のみ。任意host/port/path/query、userinfo、fragment、redirect、proxy、自動retry、複数要求を拒否する。HTTP/1.1・接続一件・keepaliveなし。
- TLS contextを明示構築し、certifi CA、hostname確認、CERT_REQUIRED、TLS1.2以上を指定する。proxy、SSL_CERT_FILE、SSLKEYLOGFILE等の環境設定を取り込まない。合成backendはTLS呼出しと設定受渡しだけを検証し、実暗号通信・証明書chain検証を代替しない。
- S2の要求builderを共有し、`stream=True`、`store=False`、`background=False`、toolsなし、truncation disabledを維持する。timeoutはHTTP extensionsへ渡しJSON本文から除く。JSON要求本文の追加上限は8MiB。
- `MemoryCredential`は本人が明示的に渡すmemory-only sourceの境界であり、環境・ファイル・Windows秘密保管を探索しない。現在の構成は固定の合成credentialだけを使う。repr/strはredacted、認証失敗は固定分類にする。秘密はRequest/settings/context hash/DB/設定JSONへ渡さず、URL・CLI引数・ログにも載せない。
- 資格情報sourceの評価・HTTP処理は、初回DB保存確認後に生成担当threadで行う。client closeのfinallyで所有参照を解放しAuthorization headerを除去する。Python・HTTPライブラリ・OSの全bufferのゼロ化は保証しない。Windows秘密保管での永続再利用やキー作成UIは未実装で、実資格情報は取得していない。
- HTTP errorはstatusだけで分類し本文を読み出さない。HTTPX/coreのDEBUG診断は当該worker threadだけ抑制し、通常のアプリ診断や別threadのloggingは変えず、資源終了確認後にfilterを外す。例外・GUIにはraw応答本文や生の下位例外を出さない。

## SSE・停止・物理終了

S2のraw byte guardを`bounded_stream.py`へ無変更で抽出し共有する。raw総4MiB・frame256KiB、semantic event65536件、完成本文32KiBの上限を維持する。S3 SSE parserは分割UTF-8、BOM、LF/CR/CRLF、複数data行、コメントを扱い、重複JSONキー・非finite値・event/type不一致を拒否する。id/retryによる再接続はしない。終端未完成や[DONE]だけでは成功にせず、S2 ResponseDecoderが検証したcanonical completed本文だけを保存する。

connect/TLS/write/readの前後に取消・総期限を確認し、各I/O timeoutを設定値と残期限の小さい方へ制限する。下位呼出しやDNS自身が戻らない間の即時取消・厳密な最大終了時刻は保証しない。GUIは停止未確認を表示し、旧worker・資源が帰還するまで次送信・切替完了・正常終了を待つ。

HTTPcoreはpool/connection/streamの状態を下位closeの正常returnより前に更新するため、NetworkStreamごとの独立witnessをTLS前後とも保持する。通常closeは既失敗資源を自動再試行せず、本人のretryで未確認資源だけを直接閉じる。返却済みstreamが下位retryを所有し、client側で同じ資源を二重retryしない。create/HTTP errorでstream未返却ならclientが終了責任を持つ。

入れ子generatorをGC任せにせず、HTTPcore streamを先に明示closeしてからiteratorを閉じる。close失敗は捕捉して未確認を保持し、unraisable callbackへ漏らさない。完成受理後にcleanupが失敗しても完成保存責任は消さず、停止が先なら遅延結果を採用しない。保存担当・DB排他・UNKNOWN照合はS1のまま。

## 検証・レビュー記録

既存環境: Python3.10.20、HTTPX0.28.1、httpcore1.0.9、h11 0.16.0、certifi2026.7.22、OpenAI SDK2.52.0、PySide6 6.11.1、pytest9.1.1。依存定義・lockfile・インストールは変更していない。S3はSDK constructorの環境由来custom headersを避けるため、明示HTTPを使う。仕様調査は既存S2資料とローカルSDK/HTTP実装を用い、外部通信禁止により最新公式サイトの再照合・実remote問合せはしていない。

```powershell
New-Item -ItemType Directory -Path outputs -Force | Out-Null
# basetempは実行ごとの新規名を使う
& $python -m pytest tests/test_s3_client.py tests/test_s3_http.py tests/test_s3_gui.py tests/test_s3_entry.py tests/test_s2_responses.py tests/test_s2_gui.py tests/test_s2_entry.py tests/test_s1_gui.py tests/test_s1_storage.py tests/test_s1_entry.py tests/test_store_exclusive.py -q -p no:cacheprovider --basetemp outputs/s3-final
```

HTTP probeは合成環境のfresh subprocessで、socket/DNS、OPENAI_*、proxy、SSL環境の参照を禁止する。実HTTP/h11、TLS設定受渡し、HTTP error本文未読、UTF-8/HTTP chunk分割、heartbeat、停止/期限、下位close失敗、同じowner thread、unraisable0を検証する。Qt/SQLiteの往復・設定固定・保存失敗・停止競合・切替・復帰・終了・再起動と、S1/S2全回帰を含める。GUIの設定欄とOffline表示も撮影・目視確認した。

内部調査・別コンテキストAstra/xhighの独立probeで、close失敗時のgenerator finalizationからの例外漏れを再現した。inner stream→iteratorの明示close順へ修正した。また、一度のretry操作でstream/clientが同じ下位transportを二重retryする反例を修正し、未確認保持と一操作一回の下位retryを検証した。

途中の失敗は最終成功へ読み替えない。合成NetworkStreamの型契約不一致、試験側の保存後snapshot先読みと初回target再使用を訂正した。上記unraisableと二重retryは製品側の実不具合として修正・回帰化した。最終件数・commit SHA・独立レビュー判定はTask完了報告に記録する。

## 次回の限定実API試験案 — まだ未承認

| 項目 | 承認候補 |
| --- | --- |
| 対象 | S3最終SHAを指定し、専用の合成sandbox。旧source/issuerはCLOSEDのまま、新HTTPの限定試験入口だけを対象とする |
| モデル | `gpt-4.1-mini`を接続smoke候補とする。現在の提供・権限・Responses互換・料金は未確認。実施前に公式情報と利用projectで確認し、使えなければ代替を無断選択せず停止する |
| endpoint | 固定の `https://api.openai.com/v1/responses`。redirect/proxy/fallback/retryなし |
| 送信内容 | 指示「あなたは接続確認用の合成キャラクターです。日本語の一文で返答してください。」、一件目「接続確認です。確認しました、とだけ返答してください。」、二件目「停止確認用です。短い日本語の文章を返してください。」。各要求は新しい合成会話とし履歴なし。指示＋入力を各1KiB以内へ固定。実会話・ファイル・記憶・画像・音声は送らない |
| 回数 | Responses POST最大2回。一件目が完成保存と資源終了まで成功した場合だけ二件目へ進む。資格情報確認のための別APIやmodel一覧取得はこの2回に含めず禁止 |
| 上限 | 各max_output_tokens=64、reasoning指定なし、read timeout=10秒・総期限=30秒、同時要求1。二件目は最初のdeltaまたは2秒後に停止。完成が先に受理済みならS0契約どおり完成を保存する |
| 費用 | 合計USD0.05を承認候補上限とする。実施前に現在の入力/出力単価と固定payloadのtoken見積を確認し、入力予算2048tokens/件・出力64tokens/件の2回分がUSD0.025以下であることを条件とする。計算不能・予算超過なら実施しない。これはAPI請求の実測やprovider側のhard spending capを保証するものではない |
| 即時中止 | 401/403/429/5xx、redirect/TLS/接続エラー、予定外要求、初回の保存失敗、期限超過、終了未確認、結果不明、料金/送信範囲を確認できない場合。自動再送せず、残りの試験も止める |

追加で必要な承認は、(1)対象SHAと新HTTP限定有効化の具体差分・再確認、(2)上表のmodel/内容/回数/費用/停止条件と外部DNS/TLS/API通信、(3)本人が選ぶ既存キー再利用または新規作成と安全な取得方法、(4)合成sandboxの作成・保存である。キーをチャット、shell引数、通常ログへ貼らない。永続保存が必要ならWindows秘密保管等の保存先も別途確認する。Git統合はさらに別承認とする。

## 未検証・維持する境界

実API成功、実TLS handshake/証明書拒否、DNS・proxy環境・回線障害時の実停止時間、モデル提供/品質/容量/課金、実credential保存・再利用、実データ移行は未検証。新通信gateと旧source/issuer CLOSED、RealTTS NO-GO、旧Windows/Native READY保留を維持する。実TTS/GPU/LoRA、環境更新、旧経路削除、通常入口一本化は行わない。
