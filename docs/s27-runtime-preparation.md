# S27 実TTS環境準備 — 2026-11-17

本書は準備Aの承認前に固定した構成案。承認後の導入・検証結果とWindows実行制限は[実施結果](s27-runtime-preparation-result.md)を参照する。
最新は[CPU/CUDA準備完了・最終試験計画](s27-runtime-ready.md)。本書のv2・未導入という記述は構成案作成時の記録であり、現契約はv3。

HERNEWWINGSでGPU情報の取得と子process環境の互換修正まで完了した。
実TTSはNO-GO、SilentCipher checkpoint許諾はUNKNOWN。依存導入・モデル複製・CUDA初期化・モデルロードはまだ行っていない。
[引継ぎ基準と過去結果](s27-resume-handoff.md)に対する続報である。

## 今回の実測と修正

| 項目 | 今回の結果 |
| --- | --- |
| GPU | NVIDIA GeForce RTX 5070 Ti、NVML報告VRAM 16,303 MiB、driver 621.14 |
| Windowsの状態 | CIM/PnPともOK、ConfigManagerErrorCode 0 |
| 固定照会 | System32のnvidia-smi 8.17.16.2114、GPU名/UUID/PCI位置/driver/VRAMのみを照会 |
| 最初の失敗 | SystemRoot/WINDIR/PATHだけの環境ではexit255、NVML Unknown Error。timeoutではなくprocess/pipeは帰還 |
| 絞込み | 同じexe/引数/非表示起動で通常環境は成功。OS path群、user path群、PATH、単一変数を比較し、ProgramFilesの追加だけで成功 |
| TTS環境との対応 | 現LaunchSpec相当の隔離環境では失敗、ProgramFilesだけ追加すると成功。個人profileやPATH全体の継承は不要 |

これは**このホスト・固定したnvidia-smiでProgramFiles追加が十分だった**という観測である。
NVML内部の失敗原因、CUDAの実動作、VRAM fit、実TTS成功まで証明したものではない。
最初の照会はstdout 42 bytesの本文を保存しなかった記録不備がある。後続は解析前にstdout/stderrを保存し、最初のUNKNOWNを変更していない。
旧PC S11/S26の失敗を同じ原因と断定したり、旧試行枠を再利用したりしない。

製品側は `LaunchSpec.program_files` を必須の明示入力にし、親が承認したpathをbootstrap/revision/plan hashへ含める。
ambient環境を読まず、childへ追加する変数はProgramFilesだけ。OS共有rootとoutput/workの衝突を拒否し、共有rootの作成や修復は行わない。
新wireは `puella-normal-irodori-launch-v2`。旧v1 bootstrap・旧S11 planは**暗黙変換せず拒否**する。
過去の原本は保持し、新しい実行SHA・v2 launch・fingerprintで実試験計画を作り直す。
通常launch/entry、旧source/issuerのCLOSED、S11の一回限定・UNKNOWN時の所有保持は維持する。

関連Fake回帰は164 PASS、Nativeの既定opt-inなし5件はSKIP。
変更後のS11/S24親operator＋実Native/Fake子を対象に1件追加確認しPASS（一会話/一生成/一保存、SQLite整合性、全closure）。
重複なし165 PASSで、前回の114件や過去209件と合算しない。
別コンテキストAstra / High指定の独立レビューは実装差分GO、blocking findingsなし。レビュー側は実GPUを再実行していない。

証拠は専用worktreeのGit除外 `outputs/s27-gpu-query-*`、`s27-gpu-environment-*`、`s27-gpu-launch-environment/`、
`s27-programfiles-regression/result.xml`、`s27-programfiles-native-integration/result.xml`。
固定UUID・各照会の終了情報もここへ保持し、一般的なGPU資源帰還保証とは区別する。

## 導入する構成案

配置先は新規 `C:\Users\aotog\Documents\Codex\Tools\PuellaTTS\s27-20261117`。
既存Python 3.11.9から専用 `venv` を作る。`sources`、`build`、`assets`、`ffmpeg`、取得記録を分け、アプリのvenvを変更しない。
source原本は固定revisionのまま保持し、DACVAE/SilentCipherのwheel作成は別build作業コピーで行う。
Irodoriは明示source_rootから読む構成を継ぎ、editable installや個人環境の.pthへ依存しない。

| 対象 | 固定する候補 |
| --- | --- |
| Irodori source | `Aratako/Irodori-TTS@aba0a1d28077c199ac3ab1c8af2c4592f1d0f5de` |
| DACVAE source | `facebookresearch/dacvae@414c20785fc3a28373073ea8ef7a1316eeeaca6e` |
| SilentCipher source | `SesameAILabs/silentcipher@d46d7d0893a583d8968ab3a6626e2289faec9152` |
| Torch / TorchAudio | `2.10.0+cu128` / `2.10.0+cu128`、公式cp311-win_amd64 wheel |
| TorchCodec | CPU版 `0.10.0`、cp311-win_amd64 wheel |
| tokenizer等 | transformers 4.57.6、tokenizers 0.22.2、huggingface-hub 0.36.2、safetensors 0.7.0、sentencepiece 0.1.99 |
| その他主要constraints | numpy 2.2.6、descript-audiotools 0.7.2。その通常の推移依存・build依存も解決して固定 |
| FFmpeg | `ffmpeg-n8.1.3-35-gf1acb0a266-win64-lgpl-shared-8.1.zip`、固定release `autobuild-2026-11-16-15-29` |
| モデル等 | M:の保全10ファイル、合計2,496,057,508 bytes。base、codec、tokenizer 4 JSON、Sonyの4ファイルのみ |

[固定upstream宣言](https://raw.githubusercontent.com/Aratako/Irodori-TTS/aba0a1d28077c199ac3ab1c8af2c4592f1d0f5de/pyproject.toml)、
[Torch](https://download.pytorch.org/whl/cu128/torch/)・[TorchAudio](https://download.pytorch.org/whl/cu128/torchaudio/)のWindows wheel、
[TorchCodec 0.10 release](https://github.com/meta-pytorch/torchcodec/releases/tag/v0.10.0)・[wheel metadata](https://pypi.org/pypi/torchcodec/0.10.0/json)を確認した。
TorchCodecにはFFmpeg shared DLLが必要。CUDA版の動画decodeは今回不要で、CUDA Toolkitの追加導入は計画に含めない。
[FFmpeg固定release](https://github.com/FFmpeg-Builds/FFmpeg-Builds/releases/tag/autobuild-2026-11-16-15-29)は旧PCの配布物とは異なるため、旧hashを流用しない。

SilentCipherは**PyPI同名1.0.5へ置換しない**。PyPI版のtorch上限制約と、旧S11が使う固定Sesame forkは異なる。
またaudiotoolsのprotobuf `<3.20` 等を含む全依存closureは未解決である。固定constraintsのまま解決し、結果・取得元・hash・freezeを保存する。
core pins変更、任意fork/latest、別モデル/CPU/精度へのfallbackを無断で行わない。
Irodori全projectのGUI・学習extraを丸ごと導入する要求ではない。

TorchCodec wheelのSHA256は `f51d9435d3c75c0b55f5dc64a22ce9cfb58ac19013cdd8ce572a523ef75e2b58`。
FFmpeg ZIPは `dd923de0811e9a26f13142e22f30a9e555454e0dd0561785bcca23b8809a58a0`（GitHub asset metadata）。
取得時に実ファイル・配布側checksum・sizeを照合し、固定配布物が消失/不一致なら停止する。
モデルの新PCでの存在・sizeは今回確認した。内容hashは過去の受信照合を参照しており、複製時にsource/destinationを再照合する。
詳細対応表と未実行のconstraintsは `outputs/s27-environment-preparation-20261117/{preparation.json,constraints.in}` にある。

## 次にまとめて承認する準備範囲

**専用TTS環境を作り、実モデルを読まずにCPU/ABIとCUDA/BF16まで確認し、実生成の最終計画を完成する**ことを一つの成果とする。

1. 上記新規root内だけへ固定source・公開依存・FFmpegを取得/照合し、依存解決・必要なlocal wheel build・専用venvへの導入を行う。
2. 保全10資産をそのrootへ複製し、固定size/hashを照合する。M:原本・旧PC・upstream原本・アプリvenv・OS/driver・恒久PATHは変更しない。
3. metadata・依存整合・import・FFmpeg DLL解決・小さいCPU合成WAVのencode/decodeを確認する。実音声deviceへ接続しない。
4. 専用子processでモデルを読まずCUDAを初期化し、固定GPUのUUID/名前・BF16対応、小さなBF16演算1回・同期/解放・process終了を確認する。
   NVML情報だけでこの項目をPASSにしない。異常時は同じ資源の終了を確認し、無制限再試行や設定修復へ進まない。
5. 成功した構成の完全inventory、最終実行SHA、v2 plan/operator/資産hash、新規試験root、停止条件を確定する。

本書作成時点では上記は**未承認・未実施**だった。その後この範囲の本人承認を得て実施した結果は、冒頭の実施結果に分離する。ネットワーク取得は固定公開source/配布物と必要な依存だけで、有料APIは使わない。
core pinsを変えずに解決できない、driver/OS変更が必要、保護対象に影響する場合は事実と代替案をまとめて相談する。
通常の依存解決・build・対象テスト・小修正は承認された準備範囲内でまとめて進める。

## 実生成に残る本人判断

Sony checkpointの許諾UNKNOWNは維持する。[公式README](https://huggingface.co/Sony/SilentCipher/raw/main/README.md)のMIT記載はcode対象で、
[checkpoint許諾のIssue](https://github.com/sony/silentcipher/issues/9)に適用許諾の確定根拠を確認できていない。
本人の限定試験リスク判断を、許諾取得や通常利用・配布許可と同一視しない。

環境準備が完了した時点で、base/no_ref・既存固定短文・1 worker/1生成・実再生/APIなし・公開/共有/配布なし・透かし維持の
**具体的なS11試験**について本人判断と実行承認を一括で得る。モデルロード・実TTSはその承認まで開始しない。
600秒は追加admissionを閉じ停止を要求する期限で、物理終了保証ではない。UNKNOWNを後のclosure成功でPASSへ書き換えない。
