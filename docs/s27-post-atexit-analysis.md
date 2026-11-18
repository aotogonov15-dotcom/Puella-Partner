# S27 atexit_tail 後の終了遅延：オフライン切り分け

2026-11-18、HERNEWWINGS。実行・調査基準は `77d476daf6b45e07507f7dfda5a57e5ed6d1aff2`、実行planは `74e33b1fb221915e1fba5405c8f681c5a77e6b4e65233a899d9b201d3e07fe4b`。
**10秒超過の原因は未確定。製品コード、期限、停止・所有権・保存の契約に変更はない。** 過去5件と今回の正式UNKNOWNを維持する。

## 証拠が示す境界

原証拠は作業treeの `outputs/s27-finalization-20261118-once/evidence`、
試験時の集計は `outputs/s27-finalization-preparation-20261118/live-verification.json`。
固定短文の生成1件、SafeSink受領、保存とWAV解放は完了していた。

| 観測 | 実測と解釈 |
| --- | --- |
| childの終了到達点 | 旧4点、`thread_shutdown_entered`、`atexit_entered` はACKと同tick。`atexit_tail` はACK後0.015秒（GetTickCount64、公称分解能15.625ms）。7点と公開順1–3は整合、pendingなし。 |
| tailの記録 | 時刻はI/O前だが公開ファイルはflush/fsync/close後。ファイル書込時刻もabort記録より約9.98秒前（補助証拠であり公開時刻ではない）。callbackの帰還や、すべての後処理が終わった時刻は未観測。 |
| 親のdebug進行 | ACK→abortで成功pumpは397→462（65件増）、最後はACK後3.718秒。残り6.282秒に成功記録がない。eventの種類・発生時刻・対象、空pollの回数、処理中eventやcreatorのスケジュール状態は不明。 |
| 期限時の親の認識 | ACK後10.000秒で `audio_worker_timeout`。最新cacheはJob active 3/total 4。direct/tree帰還・両pipe EOFは未確認、writerは完了。cacheはabort時の独立した再計測ではない。 |
| 既存Job停止経路 | abort観測からreturned観測まで0.109秒。exact wait 4件・Job active 0・両pipe EOF・writer完了、Controller/audio/storage全closed。exit eventは124×3・0×1。0.109秒は観測間隔で、停止API単体の時間ではない。正式UNKNOWNは変更しない。 |

## 候補の順位と限界

1. **Pythonの残る終了処理は候補。** [S11 entry](../app/s11/entry.py) は `-I -S -B -u` で起動し、[早期tail登録](../app/s11/finalization.py) は実runtime import前。
   threading終了callbackやnon-daemon join、早期・後期登録で挟んだ通常atexit区間で今回の長い待ちが生じた説明は、マーカー時刻と合わない。
   ただし各callbackの正常完了までは証明しない。固定base CPython 3.11.9の同flags対照では、entry import後（proof処理前）の既存通常atexit・threading終了callbackは各0件。先に登録された通常hook待ちは優先度が下がるが、実childの登録一覧を採取した結果ではない。
   通常atexitを出た後も、CPythonのGC・module/参照解放に伴う `__del__`、weakref等の処理が残り得る。合成循環参照では、通常atexitの後に `sys.is_finalizing() == True` で `__del__` が走ってからexit 0となることを確認した。実runtimeに同じ循環がある証拠ではない。
2. **C拡張の後処理・native/DLLは候補。** [assembly](../app/normal/irodori_entry.py) は `sys.path` とDLL検索directoryを戻すが、ロード済みDLLを一括unloadする処理ではない。
   固定Python同梱のC API文書（`Doc/html/_sources/c-api/init.rst.txt` の `Py_FinalizeEx`、`c-api/sys.rst.txt` の `Py_AtExit`）では、動的拡張はPythonの終了処理ではunloadされず、C終了callbackはPython内部最終化後に呼ばれる。Python最終化中に呼ばれるC拡張のdestructor、C終了callback、プロセス終了時のDLL detachは別の区間。
   [固定依存の前回調査](s27-shutdown-offline-analysis.md)で確認したpre-ACKのmodel/codec解放を今回の待ちと混同しない。Torch、codec、透かし経路はnative計算を通るが、今回のイベント数からCUDA・thread pool・特定DLLを指名する根拠はない。
3. **親のdebug処理・回収の寄与も未確定。** [NativePeer / Win32Backend](../app/normal/native_peer.py) は同じcreatorで `job.pump(0)` を1 pollにつき最大1件実行し、pipe完了、direct handle、Job照会・exact handle、releaseへ進む。
   [DiagnosticJob](../app/smoke/stage_b_process.py) は成功した `ContinueDebugEvent` 後にのみeventを手放す。logical exit eventと物理waitは別。実経路では画像/checkpoint callbackを渡さず、pipe完了確認・process waitも非blocking指定。数秒の明示待ちや、終了済みtreeのハンドル解放だけが遅れていた証拠はない。
   eventの直列処理と未帰還時のsleep、OS呼出しやschedulerによる遅れは候補として残る。明示エラーが出れば通常はその場で失敗経路へ移るため、今回のtimeoutだけを `ContinueDebugEvent` のエラーと結び付けない。
   direct handleはvenvランチャーのものである可能性があり、その生存やJob active数をそのままmarkerを書いたPython本体の状態、ML worker数に読み替えない。今回の原証拠にはその対応付けに必要なイメージ・スタック情報がない。

## 検証と次に判別できること

- 既存のWindows Native Fakeを対象に **5 PASS**：thread exit burst、正常帰還、thread待ち、通常atexit待ち、全3点後の先登録atexit待ち。burst対照は多数のeventがあっても自然終了でき、先登録hook対照は全マーカー後にも同じcreatorが期限超過とexact回収を扱えることを示す。どちらも実runtimeの遅延再現ではない。
- 上記CPython対照と合成GC probeは製品・依存を変更せず実施。ログは `outputs/s27-tail-offline-20261118`。原証拠113＋30件のSHA256を照合。外部通信、実GPU・モデルロード・実TTS・再生・音声デバイス接続なし。
- **次は追加実生成より、同じNative Fakeで受動トレースの識別力を確かめる。** ローカルのWPRにはCPU profile（CSwitch、ReadyThread、SampledProfile、ProcessThread、Loader）があることを読取コマンドで確認した。収集は開始していない。
  別途承認後、合成の後処理待ちとevent burstを短時間・ローカル限定で較正し、creatorと対象Jobのプロセス/スレッドだけを時刻で対応させる。シンボルはローカルのみ。権限、取得範囲、停止と生trace保管を先に確認し、名前・スタック・無関係なプロセスを共有記録に持ち出さない。
  creatorが実行されている間に子のPython/拡張フレームで滞留するなら子側、OS/DLL離脱側のスタックで滞留するならnative側を優先する。creatorが長く実行されない、あるいはそのWin32呼出しに滞留するなら親側の寄与を優先する。欠落・未解決シンボルは未確定とする。
  トレースだけで空pollと未処理eventを判別できず、それが残る主要仮説なら、次の設計候補は既存creator内の固定件数の集計（poll帰還・空振り・処理結果、最大poll時間）をabort/returnedに載せること。per-eventファイル、別debugger attach、新しいownerは不要。今回は追加しない。

較正で原因候補を分けられないなら同じ実試験を繰り返さない。実試験が必要になった場合は新固定計画・別承認とし、今回の試験rootや回数枠を再利用しない。
通常RealTTS NO-GO、SilentCipherの正式許諾UNKNOWN、透かし必須、所有・保存・停止要求と物理終了の区別を維持する。
