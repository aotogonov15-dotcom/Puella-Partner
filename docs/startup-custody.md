# Startup custody と factory 失敗の回収

2026-10-15 の Product Readiness P1-A/P1-B 是正。
baseline は `fda8ffbbb159da20ec7200c3a150dcc94e7d350c`、main は `0ac0247`。
ADR-0001〜0007、Storage/Settings/C1AX/AppClose/Qt owner-thread の契約は維持する。
保存の論理責任、SQL owner、Recovery Write Authority、schema、default persistence を変更しない。

## 再現した原因

P1-A: `ProductPersistence.replace_closed_store()` は、稼働する SettingsWorker を constructor
の戻り値から初めて保持していた。開始後例外では pending handoff 自体が未公開となり、
Emergency の completion 再配送が別 worker を作った。Startup と close guard が新しい worker
だけを追跡し、元 worker が帰還前でも AppClose が完了した。

P1-B: `compose_persistent_application()` は MainWindow/Composition の構築前に Storage を開始し、
構築例外時に close 責任を保持する root がなかった。`OPENAI_REASONING_EFFORT=high` の
実設定検証エラーで `OpenAIChatServiceError` が出た後、自然終了コード `0xC0000409` を確認した。
正しく Store close/dispose を行う対照は終了コード1だった。実 API は呼んでいない。

## 共通の保持・開始・引継ぎ

既存 ProductComposition が factory の構築中から Store、runtime、各 QObject の強参照を保持する。
QObject は `__new__` で割り当てて保持してから `__init__` を呼ぶ。constructor の return loss
でも同じ wrapper を見失わない。これは SQL/保存 Owner の追加ではなく既存 composition の寿命責任。
構築中は MainWindow/実 editor/Character menu の通常 admission を閉じ、construction frame を
既存 Chat/AppClose barrier に含める。未保存本文は cleanup の許可にしない。

Storage の `prepare_qt_resources()` は GUI owner thread で wrapper を確保するだけ。
filesystem/SQL/排他/bootstrap、READY、provider/write authority を作らない。
native constructor 自体も呼出し前に exact slot を保持する。未開始の構築失敗は、実行 frame が
存在しないことと native validity を確認して回収する。正式 `start()` 後の帰還証明には使わない。
MainWindow/Composition/Startup/close guard と start callback の保持が完了してから Storage を開始する。
Emergency の初期 scan 登録/capture/advance も完成 graph への引継ぎ境界まで延期する。
構築 callback が明示的に file worker を開始した場合は、partial rollback も実帰還を待つ。
成功時は従来の非同期製品経路へ進む。
公開 `compose_application` は引き続き caller-started 専用 Store を要求する。

Settings は ProductPersistence の `prepare_settings_worker()` を初回と C1AX が共用する。
exact worker を constructor 前に既存 product record へ公開し、`autostart=False` で初期化、
同じ record の close guard を登録、正式 Startup/hand-off へ移管してから一度だけ開始する。
constructor/guard/開始例外でも record を保持し、close は全 record の受付を閉じる。
Startup の settled は current worker 一個だけでなく全 record の `physically_closed` を確認する。
Settings は Python Thread、Storage は QThread、QSettings はその worker 内で構築・破棄する。
Future/論理完了/開始の戻り値を実 thread 帰還や Qt native cleanup の証拠にしない。

C1AX は pending handoff を constructor より先に保持し、replacement を既存 core の Store 集合へ
登録する。受付済み completion の再配送は同じ record/worker/guard へ合流する。
Emergency の二重 retry は同じ retirement に合流し、close 再入後は新しい Storage を開始しない。
旧 Settings/Store の実帰還後にだけ次の worker を生成する。constructor が完了しなかった
record は失敗状態と原責任を保持し、新規 worker で暗黙再実行しない。安全終了/再起動を利用できる。
開始後 return loss からの次の明示 C1AX は、元 thread の実帰還を retirement job が待ってから進む。

## 構築失敗と例外境界

| 境界 | 回収・証拠 |
|---|---|
| wrapper/Runtime/MainWindow/Root bind/Startup の構築前後 | exact QObject の参照を先に保持。未開始 resource を確認し、同じ GUI thread で native を回収 |
| Settings constructor、guard 登録前後 | 全 Settings record を保持。未開始なら close、開始済みなら実帰還まで barrier を閉じる |
| Store start 後、start callback/初期 scan の return loss | 完成した正式 AppClose が既存 Input/Core/Storage/runtime/file/callback barrier を駆動 |
| caller-started Store を使う低水準 factory の例外 | 同じ physical close-job protocol を再利用し、GUI 外の close API と Python thread/QThread 帰還を確認 |
| cleanup API/native destruction の return loss | 同じ close-job または wrapper validity から回収。未帰還処理を再開始せず、完了した cleanup の再配送/再確認だけを行う |
| AppClose/close callback 再入 | construction frame が終わるまで quit/native 破棄を許可しない。終了開始後の新規 start を拒否 |

失敗した factory は GUI thread の nested QEventLoop で既存 progress と cleanup-only timer を
配送する。GUI で Storage join/SQL/fsync を行わない。constructor の callback frames が帰還し、
Settings、close API wrapper、Storage QThread、runtime が実帰還した後に native を回収する。
完成 graph の AppClose は最終 barrier/native cleanup の後、factory failure completion へ通知する。
factory caller が元の例外を再送出するため、QApplication.quit を先に呼んだり成功へ変換したりしない。
partial graph の rollback も同じ close-job の外側帰還証拠を使い、破棄前後に保護本文/Store/worker を再確認する。

設定値は修正しない。legacy fallback、新 Conversation 自動作成、UNKNOWN write retry、GC 頼みの
回収、terminate/強制 worker 破棄、timeout 退出は追加しない。永久 I/O/不明 acceptance/未解決本文では
custody と blocker を保持する。bounded exit を保証する設計ではない。

## 検証・独立再レビュー

Astra の原資料は `outputs/review-runtime-20261015/retry_custody_probe.py` と `boundary_probe.py`。
修正前 exact HEAD で両 P1 と exit `0xC0000409`、対照 exit 1 を再確認した。
原資料は変更していない。設定エラーの同じ自然終了 probe は修正後 exit 1。
callback/gate が終了後にしか解除されない原 retry probe の停止条件は、修正後の安全な待機では
完了しないため、gate 解除と実帰還確認を含む [隔離回帰](../tests/startup_custody_probe.py) へ取り込んだ。

[test_startup_custody.py](../tests/test_startup_custody.py) は41境界を実 Qt event loop/processで検証する。
設定値/catalogueエラー、開始済み Store、MainWindow/Product/close/guard/Startup/bind/wrapper/runtime 構築前後、
MainWindowを包む関数factoryのreturn loss（prepared/started Store両方）、
Store start 後の例外、構築中 file worker、close 再入、cleanup return loss、C1AX worker 同一性と全 native validity/
destroyed thread を確認する。factory 例外の自然 exit は1、正常 AppClose は0。
Event で worker の run tail を保持し、5回の GUI progress と「帰還前は破棄しない」を確認してから
解除する。固定 sleep で race を隠さず、元 worker 実帰還後の明示 retry による第3 worker 生成も確認する。
watchdog/`os._exit` は隔離診断専用で製品退出 policy ではない。

既存 Product E2E、Recovery Completion、Navigation、Input/Bridge/Speech、Storage/Settings、
AppClose/legacy と最終 exact HEAD 全件 pytest を実行する。件数/SHA/Usage はタスク最終報告と
ignored `outputs/startup-custody-p1/` の実行ログへ記録する。実 API/GPU/TTS/ユーザー DB は実行対象外。

Astra High Review Handoff: **P1×2の再レビューへ提出可、default persistence は disabled**。
重点は constructor 前の slot、全 Settings record の guard/帰還、C1AX notification 再配送/二重 retry/
shutdown 再入、prepared と started の分離、partial/full rollback の帰還証拠、native owner thread、
原例外/自然終了コードの保持。過去の散発的 native abort と今回の factory 異常終了が同根である
証拠はない。前者の native dump/再現条件を確定する follow-up は維持する。

今回の関連テスト連続実行でも、既存
`test_app_close_converges_after_reentrant_nonphysical_runtime_loss_exit` の event wait 中に
access violation (`0xC0000005`) が一度発生した。単独実行はPASS。
cfeb8f0の全件2回が既存TTS F7 signal wait中に同コードで停止した。
独立TTS回帰416件はPASS。native dump/対象pointerの同定は未解決。
これは設定例外時の `0xC0000409` の直接再現と区別し、全件再実行のPASSで原因解決とはしない。

自己probeでMainWindowを生成後に例外を返す関数factoryからWindow nativeが残る境界も確認した。
既存root.windowの強参照に加え、MainWindow自身がQt初期化直後に同じRootのcleanup inventoryへ
登録する。constructorとfactory両方の参照をidentityで合流させ、native回収をGCへ委ねない。
構築中のC1AXが未開始file actorへretirement jobを受理させるとrollbackが待機し続けた。
未開始actorはenqueueを拒否し、formal handoff前のuser操作を受付にしない。
