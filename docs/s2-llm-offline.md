# S2 実LLM接続基盤 — Offline実装

2026-11-03。基準mainは `b35a9b3f007221cc3fba651d2678e1220f5deffe`。
[現行開発方針](development-policy-2026-11-02.md)、2026-11-02製品仕様補遺、`PUELLA-S0-20261102`と[S1](s1-fake-text.md)を適用する。S2は実APIを呼ばず、合成データで接続処理を検証する段階である。

## 起動・利用範囲

S2 worktreeで既存Python環境を使う。依存定義・lockfile・SDKは変更していない。

```powershell
$python = 'C:\onseiAi\Puella-Partner\.venv\Scripts\python.exe'
$sandbox = Join-Path $env:TEMP 'PuellaPartner-S2-synthetic-demo'
# 初回は未作成のディレクトリを指定。親は存在すること。
& $python -m app.s2 --sandbox $sandbox --create --provider openai-offline --model offline-test-model
# 再起動
& $python -m app.s2 --sandbox $sandbox --provider openai-offline --model offline-test-model
# 同じ会話担当で従来のFakeを使用する場合
& $python -m app.s2 --sandbox $sandbox --provider fake
```

`openai-offline` はOpenAI形式のイベントをメモリ内で生成する模擬接続で、モデル名も試験用文字列である。GUIにOfflineと表示する。このTaskで入力するのは合成テキストだけとする。

`python -m app.s1` のFake入口は維持している。`app.s2` は同じ会話・保存・GUI担当へproviderとCharacterProfileの接続を注入し、別の会話状態機械を作らない。S1/S2の識別済み試験保存先を開けるが、同時所有は共通DB排他で拒否する。通常AppDataや実DBは選択しない。

`--provider openai` はCLOSEDとして、保存先の作成・キー読取り・client生成より先に拒否する。`live_client_factory`も常に未承認エラーを返す。環境変数・JSON・CLIによる有効化、旧試験認可の流用はない。

## 要求の固定と文脈

`LLMSettings`は不変で、要求ごとにmodel・出力tokens上限・read timeout・総期限・入力byte予算・任意reasoning effortを固定する。具体的な実モデルの推奨・利用可能性は本Taskで決定しない。

CharacterProfileの純粋な `build_instructions()` を再利用し、送信時点の表示名・指示全文を文字列として固定する。音声・LoRA・private assetを解決しない。S2のGUIは合成profile2件で構成する。profileの作成・編集GUIや実設定の取込みを完成したとは扱わない。

文脈は保存済みの直近8成功往復だけをuser/assistant順に並べ、現在入力を最後に置く。既定の入力予算を超える場合は、古い成功往復から取り除く。現在入力・キャラクター指示は切り詰めず、単独で上限を超えればDB受付前に拒否する。採用履歴・設定を固定し、その内容をinitial保存のcontext hashへ含める。設定・profileの後続編集は進行中の要求を変えない。

S2の初期上限:

- 現在入力と保存する完成本文はそれぞれUTF-8で32KiB、指示全文は256KiB、入力文脈の既定予算は1MiB。
- 出力tokensは既定4096（設定可能範囲1～32768）。byte上限とは別である。
- read timeoutは既定30秒、総期限は120秒。いずれも最大600秒。設定・保有量の上限は実モデルのtoken容量や請求上限の保証ではない。
- delta queueは32件、semantic eventは65536件まで。SDKのraw SSEは総4MiB、frameは256KiBまで。

Fakeはモデル容量情報・確認期限・APIキーから独立したままである。

## Responses処理・取消・資源終了

純粋な要求builderは `instructions`、明示的な履歴／入力、`stream=True`、`store=False`、`background=False`、`truncation=disabled`、toolsなしを構築する。任意endpoint・自動fallback・自動再送・server側conversation／previous_response_idは使わない。

`ResponseDecoder`はresponse ID、単調なsequence、output item/content indexの対応を確認する。deltaは暫定表示だけで、`response.completed`のstatus/error/incompleteを検証したcanonical output全文だけを完成文として渡す。refusal、incomplete、failed、終了イベント欠落、別response、形式・UTF-8・byte上限違反は成功保存しない。HTTPの認証／権限、rate limit、timeout、connection、server errorは本文なしの分類へ変換し、raw例外・応答本文・秘密をGUIやログへ出さない。

`ResponsesGeneration`の単一Pythonスレッドがclient・create・stream読取・stream close・client closeを所有する。停止・切替・復帰はEventで取消を要求し、GUIはblocking closeをしない。GUIが先に受理した完成文の保存責任は、後の停止や通信cleanup失敗で消さない。取消が先なら遅延finalを採用しない。次送信・切替完了・正常終了は、生成スレッド帰還と資源終了の両方を待つ。

SDK 2.52.0を検証する `SdkOfflineClient` はHTTPX MockTransportだけを受ける。raw byteをSDK decoderへ渡す前に取消・総期限・保持量を確認するため、heartbeatや未終端dataだけのstreamも制限する。`Accept-Encoding: identity`を固定し、非identity圧縮を拒否する。buffered Mock応答も未消費のguarded Responseへ正規化し、監視を迂回させない。

HTTPXは下位closeが例外を出す前にpublicなclosed flagを更新することがある。そのflagやpublic closeの再呼出しを終了証拠にしない。下位stream/transportのclose正常returnを別witnessで保持する。失敗した資源だけを、同じ担当スレッド上の明示した `retry_close` 境界で再試行する。その境界がない資源は未確認のまま保持し、正常終了にしない。

下位read自体が戻らない間の即時取消・強制終了時間は保証しない。有限のread timeoutとraw観測で停止へ進み、未帰還・close失敗はGUIへ未確認状態として表示する。終了未確認での本人の強制終了は、S1同様に異常終了として扱う。

## 既存部品の再利用判断

旧 `OpenAIChatService`／`PreparedResponsesTransport` 全体は再利用しない。固定CAPACITY・期限・旧登録／認可／予算・Owner群へ依存し、基底Serviceのclose例外処理も新しい物理終了確認に適さないためである。

再利用したのは、CharacterProfileの指示構築、S1会話／保存／GUI／共通排他。旧接続からは成功往復のmessage順、completedだけの保存、retry0、storeFalse、truncation disabled、trust_envFalse／redirect禁止の契約を選別した。旧Owner・source seal・緊急退避・Recovery・TTS・保護物は変更しない。

## 検証とレビュー

```powershell
# outputsの親を先に作成し、実行ごとに専用の新規basetemp名を選ぶ。
New-Item -ItemType Directory -Path outputs -Force | Out-Null
& $python -m pytest tests/test_s2_responses.py tests/test_s2_gui.py tests/test_s2_entry.py tests/test_s1_gui.py tests/test_s1_storage.py tests/test_s1_entry.py tests/test_store_exclusive.py -q -p no:cacheprovider --basetemp outputs/s2-final
```

実Qtイベントループ・SQLite／生成スレッドで要求固定、保存確認前の生成なし、成功履歴、streaming、canonical final、失敗時の部分本文非保存、停止／完成競合、切替・復帰、保存失敗後のコピー／再保存／破棄、cleanup待機・再試行・正常終了・再起動を確認する。実入口の別processではSDK／旧経路importとcredential環境読取りを禁止する。

`tests/s2_sdk_probe.py` は固定の合成環境で、実SDK2.52.0＋MockTransportのserialize→分割SSE→typed event→decoder／workerを検証する。実key・SDK用credential環境の読取り・socket／DNSは拒否する。HTTP error、retry0、raw制御、下位close失敗を合成注入する。これは実API成功や実回線の停止性能の証明ではない。

内部調査でS1の1poll256件上限の後ろにあるfinalを、worker帰還だけで未結果FAILEDにし得る問題を確認し、queue受理完了も判定へ加えて600 delta＋finalの回帰を追加した。

Astra/xhighの別コンテキスト独立probeで、SDK closeの先行closed flagによる偽終了（P1）、SDK内heartbeatの停止／総期限迂回（P1）を確認して修正した。追加の圧縮byte上限迂回・buffered応答の監視迂回にも対応し、content_partの対応検査も追加した。完成保存と物理cleanupを分けるS1保証は維持している。

途中結果は最終成功へ読み替えない。初回S1回帰27件は試験先の親outputs未作成でsetup ERRORとなり、親作成後に27 PASS。SDK回帰の117 PASS／3 FAILは、Response正規化後も旧MockResponseを観測していた試験側の対象不一致で、実SDKが保持するResponseと下位close witnessの双方へ照合先を訂正した。最終件数とcommit SHA・レビュー判定はTask完了報告を参照する。

## 実API試験へ進む条件と未検証事項

実API試験とGit統合には別の明示承認が必要。本Taskは実LLMの成功、実モデルの品質・料金・token容量、実ネットワークの取消／timeout／cleanup、実環境の資格情報保管、実データ移行を検証していない。

実APIを試す前に、対象commit・model／endpoint・送信内容・回数／上限・停止条件を確定し、現在のモデル提供／利用権限／容量／費用を確認する。新経路の明示有効化と送信範囲の説明、本人が選んだ資格情報の安全な取得、実HTTP transportの取消・close保証を満たすclient factoryの接続・レビューが必要である。旧trialの認可・枠・sourceを転用したり、環境変数だけで有効化したりしない。キーの選択・取得・新規発行はこのOffline Taskでは行っていない。

旧Windows／NativeのREADY保留、RealTTS NO-GO、本番issuer等と既存LLM source sealのCLOSEDは維持する。TTS／GPU／LoRA、環境更新、通常入口の一本化はS2の完了条件に含めない。

仕様参照：OpenAI公式の[streaming guide](https://developers.openai.com/api/docs/guides/streaming-responses)と[Responses streaming events](https://developers.openai.com/api/reference/resources/responses/streaming-events)。
