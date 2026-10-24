# 実TTS統合のオフライン準備

2026-10-24 JST。開始HEAD `4d17cdac1b343c853a3c8f2c35528fc58e557f87`。
本書は実行承認でも実workerの有効化設計でもない。**実TTS/GPU/API/credentialアクセスは0**。
既存のFake-only admission、source seal、保存・所有権・終了契約を維持する。

Response06は実LLMのCompleted・GUI表示・SUCCEEDED保存、final-only Speech feed1、Fake生成1・
Fake Media再生1、正常AppClose、quit/physical各16項目を実証した。
その成果はSpeech以降のFake接続の証拠であり、実Runtime・実音響deviceの証明ではない。
Response05の未配送原因UNKNOWNは保持する。

## 現在の接続状況

| 項目 | 実装済み | 未接続・未実装 | 実環境の確認範囲 |
|---|---|---|---|
| Final Speech | canonical完成本文だけを一度配送し、既存pipelineでchunk化 | 実backendへの許可 | Response06はFake配送・生成・再生まで確認 |
| Worker admission | `TtsService._worker_launch_admitted`が固定recipeと実QProcess構成を再検査 | real recipeは存在しない。default/未知/環境指定は起動前拒否 | Fake/拒否のみ。real許可の追加には別の契約判断が必要 |
| Bootstrap/環境 | `worker_launch`、stdlib bootstrap、固定cache/temp、明示interpreter/source | real側は`--real-disabled`で停止。実起動・DLL scope・依存pin接続はない | Stage Bの隔離bindingと製品LocalWorkerを同一視しない |
| Runtime/Protocol | upstream LocalWorker v4、preload/claim/prepare/generate/shutdownとruntime generation | 製品から実Runtimeへ到達する承認経路 | source上のv4/capability形状のみ一致。実Runtime互換性はUNKNOWN |
| Session READY | exact preload→base claim→neutral prepare→binding/current voice authorityの順序。load-only READYとは別 | real環境でのREADY実証 | Fakeで検証。claim/prepare省略、no_refによるSession条件の迂回はしない |
| GPU/モデル | Stage Bのcomponent loader、pin/notice、dtype helper、診断owner | そのloaderは製品Runtimeではなく、Sessionへ自動接続しない | 過去の実load attemptはcomponent開始前の依存失敗。全モデルload/VRAM適合は未証明 |
| Media | `AudioPlayer`の実QMediaPlayer/QAudioOutput backend、queue、source解放、watchdog | 実deviceでの受理・音響・解放確認 | 今回はFake Mediaだけ。実deviceを列挙・起動しない |
| Stop | exact request/Speech取消、遅い生成結果のWAV回収、対象別playback取消 | 実CUDA処理中の取消・停止遅延の測定 | Fake faultで既存ownerを検証。GPU処理の強制preemptionは保証しない |
| 切替 | 旧activation fence、immutable Session/Runtime、古いcallback隔離、退役責任 | 実モデル切替時の物理回収・VRAM推移 | 同一Characterの切替もexact identityで区別。LoRAは初回候補外 |
| AppClose | admission閉鎖→Chat/Speech/queue/player/TTS/Store/Settings等のbarrier、WAV/source/Qt解放 | 実backendでの同じ終了条件の成立 | QProcess帰還は全descendantのexact帰還証拠ではない |

主な根拠は `app/services/tts_service.py`、`character_session_manager.py`、
`character_activation_coordinator.py`、`assistant_speech_pipeline.py`、`audio_player.py`、
`app_close_coordinator.py`、[ADR-0001](decisions/0001-activation-authority.md)、
[ADR-0002](decisions/0002-physical-ownership.md)。保存IDや成功通知から実行権限を生成しない。

## 利用許諾・固定資産

| 対象候補 | 保存済み固定revision / 条件 | 残件 |
|---|---|---|
| Aratako/Irodori-TTS code | `aba0a1d28077c199ac3ab1c8af2c4592f1d0f5de` / MIT | local追跡差分なし、source参照だけ。upstreamへ編集しない |
| Irodori-TTS-500M-v3 Base | `236c1e56591279fc24e3c1bf6609fc06e48dde28` / 保存cardはMITと利用上の制限を記載 | 宣言の範囲・noticeを保持。今回のHF固定card取得はtool errorで、新しい確認成功としない |
| Semantic-DACVAE-Japanese-32dim | `47376ee24834d7a05a48ebabfe3cde29b3c5e214` / 保存cardはMIT | 派生元の保存card本文とmetadataの相違を消さない |
| llm-jp-3-150m Tokenizer | `b112feef602fff752e4dac4c30af6a2c2fa41c7a` / Apache-2.0 | Tokenizerの4 fileだけ。LM重みは不要 |
| Meta DACVAE派生元 | 保存cardのSAM表記とApache metadataが併存 | 公式maintainerの重みもApacheとの回答を補足証拠として保持。包括的な利用権保証にはしない |
| Sony SilentCipher checkpoint | 以前の候補 `a1c4d021905e0dc5b24be5f68db5fc4dba410ee1` | **重みの許諾UNKNOWN、実利用不可。** codeのMITから拡張しない |
| 参照音声 / LoRA | 今回はprivate音声を読まず、資産変更なし | neutral referenceの対象file・話者権限・利用範囲が未指定。初回はLoRAなしを候補とする |

2026-10-24の一次資料再確認では、[Irodori code LICENSE](https://github.com/Aratako/Irodori-TTS/blob/main/LICENSE)はMIT、
[Sony checkpoint許諾Issue #9](https://github.com/sony/silentcipher/issues/9)はopenで回答を確認できなかった。
[Meta公式discussion](https://huggingface.co/facebook/dacvae-watermarked/discussions/1)ではmaintainerが重みのApache-2.0を明示している。
固定card/noticeの根拠と原矛盾は[Stage B](stage-b-model-load.md)と既存notice bundleを再利用し、書き換えない。
公開cardの取得失敗を許諾PASSへ変換しない。

upstream `InferenceRuntime.__init__` は `SilentCipherWatermarker` を生成し、`silentcipher.get_model`を呼ぶ。
installed distribution metadataは1.0.5、同packageの`__version__` literalは1.0.4であり、両者を区別する。
現在のsourceはCWD相対`../Models/...`を調べ、欠落時にHF snapshot downloadを試みる。
上流が例外を捕捉してwatermarkなしで続行できても、**依存欠落・ネット拒否・checkpoint不在を使った許諾迂回はしない**。
透かし無効化・別Runtimeへの置換・upstream patchは本Taskで実装しない。

## GPU・依存環境

実import・GPU照会をせず、既存venvのMETADATAとsourceだけを読んだ。
候補は `C:\onseiAi\Irodori-TTS-cuda-demo`、Python宣言3.10.20、torch/torchaudio 2.10.0+cu128、
torchcodec 0.10.0、transformers 4.57.6、safetensors 0.7.0、dacvae 1.0.0、
huggingface-hub 0.36.2、librosa 0.11.0、numpy 2.2.6、accelerate 1.13.0。
metadataの存在はimport/ABI成功を証明しない。

過去の `C:\onseiAi\Puella-Smoke\preflight\sb1-resume-01a144b7\completion.json` は、
RTX 3060 Laptop GPU、6 GiB、CUDA ordinal0 / NVML index0の物理対応、compute capability8.6とBF16対応を記録している。
同じ記録の実load attempt1回は **FAILED_DEPENDENCY_BEFORE_COMPONENT_STAGES** で、
Base/Tokenizer/Codec/dummyはNOT_STARTED、Stage B READY未到達、full-model peak VRAMはUNKNOWN。
診断は全process帰還を報告するが、この歴史的結果を今回の実機状態として採用しない。
旧失敗の具体的依存箇所は記録上UNKNOWNで、後のTokenizer修正との同一性もPARTIALである。

Stage Bのregistry-free `LocalFastTokenizer`は診断用component binderの変更であり、
upstream VoiceEngine/InferenceRuntimeを自動的に修正していない。
製品実経路のoptional dependency/Registry副作用と実ABIは引き続き確認が必要。
FFmpeg候補は既存Stage Aの固定8.1 LGPL shared bundleと7 DLLを再利用する。
global PATH/Driver/FFmpeg/venv/assetの変更・downloadは行わない。

## 今回実装する最小変更

`TtsService._drain_stderr`はworker stderrを全文INFOログへ転記していた。
Fake fixtureだけでもrequest本文と参照pathが含まれることを確認できるため、
通常ログを固定文言と受信byte件数へ変更する。読み取り、既存bounded tail、`stderr_received`、
同期callback、failure cohort、dispatch/cleanup/所有権は変更しない。
`stderr_tail`とsignalはprivateな診断surfaceで、通常log/UI/証拠reportへ生転記しない。
worker structured errorのmessage/stage/reasonも無害化済みとは主張しない。将来の実試験observerは本文なし固定事実だけを出す必要がある。

新回帰は実Windows Qt + stdlib Fakeで、本文/JSON-escaped参照pathが通常ログへ出ないこと、
実stderrのpositive control、262,144 bytes（256 KiB）burstのdrain、16,384文字のtail上限、旧worker callback、正常quiescenceを確認する。
既存Session READY・Stop/切替・Media source解放・AppClose回帰と、Fake-only拒否回帰を再利用する。
本変更はreal admissionや権限を追加しない。

## 実TTSまでの最小差分と承認境界

1. checkpointと参照音声の許諾・利用範囲・固定対象を確定する。SonyがUNKNOWNなら停止を維持する。
2. **real recipe/entryを許す契約追加は別途設計承認が必要**。現行Fake-only契約を変更せず実装することはできない。
   env flagや任意引数で解除しない。既存TtsService/Session/OwnedWavRegistry/AppCloseを再利用する。
3. 既存real-disabled bootstrapへ、固定interpreter/site-packages/FFmpeg/source/assets/完全offline cacheの接続を設計する。
   原型VoiceEngineのunversioned HF要求、SilentCipher fallback、optional import/Registry経路を未監査のまま許可しない。
4. 製品QProcessの帰還契約を満たす実行形を確定する。venv redirectorのkillをGPU子の帰還証明にしない。
   `-I -S -B`の明示base interpreterへ必要siteだけを追加しdescendantを作らない候補を先に検討する。
   Job/tree ownerの製品導入が必要ならarchitecture変更として別承認し、Stage C診断ownerをそのまま注入しない。
5. 実Mediaのdevice・volume・正常EndOfMediaとsource/native解放、実CUDA中のStop/退役/終了を実機で確認する。
   timeout/kill要求/worker finished signalを物理帰還とせず、UNKNOWNなら既存ownerを保持する。

以上は実行を妨げる具体的残件である。**オフライン準備の完了と、実TTS実行READYを区別する。**
今回の許可範囲で実workerを有効化することはできず、全経路実TTS READY/VERIFIEDとは判定しない。

## 次回実TTS初回試験への一括承認案（未充填・実行不可）

| 項目 | 固定候補・上限 |
|---|---|
| 対象commit | 本Taskの最終local commitを使用。real接続を追加する場合はそのreview済み最終SHAへ改めて固定 |
| 識別 | `real-tts-first-01`（LLM Trial Authorityとは別の試験識別。旧trial/root/grant/T0は使わない） |
| Fresh root | `C:\onseiAi\PuellaPartner-RealTTS-First-01`。本Taskでは作成しない |
| Evidence | `C:\onseiAi\Puella-Partner\outputs\real-tts-first-run-01`。本Taskでは作成しない |
| Model | 上記Base/Codec/Tokenizer固定revision、base character、LoRAなし。Sonyは許諾と完全pin確定が先 |
| 参照音声 | 使用権確認済みsourceの正確なpath/hash/範囲が未指定。dest候補は新rootの`assets/reference.wav`。無音Fakeで代用しない |
| GPU | 歴史的RTX3060 Laptop 6GiB / cuda:0 / BF16を候補。現在のdevice対応・余裕・依存一致を承認後1回照合し、不一致なら停止 |
| Runtime | 上記CUDA venvの依存をreadonly使用、固定FFmpeg8.1。base interpreterの正確なpath/bytesとsource/依存pinは実行契約決定後に充填 |
| 実操作 | private directory/SID/DACL必要最小限、依存/asset pin照合1、GPU/ABI preflight1、worker起動/Runtime load各最大1 |
| Session/生成/再生 | preload/claim/neutral prepare各最大1、短い固定合成final1・generate最大1・実Media再生最大1・通常AppClose1 |
| API/credential | 0。Fake Chatまたは合成finalから既存Speech経路を使う。Response06の送信枠は再利用しない |
| 出力・cache | 新rootのassets、wav、cache、tmp、worker、diagnostics、専用settings/Storeが必要なら新root内だけ。既存asset/cache/upstreamはreadonly |
| 資産copy | 既存public6file+noticeをcopyする必要がある場合だけ、対象/容量/完全pin/新規先を別途明示。Sonyと参照音声は未充填のまま承認不可 |
| 制限 | 全体最大60分候補、既存start/preload/prepare/generate/終了timeoutを緩めない。失敗時の自動worker再起動・追加生成・再生・試験ID置換なし |
| 費用 | 外部API費用USD0、cloud GPUなし。ローカル電力/運用費は未算定。VRAMをhard cap保証としない |
| 実行前gate | 許諾・参照音声・real entry/owner設計の承認、完全pin/適用差分の実Astra/high最終PASS、本人GUI/音響操作可能の確認 |
| 停止条件 | pin/device/依存/権限不一致、OOM、HTTP/download/credential要求、timeout、非空/不明partial state、帰還/解放/保存UNKNOWN。再試行せず保全・既存cleanupだけ |

初回は正常な生成・再生・終了の1回に限定し、Stop/切替の実GPU fault試験まで成功扱いしない。
その差分はFake回帰と別の実行上限・承認が必要。未充填項目と契約変更の承認前に、上表を実行可能な一括承認と解釈しない。

## 証拠・残存事項

Task証拠はignored `outputs/real-tts-offline-preparation-01`。
開始/終了Usage、実Main model/effort、実Astra spawn/turn_context/final handoff、Git/保護比較、
全runのPASS/FAIL/ERROR/TIMEOUT/SKIPは同Task報告へ記録する。
途中FAILを後続PASSで消去せず、continuous full suite、旧Qt native異常、強制GC、13 Git fixture ERROR、
過去FAIL/ERROR/TIMEOUT、P3の継続状態を変更しない。
2026-10-17開発方針の独立した原文は今回もrepositoryで所在を確認できず、出典UNKNOWN。
現在のAGENTS・architecture/ADRと明示されたユーザー範囲を適用した。
