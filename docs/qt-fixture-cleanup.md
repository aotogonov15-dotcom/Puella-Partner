# Qt fixture の終了責任

`tests/test_persistent_startup.py` の `startup_product` は、実 MainWindow、
Storage QThread、Settings worker、Emergency file worker を作る。
fixture も `close.request_close()` から正式 AppClose を実行し、
`root.qt_disposed` と quit の一回の呼出しまで同じ graph を保持する。
production の Startup／Storage／Settings／Speech／Playback／AppClose 契約は変更しない。

## active TTS AppClose fixture の限定寿命修正

`test_real_qprocess_active_tts_shutdown_reaches_global_barrier`と、そのNative版は
`RecordingApplication.quit()`で回数を記録するが、共有の実QApplicationを終了しない。
従来はwindow.close後もMainWindow→QuiescenceTracker→predicate lambda→MainWindow等の
循環参照が残り、後続Native creatorのGCがGUI以外でQWidgetを破棄する反例を確認した。
baseline 6a34febにも同じ反例がある。過去のQt6Widgets AVとの因果は未確定のままである。

このgraphだけは既存RecordingApplicationの限定派生`ActiveTtsCloseApplication`を実QApplicationの
QObject childとする。完成したwindow/player/tts/closeの強参照をNative仕事の開始前に結合する。
fake audio outputもAudioPlayerのchildにし、parentless nativeをGCへ残さない。
これはテストgraphのQt寿命の保管であり、新しいshutdown coordinatorではない。
停止・WAV・Native ownerの収束と判定は既存AppCloseCoordinator/TtsServiceに委ねる。

bodyの正常終了・assertion・watchdogのいずれでもfinallyから同じAppCloseへ入る。
UNKNOWNやtimeoutでbarrierが成立しなければ、QApplicationのnative親所有権と同じgraphを保持する。
owner帰還後の既存quit通知はGUI contextへ破棄callbackを再配送できる。失敗を成功や枠返却にしない。
body内の元の終了assertionはnativeが有効なまま確認し、bodyの終了後だけ破棄へ進む。

QUIT_REQUESTED・既存final-ready・callback frame帰還を確認後、既存ProductCompositionの単一object用
delete primitiveとTtsService.dispose_qt_resourcesを再利用する。windowとその子孫、player、tts、
最後にfake applicationとcontrolをGUI threadで処分する。各試行を先に記録し、部分成功・return lossでも
同じ対象を保持する。要求済みだけでは完了にせず、全対象のisValid=Falseを確認後にqt_disposedを立て、
保管参照を解放する。途中の未破棄は同じ対象で継続し、未登録のnative消失は成功にしない。
既存AppCloseがquitを一度確定した後のQt破棄失敗は、同じfake applicationがGUI contextへ
50ms後に再配送する。新しいshutdown・Worker・Sessionは開始せず、元の対象/試行記録だけを継続する。

別threadからのclose/disposeを拒否する。event loopがcallbackやDeferredDeleteを処理しなければ
qt_disposedはfalseのままである。実QApplication自体を未帰還ownerごと破棄する契約は追加しない。
対象は完成したactive-TTS fixtureの正常/異常AppCloseで、汎用constructor failure処理の増設ではない。
永続graphの正式finalizer、実起動、既存認可、source CLOSEDは変更しない。

`tests/test_active_tts_qt_lifetime.py`はDirectConnectionで捕捉したnativeの破棄thread/件数/affinity、
Native creator上のGC、body失敗・owner shutdown失敗、caller watchdogとwitness/receipt UNKNOWN、
未処理の実DeferredDelete、誤thread拒否、帰還後の解放を区別して観測する。
外側HostのJob=0は内部Native ownerのcomplete/receiptやQt物理破棄の代わりにしない。

### 2026-11-01 の限定検証記録

基準は332725d。既存`outputs/qt-native-av-analysis-p01/report.json`と`candidate.patch`は
変更せず参照した。候補の正常終了後だけの破棄をそのまま採用せず、body失敗、shutdown失敗、
watchdog、witness/receipt UNKNOWNでも同じgraphを保持する経路を検証した。
変更対象はactive-TTSテストfixture、Native版の破棄後観測、新しい合成回帰と本文書のみ。
productionのMainWindow/AppClose/Native資源/認可の契約や終了順序は変更していない。

| Evidence（outputs配下） | 結果・観測範囲 |
| --- | --- |
| qt-lifetime-focus-p01 / focus-p02 / final-p03 | 段階的に8 / 9 / 10 PASS。正常・異常経路の観測追加。 |
| qt-lifetime-redrive-p04 | 11 PASS。破棄前失敗・部分破棄・破棄後return lossの自動再配送も含む。 |
| qt-lifetime-final-windows-p05 | 最終差分で11 PASS、`--windows-gui`。捕捉Qt全対象がGUI threadで破棄。Native exact-return 11組、bootstrap finally欠落0、違反0。 |
| qt-lifetime-qt-related-p01 | Startup fixtureとAppCloseの保存・registry・終了待ち関連12 PASS。 |
| qt-lifetime-windows-native-p01 | Windows Native全module 28 PASS。終了前killを含む異常系でbootstrap finally欠落5、suspended帰還3だが、exact custodyで21組の物理帰還を照合。finally実行や正常protocol ACKへ読み替えない。 |
| qt-lifetime-final-native-p02 | Astra修正後の最終差分で元のWindows Native全moduleを一度再確認し、28 PASS。内側exact-return 21組、suspended帰還3、finally欠落5、違反0。外側Hostはexit 0/physical_return/Job active 0。 |
| qt-lifetime-tts-contracts-p01 | 通常Personal Local、First Trial、登録認可、旧Real entryの109 PASS。複数chunk/Turn/Session、単回枠、失効/UNKNOWN、CLOSED拒否を維持。故障注入でfinally欠落9、suspended帰還1、exact-return 18組、違反0。 |

Astra High独立レビューは、最初の実装に「Qt破棄の一度の失敗後に再配送されず、
graphを永久保持する」P2を指摘した。`qt-lifetime-astra-redrive-p03`の1 PASSは
その不具合の再現を期待したprobeであり、修正成功の証拠ではない。同じQt dutyだけの
再配送を追加した後の`qt-lifetime-astra-redrive-p04`は、呼出し側の再closeや手動disposeなしで
GUI破棄とweak参照の解放を確認した1 PASSである。再レビューと構築threadガードの最終確認は
Qt Lifetime Offline GO、blocking 0。独立probe p01はNamedPipe AccessDeniedでpreflight未完、
p02は別Evidenceの読取をguardが拒否して対象未到達。いずれも保持し、成功には数えない。

正常なfixture終了時は循環graphの保管を解除できる。未帰還ownerや未実行event loopを
含むUNKNOWNでは保管を継続し、破棄完了を偽らない。外側Hostの帰還と内側Native ownerの
receipt/complete、Qtのdestroyed/isValidを別々に観測する。

過去のQt6Widgets AV、REQUEST未到達FAIL、以前のscale TIMEOUTは未解決の別Evidenceとして
残す。今回はAV原因の追加探索、全repository suite、16673-file scaleを実施していない。
実runtime/Worker/モデル/参照音声/GPU/APIは使用せず、実認可未発行、source CLOSED、
RealTTS NO-GOを維持する。2026-10-17版の独立した方針文書は検索範囲で見つからず、
実在AGENTS.mdとarchitecture/所有権契約を参照した。

## 従来の差と修正

従来の teardown は Startup/Settings と一部 adapter を待った後、GUI thread で
`store.close()` を呼び、window/control/root を `deleteLater()` で直接削除していた。
Store QThread native の明示 disposal、Emergency/callback、全 runtime の最終 barrier、
AppClose の generation 再確認を正式 finalizer と同じ形では確認していなかった。
最後に AppClose の private state を `QUIT_REQUESTED` へ書き換えていた。

現在は fixture 自身が Store close や native delete を実行しない。
Storage の非同期 close-job と QThread の実帰還、Settings の exact worker の実帰還、
Emergency、adapter/executor、Speech/Playback は既存 owner が収束させる。
`ProductComposition.finalize_qt()` が Storage QThread を owner thread で disposal し、
Startup/product の detach、window/control/root の native cleanup を担当する。
fixture は結果を観測し、失敗や watchdog を native 破棄の許可に変えない。
複数 graph は生成と逆の順で閉じ、共有 QApplication の quit 観測先を exact graph へ結び直す。

fixture が注入する fake audio output QObject は AudioPlayer の子にする。
外部注入した native の cleanup 責任を Python GC の時期へ残さない。

## 観測する事実

生成後と teardown 開始時に graph roots、その時点の QObject 子孫、全 Store QThread を保持する。
各 native の affinity と `destroyed` の実行 thread を確認する。
`destroyed` 接続は `DirectConnection` とし、queued 配送先の thread を破棄 thread と誤認しない。
全捕捉 native の invalid 化と destroyed 件数の一致を確認する。
通常使用中に置換される UI 子は AppClose 前にも破棄できるが、graph roots／Store QThread の
destroyed 時には Settings／Storage／close-job／Emergency／adapter の帰還条件を再観測する。
Settings の Future 完了だけ、Storage の SQL close だけ、adapter の論理終了だけでは代用しない。

これは捕捉した graph の native と正式 owner の観測であり、OS 全体の QObject inventory ではない。
worker 内で生成・破棄する QSettings 等の寿命は既存 worker の責任を維持する。

未送信 editor を保持する二つのテストは、元の保持 assertion の後に明示的に入力欄を編集する。
draft 保持テストは、元の assertion の後に predecessor の終了を待ち、明示的に draft を送信する。
fixture 自身は本文破棄、draft の自動送信、ack の代行、UNKNOWN の書換えを行わない。
同じ fixture を共有する Recovery P1 の7ケースも、保持 assertion の後に明示編集で
未送信 editor を終了する。復旧copyの disposition／同意は変更しない。
共有利用先の Admission Queue／Recovery Completion／Recovery P1 も回帰対象に含める。

## 回帰と再現

`tests/test_startup_fixture_cleanup.py` は実 Settings worker と Storage QThread の run 末尾を
Event gate で保持する。body/queue 処理後にも GUI が5 tick進み、window／QThread が残り、
quit せず、gate 解除後の実帰還を待って終了することを確認する。
同じ graph の二重 cleanup、破棄後の queued progress、二つの同時 live graph、
fixture watchdog 例外後の native 保持と同一 graph の終了再開も検証する。
既存 timeout、assertion、GC 設定は緩和しない。新しい固定 sleep は追加しない。

```powershell
.\.venv\Scripts\python.exe -B -X faulthandler -m pytest `
  tests/test_startup_fixture_cleanup.py tests/test_persistent_startup.py `
  -p no:cacheprovider --basetemp outputs/<実行ごとに新規の短いpath>
```

2026-10-15 の修正前比較は、前回独立レビューの `revision_runner.py`、`startup_limit.py`、
`controlled_teardown` と `REVIEW_STARTUP_LIMIT=1` を再利用した隔離 process で行った。
Startup 先頭一件＋TTS前半の31 node順序で直接破棄は2/2が `0xC0000005`、
正式 AppClose を先に行う対照は31 PASS／exit 0だった。
直接破棄の両回には abort 前の TTS assertion／teardown error もあり、成功扱いにしない。
修正後の同じ順序、逆順、反復順序、関連回帰、local commit 後の exact HEAD 全件の
実行ログ・終了コード・監査は `outputs/qt-fixture-20261015/` に別名で保存する。
既存レビュー成果物は変更しない。

この対照は fixture の終了経路と障害の関連を示すが、faulting pointer と真の破棄起点を
特定するものではない。前回の `Qt6Core.dll + 0xB2FF8 / QEventLoop::exec + 0x28` は
観測位置であり、根因とは断定しない。native dump を伴う根因特定と、今回の再現順序の
解消／全件通過は別の判定として報告する。
実 API／GPU／実 Irodori-TTS smoke と default persistence 有効化は対象外とする。
