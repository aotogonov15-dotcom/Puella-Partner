# S27 shutdown応答後の帰還遅延調査

2026-11-17開始、2026-11-18完了、HERNEWWINGS。基準は `af015ce66ab0cd197b4fdf960cc895c75c297827`、
作業branchは `codex/s27-shutdown-return`。実GPU・CUDA初期化・モデルロード・実TTS・実再生・
外部API・依存環境変更を行わず、既存証拠、read-only source、Fakeで調査した。

## 結論と証拠の限界

**ACK後10秒超過の直接原因は未確定。今回の変更は原因を判別する観測の補強であり、
実runtimeの終了遅延を解消したという結果ではない。** Native期限は延長しない。
既存の証拠にないstack、終了phase、debug event件数を後から推定して補わない。

| 区分 | 確認したこと | 根拠・限界 |
| --- | --- | --- |
| 過去の実記録 | AW920H試験はclose開始から約2.256秒でACK、ACK後約10.0003秒で期限超過。abort前はdirect/tree帰還と両EOFが未成立。その後Job停止でexit 124、exact returnと全担当closure成立 | [実再生結果](s27-aw920h-playback-result.md)、原 `native-close-*.json`。ファイル更新時刻の差であり専用性能計測ではない |
| 過去の実記録 | 先行再試験ではACK後約9.88秒で自然帰還exit 0を観測したが、当時の2秒判定による正式UNKNOWNは保持 | [実TTS再試験結果](s27-real-tts-retrial-result.md)。今回の10秒超過と同一原因とは断定しない |
| 静的確認 | 固定upstreamは `engine.close()` / `runtime.unload()` が戻った後にshutdown ACKを書く。明示unload中の `gc.collect()` / `torch.cuda.empty_cache()` はACK前 | Irodori-TTS `aba0a1d28077c199ac3ab1c8af2c4592f1d0f5de` の `local_worker.py` shutdown handler・`voice_engine.py:close`・`inference_runtime.py:unload`。実runtimeはimportしていない |
| 静的確認 | ACK後にもworker loop帰還、dependencyとruntime scope復元、Python interpreter・native DLL等の終了処理、debug tree / pipeの回収が残る | [entry](../app/normal/irodori_entry.py)、[S11 entry](../app/s11/entry.py)、[NativePeer](../app/normal/native_peer.py)、[DiagnosticJob](../app/smoke/stage_b_process.py)。残る可能性の列挙であり犯人の特定ではない |
| 今回のFake実測 | 256本のstdlib threadをACK後に終了するWin32 childは、ACK後263 debug events、約0.422秒で自然帰還。exact 2 members exit 0、EOFとhandle回収を確認 | `outputs/s27-shutdown-return/probe-before.json`。単発のSynthetic probeであり、実runtimeの負荷・DLL・GPU終了を再現していない |

1 eventごとのpollとsleepには処理時間がかかるが、このFake結果だけでは実試験の10秒を説明できない。
根拠のないevent batching、明示unloadの置換、`os._exit`、正常扱いの強制終了は採用しない。
PyTorchの静的sourceにはcompile poolのatexit処理もあるが、当該実行での利用証拠はない。
Puellaの固定engineは `compile_model=False` であり、poolが原因とは扱わない。

## 今回の変更と検証

S11の子entryから同じassemblyへoptional observerを渡し、次の3点だけをwrite-onceで記録する。
通常entryにはobserverを自動で接続しない。新しいthread、owner、atexit hookは追加しない。

| `child-close-<phase>.json` | 正の観測が示すこと |
| --- | --- |
| `worker_returned` | upstream worker loopの呼出しが戻った。contextはまだ有効 |
| `dependencies_released` | local dependencyの復元scopeを抜けた。Hub/runtime scopeはまだ有効 |
| `runtime_released` | Hub/runtimeを含む全contextを抜けた。entryのreturnやinterpreter／OS終了の証明ではない |

markerはschema、計画fingerprint、固定phase、`observed_at`のみを持ち、本文・音声・path・
raw exceptionを記録しない。observerの例外は全scopeの復元を妨げず、復元後に固定例外でnonzero終了とする。
本来のworker/scope例外があればそちらを保ち、観測例外で置き換えない。
親は既存の異常終了判定と物理回収を続ける。marker欠落だけから、そのphaseに到達しなかったと断定しない。

Nativeの既存close snapshotには親laneの単調時刻、累積処理済みdebug event数、最後に取得済みの
Job accounting、最大16件の既存process記録と省略件数を加える。診断のために新たなWin32 queryを行わない。
accountingはcached値、`exit_seen`は論理eventであり、どちらも現在のkernel wait成功を意味しない。
計測時刻は同一process内のphase差に用い、過去のファイル更新時刻とは混同しない。
write-once I/Oの時間も実行時の待機budget内に含まれるため、無負荷とみなさない。

今回の検証は次の通り。既存アプリ用venvで実行し、実runtime用venvやGPUを起動していない。

- `tests/test_s10_launch.py`、`test_s10_native.py`、`test_s11_gate.py`、
  `test_s11_operator.py`、`test_s27_gui.py`：**266 PASS**、15.65秒。
  同一lane・scope復元順、各markerの観測故障、元例外の保持、有限snapshot、
  ACK後未帰還とUNKNOWN・closure・保存・GUIの関連契約を確認した。
- `PUELLA_S27_NATIVE_FAKE=1` で `tests/test_s27_native_windows.py`：**6 PASS**、3.03秒。
  固定stdlib childのみ。通常往復、取消／timeout、ACK後の異常終了、thread終了burstを検証し、
  Jobのexact process帰還・EOF・handle releaseを確認した。実TTS／実再生は含まない。
- 追加のS11 main接続をmarker記録テストと合わせて確認：**2 PASS**、0.22秒。
  うち1件は上記266件の再確認、1件は新規接続回帰。関連回帰の独立したcaseは計267件。
- ログは `outputs/s27-shutdown-return/` の `regression.log`、`native.log`、`entry-wiring.log`。
  Native burstの最終証拠は `thread-burst-native-close-observations.json` と
  `thread-burst-native-return.json`。初期性能probeとは別実行として保存する。
- Astra / High指定の独立レビューは **GO、blockingなし**。worker例外の同一性、
  observer故障後に発生したdependency cleanup例外の優先と外側scope復元を別probeで確認した。
  実装側のテストログを照合し、無関係な全面再実行は行っていない。
  `independent-review.json` に対象source 8ファイルのSHA256を保存し、最終sourceとの一致を確認した。
- 過去3試験の原evidence **60ファイルのSHA256不変**、`git diff --check`成功。
  `historical-evidence-before.json` と `integrity-check.json` に照合結果を保存した。

## 保護した契約と次の切り分け

- shutdown ACK、子entryの帰還、OS processの帰還、Jobの全子帰還、pipeとhandleの回収は別の観測。
  markerやevent数は物理帰還の代用にしない。exact handleを持つ既存creatorが最後まで回収を所有する。
- 期限超過・証拠故障はUNKNOWNとして保持し、後続cleanup成功で上書きしない。
  GUIのWAITING通知、保存責任、音声source解放と再生回数の契約は維持する。
- 過去3試験の原 `evidence/` は読み取り専用で扱う。今回の調査証拠は新worktreeの
  `outputs/s27-shutdown-return/` に分離する。旧試験rootや単回承認は再使用しない。
- 次の実runtime調査には、最終commitと観測変更を含む新しいpin・inventory・計画、
  調査目的と実GPU／モデル／生成の回数を示す別承認が必要。今回のFakeを実TTS／実再生の成功とは扱わない。
  次の候補は再生なしのS11単回診断（モデルロード1回・短文生成1件・shutdown1回・再生0回）。
  これは未承認の候補であり、今回の作業で新しい実行計画や承認を発行したものではない。
  worker marker前、dependency復元中、残るcontext復元中、全context復元後〜OS帰還の順に
  正のmarkerを使って区間を絞り、Nativeのevent進行とcached process状態を併記する。
  観測I/O故障・記録欠落を考慮し、最終markerだけで正常終了や特定のruntime原因を断定しない。
- RealTTS NO-GO、SilentCipher正式許諾UNKNOWN、透かしskip禁止、upstream read-onlyを維持する。

## 実行環境・Git・Usage

主担当の実metadataは `gpt-6-astra / xhigh`。実装は `gpt-6.1-sol / xhigh`、
独立レビューは `gpt-6-astra / high` を起動時に指定した。subagentの実metadataは独立取得できず、指定値と区別する。
Task開始時の共有7日枠は87%、終了時89%（10080分window）。
共有枠の率や差分をTask単独の消費量とは解釈しない。
mainと前回GUI branchを保持し、新worktreeで作業する。merge・push・branch削除は行わない。
開始・終了のrepository検証はroot／branch／remoteの期待値を満たし、feature branchと
`origin/main` の差は既知のWARNINGとして扱う。local commit SHAと終了Git状態は
ignoredの `outputs/s27-shutdown-return/task-completion.json` と完了報告に記録する。
