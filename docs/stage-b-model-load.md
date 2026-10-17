# Stage B モデルロード接続（SilentCipher checkpoint 除外）

2026-10-16 の Real Load Integration。公開3系統の専用cacheと既存load-only pipelineへ実APIを接続した。
**既定はFake。今回の検証はFakeのみで、実選択経路を実行していない。**
実モデルロード、Codec dummy encode、GPU tensor計算は独立レビューとユーザーの別承認後だけに実行する。
生成、prepare_voice、Playback、LoRA、実OpenAI APIはこのharnessの対象外。

## SilentCipher の除外境界

upstream `InferenceRuntime.__init__` は `SilentCipherWatermarker` を必ず生成し、
backendが `silentcipher.get_model` を呼ぶ。引数未指定で無効にはならない。
Stage Bは `VoiceEngine.load` / `InferenceRuntime.from_key` / Runtime constructor を呼ばず、
Base・Tokenizer・Codecだけの独立component pipelineとする。
将来の実backendは既存の `TextToLatentRFDiT` / `PretrainedTextTokenizer` / `DACVAECodec` の
低水準APIを再利用し、upstreamのpatch/monkeypatchは不要。
[ComponentLoader](../app/smoke/stage_b_components.py) が低水準APIへのadapterを提供する。
必須apiをfakeで注入してcall順・local path・dtype・部分構築のslotを検証し、
[実binding](../app/smoke/stage_b_real.py) は明示real childだけがimportする。
Baseはsafetensors CPU読み込み → strict state適用 → CUDA転送 → 指定dtype変換 → eval、
Tokenizerは固定snapshotの絶対pathを公開`PreTrainedTokenizerFast.from_pretrained`へ渡し、
local_files_only=True / trust_remote_code=False / token=Falseを固定する。
既存`PretrainedTextTokenizer` constructorでBOS/pad/right-paddingを維持する。
classの根拠、Registry依存経路、代替案と検証は[Tokenizer依存解決](stage-b-tokenizer-resolution.md)を参照。
Codecは固定weights.pthの絶対pathをDACVAECodec.loadへ渡す。caption/別Tokenizerは拒否する。
installed DACVAEのimport失敗を伝播させ、upstreamの隣接clone fallbackを採用しない。
dtype変換はhash固定inference_runtime.pyの既存 `_move_inference_module` 関数だけをASTで抽出して再利用する。
moduleのimports/constructorは実行しない。floating値だけをcastし、complex RoPE bufferを保持する
upstreamの動作を維持する。単純なModule.to(dtype)によるcomplex bufferの情報喪失を避ける。

`LoadPlan.watermark` は必須で、`disabled` だけを受ける。成功/失敗/timeoutでも
`watermark=disabled` / `silentcipher_checkpoint_loaded=false` を記録する。
Fakeはreal_model_load=false。real失敗でロード到達を証明できなければUNKNOWNとし、成功時だけtrue。
専用HF treeは固定6fileと3refだけを許し、Sony cache、LoRA、未知file/空directoryを拒否する。
既定cacheにcheckpointがあっても、sourceの固定6path以外を探索・コピーしない。
Fakeはモデル関連importを拒否する。realでもImportBoundaryとauditがsilentcipher、VoiceEngine、
InferenceRuntime、watermark、openaiのimportを拒否する。固定6file以外のcheckpoint拡張子、
silentcipherを含むpath、専用HF tree/license bundleへのPython書込みを拒否する。
両経路ともnetwork/process/registry操作を拒否する。harnessに本文/参照音声/watermark APIはない。
公開Codec archiveのentry名をstdlibだけで検査し、torch.packageのembedded code等を拒否する。
固定public archiveはstate-dict形式でembedded Pythonがないことをread-only確認した。
これらは実装境界と固定入力への保証であり、native IOや敵対的な依存をOSで完全隔離する保証ではない。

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
notice修正後の配置先は `C:\onseiAi\Puella-Smoke\stage-b\notices-02`。
旧 `without-sony-01` と既存HF cacheは保持し、in-place migration/修復をしない。
rootは毎回明示必須で、このpathへのソフトウェアfallbackはない。

```powershell
.\.venv\Scripts\python.exe -B -m scripts.stage_b_prepare `
  --root C:\onseiAi\Puella-Smoke\stage-b\notices-02 `
  --source-cache C:\Users\aotog\.cache\huggingface\hub
```

全sourceのhash/size、容量とdestination長pathを副作用前に確認する。copyはexclusive createし、
flush/fsync後にsource/destinationを再hash、markerを最後に公開する。
不完全な非空cache、marker不正、欠落・破損は採用/修復しない。再実行は同じassetの検証だけ。
Windows destinationが250文字以上なら短いrootを要求し、long-path registryは変更しない。
hashは既存cacheの固定・コピー一致であり、配布者署名/独立した供給網監査ではない。

### 固定license / copyright / notice bundle

公開6資産＋3refのHF allowlistは維持し、noticeは別の
`root/licenses/stage-b-v1` へ通常fileとして独立copyする。
[bundle manifest](../app/smoke/stage_b_notices/manifest.json) は各資産のrole/repo/revision、
宣言license、必要fileの対応、公式取得URL/source revision、size/SHA-256を保持する。
manifest自体のsize/hashを実装へ固定し、asset marker v2からも参照する。
bundleの10 fileとmanifestの欠落・改変・未知entry・revision不一致をcopy時/再利用時とも拒否する。
source bundleの検証は最初の資産copy前、destination検証はmarker公開前と毎回のload admissionで行う。
旧v1資産領域を自動採用しない。Gitではbundleを `-text` とし、checkout時の改行変換を防ぐ。

Base/Codecの固定card全文（MITとBaseのethical restrictions/attribution）、Tokenizerの固定card全文
（Apache-2.0）を無改変で保存する。固定HF treeには別LICENSE/NOTICE/COPYRIGHT fileはない。
次の公式参照元も原文で保存し、未記載の著作権者や年は補わない。

- Irodori-TTS `aba0a1d28077c199ac3ab1c8af2c4592f1d0f5de` のMIT全文と `Copyright (c) 2026 Aratako`。
- Tokenizer cardが参照するv3.0b2 / `c693f9d89cfd25060c872096809c83756ba58eb0` のREADME、Apache-2.0全文と `Copyright 2023 LLM-jp`。Apache公式英語本文も保存。
- Codec cardの参照するDACVAEのcode `414c20785fc3a28373073ea8ef7a1316eeeaca6e` のApache-2.0全文とMeta Platformsの公式source copyright表示。
- 重み派生元 `facebook/dacvae-watermarked` / `8680102d141858a21bd533543966a2eb2e569f92` のcard全文。

最後のcardはmetadataのApache-2.0と本文のSAM Licenseが食い違い、リンク先LICENSEは同treeにない。
この矛盾をbundle内にも明記し、code licenseで重みの許諾を推定しない。
これは既存copy/fake準備のnotice保存であり、実利用・生成・同梱・再配布の権利確認完了ではない。
MITのcopyへの表示保持、Apache-2.0のlicense/attribution/NOTICE条件を区別し、
元にないNOTICEや重みの著作権表示を創作しない。SilentCipher checkpointは引き続き対象外。

### Meta公式maintainerの一次証拠（follow-up）

2026-10-16 JSTに[公式discussion #1](https://huggingface.co/facebook/dacvae-watermarked/discussions/1)を確認した。
2025-12-19、AI at Meta org表示の `lematt1991` は、モデル重みのlicenseへの質問に
「Yes, also apache-2.0. Updated the model card」と回答している。
確認済み事実は、重みについてのこの明示回答とmetadataのApache-2.0表記である。
一方、保存済みrevision `8680102d141858a21bd533543966a2eb2e569f92` の本文はSAM Licenseのまま。
[同revisionのcommit](https://huggingface.co/facebook/dacvae-watermarked/commit/8680102d141858a21bd533543966a2eb2e569f92)
でもmetadata追加と本文のSAM表記の併存を確認できる。回答で保存bundleを書き換えたり、矛盾を消したりしない。
この補足は一次証拠の記録であり、全面的な権利保証、派生資産の全条件確定、将来の商用利用・
同梱・再配布の包括承認ではない。既存bundleのmanifest/hash/sizeは変更していない。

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
  --root C:\onseiAi\Puella-Smoke\stage-b\notices-02 `
  --python C:\onseiAi\Irodori-TTS-cuda-demo\Scripts\python.exe `
  --upstream C:\onseiAi\Irodori-TTS `
  --ffmpeg C:\onseiAi\Puella-Smoke\dependencies\ffmpeg\btbn-n8.1.3-18-20261015-lgpl-shared\extracted\ffmpeg-n8.1.3-18-g46d899d7a0-win64-lgpl-shared-8.1\bin `
  --device cuda:0 --dtype bf16 --watermark disabled --fake
```

`--scenario failure|hang|abnormal` は合成fault。実実行へは切り替わらない。
`--fake`省略時もFake。環境変数からの自動real選択はない。
将来の別承認後だけ、同じ明示引数に `--real-load --acknowledge-gpu-compute --nvml <canonical-nvml.dll-path>`
を指定する。realはsynthetic資産と合成faultを拒否し、CUDA Python/FFmpeg/source pin、公開6fileと
3ref、notice bundle、Codec archiveをprocess生成前とchild側で再検証する。
親のfake planはstage-b-plan.json、real planはstage-b-real-plan.jsonへ別保存し、既存fake planを変更しない。
同じbackendの異なる明示planは拒否する。real_loaderは-I/-B/-S、専用CWD、real import guardも要求する。
`--timeout` は0より大きく120秒以下。timeoutは成功や破棄同意ではない。
`stage_b_pins.json` はStage A FFmpegの7 DLL/ffmpeg.exe、Python/pyvenv.cfgと
upstream参照source4個をhash/size検証する。venv全依存pinや実ABI再検証ではない。

環境は親の全継承をせずSystemRoot/WINDIRと専用HOME/USERPROFILE/AppData/temp/HF/
Transformers/Torch/Numba/CUDA/Triton/Inductor/XDG等から構築する。
FFmpeg binとSystem32だけを子PATHへ追加し、global PATH/venvへのDLL copyは行わない。
NVML用の非秘密ProgramFilesとexact ComSpecを明示する。fakeはNVML/FFmpeg/native処理を呼ばない。
実native順序はStage Aのtorch → TorchCodec core/custom/pybind8 + FFmpeg8を維持し、
FFmpeg8が選択されたことも確認する。process-local DLL directory handleをcleanupまで保持する。
追加pinはupstreamのpackage入口/lora定義/speaker_inversion/dtype helper参照sourceとinstalled DACVAE主要source、
AudioTools BaseModel、TorchCodec ops。全venv/driver/native DLLの完全な供給網監査ではない。

子Pythonは `-I -B -S`、CWDはroot/worker。site/.pthを実行せず、明示CUDA venvの
site-packagesだけを追加し、HF `try_to_load_from_cache` で6fileの固定revisionとmainの解決先を照合する。
networkはauditで拒否し、TRANSFORMERS_CACHE/HF_HUB_CACHEを同じ専用treeに固定する。
Transformers/AutoTokenizerのGPU-free import検証は後述のtokenizer境界是正を参照する。
実ロード経路の実ABI/実資産との動作確認は残る。

子はCREATE_SUSPENDED + DEBUG_PROCESSで生成し、KILL_ON_JOB_CLOSEの専用Windows Jobへ
所属させてから、保持したprimary thread handleのResumeThreadで再開する。
venv redirectorが所属前に子を作るraceを避ける。CreateProcessWの出力構造体はOS呼出し前から
既存FakeLoadRunのprocess slotが保持する。API直後の例外/return lossでもhandle/PIDを失わない。
継承handle listは専用NULだけに限定し、stdin/stdout/stderrをNULへ向ける。reader threadはない。

診断Jobがtreeの所属と停止を担い、同じowner内のprocess recordが各exact handleの実終了を証明する。
CREATE_PROCESS_DEBUG_EVENTは子孫のuser-mode開始前に届くため、OSが渡すhandleを複製し、
PID＋作成時刻を保持してからContinueDebugEventする。PIDから再openせず、保持handleがPID再利用も防ぐ。
EXIT_PROCESS_DEBUG_EVENTやJob active=0だけでは物理帰還としない。
EXIT eventをContinueした後も複製handleを残し、すべてのWaitForSingleObject(handle, 0)が
WAIT_OBJECT_0のときだけ帰還とする。WAIT_TIMEOUT(258)は未帰還、WAIT_FAILEDは不明として拒否する。
Job active=0、TotalProcessesと保持record総数の一致、全EXIT event処理、direct processを含む
全handleのsignaled確認後にだけprocess/Job handleをcloseし、slotを解放する。
DEBUG_PROCESSを継承しない未知の子孫等で件数が不一致なら、Job custodyを保持して拒否する。
job/recordを先に解放して親終了から子孫終了を推定しない。

失敗/timeout/shutdownは同じ診断treeだけを停止する。cleanupの10秒budgetが尽きた場合は
`physical_return=false; cleanup pending` の固定errorとし、成功reportを出さない。
OS終了要求済みでも未signaledなら同じrecordでevent/waitを進め、終了要求の再入だけで帰還としない。
debug eventのAPIは作成threadに結び付くため、cleanup再駆動も同じCLI threadで行う。
shutdown latchだけは別threadから要求できる。GUI event loopへ同期waitを接続しない。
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
Codecはinstalled DACVAE → AudioTools BaseModel.loadのpackage試行/torch.loadを再利用する。
固定hashとarchive形状を事前確認し、checkpointへのPython openも6fileに制限するが、
pickle/native処理の完全な隔離を主張しない。実ABIと依存全体の監査は実行承認前の残条件である。

実Stage Bはcache再hash、残る依存/ロード経路監査、本実装の独立レビューと
ユーザーの別承認後だけに進む。VoiceEngine/InferenceRuntimeを経由しない。
CodecのDACVAECodec.loadは2048 sampleのdummy encodeを含み、次回の承認範囲に明示が必要。
生成・prepare_voice・Playbackは別範囲。
VRAMはCUDA前、初期化後、Base後、Tokenizer後、Codec/dummy後、解放後の子生存中、物理終了後に観測する。
PyTorch allocated/reserved/peak bytesと、NVMLのGPU全体total/free/usedを分け、WDDM制約も記録する。
OOM/非対応dtype/不整合/欠落は失敗とし、CPUや別モデルへfallbackしない。
成功条件は3componentと整合検査、watermark無効の記録、終了/回収。6GiBへの収容・音声品質・権利確認をfakeから推測しない。

### 計測と障害診断

[Measurements](../app/smoke/stage_b_measurements.py)はCUDA初期化前後、Baseロード/転送/dtype変換前後、
Tokenizer前後、Codecロード前後、dummy作成前とencode後、READY、cleanup前後、failureを記録する。
dtype=bf16/fp32を記録し、bf16変換の前後を識別できる。各行を専用diagnosticsのUUID journalへ
flush/fsyncし、native crashでも完了済み行を残す。親はschema/値/sizeを検査し、成功には全境界の順序一致を要求する。
最後のphysical_returnは既存ownerが全exact handleのsignaled/Job件数を確認した後だけ追加する。
この時点のPyTorch値はUNKNOWN。終了したprocessのallocator値を0と推測しない。

NVMLは明示DLLのindexに対するGPU全体値。CUDA device ordinalとの対応は未照合なので
device_mapping=UNKNOWNと明記し、両者の値を同一process/GPUの使用量と混同しない。
CUDA未初期化、WDDM/依存エラー等で取得不能な値はUNKNOWN。Fakeのnative値はすべてUNKNOWN。
計測はallocator照会のみで、tensor、synchronize、peak reset、empty_cacheを追加しない。
非同期kernelの完了時刻や6GiB適合を保証しない。

Codec内はhash固定のDACVAECodec.loadのexact code frameだけをsys.settraceで観測する。
dummy割当て行の前と、encode成功後のreturn行で取得し、関数/locals/tensor/引数/戻り値を変更しない。
既存traceがあれば拒否し、例外でもtraceを解除する。実測前後の時間にはPython観測のoverheadがある。
CUDA OOMはtyped cuda_oom、ImportError/OSErrorはdependency、他例外はload_exception。
crash/timeout/shutdownは親のnative exitと固定failure_kindで記録し、raw例外/環境/標準出力を保存しない。
失敗時も既存ownerが同じJob/保持handleを回収する。cleanup不明なら成功せずcustodyを保持する。

## 検証・Astra High Review Handoff

`tests/test_stage_b_preparation.py` は合成asset setを明示し、copy独立性、未知cache拒否、
容量/長path、設定/秘密非継承、slot回収、例外/timeout/native exit、CreateProcess開始後return loss、
Job所属失敗、shutdown/再入/late callback、別process同一rootを検証する。
合成assetはsynthetic=trueで、public準備成功と混同しない。
process検証はStage A固定Windows環境を使うが、HFのoffline照会とfakeだけを実行する。
未設置環境では該当integrationをskipする。既存8.3/IsolatedSmoke/API3/Startup/TTS/AppClose/
legacy/persistent回帰と最終exact HEAD全件pytestの実結果はTask報告に記す。

Astra重点: Sony暗黙参照不在、snapshot/refs/notice実体一致、未知時拒否、redirect前admission、
-S/明示site、suspended→Job→resume、OS出力前slot、CREATE event前のrecord、EXIT後の全exact handle wait、
Job総数照合、cleanup失敗の再入禁止、診断schema。ADR-0001〜0007/default persistence/既存ownerの維持を確認する。
`tests/test_stage_b_process_return.py` は別process内のnative probeで正常/遅延/論理EXIT直後258、
親先行終了の子孫、短命な子孫、timeout/WAIT_FAILED、開始直後の例外/return loss、登録return loss、
二重closeを確認する。FakeLoader resourceのcloseを本物のprocess帰還の代用にしない。
`tests/test_stage_b_components.py` はadapterの既存APIへの引数、constructor前slot、
LoRA拒否、vocab/latent不一致、JSON headerのみの構成抽出をfakeで検証する。
`tests/test_stage_b_real_integration.py` は既定Fake、明示real設定の静的検証、実bindingへのFake配線、
real import/checkpoint guard、固定upstream Codec.loadのFake計算、計測順序/UNKNOWN/途中journal、
正常/例外/crash/timeoutと全exact帰還を確認する。実選択経路/torch/native modelは実行しない。
dtype helperもFake parameter/bufferでcomplex保持を検証する。
実ロード承認は本Taskに含まない。

### P1/P2 review修正: read-only依存と終了原因

外部依存の検証は `stage_b_dependencies.py` へ限定する。固定catalogueに記載した
Python/upstream/FFmpeg/real siteファイルだけはleafのhardlink数が複数でも許容する。
canonical long path、全祖先の非reparse、固定size/SHA-256、volume＋128-bit file identityを確認する。
GENERIC_READ / FILE_SHARE_READのみのhandleを保持して同じ実体をhashし、検査後のidentity/size/mtime/link数と
名前から再openした実体を照合する。identity不明、8.3 alias、junction、変化、不一致は拒否する。
これは外部依存の読み取り検査だけであり、SmokePaths/check_file/asset/noticeの規則は変更しない。
専用rootのモデルcopy、DB/Settings、cache/temp/WAV、診断、license bundleは引き続きhardlinkを拒否する。

NVMLは環境変数でなくGetSystemDirectoryWから取得したSystem32のnvml.dllに限定し、固定size/hashに加え、
同じread handleをWinVerifyTrustへ渡して信頼chainと署名者organization=`NVIDIA Corporation`を確認する。
対象NVMLをLoadLibraryして検査しない。Windowsのwintrust/crypt32だけをOS system directoryから利用する。
[WTD_CACHE_ONLY_URL_RETRIEVAL](https://learn.microsoft.com/en-us/windows/win32/api/wintrust/ns-wintrust-wintrust_data)
を指定し、UI/オンライン取得を禁止し、stateは成功/失敗ともcloseする。
offline検証は最新の失効状態を保証しない。Driver更新時のpin変更は再検証・レビューを必要とする。
handle解放から後のimport/LoadLibraryまでのTOCTOU、native I/O、依存全体の監査は残る。

`--preflight-only` はplanの検査までで終了し、モデルimport、binder、process生成、NVML読込み、
CUDA初期化、tensor/dummy encodeへ接続しない。real選択の二重指定、public asset、watermark disabledの
要件はこの経路でも維持する。指定環境は30依存（hardlink12件）と6公開資産で検証する。
実行例（独立preflightの成功はGPU実行の許可を意味しない）:

```powershell
./.venv/Scripts/python.exe -B -m scripts.stage_b_load_only `
  --root C:/onseiAi/Puella-Smoke/stage-b/notices-02 `
  --python C:/onseiAi/Irodori-TTS-cuda-demo/Scripts/python.exe `
  --upstream C:/onseiAi/Irodori-TTS `
  --ffmpeg C:/onseiAi/Puella-Smoke/dependencies/ffmpeg/btbn-n8.1.3-18-20261015-lgpl-shared/extracted/ffmpeg-n8.1.3-18-g46d899d7a0-win64-lgpl-shared-8.1/bin `
  --device cuda:0 --dtype bf16 --watermark disabled `
  --real-load --acknowledge-gpu-compute --nvml C:\Windows\System32\nvml.dll --preflight-only
```

終了原因は物理帰還とは別に判定する。safe report destinationを確定できた子はpreflight拒否を
`preflight_refused` / Python exit 2で報告する。load中のSystemExitは`python_exit`、Python例外は
既存の`load_exception`/`dependency`/`cuda_oom`、計測失敗は`measurement_failure`とする。
親は定型schemaと実OS exitの一致を要求する。reportがない/不整合ならexit 2や93でもUNKNOWN。
Windowsらしい終了コードだけでもnative crashとはしない。
native_crashは保持済みexact process recordのsecond-chance例外と同じrecordのEXIT event code、
全tree帰還後に同じhandleから取得したkernel exit codeの一致でのみ確定する。
first-chance例外は証拠にしない。timeout/shutdown/start_failedは別分類を維持する。
Job件数、全EXIT/Continue、全exact handleのsignaled、return loss時のcustodyは従来通り必須。

`test_stage_b_dependency_trust.py` はread-only hardlinkと拒否条件、実11依存/link数4と
System32 NVML/link数2、write対象保護、cold processでのreal preflightを検証する。
cold probeはモデルimport/NVML dlopen/process生成/network/registryを拒否して実行する。
`test_stage_b_failure_classification.py` はPython preflight/exit2/例外/証拠なしexit93、
隔離Fake子のRaiseFailFastException、first/second-chanceとkernel exit不一致を確認する。
実GPU/TTS/APIは実行しない。従来のStartup停止の原因解明・修正は本変更の範囲外。
NVMLとCUDA ordinalの同一性はUNKNOWN、VRAM準備はPARTIAL、実ABI/GPU動作は未検証のままとする。

### Sol → Astra High Review Handoff

実装完了、Fake検証対象。判定対象は実ロード接続コードであり、GPUへの収容や実ABIの承認ではない。
重点はreal選択の二重指定/guard、固定6file/notice/archive、Runtimeをimportしないdtype helperの
限定AST再利用とcomplex保持、固定Codec frameの観測、exact帰還後だけの最終計測。
既存FakeLoadRunのP1終了責任、Startup/Storage/Settings/AppClose/default persistence契約を維持した。
回帰はStage B focused/native process、Isolated Smoke/API3、alias、Startup/Storage/Settings、TTS/AppClose、
legacy/persistentと最終exact HEADの全件pytestを確認する。
未解決は実ABI/実GPU動作、NVMLとCUDA ordinalの対応、依存全体の監査、README license矛盾、
従来のTOCTOU/native IO制限。実GPU/生成/APIはレビューとユーザー別承認まで実行しない。

### 部分stage失敗の診断契約（P2 follow-up）

実ComponentLoaderは資源holderを先にslotへ公開し、成功したstageだけを`loaded`へ追加する。
Base transfer、Tokenizer factory、Codec factoryの途中で例外になると、失敗stageの部分資源も
cleanup対象となる。このため`closed == reversed(loaded)`を必須とする旧schemaは正しい
`load_exception` / `cuda_oom` / `python_exit`をUNKNOWNへ捨てていた。

既存load-only harness内の`LoadProgress`で、loaderの戻り値とは独立に次を観測する。

- `attempted`: load呼出しを開始したBase → Tokenizer → Codecのprefix。
- `loaded`: load呼出しが正常帰還したprefix。未実行/途中失敗stageを追加しない。
- `failure_stage`: 元の失敗が起きたstage。binding段階等なら`null`。
- `cleanup_required`: cleanup開始時に実際に資源を持つslotの逆順。
- `cleanup_attempted` / `closed` / `cleanup_failed`: close呼出し開始、正常帰還かつslot解放確認、
  例外または解放未確認を別々に記録する。close後のreturn lossは`closed`へ推測追加しない。
- `cleanup_status`: `not_started` / `pending` / `complete` / `failed`。
  native scopeとNVML readerのcloseは`scope_cleanup_status`で別記する。

cleanup例外/SystemExitは他slotの回収を妨げず、元のstage例外/SystemExitを置き換えない。
元のload失敗がなくcleanupだけが失敗した場合は`cleanup_failure`、計測だけなら従来の
`measurement_failure`となり、成功へ変換しない。cleanup成功も元の失敗を取り消さない。

子は同じrunの診断をstage入口とcleanup進行時にatomic置換で更新する。親が生成した
結果ファイル名のUUIDと`run_id`を一致確認し、他runの遅延/旧結果は受理しない。
進行中checkpointの`python_exit=null`は終了結果ではない。cleanupが停止/未確定でも
その時点までのstage原因を`load_diagnostics`へ保持できる。
親の`failure_kind`はtimeout/shutdown、exact native exception evidence、最終Python witnessと
OS exit一致の順に判定するため、timeoutと既知のstage失敗を同時に表せる。
証拠なし異常終了、最終code不一致、schema/identity不正はUNKNOWNのまま。

親はstage順序、prefix、cleanup対象/試行順、成功/失敗集合と状態をstrictに検証する。
許可されたstage名・固定分類・状態・数値以外の例外本文/stack/path/会話/音声を記録しない。
更新失敗は元の原因や必須cleanupを中断せず、次の同一run publicationを試行可能にする。
検査後交換のTOCTOU/native IO完全隔離の限界は従来どおり残る。

この記録はPython内の補助事実でありOS物理帰還証拠ではない。`FakeLoadRun`の既存Job、
redirector/conhost/子孫のexact handle、EXIT/Continue、kernel signaled確認とcustodyを維持する。
stage cleanup未完でも全OS processの実終了を別途確認でき、逆にcleanup完了だけから
`physical_return=true`とはしない。製品Startup/AppClose/default persistence契約は変更しない。

`test_stage_b_partial_diagnostics.py`はAstraの3stage × Python例外/OOM/SystemExit2の9反例、
cleanup例外/遅延/return loss、計測・publication loss、不正schemaを合成APIで検証する。
`test_stage_b_partial_process.py`は実ComponentLoaderへ合成APIだけを注入し、既存の隔離子経路と
Windows Job上で同じ9反例、cleanup失敗/停止、旧run拒否、shutdown再入を検証する。
9反例ではclose直前に独立複製した全process handleのsignaledも確認する。
実モデル/実CUDA/OOM/Codec計算/NVML device identityの確認とは扱わない。

Astra High Review Handoff: 部分stage原因とcleanup状態、未完了checkpointの非terminal性、
exact run相関、不正witnessの拒否を重点確認する。元の9反例の修正前後、focused、関連回帰、
最終exact HEAD全件pytestとWindows終了codeはTask報告/ignored成果物に記録する。
実GPUモデルロード・実Codec dummy encode・API/TTS/Playbackは未実施、別承認を要する。
既存の実ABI、VRAM、CUDA/NVML物理device同一性、依存全体監査、license表記、
TOCTOU/native IO、散発的Qt native abort/Startup/Navigationの未解決条件を維持する。

### 依存境界のNUL許可と例外診断

2026-10-16のGPUなし隔離再現で、修正前guardは`dill 0.4.0`のimport時に
`open(os.devnull, 'rb')`を拒否し、`PermissionError`になることを確認した。
audit eventは`open`、Windowsの元tokenは`nul`、modeは`r`、flagsは32896。
固定環境のtorch sourceとStage Aの記録もtorch → data → dill → devnullに一致する。
今回torchをimportしていない。前回Stage Bの実例外は未保存なので、拒否機構は
CONFIRMED、前回実行の歴史的根因はPARTIALのままとする。

例外はWindowsで元のaudit引数がexactな`os.devnull`のstrである`open`だけに適用する。
abspath、case folding、basename比較で別表記を許可しない。観測した組は次の6種類。

| audit mode | flags | 用途 |
|---|---:|---|
| `r` / `null` | 32896 | read（binary + no-inherit） |
| `r+` / `null` | 32898 | read/write（binary + no-inherit） |
| `w` / `null` | 33665 | write/create/truncate（binary + no-inherit） |

`null` modeは`_pyio`からの`os.open`に対応する。標準IOと`_pyio`の計9回の
type discoveryが成功する。append、exclusive、余分なflags等は拒否する。
`NUL`別表記、path付きNUL、拡張子/末尾空白、device namespace、CON/PRN/AUX/COM/LPT等は
例外に含めず、root内の予約device名も拒否する。他eventへのNUL例外はない。
通常fileのroot/read-only境界、reparse/8.3/hardlink、固定checkpoint/license検査は維持する。

子reportの`failure_diagnostics`はversion 1で、`primary`と`cleanup`を分ける。
元失敗はmake_loader、DLL scope、依存import、CUDA/binding、各stageの固定boundaryと
許可済み依存/module識別子、例外型、numeric errno/winerror、audit拒否のevent/reason/targetを持つ。
`__cause__`/`__context__`は関係・親index・context抑制の事実を最大8件まで保持し、
循環/再参照/上限による省略を`chain_truncated`で示す。未知の型/名前はOTHER/nullとする。
message、args、filename、raw path、source行、locals、会話、key、音声内容は出力しない。
任意の依存名や例外class名を正規表現だけで安全とみなさず、固定allowlistへ射影する。

元原因はcleanup開始前にメモリへ捕捉し、同一runのcheckpoint publicationを試みる。
binder内のExitStack、各component、native scope/GPU観測readerのcleanup二次例外は
独立リスト（最大8件、現行cleanup境界は最大6件）へ記録し、元原因を上書きしない。
publication失敗時も捕捉済み原因を維持して必須cleanupを続ける。書込み不能やprocess deathで
durable診断が得られる保証はない。元例外objectやtraceback object自体は診断へ保持しない。
各診断は既存reportの`run_id`/stage事実に結び付け、親も固定schemaを検証する。
旧形式のpreflight拒否は分類を維持する。codeだけからnative crashを推定しない。

`test_stage_b_dependency_diagnostics.py`はcold dill-only import、Fake make_loader、実guardの
device/mode/外部file拒否、binder cleanup前checkpoint、各stage部分失敗、原因chainの
秘匿とschema拒否を検証する。probeは追加のmodel import/DLL境界でtorch/GPUを拒否し、
既存DiagnosticJobとexact handleによる全processの物理帰還後に結果を読む。
Fake成功を実GPUモデルロード成功の証明へ昇格しない。既存Process Ownership、
API3制限、保存先分離、SilentCipher除外、default persistence disabledは変更しない。
実Stage Bモデルロード再試行は別承認を要する。

Astra High Review Handoff: 原audit引数/mode/flagsの限定、device表記の拒否、producerと親双方の
秘匿schema、binder内cleanup前publicationとsecondary原因分離を重点審査する。
Stage B全回帰、exact child/descendant return、Isolated Smoke、最終exact HEAD全件pytestの
結果はタスク最終報告と新規ignored logに記録する。既存TOCTOU/native IO限界は残る。

### 診断失敗の例外安全性（Astra P1是正）

`b1472d2`の診断は、例外propertyの取得失敗がbinderのcloseより前やcleanup loop中に
伝播する問題を持っていた。`errno` getterがRuntimeErrorになる合成例外で、元import原因の
置換、ExitStack未close、Codec失敗後のTokenizer/Base未close、native scope失敗後の
GPU reader未closeを再現した。checkpointの`asdict`もpublication保護のtry外だった。

診断の詳細生成はno-throw境界を通し、生成前に固定fallbackを保持する。
fallbackは`exception_type=UNKNOWN`、nullのmodule/code/audit、`chain_truncated=true`とし、
boundaryも固定allowlistの識別子だけを使う。例外や新しい診断例外のpropertyを再読せず、
message/str/repr/path/traceback/localsを使わない。正常な診断のschemaと詳細は維持する。
詳細のUNKNOWNと、report自体のprimary/fallback publication状態は独立して扱う。

元の分類とSystemExit codeは診断より先に確定する。binderでは診断通知をbest-effortにし、
finallyで失敗経路のExitStackを一回だけcloseする。成功時のscope handoffは従来どおり。
binder close失敗の事実は診断detailとは独立したflagへ先に保持する。
componentのcleanup_failedとnative scope/GPU readerの失敗も先に確定し、診断や
progress callbackが失敗しても残りのcloseを同じ逆順で試行する。close未帰還/未確認を
closedへ追加しない。元原因とcleanup二次例外の区別、cleanup-only分類を維持する。

checkpointと最終reportは構築からpublicationまでを保護し、失敗時は別のfallbackを試す。
report fallbackは固定のUNKNOWN診断と、例外objectを含まない既存ownerのstage/cleanup事実を
直接構築する。失敗したasdict/detail generatorを再呼出ししない。
`report_status.record`は`primary`/`fallback`、`operation_status`はreporting前の
`running`/`ok`/`failed`（preflightでは`refused`）を表す。公開済みrecordを読むことで
どちらのpublicationが成立したか分かる。元の処理失敗がある場合はそのkind/codeを保持し、
処理が成功して最終reportだけ失敗した場合は`diagnostic_failure`・exit 1とする。
両publicationが失敗しても必須cleanupを終え、元の非zero code（処理成功なら1）を返す。
report不在/途中checkpoint/code不一致は親でUNKNOWNとなり、成功証拠にしない。

atomic publicationはserialization失敗も含めて自身が作成したpending fileだけを除去し、
前のwitnessを維持してfallbackを試行可能にする。除去失敗も元原因を置換しない。
永続化できない場合に必ずreportを残せる保証はない。report状態はOS物理帰還とは独立し、
既存Job custody、exact handle/kernel signaled、AppClose/default persistence契約を変更しない。

`test_stage_b_diagnostic_safety.py`はAstraの4ケース（Codecは元load失敗の有無も）を
修正前に再現し、複数close失敗、property再読なし、OOM/dependency/SystemExit、構築と
publicationのfallback、両publication失敗、pending除去、親の拒否を検証する。
`test_stage_b_partial_process.py`は診断property/構築/両publication失敗を実Windows Jobの
Fake子でも注入し、元OOMの保持またはUNKNOWN、残りcleanup、exact tree帰還を確認する。

未解決事項: Astraが指摘したdrive-relative device表記`C:CON`/`C:PRN`の受理リスクは
今回のP1とは別件として残す。NULのexact限定許可とguard本体は変更していない。
全device表記の拒否、TOCTOU/native IO完全隔離の解消は主張しない。
実GPUモデルロード、実TTS/API、merge/push/branch削除は今回の実施範囲に含めない。

Astra re-review handoff: 診断propertyやbuilderの例外がcleanup/元分類へ伝播しないこと、
固定fallbackの秘匿性、binder一回closeと独立close失敗flag、最終publicationのfail-closed、
既存exact process帰還とNUL限定許可の維持を重点確認する。4ケースの修正前後と
focused/関連/最終exact HEAD全件の結果・Windows codeはタスク報告/ignored logに記録する。

### Tokenizer optional dependency境界の是正（2026-10-17）

修正前guardを使ったGPU-free隔離childで、`find_spec("openai")`とinstalled Transformers
4.57.6の初期化が、ともに`ImportBoundary.find_spec`の`openai`拒否へ到達した。
後者は`transformers.utils.import_utils._is_package_available`のoptional dependency照会であり、
OpenAI SDKは実行していない。機構の根因はCONFIRMED。過去の実Stage B reportは拒否名を
保存していないため、そのrunの歴史的原因はPARTIALであり、今回の再現から確定しない。

比較した修正方法:

| 案 | 評価 |
|---|---|
| meta_pathで`None`を返す | 後続finderが探索を続けるので実import拒否を保証しない。採用しない |
| 拒否loader付きspecを全照会に返す | 未installedでも存在すると伝え、optional providerを有効にしてしまう。採用しない |
| Transformersのcall stackへ依存する例外 | private helperや呼出し形状へ依存する。finderだけではnegative結果の終端にもできない |
| stdlibのavailability helperを固定1名だけ限定 | 採用。実import機構を維持し、利用不可のproviderだけを非実行で隠す |

[stage_b_imports](../app/smoke/stage_b_imports.py)はreal Stage Bのguard設置時だけ、
process-localな`importlib.util.find_spec`へexact str `openai`の固定policyを入れる。
installed/absentとも`None`を返す。これはdisk上の未installedを主張せず、
「このchildでは利用不可」を意味する。他の名、submodule、relative名とpackage引数は
元のhelperへそのまま渡す。依存source、`_is_package_available`、meta_path、loaderを
書き換えず、他のoptional依存を一括無効化しない。Fake childは従来の拒否を維持する。

CPythonのimport文と`importlib.import_module`はこのutil helperを経由しない。
auditとmeta_pathの元の完全一致/子module拒否を残し、SDKの実コードを読む前に拒否する。
事前captureした古いhelperにも拒否が残る。`sys.modules`内に禁止名がある場合は設置を拒否する。
helperの戻り値を実import許可として扱わない。これは既存の協調的Python境界の限定であり、
任意loaderの直接実行、依存の悪意ある改変、native IO完全隔離の保証を追加しない。

`failure_diagnostics.version=2`では既存の`audit_guard`へ次の固定項目を追加する。

- `denylist_id`: `OPENAI` / `SILENTCIPHER` / `VOICE_ENGINE` / `INFERENCE_RUNTIME` / `WATERMARK`。
  Fake専用は`FAKE_TORCH` / `FAKE_TORCHAUDIO` / `FAKE_TORCHCODEC` /
  `FAKE_TRANSFORMERS` / `FAKE_IRODORI_TTS`。未知は`UNKNOWN`。
- `match`: `exact` / `submodule` / `UNKNOWN`。private suffixは保存しない。
- `source`: `meta_path` / `audit` / `guard_installation` / `UNKNOWN`。

event/reason/target、primary例外分類、stage boundary、親発行run_idは既存契約を維持する。
生module名/path、message、traceback、localsは追加しない。親はversion別の固定schemaで
検証する。旧version 1は3項目の旧guard schemaだけを受理し、新旧項目の混在を拒否する。
元分類を先に確定し、診断詳細のproperty取得や構築が失敗した場合はUNKNOWN fallbackへ落とす。
report構築/publication、cleanup二次例外の分離、全resourceの回収継続とexactly-once責任、
exact process physical returnは従来のownerを使う。

[import回帰](../tests/test_stage_b_import_boundary.py)のcold childは`-I -B -S`、専用CWD/temp、
HOME/cache、offline設定と既存DiagnosticJobで管理する。GPU backendを無効にする環境設定に加え、
backendの実探索を拒否する追加finderを置く。修正後はinstalled Transformers 4.57.6と
`AutoTokenizer`のclass importまで成功する。`from_pretrained`、checkpoint、upstream Tokenizer、
実torch/CUDA、Base/Codec、binderは呼ばない。実Stage Bで先にtorchをロードする経路や
Tokenizer checkpointの初期化、6 GiBへの収容を検証したものではない。
installed/absentの合成package、実import/子module拒否、類似名、設置拒否、固定ID秘匿、
新しいguard property失敗のfallbackとcleanup継続、child→parentの同一run schemaも確認する。
OSの全process帰還とPython report成功は独立に判定する。

Astra High Review Handoff: 固定1名のavailability限定がactual importを許可しないこと、
未知名/private suffixの非保存、v1/v2のstrict受理、診断失敗時の元分類とcleanup継続を重点確認する。
focused、Stage B/Isolated Smoke/API3/保存先分離、最終HEAD全件pytestの結果はTask報告に記録する。
実GPUロード/API/TTSは今回0回。default persistenceはdisabledのまま。歴史的原因、実ABI/VRAM、
CUDA/NVML対応、既存`C:CON`/`C:PRN`リスク、TOCTOU/native IOは未解決の別件として維持する。
