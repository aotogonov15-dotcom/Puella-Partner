# Qt fixture の終了責任

`tests/test_persistent_startup.py` の `startup_product` は、実 MainWindow、
Storage QThread、Settings worker、Emergency file worker を作る。
fixture も `close.request_close()` から正式 AppClose を実行し、
`root.qt_disposed` と quit の一回の呼出しまで同じ graph を保持する。
production の Startup／Storage／Settings／Speech／Playback／AppClose 契約は変更しない。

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
