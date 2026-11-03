# S10 実Irodori-TTS接続の実装（オフライン）

2026-11-04。基準main: `44e7c5d6a063099f1f1a27d9264ea9ff7d1d6092`。
開発方針2026-11-02、採用済み製品仕様補遺、PUELLA-S0-20261102、S8/S9を基準とする。
本Taskは接続実装とオフライン検証まで。実モデル・実GPU・実API・実Native Workerは起動していない。

## 完成した接続とCLOSED

新しい通常会話から、immutableなLaunchSpecとcharacter別VoiceSnapshotを既存AudioPipelineへ接続できる。
`NormalController.configure_irodori(spec, voices, peer_factory=...)` は内部の明示composition入口であり、
設定JSON、環境変数、GUIの同意、過去の試験記録を起動権限へ変換しない。
構成交換はidle、音声無効、非busy、全資源帰還後のみ。output_rootはその通常保存先のaudioと一致させる。
同じspecでも模擬backendと標準CLOSEDの交換をrevisionで区別し、古いfactoryを残さない。

通常GUIは引き続きFake・音声無効で始まる。有料APIも起動時CLOSED。
Irodori候補はCLOSED表示とし、GUIから実launchを解放する項目や実資産の自動探索は追加しない。
OpaqueなモデルIDの候補からFake/Worker模擬へ戻る際は、選択先の合成モデル既定値を使う。
構成や許可状態を自動保存・復元せず、既存Fake/S9 Worker模擬も維持する。

標準の起動は、固定CLOSED guard→既設layout確認→遅延Win32 primitive loader→Win32Backendへ配線した。
実entryも固定CLOSED guard→固定repository path→local runtime bindings→stdin bootstrapへ配線した。
現在のguardは必ず拒否する。設定やCLIを足すだけで実行できる状態にはしない。
同じassemblyへFake依存を注入して検証し、実依存を初期化せずに接続順序を確認する。

## 明示された起動構成

`app/normal/irodori_launch.py` はstdlibのみで次を固定する。構築・digest計算は資産を読まない。

- interpreter、upstream source、site-packages、DLL directories。
- opaque model ID、local checkpoint、local codec、tokenizer/caption snapshotと対応repo。
- SilentCipherのlocal配置、model/codec device・precision。
- output/scratch、隔離用home/temp/cacheの明示layout、有限のphase別期限。
- character別の正規化settings、単一referenceまたは明示no_ref、設定revision。

source/モデル/参照をoutputやscratchで上書きするpath衝突を拒否し、directoryは自動作成・修復しない。
実起動前にはrequired_directoriesの既設確認を行う。今回は注入predicateで検証した。
LoRA設定は保持できるが、今回未対応のLoRAをbaseへ黙って変換せず、準備前に拒否する。
将来はVoiceSnapshotとclaimの接続箇所へ拡張できる。

commandは固定entryと `-I -S -B -u`。設定はstdin先頭の有限JSON一行で渡し、v4要求の本文と分ける。
親環境のコピーや資格情報の自動継承を行わず、明示された環境だけを子へ渡す。
entryではWindows環境名を正規化して照合し、余分な変数を見つけた場合は値を読む前に拒否する。
site.addsitedirや.pthの自動実行を避け、指定DLL handleをruntime scope中保持する。

## 実ロードのassembly

upstreamの `LocalWorker.run_worker(engine_factory=...)` を利用する。
VoiceEngineの生成・claim・closeを再利用し、loadだけをlocal checkpoint/codecのRuntimeKeyへ置き換える。
preloadからloadが実帰還した後にのみ、既存v4のREADYを採用する。
モデル切替RPCを新設せず、旧peer全帰還後に新specで起動・preload・claimする。

tokenizerとcaptionは登録したrepo→local snapshotだけを受け入れ、
local_files_only=True、trust_remote_code=False、token=Falseで読む候補実装とした。
SilentCipherはckpt/configの配置を明示し、欠落・ロード不能・不完全encodeを成功へ読み替えない。
HF download関数へのfallbackも拒否する。
これらはFakeImporterで検証した依存境界であり、OS通信sandboxではない。
実依存のABI、local-onlyの実効性、必要ファイル閉包、実資産の権利は未検証である。

## Native資源の責任

`app/normal/native_peer.py` のNativePeerはS9のrequest/close/abort/usable/returnedを実装する。
normal audioの単一workerをcreatorとし、別のQt Owner、observer thread、旧認可台帳を増やさない。
Win32Backendは下位DiagnosticProcess/DiagnosticJob、overlapped Pipe、release receiptを選んで再利用する。
旧TtsService/NativeResources全体、issuer/source/lease等は移植せず、既存実装とgateを変更しない。

起動は部分構築slotを先に保持し、suspended作成→Job割当→exact root identity保持→Resume戻り1確認の順。
debug eventとstdin/stdout/stderrを同creatorでpumpし、stdoutは有限frame/queue、stderr本文は保持しない。
Named Pipeのconnect pendingとwrite pendingを区別してbootstrapを送る。
取消後もoverlapped buffer/eventをcompletionまで保持し、正常後着も回収する。
CancelIoExの1168、Terminate成功、EOF、直接process終了、shutdown ACKを単独の帰還根拠にしない。

帰還にはexact child tree、direct終了、全I/O completion、EOF、必要な証拠とrelease receiptが必要。
Job handleだけが先に閉じても、残るrecordのcleanupを同じslotで再確認する。
ACKのないexit 0は正常shutdownとしない。失敗履歴を再試行成功で消さない。
音声全帰還までDB所有を保持し、未帰還はGUIでUNKNOWNとして待つ。
CLOSED guardの後にしか本番primitiveを選ばず、Win32Backend直接起動も未注入時はCLOSEDである。

## S8/S9から維持する保証とWAV容量

新発話DB commitで旧検査済みclipだけをDRAINへ残し、新first clipの検査後に旧音声を取り消す。
旧playerのsource帰還後に新再生を始める。明示Stop・切替・復帰・終了は全取消。
遅延結果を採用せず、音声失敗で成功本文・保存責任を失わせない。

S0で数値未確定だった有限WAV容量は、S8の短いFake確認音用256KiBから8MiBへ調整した。
44.1kHz mono FLOAT32の30秒は約5.3MBであり、有限量を保って通常の一区切りを扱うための接続上の変更である。
同時clip枠は既定2、本文32KiBとの分離、writer帰還後の削除、再生前再検査を維持する。
5秒の合成PCM16がpipeline→player→所有file削除まで通り、8MiB超の有効WAVを拒否することを確認した。
実発話長・音質・実性能を測定したものではない。

## 検証・レビュー

対象は `test_s10_launch.py`、`test_s10_native.py`、`test_s10_integration.py`、`test_s10_audio_size.py`。
S10対象90件PASS（launch35、Native42、GUI統合10、WAV3）。
関連回帰440件PASSと追加GUI回帰2件を合わせ、重複を除く442件がPASSした。
最後のGUI修正後はS10全対象と関連GUIの136件を再実行してPASS。
Astra / Very High指定の別コンテキスト独立レビューはCLOSED/offline範囲でGO、blocking findingsは0。
独立probeで検出した環境名・WAV容量・opaque GUI切替の3点を修正し、重点再レビューで確認した。
Native対象はWinDLL/Popen禁止のFake primitive/kernel、GUI統合はTTS loader/import/Popen禁止の模擬Nativeで実行。
通常保存のSQLite/Qtが使う既存OS機能と、新しいTTS Native起動を区別した。
ModelledBackendのreference revisionは合成manifest由来で、実参照音声の内容照合を証明しない。
実デバイスの追加再生試験は行っていない。

内部検証でpending connect時のbootstrap、部分Job解放後のrecord再確認、ACKなし終了を修正した。
独立レビューのWindows環境名反例を修正前1 FAIL/1 PASSで再現し、正規化と余分な値の非読取り拒否で解消した。
opaque ID候補からGUIでFakeへ戻れない反例も両選択先で再現し、既定モデル選択を修正した。
途中のfixtureでは、全WinDLL拒否によるSQLite起動阻害、模擬モデル二択外ID、
generate用短期限のprepareへの波及、DB idleと音声生成帰還の混同を修正した。
製品timeoutを延長したり実行境界を緩めたりしてPASSへ読み替えたものではない。

## 限定実TTS試験へ移る条件（未承認）

実モデルの実行とGit統合は別承認。本TaskのFake成功でRealTTS NO-GO、旧Native READY保留を解除しない。
次の候補を、実行前に具体的な計画・SHA・配置へ固定して承認する必要がある。

| 項目 | 初回候補と残る確認 |
| --- | --- |
| モデル | upstreamが使用するIrodori-TTS-500M-v3とcodecを明示local配置。checkpoint/codec/source/依存のhash・版を固定し、downloadなし |
| tokenizer | 実checkpointが要求するrepoと登録snapshotの一致、caption有無、必要ファイル閉包を確認 |
| 参照・LoRA | 初回候補はbase・no_ref。参照ありへ進む場合は本人が権利を確認した単一音声と前処理を固定。LoRAは対象外 |
| 回数・送信内容 | 単一runtimeのpreload/claim、短い合成文一件のgenerate、shutdown。追加生成・自動再送・fallbackなし |
| GPU | 明示したGPU 0、device/precision、必要VRAMと他アプリへの影響を確認。環境設定変更・学習なし |
| 時間 | 候補start10秒、preload180秒、claim/prepare各60秒、generate180秒、shutdown10秒、全体600秒。未実測値として承認時に固定 |
| 保存先 | 新規 `outputs/s10-live-<date>-once/chat` と別の専用runtime scratchを候補とし、既存DB/実データを使わない。audio rootをchat/audioへ一致 |
| 中止条件 | READY/生成/保存/再生の失敗、予定外要求、資産不一致、資源帰還UNKNOWNで追加試行を中止。終了UNKNOWNを正常終了としない |
| 権利・境界 | モデル/codec/tokenizer/SilentCipherと参照音声の利用条件、実runtime信頼範囲、通信条件を別途確認。OS通信遮断・環境操作が必要なら別承認 |

実launch/entry guardの開放は、上記対象を固定した差分・オフライン確認・独立レビュー後の明示承認まで行わない。
旧NativeのACTIVE前worker_lost/process_start_timeout、Named Pipe client error 5、
Qtクラッシュ原因未特定範囲、実Job/pipe/ABI・GPU資源帰還・音響品質は引き続き未検証/未解決である。
