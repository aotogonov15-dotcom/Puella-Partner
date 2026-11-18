# S27終了設計の再評価

HERNEWWINGS、実診断基準 `5947498cffd7e608d5ccb6ae75d8580b37dea9ce`、計画 `abb236c0f0a16775c45154ac9c5439de5b95a2d302bdc612440cafecb689105d`。
正式結果は `UNKNOWN / s11_close_failed`。ACK後の大半は、子のWindowsプロセス終了中に複数DLLのdetach処理がヒープ解放を行う区間だった。診断用ヒープ検査の寄与は合成Native Fakeで再現できた。実workerでの寄与量と変更後の正常終了は未検証。

## ACKと物理終了の責任

| 境界 | 解放済みのものと残る責任 |
| --- | --- |
| 保存済みturnからshutdownへ | Controllerが所定turnの保存を確認。音声出力は透かしの生成相関を通過し、SafeSinkが受領。Controllerは音声帰還・ストレージ閉鎖・残る解放を確認するまで閉鎖を完了しない。今回のSQLite実証拠はMAIN・SUCCEEDED turn各1件、試験用WAV残存0。 |
| 子のshutdown ACK | 固定Irodori `local_worker.py` は要求を直列に処理し、claimとcache/engineの参照を切ってcloseしてから応答する。`voice_engine.py` のcloseはruntimeのunloadを呼ぶ。`inference_runtime.py` のunloadは推論lock内でキャッシュ登録を外し、model・tokenizer・codec参照を削除してGCとdevice cache解放を呼ぶ。正常ACKの保証範囲はこの同期処理の帰還まで。 |
| ACK後の子 | Workerループが帰還し、Puellaの透かし・依存import差し替え、検索パス、DLL検索directoryを復元する。ロード済みDLLの終了処理はプロセスの寿命に従う。CPythonのthreading・atexit、module/参照の最終化、CランタイムとWindows loaderの終了処理が続く。`atexit_tail` はコールバック内の観測点。OS終了は親が別に確認する。 |
| 親のNative owner | 音声の同じcreatorがsuspended childをJobへ加入させ、debug creation eventからexact HANDLEを保持する。同じcreatorがdebug event・pipeを進め、direct/tree wait、Job active 0、両pipe EOF、writer完了と解放receiptを確認する。venv launcher、実worker、console hostを個別に扱い、PID不在だけでは判定しない。期限超過は失敗を確定し、そのownerがJob停止を要求して物理帰還まで保持する。 |

根拠は[実行・保存経路](../app/s11/operator.py)、[子のassembly](../app/normal/irodori_entry.py)、[finalization](../app/s11/finalization.py)、[Native Peer](../app/normal/native_peer.py)、[Windows debug/Job](../app/smoke/stage_b_process.py)、[物理所有権ADR](decisions/0002-physical-ownership.md)。固定Irodoriの上記3ファイルは `aba0a1d28077c199ac3ab1c8af2c4592f1d0f5de` のローカル原本で照合した。

## 既存ETLで特定できた区間

- ACKを起点に、`atexit_tail` は約+0.016秒、最後の成功debug pumpは+5.313秒、期限超過は+10.000秒。同じcreatorのexact帰還は停止要求への移行観測の約0.125秒後。Jobのexact wait 4件、active 0、両pipe EOFと全ownerの閉鎖を確認した。正式UNKNOWNは保持する。
- tailからabortまでの境界を除いた9.934秒では、親creatorは6,671回スケジュールされ、最長off-CPUは約2.192 ms。workerの1スレッドが約9.826 CPU秒を消費した。成功pumpが途絶えた後も同じ傾向だった。親の長時間のスケジュール停止、子全体の停止、終了後のハンドル回収だけで、この遅延を説明する証拠は得られなかった。親の短いpollやevent処理の内訳は未計測。
- 最後の約4.624秒で、同定したworkerのSampledProfile 4,618件すべてをStackWalkに結合した。共通時刻原点を別の対応でも照合し、時刻・TID・先頭命令位置の一致を要求した。ロード期間内の同版PEを使い、export、unwind範囲、呼出し命令を照合した結果、4,557件に同一stack内の `RtlExitUserProcess → LdrShutdownProcess → DLLコールバック → RtlFreeHeap` があった。dll entry呼出しの引数は `DLL_PROCESS_DETACH` の値0。最頻の3,472件は同じ `ntdll.dll+0xac6a` にあり、cuDNN、Torch、cuBLASLtなど複数のdetach経路を通る。ここでの観測はCPU上の命令と呼出し経路で、GPU稼働時間や特定ライブラリの故障を表さない。
- tail後のより長い窓では、同じworker TIDの9,809サンプル中9,022件でOS loader終了の経路が確認できた。`python311.dll` を含むstackはACK後約0.77秒まで観測され、OS loader終了経路は約0.87秒から約9.96秒まで観測された。観測時刻は各処理の正確な開始・終了時刻ではない。最頻位置を含む命令列にはfree blockの整合性検査があり、別の経路には解放済み領域のfill pattern比較があった。個別のallocationや破損、実workerのヒープフラグ、検査を無効にした場合の実測値は未確認。

採取済みETLは `outputs/s27-etw-rearm-20261118-trace/shutdown.etl`（SHA256 `7b5e9b7565cd1a38af82ee040053680fe9e3b58e8bb180f25180019e52b5090d`）。物理証拠は同ディレクトリの `live-verification.json` と `outputs/s27-etw-rearm-20261118-once/evidence`。再解析のコードと集計は新規 `outputs/s27-etw-design-reassessment-20261119/etw-agent` と `architecture-agent`。独立解析もロード期間とPEの同一性を照合し、同じ順序のheap解放とloader終了フレームを確認した。生トレース、変換XML、原証拠はローカルで保持する。

## Fake検証と設計判断

1. **ACK判定を厳密化した。** JSONの `1` と `1.0` がPythonの `True` と等しいため、既存の辞書比較は不正応答を成功扱いした。Nativeと限定S9 Fake transportで、既存の同一ID・正確なfield集合に加え `ok is True` を要求する。Nativeでは不正ACKを記録せず、未帰還なら同じcreatorで停止・正確な回収を行い、失敗を保持する。固定実workerはbooleanを返し、今回の遅延は正規ACK後に発生した。 [Native回帰](../tests/test_s10_native.py)・[S9回帰](../tests/test_s9_tts_worker.py)
2. **CPU稼働中の子を正常終了と誤認しないことを確認した。** Windows NativeのS11/S24非live経路で正常対照に加え、全7マーカーの後に少なくとも30 msのthread CPUを消費して回り続ける合成callbackを検証した。1秒のFake予算では停止後に同一creatorのexact帰還、pipe・writer・解放、DB保存を確認しても、試験結果とclosureは `UNKNOWN / s11_close_failed` を保持する。 [Windows Native回帰](../tests/test_s27_native_windows.py)
3. **診断用ヒープ検査の合成対照を実施した。** 同じ `DEBUG_PROCESS`、Job、pipeと固定base CPythonのFake子で、子の環境だけを `_NO_DEBUG_HEAP` 未設定と `1` に変えた。両方でdebugger接続は有効。子の `NtGlobalFlags` は `0x70` と `0x0`。同じ32,768ブロックの解放でACK→exact帰還は各2回、未設定0.734–0.750秒、`1` で0.031–0.032秒。別のCPU期限超過対照は両設定で失敗を保持し、Job/pipe/handleを同じcreatorで回収した。試験は合成heap操作であり、実workerでの設定値と短縮幅は未確定。手順・集計は新規 `outputs/s27-etw-design-reassessment-20261119/heap-agent`。

**既存の終了設計を維持する。** 同一creatorのdebug/Job/回収、2秒の待機通知、ACK待ちと帰還待ちの各10秒、試験全体600秒を維持する。現設計では、通常時に子がDLL detachまで進み、期限超過時に親がexact回収する。ACKを移しても解放コスト自体は残る。手動DLL unload、追加GC、正常時の強制終了、debuggerの撤去は、依存関係や正常終了・exact帰還の保証を改めて立証する必要がある。先行UNKNOWNを保持し、後着の物理帰還はclosureに記録する。RealTTS NO-GO、SilentCipher正式許諾UNKNOWN、透かし必須、保存順序も維持する。

次に実機で因果を確かめるには、同条件の診断を増やす前に、**子だけの診断用heap設定を変える比較**を独立レビューして承認する必要がある。対象設定でWindowsの診断用heapチェックが外れる影響を評価し、同じdebugger・Job・exact物理帰還・保存・透かしを維持する。実診断を組むなら、固定した新規計画に子の設定値と実効フラグ、同じモデル条件、期限内の正常終了と失敗時のexact回収を含める。実workerの設定変更、モデルロード、実GPU、実TTS、新規WPR採取、再生、外部APIは今回各0件。

## 検証と残る課題

- S9/S10/S11/S27の関連回帰439件が合格。独立レビュー（GPT-6.2 Astra / xhigh）はblocker 0。旧コードで数値ACKの誤判定を再現し、修正後は17ケースの独立probe、関連回帰8件、Windows Nativeでの正常とCPU期限超過各1件に合格した。
- `_Operator.finished` には、成功時に `result.json` を書いた後で `closure.json` の書込みが失敗すると、返値はUNKNOWNでも先行ファイルにPASSが残り得る既存経路がある。過去のwrite-once判定を維持した上で、両証拠を使う成功の公開順を定義する必要がある。今回のETL試験では必要な証拠が両方揃い、正式UNKNOWNだった。[S11 operator](../app/s11/operator.py)
- S9の固定Fakeには先行した自然終了をclose成功扱いする既存挙動がある。今回の厳密化は受信したshutdown応答に適用される。S11のNativeはACK前の自然終了をclose失敗として扱う。[S9 transport](../app/normal/tts_worker.py)・[Native transport](../app/normal/native_peer.py)
