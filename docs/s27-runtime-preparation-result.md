# S27 専用環境の導入・検証結果 — 2026-11-17

本書はSmart App Control OFF前の停止記録。後続の本人操作・CPU/CUDA成功・wire v3・最終試験計画は[準備完了メモ](s27-runtime-ready.md)を参照する。以下の「現在」「未完了」は停止時点を表す。

HERNEWWINGSで[準備A](s27-runtime-preparation.md)の本人承認後、専用環境の導入と10資産の複製・照合を完了した。
**Windows Smart App ControlによるTorch DLL拒否でCPU検証が止まり、CUDA/BF16・実生成計画の最終確定は未完了。**
実モデルロード・TTS・再生・外部生成APIは未実行。SilentCipher許諾UNKNOWN／RealTTS NO-GOを維持する。

## 今回確認できたこと

配置先は `C:\Users\aotog\Documents\Codex\Tools\PuellaTTS\s27-20261117`（以下E）。
Python 3.11.9の専用venvへ107 distributionsを導入し、固定10 core pins全件一致、`pip check` PASS。
Torch/TorchAudio 2.10.0+cu128、TorchCodec 0.10.0ほかの主要版は承認案から変更していない。
protobufは依存制約内の3.19.6に解決した。完全freeze・pip inspect・install reportを保存した。

固定Irodori/DACVAE/Sesame SilentCipher source原本を保存し、必要なwheelは別buildコピーで作成。
同名PyPI SilentCipherへ置換していない。wheelhouse103件は公開配布97件＋公式Torch2件＋local build4件を区別し、取得物のSHA256/sizeを照合した。
source原本は全hash再一致。旧S11 source pinsとの4件の差はLF/CRLFによるものと確認し、原本は変換していない。

M:からの保全10資産は計2,496,057,508 bytes。今回、複製前のsource hash、複製後のtarget hashとも固定値へ一致した。
内容をモデルとしてdeserializeしていない。M:・旧PC・既存upstreamコピー・アプリvenv・OS/driver設定は変更していない。

| 検証 | 今回の観測 |
| --- | --- |
| 依存整合 | 107 distributions、固定10 pins、pip check PASS |
| CPU01 | 検証用auditがCPythonのOS版数照会を拒否。子FAIL／親UNKNOWN。Job3 process・pipeすべて帰還 |
| CPU02 | 固定`cmd.exe /d /c ver`だけを許可するprobe修正後、Torch importがWinError4551で失敗。Job4 process・pipeすべて帰還 |
| Torchの拒否対象 | `E\venv\Lib\site-packages\torch\lib\c10_cuda.dll`。Code Integrity event3033/3077とSHA256が一致 |
| FFmpeg CLI | `ffmpeg.exe -version`は同じWinError4551、process作成前に拒否 |
| FFmpeg静的確認 | AMD64、7系統shared DLL、同梱LGPL、GPL/nonfree enableなし。DLLの実ABI成功とは別 |
| CPU音声／CUDA | Torch import前提を満たさず、合成WAV encode/decode・CUDA identity/BF16演算は未到達／未実行 |

CPU01/02は各1回で、元記録を上書きしていない。全exact HANDLE wait0、Job active0、stdout/stderr EOF、I/O帰還を確認した。
CPU02の子JSONはWindows既定cp932で出力され、親のUTF-8解析も失敗したため親UNKNOWNとなった。
raw SHA256を保持してcp932で別途読取り、子の既知のDLL拒否FAILを確認した。物理帰還のUNKNOWNとは区別する。
将来用probeの出力はASCII JSONへ修正済みだが、同じ拒否を再実行して成功記録へ置換していない。
OS照会wrapperはprobe限定。Python原本・製品runtimeへ変更を加えていない。

Torch取得中の公式download-r2転送停止、pip inspectのcp932失敗も保持。
前者は同一公式wheelを別の公式URLから取得して公式SHAへ一致、後者はUTF-8出力で再取得した。
依存導入の成功と実行時ABI／GPU成功を混同しない。前回165件、初回114件、旧209件のテスト数へ今回結果を合算しない。

## 現在の障害と承認境界

実測はWindows 11 Home 10.0.26300、`VerifiedAndReputablePolicyState=1`。
拒否eventのPolicyNameは`VerifiedAndReputableDesktop`、Statusは`0xc0e90002`。
対象c10_cuda.dllとffmpeg.exeはAuthenticode `NotSigned`。公式取得物との一致は確認済みで、破損や別配布物への置換を示す結果ではない。
**この実行制限が現在の直接の停止理由**であり、CUDA演算の故障や旧PC S26の問題と断定しない。

[Microsoft公式FAQ](https://support.microsoft.com/en-us/windows/security/threat-malware-protection/smart-app-control-frequently-asked-questions)は、
Smart App Controlにアプリ単位の例外がないことを明記する。OFFはPuellaだけでなくPC全体のこの保護に影響する。
最近の更新では再有効化できる旨もあるが、HERNEWWINGSのUIでの再有効化可否は未確認で、「必ず一時解除できる」とは扱わない。
保護設定の変更、Unblock、独自証明書・署名付与、配布物変更は実施していない。

継続には次のどちらかの判断が必要。

- 保護を維持し、提供元による署名・信頼判定や別の互換構成を検討する。承認core pinsの変更・代替導入は別途判断。
- **PC全体のSmart App ControlをOFFにする変更**を明示承認し、同じ固定環境でCPU／CUDA検証を再開する。Defender Antivirus等の他の保護を変更する承認ではない。

後者でもモデルロード・実TTSの承認は増えない。CPU／CUDA確認後に最終inventory・plan hash・実行SHAを固定し、
Sony限定リスクの本人判断、local runtimeの通信抑止がOS全通信遮断ではない信頼範囲、単回base/no_ref実生成のB承認を得る。

## 再開時に使う成果

E配下の `inventory/` に配置先、公開配布元、core pins、source/wheel/venv/FFmpeg全file hashを保存した。
`venv-files.json`は46,432件／5,413,450,426 bytes、`wheelhouse-files.json`は103件／3,045,729,251 bytes。
取得物・build・部分取得・失敗logは保全している。追加インストールを最初から繰り返す必要はない。

feature worktreeのGit除外 `outputs/s27-environment-preparation-20261117/` に次を保存した。

- `assets-copy-result.json`、`probe-diagnosis.json`、`runtime-code-integrity.json`：今回の実測と分類。
- `runtime_probe_child.py`、`run_runtime_probe.py`、各config：修正済みprobe。消費済みCPU01/02 rootは再利用しない。
- `build_trial_plan.py`、`operator_candidate.py`：既存S11/S24へ渡す候補。外側trial v1／内側launch v2、10資産とsource原本の固定照合、完全runtime file-set/hash、proofサイズ、clean HEADを検査する。

builder/operator候補の静的確認はGOだが、builderは未実行で、最終plan・実行approval・実trial rootは作成していない。
CPU/CUDA成功記録の参照を確定してから、`-B`・最適化なしで最終doc commit後に一度だけ生成する。
承認雛形は全Falseを予定し、Preparation Aからlive gateを呼ばない。通常CLOSEDは維持。
