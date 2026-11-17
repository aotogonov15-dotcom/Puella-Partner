# S27 CPU／CUDA準備完了と限定試験計画 — 2026-11-17

本書は実モデル使用前の準備記録。後続の本人承認による[単回実TTS結果と終了処理の修正](s27-real-tts-result.md)では、生成到達・終了UNKNOWNを区別して記録している。

HERNEWWINGSで本人がSmart App ControlをOFFにした後、モデルを使わないCPU／CUDA検証まで完了した。
**実モデルロード・実TTS・再生・外部生成APIは0回。SilentCipher checkpoint許諾UNKNOWN、RealTTS NO-GO、通常入口CLOSEDを維持する。**
今回の結果は、[導入時の停止記録](s27-runtime-preparation-result.md)の続報である。
[初回引継ぎメモ](s27-resume-handoff.md)の設計判断・保全範囲を変更せず、旧PC S26修復を前提にしない。

以下のEは `C:\Users\aotog\Documents\Codex\Tools\PuellaTTS\s27-20261117`、
Pは専用worktreeの `outputs/s27-environment-preparation-20261117`。
Gitへprivateモデル・音声やローカルinventoryは追加せず、PとEの原記録を保持する。

## 今回の実測と修正

| 項目 | 今回の結果・根拠 |
| --- | --- |
| Smart App Control | 本人の操作後、`VerifiedAndReputablePolicyState=0`を読取り確認。Pの`sac-off-observed.json`。OFFは継続し、他の保護設定は変更していない |
| CPU03 | DLL拒否を通過後、TorchInductorのcache既定値が`getpass.getuser()`経由でWindowsにない`pwd`へ進み失敗。子FAIL／親UNKNOWNの原記録を保持。Eの`probes/cpu-03/evidence/` |
| 最小互換修正 | `TORCHINDUCTOR_CACHE_DIR=work_root/cache/inductor`をLaunchSpec環境と作成対象へ追加。個人usernameを継承せず、installed Torchやupstream sourceを修正しない。環境契約をwire v3へ更新し、旧v1/v2 planは拒否 |
| CPU04 | Torch、TorchCodec、transformers、DACVAE、SilentCipher、Irodoriの5 module import成功。16 kHz・1秒の合成sine WAVをencode/decodeし、最大誤差0.0000152587890625。CUDA未初期化。Eの`probes/cpu-04/evidence/result.json` |
| CUDA02 | RTX 5070 TiのCUDA ordinal 0、GPU UUID/名前一致、compute capability 12.0、native BF16対応。16×16のBF16加算・同期・解放成功。peak allocated 1,024 bytes、解放後allocated/reservedとも0。Eの`probes/cuda-02/evidence/result.json` |
| 終了 | CPU04/CUDA02ともexit0、各Jobの4 process全exact HANDLE wait0、Job active0、両pipe EOF、writer完了、例外証跡なし。同じownerで帰還を確認 |
| 対象回帰 | 169 PASS／5 SKIP。`outputs/s27-inductor-cache-regression/result.xml`。SKIPは明示opt-inのNative試験。今回の2実probeとは別集計で、以前の165/114/209件と合算しない |

製品差分は[LaunchSpec](../app/normal/irodori_launch.py)とS10/S11の対象テスト。
自己レビューと別コンテキストAstra / High指定の独立レビューでblocking findingsなし。
runtime probeの親は、整合する子FAIL・exit1・運用上の不確実性なしの場合だけFAILに分類するよう修正。
過去UNKNOWNは上書きしていない。

CPU probeではaudiotools import時の`torch.cuda.is_available()`だけをFalseへ固定し、下位CUDA照会・初期化を拒否した（呼出し1回）。
CPythonのOS版数照会は固定`cmd.exe /d /c ver`だけ許可。これらはprobe限定で、製品・Python原本を変更していない。
資産rootへのopen、モデルdeserialize、network接続、任意subprocessは拒否した。
このためCPU PASSは無加工の実TTS全経路のPASSではない。CUDA02は実CUDAを使用した独立の小演算である。
TorchCodec DLLの実loadと合成WAV往復は確認済みだが、FFmpeg CLIの全機能試験は実施していない。

## 実行前の最終計画

最終code/docのlocal commit後、Pの`build_trial_plan.py`を既存Pythonで`-I -S -B`・最適化なしで実行する。
生成物の具体的な実行SHA・plan SHA256・pin件数はPの`trial-binding.json`を正本とし、実行可能な承認とは区別する。
builderはlive入口を呼ばず、既存S11の形式・size上限・個別hash・clean HEADを検査する。

| 成果 | 内容 |
| --- | --- |
| `frozen-runtime.json` | v2。専用venv・FFmpeg・3固定source・base Python・親アプリvenv・worktree appの完全file-set/bytes/SHA256/link数。OS/driverはこのinventory外の信頼範囲 |
| `trial-plan.json` | 外側`puella-s11-trial-v1`／内側launch v3。10資産、主要code/DLL、manifest/operator、CPU04/CUDA02の結果とconfig、probe codeをpin |
| `approval-unapproved.json` | 具体的SHA/hashを持つが、5個の承認decisionはすべてFalse。生成日の雛形であり本人承認ではない |
| `operator_candidate.py` | 外部から渡す既存ApprovedTrialを検証→個別pin→完全inventory→承認再検証→既存S11/S24 operator。CLI起動だけでは実試験を開始しない |

10資産は導入承認時の固定path/bytes/hash、3sourceは導入時baseline全file-set/hashへ照合する。
CPU04/CUDA02はmode/PASS/モデル0/全帰還に加え、probe・configの実ファイルhashと一致することを確認する。
pin数256件・plan/proof各65,536 bytesの既存上限を維持する。
実行時も`-B`、`-O/-OO`なしを使い、親は既存のアプリvenv、子は専用TTS venvとする。
実trial root `outputs/s27-real-tts-20261117-once` は準備では作成しない。

最初のbuilderは追加inventoryの一律singlelink条件で停止し、計画・manifest・実trialを作成しなかった。
既存の保護対象main `.venv` 内に6,158件の複数hardlink（6,132件が3、26件が2）を実測したためである。
代表`py.py`はuv cache・過去の復元環境・main `.venv`の3パスを共有していた。全件の由来を推定で断定しない。
原記録はPの`trial-builder-01-multiple-links.json`。原本の変更・リンク解除・環境複製は行わない。
追加inventoryはこの固定main `.venv`だけ既存link数を記録し、実行前に同じ数・regular file・安全なpath・bytes/hashを照合する。
他rootと全direct FilePinのsinglelink契約は維持する。共有aliasからの変更余地があり、照合は検査時点の一致であって実行中の不変性保証ではない。
独立レビューで承認前候補の局所修正と確認し、このv2 manifest/operatorを新plan hashへ固定する。

限定試験は既存S11/S24に沿い、1 worker・preload1・base/no_ref claim1・生成1・shutdownとする。
固定合成キャラクターとS11既定短文、16 steps／seed1234／候補1、参照音声・LoRA・captionなし。
透かし処理をskipしない。WAVは8 MiB上限のSafeSinkで検査し、スピーカーへ再生しない。
MAIN作成完了を同じStorageWorkerで待ち、1会話・user/assistant各1件のSUCCEEDED保存と全closureを確認する。
モデル・精度のfallback、再試行、追加生成は行わない。

全体600秒は追加受付を閉じ停止要求する期限で、物理終了保証ではない。
既存timeout（start10/preload180/prepare60/generate180/shutdown10秒）を変更しない。
startはprocess起動・bootstrap送信までで、全importを10秒以内に完了したという保証ではない。
異常・保存不明・終了UNKNOWNでは同じownerを保持し、後のclosure成功で先のUNKNOWNをPASSへ変更しない。

## 未確認と次回の承認条件

モデルのVRAM fit/peak、実preload所要時間、実生成・watermark完了、音声内容/音質、実取消とGPUの物理帰還は未確認。
小演算後のTorch allocator 0とprocess帰還だけでは、これらを証明しない。
GPU PCI位置は先行NVML記録とUUIDで対応するが、S11のCUDA検査自体はPCI位置を比較しない。
これらはモデルを使用する次の限定試験の確認対象であり、準備をやり直す理由ではない。

次回、次の事項をまとめた明示承認を得てから1回の試験を行う。

1. 本文と`trial-binding.json`の実行SHA・plan hash・専用runtime・未使用rootを対象とする、実モデルロードと実TTSの単回承認。
2. SilentCipher checkpoint許諾UNKNOWNについての本人の限定試験リスク判断。許諾取得・通常利用・公開/共有/配布許可へ読み替えない。
3. offline guardがOS全通信遮断ではないlocal runtime信頼範囲、固定GPU metadataとinventory、独立レビュー結果の確認。

承認日は実行当日でなければならない。雛形の日付を自動更新して承認扱いにはしない。
code/plan/runtimeが変わった場合は差分とhashを確認して計画を更新し、旧SHAの承認を流用しない。
通常GUI開放・実再生・実LLM結合、merge/pushはこの試験承認にも含めない。
