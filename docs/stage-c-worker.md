# Stage C 隔離worker基盤（Fake専用）

Stage Bのload-only READYと、neutral voiceのprepare・exact activationを要する製品
Character Session READYは別の状態である。この基盤はどちらも公開しない。
`product_ready=False`を返す独立した同期診断であり、通常起動・製品TTS・保存・Playbackへ
接続しない。default persistenceはOFFのまま。

## 実行できること

```powershell
.\.venv\Scripts\python.exe -B -m scripts.stage_c_worker `
  --python C:\onseiAi\Puella-Partner\.venv\Scripts\python.exe `
  --entrypoint C:\onseiAi\Puella-Partner\app\smoke\worker_bootstrap.py `
  --root C:\onseiAi\Puella-Smoke\runs\stage-c-fake-001 --fake
```

Python・承認済みbootstrapの絶対path・専用root・Fake指定は必須。
上例のrootは実行者が指定する新しい専用領域であり、製品dataを採用しない。
`WorkerPlan`／`IsolatedWorkerRun.run()`も同じ条件を検査する。upstream root、`.venv`、
環境変数によるinterpreter補完、real opt-inは提供しない。`backend != "fake"`は
root作成やprocess開始より前に拒否する。

一回のrunでv4のpreload（explicit mode）、base character claim、synthetic referenceの
prepare、固定の合成文字列による無音WAV作成、shutdownを順に往復する。
request ID・runtime generation・session ID・prepared handle・reference revision・出力pathを
照合し、24 kHz mono/16-bit/2400 sampleの合成無音を確認する。Fakeの生成は既存
`fake_worker.serve()`を共有する。実音声・任意本文・LoRAの検証APIではない。

upstream LocalWorkerのv4 request/response fieldを静的照合し、製品TtsServiceの既存Fake
回帰も実施する。upstream LocalWorker/VoiceEngine/InferenceRuntimeの実import・実行を
互換性証明に使わない。Fake成功から実Runtimeとの動作互換性は推定しない。

## 再利用と追加範囲

- `SmokePaths`: rootの保護path/reparse/hardlink検査、marker、cache/temp/home、環境allowlist。
- `worker_bootstrap.py`: Stage C専用`-I -B -S`入口を追加。既存Smokeの起動経路は維持。
- `stage_b_child.install_guard`: OpenAI/SilentCipher/upstream/torch等のimport、socket、
  外部process、registry、root外writeを拒否。stdlibとFake source以外の依存探索を不要にする。
- `DiagnosticJob`／`FakeLoadRun`: suspended creation、実行前Job所属、debug tree全processの
  handle複製、creation FILETIME、EXIT/Continue、signaled、Job accountingの一致を共有。
- `_DiagnosticProcess.start`: NULの既定動作に加え、Stage Cが所有する3本のstdio handleを
  明示指定できるようにした。CreateProcessのapplicationも明示Pythonに固定する。
- Stage C追加部分: bounded JSONL、PeekNamedPipeによるthreadなしのpipe観測、固定Fake
  protocol往復、合成artifactの一回限り予約と終了後回収、本文なし結果report。

既存TtsServiceはQProcessとRuntime/Session/OwnedWavRegistryの製品責任を持つ。
Stage CのJob帰還証明はそのQProcess契約と同一ではないため、製品ownerへ無理に注入せず、
同期CLIの範囲でStage B ownerを拡張した。製品通信実装やSession状態機械は複製しない。

## 終了・失敗の契約

creating threadがrun/cleanupを所有する。`shutdown()`だけは別threadから呼べる単調latch。
新しいrunはactive frame、shutdown済み、未回収slotがある間は拒否する。
requestは一件ずつ（最大4096 bytes）、responseは最大65536 bytes。
stdoutの不正JSON、過大/途中frame、id不一致、重複、generation等の不整合を成功扱いしない。
stderrはbounded readで捨て、本文をlog/reportへ残さない。

正常時はshutdown ackの後も全treeの物理帰還と両pipe EOFを待つ。
失敗・timeout・cancel時は自分のJobを停止し、exact handleのsignaledを確認する。
外側venv redirectorのexit、内側Pythonのexit、Job empty、pipe EOFは別の事実である。
`native_exit`は直接processのcodeであり、`process_exits`は各exact processのcodeを記録する。
内側が異常終了しても、まだ帰還していない外側redirectorをcleanupで停止すれば、両codeは
異なり得る。`eof_before_return`はEOF時に直接processが生存していた観測である。

process cleanupは既存10秒上限、帰還後pipe drainは2秒上限を維持する。
回収不明なら`WorkerCleanupError`（`IsolationError`の派生）を返し、未完slotだけを保持する。
`primary_status`と元の`primary_exception`をcleanupより先に保持し、close・drain・診断の失敗で
置き換えない。個別失敗の履歴は`cleanup_errors`、現在の義務は`pending_resources`で区別する。
raw例外はprivateな調査用であり、文字列化・log/reportへのserializeはしない。
reportのcleanup診断は固定operation IDだけである。
creating threadで`cleanup()`を再実行できる。回収不能を成功reportへ変換しない。
各pipeの作成済み状態を追跡し、未作成streamをEOFとみなさない（`pipe_created`と`pipe_eof`は別）。
個別closeが失敗しても残りのFDと既存Job ownerの停止・exact帰還を進める。
閉じられない親writerはEOFの根拠にせず、そのpairを次回cleanupへ保持する。
診断生成に失敗しても残りcleanupを進め、必要な帰還evidence/診断slotを保持して再試行する。
Stage C専用`_WorkerJob`は`captured_exceptions=None`（未取得）とtuple（空でも取得済み）を
OSの`verified`と別に保持する。共有ownerのclose入口で未取得なら同一Jobの有効なhandleから
再取得し、取得成功までnative handleを解放しない。成功後はsnapshotを再利用する。
`_capture_return()`はこのsnapshotがなければ`return_evidence`をpendingに保つ。
証拠取得後のhandle close/metadata生成失敗でsnapshotを失わず、未取得として取り直さない。
Job構築がnative custody取得前に失敗した場合だけは、存在しないJobの証拠を要求しない。
Stage B共有owner/Job sourceと停止・exact帰還条件は変更しない。
物理帰還・EOF後に、このrunが排他的に予約したUUIDの合成WAVだけを削除する。
既存artifact、Session registry、製品source/WAV所有権、保存ticketには触れない。

## 無効のままのものと限界

Stage Cは実workerを開始する分岐を持たない。SilentCipherのcheckpoint不在や
依存欠落を利用した起動は行わず、実VoiceEngine/InferenceRuntimeへ到達しない。
実Tokenizer/Base/Codec、CUDA、dummy encode、実TTS/Playback、OpenAI SDK/API、downloadは
実行しない。ライセンスの解決や実起動には別の承認と独立レビューが必要。

Python audit hookはOS sandboxではない。承認されたPythonとfirst-party sourceを信頼し、
悪意あるinterpreter/native syscall、TOCTOU、native I/Oの完全隔離は保証しない。
既存`C:CON`/`C:PRN`のguardリスクも解決済みとしない。既存cacheのACLは変更しない。
既知P1 Qt native abortの根因はUNKNOWN、P2 cross-process timeoutの歴史的保持主体は
未同定（PARTIAL）のまま。この基盤のFake成功で解決済みとは扱わない。

検証の確定件数・初回失敗・許可全件の結果・commit・Usageは
[検証記録](stage-c-verification.md)を参照する。
