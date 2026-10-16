# Stage B モデルロード準備（SilentCipher checkpoint 除外）

2026-10-16 の限定scope改訂。公開3系統の専用cache、load-only pipeline、fake子processを準備する。
**このrevisionには実loaderを有効化するflagがない。** `real_loader()` は常に拒否する。
実モデルロード、Codec dummy encode、GPU tensor計算、実worker、生成、Playback、LoRA、
実APIは別の独立レビューとユーザー承認まで実行しない。

## SilentCipher の除外境界

upstream `InferenceRuntime.__init__` は `SilentCipherWatermarker` を必ず生成し、
backendが `silentcipher.get_model` を呼ぶ。引数未指定で無効にはならない。
Stage Bは `VoiceEngine.load` / `InferenceRuntime.from_key` / Runtime constructor を呼ばず、
Base・Tokenizer・Codecだけの独立component pipelineとする。
将来の実backendは既存の `TextToLatentRFDiT` / `PretrainedTextTokenizer` / `DACVAECodec` の
低水準APIを使う方針であり、upstreamのpatch/monkeypatchは不要。今回のbackendはFakeLoaderのみ。
[ComponentLoader](../app/smoke/stage_b_components.py) が低水準APIへのadapterを提供する。
必須apiをfakeで注入してcall順・local path・dtype・部分構築のslotを検証し、
実API import/自動選択は提供しない。実API結線・有効化と実組合せの検証は次の承認済みTaskに残る。

`LoadPlan.watermark` は必須で、`disabled` だけを受ける。成功/失敗/timeoutでも
`watermark=disabled` / `silentcipher_checkpoint_loaded=false` / `real_model_load=false` を記録する。
専用HF treeは固定6fileと3refだけを許し、Sony cache、LoRA、未知file/空directoryを拒否する。
既定cacheにcheckpointがあっても、sourceの固定6path以外を探索・コピーしない。
子のauditはsilentcipher/irodori_tts/torch/torchaudio/torchcodec/transformersのimport、
network/process/registry操作を拒否する。fake loaderには本文/参照音声/watermarkのAPIがない。

[Sony公式repository Issue #9](https://github.com/sony/silentcipher/issues/9) の未解決事項は継続する。
コードのMITを重みに拡張せず、watermark無効化を商用・出力・再配布の権利確認完了としない。
Codec内のMeta系watermark branchと、別資産のSony SilentCipherは区別する。
実Codecロード/branch挙動は今回検証していない。

## 公開snapshotと利用条件

固定revisionの公開READMEを2026-10-16 JSTにHTTP 200で読み取り確認した。
モデル・音声・新しいHF snapshotはdownloadせず、既存cacheの6fileだけをコピーする。
条件確認の範囲は今回のローカル内部copy/fake準備。製品同梱/再配布の判定ではない。

| 対象 | revision | 宣言された条件 |
|---|---|---|
| [Base](https://huggingface.co/Aratako/Irodori-TTS-500M-v3/raw/236c1e56591279fc24e3c1bf6609fc06e48dde28/README.md) | `236c1e56591279fc24e3c1bf6609fc06e48dde28` | MIT。cardのなりすまし・誤認目的等の制限も保持 |
| [Codec](https://huggingface.co/Aratako/Semantic-DACVAE-Japanese-32dim/raw/47376ee24834d7a05a48ebabfe3cde29b3c5e214/README.md) | `47376ee24834d7a05a48ebabfe3cde29b3c5e214` | MIT |
| [Tokenizer](https://huggingface.co/llm-jp/llm-jp-3-150m/raw/b112feef602fff752e4dac4c30af6a2c2fa41c7a/README.md) | `b112feef602fff752e4dac4c30af6a2c2fa41c7a` | Apache-2.0 |

確認したREADMEのUTF-8 SHA-256（重みhashとは別）:

```text
Base       2c425c12fb6bc4a6bd84e4d95f1bc21a014d7c7b6da6d91ea4355e8383526204
Codec      105a6541b90e1c7817f2c5012f431ad107fed066aaa35d5b501c6d09d31f99ec
Tokenizer  2c31f8da51874f87cdd758239538dacfc2a604ec509f96785b7436533de85f04
```

[PUBLIC_ASSETS](../app/smoke/stage_b_assets.py) がfile/revision/size/SHA-256の正本。
Base `model.safetensors`、Codec `weights.pth`、Tokenizerの `config.json` / `tokenizer.json` /
`tokenizer_config.json` / `special_tokens_map.json`、合計2,484,307,657 bytes。
150m言語モデル重み・参照音声・Sony重み・optimizerは対象外。
Baseのsafetensors JSON headerをstdlibで読み、text_tokenizer_repo=llm-jp/llm-jp-3-150m、
use_caption_condition=false、latent_dim=32を確認した。tensor本文はロードしていない。

配置は `root/cache/hf/hub/models--<owner>--<name>/snapshots/<revision>/<file>`。
`refs/main` は固定revisionを持つ通常file。blobs/symlink/hardlinkを作らない。
今回の配置先は `C:\onseiAi\Puella-Smoke\stage-b\without-sony-01`。
rootは毎回明示必須で、このpathへのソフトウェアfallbackはない。

```powershell
.\.venv\Scripts\python.exe -B -m scripts.stage_b_prepare `
  --root C:\onseiAi\Puella-Smoke\stage-b\without-sony-01 `
  --source-cache C:\Users\aotog\.cache\huggingface\hub
```

全sourceのhash/size、容量とdestination長pathを副作用前に確認する。copyはexclusive createし、
flush/fsync後にsource/destinationを再hash、markerを最後に公開する。
不完全な非空cache、marker不正、欠落・破損は採用/修復しない。再実行は同じassetの検証だけ。
Windows destinationが250文字以上なら短いrootを要求し、long-path registryは変更しない。
hashは既存cacheの固定・コピー一致であり、配布者署名/独立した供給網監査ではない。

## Harness・環境・終了責任

[LoadPlan/load_only](../app/smoke/stage_b.py) は明示注入loaderでBase → Tokenizer → Codecを制御する。
資源slotを呼出し前に確保し、loaderは部分確保をslotへ公開する。
return loss/例外でも同じslotを逆順に回収する。cleanup例外は他slot回収を妨げず、成功にしない。

[FakeLoadRun](../app/smoke/stage_b_process.py) は独立CLI診断だけのprocess wrapper。
製品Store/TTS/AppCloseのowner/participantを追加せず、製品graphから診断を起動しない。
通常legacy・明示persistent・Isolated Smokeのcompositionは変更しない。
将来の製品実workerの寿命責任は既存TTS ownerへ戻す。

```powershell
.\.venv\Scripts\python.exe -B -m scripts.stage_b_load_only `
  --root C:\onseiAi\Puella-Smoke\stage-b\without-sony-01 `
  --python C:\onseiAi\Irodori-TTS-cuda-demo\Scripts\python.exe `
  --upstream C:\onseiAi\Irodori-TTS `
  --ffmpeg C:\onseiAi\Puella-Smoke\dependencies\ffmpeg\btbn-n8.1.3-18-20261015-lgpl-shared\extracted\ffmpeg-n8.1.3-18-g46d899d7a0-win64-lgpl-shared-8.1\bin `
  --device cuda:0 --dtype bf16 --watermark disabled --fake
```

`--scenario failure|hang|abnormal` は合成fault。実実行へは切り替わらない。
`--timeout` は0より大きく120秒以下。timeoutは成功や破棄同意ではない。
`stage_b_pins.json` はStage A FFmpegの7 DLL/ffmpeg.exe、Python/pyvenv.cfgと
upstream参照source4個をhash/size検証する。venv全依存pinや実ABI再検証ではない。

環境は親の全継承をせずSystemRoot/WINDIRと専用HOME/USERPROFILE/AppData/temp/HF/
Transformers/Torch/Numba/CUDA/Triton/Inductor/XDG等から構築する。
FFmpeg binとSystem32だけを子PATHへ追加し、global PATH/venvへのDLL copyは行わない。
NVML用の非秘密ProgramFilesとexact ComSpecを明示する。fakeはNVML/FFmpeg/native処理を呼ばない。
将来の実native順序はStage Aのtorch → TorchCodec core/custom/pybind8 + FFmpeg8を維持し、
process-local DLL directory handleの寿命も実ロード終了まで保持する必要がある。

子Pythonは `-I -B -S`、CWDはroot/worker。site/.pthを実行せず、明示CUDA venvの
site-packagesだけを追加し、HF `try_to_load_from_cache` で6fileの固定revisionとmainの解決先を照合する。
networkはauditで拒否し、TRANSFORMERS_CACHE/HF_HUB_CACHEを同じ専用treeに固定する。
Transformers/AutoTokenizer実import・生成は今回行わず、実backendでの組合せ検証は残る。

子はCREATE_SUSPENDEDで生成し、KILL_ON_JOB_CLOSEの専用Windows Jobへ所属させてから
NtResumeProcessで再開する。venv redirectorが所属前に子を作るraceを避ける。
Job/Popen wrapperをconstructor/start前に保持し、開始後return lossでも失わない。
失敗/timeout/shutdownは診断process treeだけを停止し、waitとJob active=0を確認して
process/Job handleを明示closeする。stdout/stderrはDEVNULLでreader threadを作らない。
終了責任不明ならslotを保持して再入を拒否し、cleanupの再観測だけを許す。
CLIも同じwrapperを保持し、cleanupが不明なら再送せず回収だけを再駆動する。
永続的なOS観測失敗でbounded exitは保証しない。
製品AppCloseへの強制終了policy導入ではない。

shutdownは冪等latchで、実行frameが回収を保持し、再入をlockで拒否する。
古いcallbackからloadを復活させない。診断は固定schemaだけを出力し、例外message/traceback、
API key、環境値、本文、payload、raw stdout/stderrを書かない。

## 隔離範囲・実Stage Bの残条件

親は既存SmokePathsの8.3を含む保護領域identity、全祖先reparse/junction、hardlink、
非空未登録root拒否を使う。Stage B planはcanonical long表記も要求する。
子は親がadmissionしたprepared rootを写像し、canonical identity/tree/marker/budgetを再検査する。
redirect後のHOMEをproduction homeとしてroot初期化しない。このprivate子入口は親admissionを代替せず、
単独の任意config実行をsupportedとしない。

handle相対atomic IOではなく、TOCTOU/検査後の敵対的交換/native C++ IOの完全隔離は保証しない。
同じユーザーによるconfig/marker/実装改変を防ぐOS sandboxではない。
実SDK/native依存/Codecのpickle/package処理の監査は実backend承認前に必要。

実Stage Bはcache再hash、全runtime依存/ロード経路監査、実backend実装の独立レビューと
ユーザー承認後だけに進む。VoiceEngine/InferenceRuntimeを経由しない。
CodecのDACVAECodec.loadは2048 sampleのdummy encodeを含み、次回の承認範囲に明示が必要。
生成・prepare_voice・Playbackは別範囲。
VRAMはCUDA前、初期化後、Base後、Tokenizer後、Codec/dummy後、解放後の子生存中、物理終了後に観測する。
PyTorch allocated/reserved/peak bytesと、NVMLのGPU全体total/free/usedを分け、WDDM制約も記録する。
OOM/非対応dtype/不整合/欠落は失敗とし、CPUや別モデルへfallbackしない。
成功条件は3componentと整合検査、watermark無効の記録、終了/回収。6GiBへの収容・音声品質・権利確認をfakeから推測しない。

## 検証・Astra High Review Handoff

`tests/test_stage_b_preparation.py` は合成asset setを明示し、copy独立性、未知cache拒否、
容量/長path、設定/秘密非継承、slot回収、例外/timeout/native exit、Popen開始後return loss、
Job所属失敗、shutdown/再入/late callback、別process同一rootを検証する。
合成assetはsynthetic=trueで、public準備成功と混同しない。
process検証はStage A固定Windows環境を使うが、HFのoffline照会とfakeだけを実行する。
未設置環境では該当integrationをskipする。既存8.3/IsolatedSmoke/API3/Startup/TTS/AppClose/
legacy/persistent回帰と最終exact HEAD全件pytestの実結果はTask報告に記す。

Astra重点: Sony暗黙参照不在、snapshot/refs実体一致、未知時拒否、redirect前admission、
-S/明示site、suspended→Job→resume、constructor前slot、return loss後wait/active=0/handle close、
cleanup失敗の再入禁止、診断schema。ADR-0001〜0007/default persistence/既存ownerの維持を確認する。
`tests/test_stage_b_components.py` はadapterの既存APIへの引数、constructor前slot、
LoRA拒否、vocab/latent不一致、JSON headerのみの構成抽出をfakeで検証する。
実API結線は未有効化。実ロード承認は本Taskに含まない。
