# Puella Partner

**キャラクターごとに会話を保存し、次に開いたときも同じ話の続きを楽しめる Windows アプリです。**

[**Windows x64 版をダウンロード**](https://github.com/aotogonov15-dotcom/PuellaPartner/releases/download/v0.1.0/PuellaPartner-v0.1.0-windows-x64.zip)　·　[使い方](https://github.com/aotogonov15-dotcom/PuellaPartner/blob/v0.1.0/docs/partner/README.txt)　·　[リリースとチェックサム](https://github.com/aotogonov15-dotcom/PuellaPartner/releases/tag/v0.1.0)　·　[開発の歩み](docs/journey.md)

2026年8月1日に [最初のコミット](https://github.com/aotogonov15-dotcom/Puella-Partner/commit/287b91710621fe633afe426cacdecf582a656ba0) を作り、12月18日に Windows 版 v0.1.0 を公開しました。このリポジトリには、初期の画面設計から会話の保存・再開に至る開発記録があります。[配布版のソース](https://github.com/aotogonov15-dotcom/PuellaPartner/tree/v0.1.0) は別のリポジトリにまとめています。

![Windows 版 v0.1.0 の初回画面。星を抱くうさぎと、あかりのメイン会話を左右に表示](docs/partner-v0.1.0.png)

## 会話の続きを試す

1. ZIP をすべて展開し、`PuellaPartner` フォルダーの `PuellaPartner.exe` を開きます。Python や API キーは不要です。
2. キャラクターを選び「メイン会話を作成」を押します。星の話を送ると、体験モードが通信せずに定型文で応じます。
3. 「会話の管理」から別の話題用にサブ会話を作り、メインに戻ってみてください。履歴はそれぞれに残ります。
4. アプリを終了し、もう一度開いて「会話を選ぶ」から再開します。

配布版は Windows 11 x64 を想定した署名なしの試用版です。履歴とバックアップは暗号化されません。「返答を読む」を押すと、PC にインストール済みの Windows 音声で保存済みの返答を読みます。マイク入力、録音素材、音声モデル、Live2D は含みません。

AI と会話する場合は、利用者が接続先を設定し、有効にします。入力、キャラクター設定、会話履歴、選んだ記憶が接続先に送られます。OpenAI API の利用には料金がかかる場合があります。再起動時は体験モードに戻ります。

## 開発の見どころ

| 課題 | 実装で工夫したこと | 当時の記録 |
| --- | --- | --- |
| 長い返答を待つ間に読み始めたい | 最初の文字を表示するまでの時間と、返答が完了するまでの時間を分けて測定 | [逐次表示の PR #12](https://github.com/aotogonov15-dotcom/Puella-Partner/pull/12) |
| 長文を読み上げると待ち時間が延びる | 文章の長さを変えて測り、文ごとの処理と中断を段階的に実装 | [計測結果 #19](https://github.com/aotogonov15-dotcom/Puella-Partner/issues/19#issuecomment-5599292025) · [設計 #20](https://github.com/aotogonov15-dotcom/Puella-Partner/issues/20) |
| 返答の途中で閉じても会話を失いたくない | 入力の受理と返答の保存を分け、再開時に確定した履歴を確認 | [保存の設計](docs/decisions/0003-persistence-orchestration.md) · [配布版の再開テスト](https://github.com/aotogonov15-dotcom/PuellaPartner/blob/v0.1.0/tests/test_partner_desktop.py#L97-L110) |

[開発の歩みと検証手順](docs/journey.md) には、当時の Issue・PR、10月以降の設計判断、配布版の実装とテストをまとめました。個人開発で、コード作成と検証には OpenAI Codex を利用しています。

## 開発版で会話を始める

以下はこのリポジトリの開発版向けです。配布版を試す場合は上の ZIP を使えます。

1. [セットアップ](#セットアップ)を済ませて、`PuellaPartner.cmd` をダブルクリックします。
2. 「新しく会話を始める」で保存先を決め、キャラクターを選びます。
3. 「メイン会話を作成」を押して、メッセージを送ります。最初は通信も課金もない模擬応答です。

有料接続と音声は起動時に無効です。接続の切り替え、参考料金、バックアップは[使い方ガイド](docs/text-first-guide.md)にまとめています。

<details>
<summary>開発版の実験記録と接続条件</summary>

## 実装と検証の記録

音声合成には、外部の upstream プロジェクトを基にした Irodori-TTS backend を使用します。

新しい通常テキスト会話GUIは `python -m app.normal` です。キャラクター設定・履歴を使うOpenAI接続と、Fake/HTTP模擬を選べます。起動時の有料接続は無効で、GUIの明示同意・有効化後にだけ送信します。
従来の `app.main` の立ち絵・音声経路も保持しています。旧source/issuerのCLOSED、RealTTS NO-GOは変更していません。

通常GUIの平文モードは返答全文を表示・保存し、閉じた本人発話を順に音声へ渡します。
HTTP接続のLLM設定で「構造化返答を使う」を有効にすると、検証済みの発話・描写・他者引用から全文を組み立て、返答全体の検証後に本人発話だけを音声へ渡します。構造化設定の既定値はOFFです。
[S31の処理と制約](docs/s31-dialogue-speech.md) · [限定実LLM受入と完了引継ぎ](docs/s31-completion-handoff.md)

キャラクターごとに参照音源を登録し、必要に応じてバックアップへ同梱できます。S49 r2の隔離試用では、実LLMへの自由入力3件と登録音源での本人発話の再生が正式PASSです。通常起動での実音声はCLOSEDです。 [参照音源の管理](docs/text-first-guide.md#キャラクターの参照音源を登録する) · [S49の完了記録](docs/s49-free-input-voice-pilot.md#r2実機の正式記録) · [S46の完了記録](docs/s46-llm-registered-voice.md#限定総合受入の完了)

## S18 起動先と会話への移動

ホーム・前回キャラクターのメイン・前回開いた会話・キャラクター選択を、アプリ全体の起動先として保存できます。通常GUIの上部からホームや既存会話へ移動でき、不在の会話は別会話へ自動置換しません。
[操作・失敗時の案内・起動設定の互換性](docs/s18-startup-navigation.md)を参照してください。

## S17 会話の整理

通常GUIの「会話を整理」から、会話名の変更とサブ／未分類会話の削除ができます。削除対象と未送信入力への影響を確認し、結果不明時は再実行せず照合します。
[操作・削除範囲・選択設定修復・DB互換性](docs/s17-conversation-management.md)を参照してください。メインの削除・交代は未対応です。

## S16 メイン／サブ会話

キャラクターを選び、初回のメイン会話を明示作成してからサブ会話を管理できます。会話ごとの履歴・入力を分け、キャラクター別の最後の会話を再開します。以前の会話は未分類として保持し、確認後にメインへ採用できます。
[操作・記憶参照の分離・DB互換性・制約](docs/s16-main-sub.md)を参照してください。

## S15 起動・会話再開

引数なしの `python -m app.normal` は、前回正常に開いた保存先を表示します。「前回の会話を再開」で選択中のキャラクター・保存済み履歴・設定へ戻れます。有料接続と音声は毎回無効です。起動履歴だけを消去でき、会話データは残ります。
[操作・保存場所・未対応仕様・検証と制約](docs/s15-daily-gui.md)を参照してください。

## S10 Irodori接続候補（実起動CLOSED）

新通常経路へ明示した起動・声設定とNative資源管理を接続し、模擬Nativeで検証しました。
標準の実launchとentryはCLOSEDです。GUIの有効化や構成だけでは実モデルを起動しません。
[接続・資源回収・検証・限定実TTS試験の条件](docs/s10-irodori-offline.md)を参照してください。

## S9 Worker接続のオフライン検証

通常GUIの音声を無効化し、終了確認後に「Irodori Worker模擬（実モデルなし）」を選ぶと、
固定Fake processのprotocol v4を使って準備・生成・停止・切替を確認できます。実TTS起動はCLOSEDです。
[操作・責任分離・再利用判断・限定実TTSへ残る条件](docs/s9-tts-offline.md)を参照してください。

## S8 Fake音声

通常GUIの「確認音を有効化」で、返答のセリフを抽出し、Fake音声の順次生成・再生・停止を試せます。
鳴るのは小さな確認音です。実Irodori-TTSやキャラクターの音声合成は実行しません。
音声は起動時に無効です。テキスト保存後の音声だけの停止にも対応します。
[操作・引継ぎ・取消・終了と実TTSへの条件](docs/s8-fake-audio.md)を参照してください。

## S7 通常GUIのOpenAIキャラクター会話

引数なしの `python -m app.normal` で保存先を新規作成／再度開けます。モデル設定を保存し、OpenAIを選択、同意して「この起動中だけ接続を有効化」後に送信します。設定・キャラ・履歴・stream・保存・停止・切替・終了・再起動を同じ新経路で扱います。有効化状態やキー値は保存しません。
[起動・操作・資格情報・使用量/参考料金・既知制約・次回実API承認](docs/s7-normal-gui.md)を参照してください。S7実装時の検証記録はオフラインまでです。後日の限定実API試験では通常GUIの会話・保存・途中表示・停止を確認しました。実証範囲と未検証事項は上記の利用ガイドと各Taskの完了記録を区別して参照してください。今後の実API試験には別承認が必要です。

## S6実装時の経路（履歴）

`python -m app.normal --data-dir <新規保存先> --create` で、GUIからキャラクターの作成・編集、選択、複数ターンの会話・保存・停止・再起動を利用できます。再起動時は `--create` を外します。
既定はFake、`--mode http-offline` は実HTTP処理の模擬応答です。S6実装時は実通信入口CLOSEDで、後日の同SHAによる限定4 POST試験は成功3・取消1、正常終了しました。現在の通常GUIでの有効化は上記S7を参照してください。
[起動手順・保存/費用の保証・検証・実API前の承認事項](docs/s6-normal-character-conversation.md)を参照してください。以下の旧 `app.main` の説明とは入口と保存先が異なります。

</details>

## セットアップ

Python 3.10以上とuvを用意して、依存関係を同期します。

```powershell
uv sync
```

<details>
<summary>従来の画面とキャラクター設定</summary>

## 従来入口 app.main のChat Providerと実LLM認可

`--chat-provider fake`で固定の合成応答を選択できます。タイトルに`Fake / Offline`を表示します。
保存・別PID再開には既存の明示`--persistent`を併用します。引数なしの保存は従来どおりOFFです。

```powershell
.\.venv\Scripts\python.exe -m app.main --persistent --chat-provider fake
```

既定の`openai`は`Real API Not Authorized`として送信前に拒否し、入力を保持します。
APIキー引数、`OPENAI_API_KEY`、CLI、候補ファイルだけで実通信を有効にはできません。
完了済みの限定trialは通算3枠を消費済みで、認可・予算・期限を流用しません。
実利用の残条件は[通常Chat統合](docs/normal-chat-llm-integration.md)を参照してください。
通常GUIで最大1回の実LLM実証を行うための準備・承認条件は
[初回実LLM会話](docs/normal-gui-first-real-llm.md)にまとめています。実通信は別途明示承認が必要です。
Responsesの既存exact `gpt-5-mini`／容量期限は[長文Prompt v2](docs/long-character-prompt-v2.md)を維持します。
APIキーや秘密情報をGitへコミットしないでください。

## キャラクター設定

従来の画面（`app.main`）では、[あかりのプロフィール](config/characters/akari.json) で表示名や話し方を設定します。サンプルはテキスト専用です。[画像と音声の扱い・表示テスト](docs/public-sample.md) も参照できます。

主な項目は以下です。

- `character_id`: キャラクターを識別するID
- `display_name`: 会話履歴に表示する名前
- `first_person`: AIが使う一人称
- `personality`: 性格の特徴
- `speaking_style`: 話し方の特徴
- `relationship`: ユーザーとの関係
- `response_rules`: 返答時に守るルール

JSONを編集すると、表示名、性格、話し方、返答ルールを変更できます。APIキーなどの機密情報はキャラクターJSONには書かず、`OPENAI_API_KEY`などの環境変数で管理してください。

Phase C以降の音声product設定は、キャラクター側の`voice_profile_id`から`config/voices/<voice_profile_id>.json`を参照します。VoiceProfileは正の整数`revision`とneutral voiceだけを持ち、参照音声などのpathは`assets/private/`基準で記述します。`character_lora`はCharacterProfile側に置き、asset pathと`backend` / `base_model_id`のcompatibility制約だけを保存します。runtime generation、character session ID、Prepared voice handleは設定や履歴へ保存しません。

既存のinline `voice`は移行期間中だけ互換入力として読み込み、runtime-onlyの一時VoiceProfileへ変換します。新規設定では`voice_profile_id`を使用してください。起動時のUIはキャラクター未選択です。メニューから選択するとCharacterSessionManagerが設定を解決し、activation orchestratorが選択を確定します。

起動だけではTTS preloadやworker起動は行いません。音声キャラクターを選んだ場合に限り、選択されたactivationのSession準備からTTS Runtimeを開始します。メニューの「テキストのみ」を選べば、静的設定に音声があってもSessionやRuntimeを作らずChatを利用できます。OpenAI Responses APIのstreaming deltaは暫定表示です。providerのcompleted・完成本文とexact requestの最終受理を確認した後、canonical final全文を一度だけSpeechへ渡します。通常・永続モードともfinal前には音声生成を開始しません。既定の12 / 60 / 100文字（最小 / soft上限 / hard上限）のchunk分割と最大2 chunk先までのTTS dispatchは、完成確認後の本文に適用します。deltaとfinalが異なる場合もfinalだけを発声対象にします。

新しいユーザー入力は前のinteractionの生成待ち・再生待ち・再生中audioを対象指定で中断し、新しいinteractionへ切り替えます。アプリ終了時はchat、TTS、再生の新規受付を閉じ、各ownerが保有する処理と音声sourceの解放を待って安全に終了します。音声Session準備に失敗した場合はREADYへ進まず、メニューから再選択できます。参照音声はproject root基準の相対pathで指定し、private assetは`assets/private/`へ配置してください。

現在、通常製品の実TTS workerは[起動前admission](docs/product-tts-admission.md)で拒否されます。
音声キャラクターの準備は失敗として表示され、「テキストのみ」を選ぶと会話できます。
隣接する`../Irodori-TTS`、`IRODORI_TTS_ROOT`／`IRODORI_TTS_PYTHON`、任意のworker引数だけで
この拒否を解除することはできません。既存の明示Fake検証経路は維持します。

`scripts.manual_tts_smoke` は利用許諾のある参照音声の明示指定（`--reference`）が必要です。同じTtsServiceの拒否を受けます。実modelでの手動確認と実worker有効化には、
未解決の許諾・安全条件の解決、独立レビュー、別のユーザー承認が必要です。

TTS有効時は、`[ChatTiming]`ログの`user_submit`、`assistant_reply_complete`、`speech_chunk_request`、`speech_chunk_ready`、`speech_playback_start`で処理を相関できます。`user_submit_to_first_playback` / `user_submit_to_first_playback_ms`はユーザー送信から最初の実playback startedまでをinteractionごとに一度だけ記録します。`final_playback_complete` / `final_playback_completed_at`は、正常完了した最後のchunkのlogical EndOfMedia時刻であり、TTS生成完了やqueue投入時刻でも、物理source解放時刻でもありません。`app_tts_elapsed`はPartnerがTTS requestを受け付けてから成功responseを確定するまでのwall time、`worker_generation_seconds`はIrodori-TTS workerが報告する生成処理時間です。

音声interactionのterminal outcomeは`completed`（実再生の正常完了）、`text_only`（assistant textは正常完了したが再生開始なし）、`cancelled`（ユーザー操作・切替・安全停止）、`failed`（TTSまたは再生失敗）を区別します。`text_only`、`cancelled`、`failed`には正常完了の`final_playback_completed_at`を設定しません。

現在、生成したWAVはその場の再生と安全なsource解放のためだけに扱い、会話履歴からの音声再生、音声履歴、WAV retentionは提供していません。実機でのOpenAI/Irodori-TTSを通したlatency・音切れ評価は環境依存のため、fakeによるcontract testとは別に確認が必要です。

## 従来入口 app.main の起動

以下は旧経路の説明です。テキスト先行版は `app.normal` と上記の利用ガイドを使ってください。

```powershell
uv run python -m app.main
```

実credentialなしで起動できます。既定Providerの送信は未認可として拒否し、明示Fakeでオフライン会話を利用できます。

初期設定ではタイトル画面を表示します。クリック・タップ・Enter・Spaceでホームへ進みます。
ホームの「アプリ設定」からタイトル表示と4種類の起動先を保存でき、次回起動から反映します。
通常起動は会話の保存・復元がOFFです。前回チャットへの起動設定は説明付きホームへ進みます。
「キャラクター」メニューから「あかり — テキストのみ」を選びます。音声を設定したキャラクターには音声の選択肢も表示されます。
入力は必要な準備が完了してから利用できます。詳細は[起動先設定とタイトル画面](docs/startup-destination-title.md)を参照してください。

## 構成

デスクトップUIは`app/main_window.py`が全体の左右レイアウトとWidget間の連携を担当します。

再利用しやすい画面部品は`app/widgets/`に分けています。`CharacterPanel`は立ち絵表示、`ChatPanel`は会話履歴・入力欄・送信操作を担当します。

OpenAIとの通信は`app/services/openai_chat_service.py`、バックグラウンド実行は`app/workers/chat_worker.py`が担当します。

</details>

## テスト

```powershell
uv run pytest
```

<details>
<summary>保存・接続を段階的に検証した記録</summary>

## S1 Fakeテキスト会話

新しい通常経路の最初の縦切り実装は `python -m app.s1` です。[S1の起動・操作・保存契約・A1〜A10検証](docs/s1-fake-text.md)を参照してください。合成データ専用の明示した試験保存先で動き、旧起動入口と実API/TTSは使用しません。

## S2 LLM接続基盤（Offline）

`python -m app.s2 --provider openai-offline` で、同じ会話・保存経路へOpenAI Responses形式の模擬streamを接続できます。実通信入口はCLOSEDで、キーを読みません。[S2の起動・保証・検証・実API前の条件](docs/s2-llm-offline.md)を参照してください。既存のS1 Fake入口は維持します。

## S3 HTTP接続処理（Offline）

`python -m app.s3 --provider http-offline` で、実HTTP/h11処理をメモリ内NetworkBackendで検証できます。モデル・上限・期限の非秘密設定GUIを備え、実通信gateと資格情報取得はCLOSEDのままです。[S3の起動・保証・検証・限定実API試験案](docs/s3-http-offline.md)を参照してください。

## S4 限定実API試験の準備

`python -m app.s4 --preview` で固定2件の送信内容・hash・費用仮定・未承認条件を確認できます。`--offline --gui --sandbox <新規の合成保存先>` は同じHTTP経路を合成backendでリハーサルし、保存/終了判断の画面を表示します。実通信・実キー取得はCLOSEDのままです。[S4の起動・上限・承認事項](docs/s4-api-trial-prep.md)を参照してください。

</details>

## 開発

[アーキテクチャ](docs/architecture.md)　·　[設計判断](docs/decisions/)　·　[開発版の使い方と保存先](docs/text-first-guide.md)

開発作業は [AGENTS.md](AGENTS.md) と [2026-11-02 開発運用方針](docs/development-policy-2026-11-02.md) を参照してください。
S1で使う仕様補遺・S0の所在と優先関係も同方針に記載しています。以下は現行経路の操作・実装状況であり、新経路の実装完了や実API/TTSの実行許可を意味しません。

<details>
<summary>GUI・音声・バックアップの実装メモ</summary>

チャットの[停止UI](docs/chat-stop-ui.md)はlegacyと明示persistentの両経路で利用できます。
現在の応答・音声へ停止を要求し、その後の送信は既存admissionと保存・終了barrierに従います。

[Stage C隔離worker基盤](docs/stage-c-worker.md)は明示Python/entrypoint/rootを使う
Fake専用のJSONL・process帰還診断です。実worker・モデル・GPU・外部APIは有効化しません。
通常起動/default persistenceは変更しません。

実API/TTSを使わずに専用rootで保存・再起動・音声・通算3送信制限を確認する
[隔離Smoke Launcher](docs/isolated-smoke.md)を追加した。`--fake`、`--root`、
`--model`、`--max-output-tokens`を明示する。実Smokeは独立レビューと別承認まで無効。

[Current v2の限定LLM試験準備](docs/bounded-real-llm-trial-preparation.md)は、明示root/試験IDと
永続3送信予算を検証するoffline専用Launcher。50,000文字・履歴継続・Fake Speechを確認でき、
実API通信を有効にするflagはありません。
F1/F2修正では固定root外のoffline認可台帳と初期Store登録を必須にし、root巻戻しと
予算0件での未登録Store混入を拒否します。既存台帳の再初期化・自動修復は行いません。

[Bounded Responses Transport準備](docs/bounded-real-llm-transport-preparation.md)では
送信設定・出力上限を不変planへ固定し、実SDKをHTTP Mockだけで検証します。
実client境界は認可未実装として常に拒否し、実APIを有効化する設定や認可発行機能はありません。

[Live Admission準備](docs/bounded-real-llm-live-admission-preparation.md)では、承認候補条件と
offline疑似認可を分離し、耐久Fake消費後のdummy資格情報受渡しを検証します。
実認可の発行・実キー取得・実clientの有効化には、後続実装・独立レビュー・別承認が必要です。

[Live Execution Enablement準備](docs/bounded-real-llm-live-execution-preparation.md)では、
一度限りの認可発行処理、exact台帳結合、正規owner観測、短期leaseとSDK構築の接続を
オフライン実装しています。実発行と実entryのsource sealは常に拒否し、Fakeとは別型・別domainです。
実キー取得元・実試験条件・有効化・通信には、後続の明示承認と独立レビューが必要です。

[Stage B モデルロード接続](docs/stage-b-model-load.md)はSilentCipher checkpointを除外した
公開cacheと独立load-only診断です。既定はFake。実backendの接続/計測はFake検証済みとし、
実モデル/GPUロードは独立レビューとユーザーの別承認後だけに実行します。

永続起動・メインチャット作成/再開・4種類の起動先設定は[永続起動製品経路](docs/persistent-startup.md)で利用できます。
明示永続経路の「画面 → 保存済みConversation一覧…」から、選択中Characterの保存済み会話を
[一覧で選択・再開](docs/conversation-list-selection.md)できます。未保存内容・処理中の保存責任がある切替は既存の保護UIで拒否します。
メインチャットを開いた後は「画面 → 新しいサブConversationを作成」または一覧の同名ボタンで、
選択中Characterの[独立したサブConversation](docs/new-sub-conversation.md)を明示作成できます。
空の会話も作成時に保存され、一覧から再開できます。Characterの通常選択は引き続きmainを開きます。
一覧の「タイトルを変更…」からmain/subの[会話タイトルを手動変更](docs/conversation-rename.md)できます。
日本語に対応し、保存確認後に一覧と現在会話へ反映します。同名はIDで区別します。
通常起動・明示永続起動の両方で、ホームまたはキャラクター選択画面から[Characterの作成・編集](docs/character-creation-editing.md)ができます。
名前だけでも作成でき、4段階の確認後に明示保存します。長文の詳細プロンプトは原文を保持し、編集は同じCharacter IDで保存します。
ユーザーJSONは同梱設定に優先し、会話DBの既定OFFは維持します。保存容量8 MiBと新規会話のinstructions投入上限262,144 UTF-8 bytesは別です。
製品の接続状況、Runtime安定性の検証、通常起動の永続化へ進む残条件は[製品準備状況](docs/product-readiness.md)を参照してください。

```powershell
.\.venv\Scripts\python.exe -m app.main --persistent
```

WindowsユーザーのLocal data領域を既存Storage契約で検証し、ホームまたは設定した起動先を開きます。
初回メインチャットは明示作成が必要です。ホームの「アプリ設定」からタイトル表示と起動先を保存します。
従来の「画面→起動先」も利用できます。
通常の引数なし起動は従来のlegacy送信で、default保存付き送信はdisabledのままです。

明示永続経路では[未保存本文の保護と安全な終了UX](docs/unsaved-data-protection.md)を利用できます。
未保存内容があるclose・画面切替では警告し、本文を確認・コピー・別ファイルへ書き出せます。終了開始前は
「このまま会話を続ける」で入力を保ちます。保存retryは既存の安全条件内だけで行い、UNKNOWNを
無条件に再送しません。[自動退避と再起動後の復旧確認](docs/emergency-recovery.md)では、
privateな独立fileへの退避、元DBとの非変更照合、退避原文の確認・copy・書出しを提供します。
未復旧データがある間は保存付き送信を閉じます。[Recovery Completion](docs/recovery-completion.md)は、
承認済みADR-0007に従い元Conversationへの限定復旧、永続disposition、明示断念、再確認と30日整理を提供します。
終了開始後の再開・不可逆discard・強制終了は提供しません。保存責任が解消しない場合は本文を保持して終了を待ちます。

実MainWindow/ChatPanelの保存対応は[明示opt-in composition](docs/product-composition.md)で利用できます。
`app.main.compose_application(app, profile, persistence_store=store)` に専用storeとそのclose責任を渡し、
CharacterとLIVE Conversationを明示選択して送信します。factoryはstore start/create/open/resumeを行いません。
canonical receipt/revisionでeditorをclearし、既存BridgeとAppCloseに接続します。未保存editor/draft/heldは
保持したままBLOCKEDになるため、default起動のlegacy送信・default persistence disabledは維持します。
検証は `tests/test_product_composition.py` を使います。以下の独立sliceの記述はdefaultへの自動統合を意味しません。

環境の準備には `uv sync` を使用します。Windows では repository 内の Python を直接指定して起動できます。

```powershell
.\.venv\Scripts\python.exe -m app.main
```

テストは変更範囲に応じて実行します。

```powershell
# 対象ファイルの例
.\.venv\Scripts\python.exe -m pytest tests\test_character_activation_orchestrator.py
# 関連する複数パスを指定する例（変更範囲に応じて選ぶ）
.\.venv\Scripts\python.exe -m pytest tests\test_character_activation_orchestrator.py tests\test_character_session.py
# 全件
.\.venv\Scripts\python.exe -m pytest
```

`uv` が使える環境では `uv run pytest` も便宜的に利用できます。

永続化opt-in GUIの[未送信draftの明示処理](docs/normal-gui-draft-settlement.md)は、未保存確認画面から
新規UTF-8ファイルへの正式保存または対象を照合した取下げを選べます。通常DB保存とは区別し、
保存結果が不明な場合や受理済み責任・cleanupが残る場合は終了を待ちます。

Turn persistence の volatile owner core は `app/services/turn_persistence.py` にあります。C1C の storage primitive の上で initial から terminal、retry、非変更照合、history/snapshot handoff と物理 retirement を追跡します。独立した保存対応 Chat execution adapter は `app/services/persistence_chat_execution.py` にあります。optional な [persistence shutdown participant](docs/persistence-shutdown.md) を `AppCloseCoordinator` に注入すると、保存責任と非同期 storage close を終了 barrier に含めます。default application の通常送信は legacy path のままで、owner/adapter/participant は自動生成しません。実製品UIへの接続は明示opt-in compositionで実装済みです。API と境界は [architecture の owner core 節](docs/architecture.md#owner-core-の実装-api)、adapter の呼出し契約は [execution adapter](docs/persistence-chat-execution.md) を参照してください。fake と一時 SQLite store による検証に実 OpenAI API、GPU、TTS は不要です。

[ADR-0006](docs/decisions/0006-executor-owned-physical-return.md) の executor-owned exact post-return receipt と single-delivery 専有 Qt backend、上限、runner/adapter/AppClose 接続を実装しました。F1/F2/F3 の修正と fault-injection 検証は [実装契約](docs/executor-post-return.md) を参照してください。feature branch は独立審査待ちで、default persistence sending は disabled のままです。

[製品 Conversation binding](docs/conversation-binding.md) は optional store の明示 open と、検証済み保存先を accepted exact request に固定する API です。通常送信への保存、自動 create/open、held/draft、final 本文 handoff は有効化しません。検証は `tests/test_conversation_binding.py` を使います。

[Input admission / held-draft](docs/input-admission.md) は独立した入力ownerとeditor bufferです。正式受理receiptとrevisionによるclear、initial/terminal保存待ち、最大一件のheldと最新draft、停止済み未保存本文handoffを提供します。optionalな [AppClose登録](docs/persistence-shutdown.md) の `admission / bridge` へexact ownerを渡すと、Input/Binding/Bridgeの責任とgenerationを既存storage/runtimeの最終barrierへ合成します。draft/未保存本文/ackが残れば保持したままBLOCKEDになり、未承認の破棄・追加保存・自動送信は行いません。検証は `tests/test_input_admission.py` と `tests/test_input_app_close.py` を使います。Windowsで既存pytest cacheのACLに制約がある場合は `-p no:cacheprovider` と、その実行専用の新規 `--basetemp` を指定し、既存cacheのACLを変更しません。

[UI / Speech bridge](docs/ui-speech-bridge.md) は明示composition用の独立実装です。正式受理されたfinal本文の保持/ack、exact selection/requestの暫定stream表示、final-only Product Speech、停止・再入・通知/return lossの回収を提供します。default保存付き通常送信はdisabled、通常送信はlegacy pathを維持します。Input admissionの最終AppClose barrierはoptional登録に対応し、実editorのopt-in wiringは実装済みで、default有効化と未承認のdiscard/recovery policyは対象外です。検証は `tests/test_persistence_chat_bridge.py` と `tests/test_persistence_chat_bridge_review.py` を使います。Qtのowner-thread cleanup責任と元native abortの検証限界はbridge文書を参照してください。

```powershell
.\.venv\Scripts\python.exe -m pytest tests\test_turn_persistence.py
.\.venv\Scripts\python.exe -m pytest tests\test_persistence_chat_execution.py
.\.venv\Scripts\python.exe -m pytest tests\test_persistence_shutdown.py
```

作業前後の状態確認は [AGENTS.md](AGENTS.md) と [repository-state helper](scripts/verify_repo_state.ps1) を参照してください。承認済み設計は [architecture.md](docs/architecture.md)、判断理由は [ADRs](docs/decisions/) にあります。実 OpenAI API と実 Irodori/GPU smoke は、それぞれのタスクで明示的な許可を得てから実行します。

S5の限定実API試験の承認前準備は [S5記録](docs/s5-api-trial.md) を参照。

通常GUIの[バックアップ・復元とDB互換性](docs/s14-data-protection.md)は、保存済みデータを検証して保管し、未作成の別保存先へ一式復元します。キャラクターに登録した参照WAVは任意で同梱できます。APIキーや外部モデル・外部参照音声は別管理です。

</details>
