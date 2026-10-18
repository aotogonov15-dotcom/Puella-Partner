# 製品TTS workerの起動前 admission

2026-10-18。通常製品の未承認real workerを起動前に拒否する。
SilentCipher checkpointの利用許諾はUNKNOWN。実workerの許可分岐は追加しない。

## 配置と起動入口

`TtsService._worker_launch_admitted()` が、その時点の固定Fake構成を確認する。
デフォルト、未知、不正、欠落構成は拒否する。例外も拒否として扱い、例外本文を公開しない。

| 入口／境界 | 検査と副作用の順序 |
|---|---|
| `preload()` / `preload_character_session()` | pending/READY再利用を返す前、出力directory作成前に検査。Session開始・character activationもこの入口を使用する。 |
| cold / warm `generate()` | reference変更通知、出力directory、Registry初期化、WAV予約より前に検査。directory作成入口でも再検査する。 |
| `claim_character()` / `prepare_voice()` | 既存typed failureで拒否し、request登録／dispatchへ進めない。 |
| `_pump_queue()` | 再利用／再起動を選ぶ前に検査。拒否時は既存の凍結failure cohortを使用する。 |
| `_start_process()` | 入場時、binding invalidationの同期callback後、generation割当前に再検査する。 |
| 最終start | QProcessの実program/arguments/CWD/environmentと構成を照合。既存exact authorityの`process-start` commit内でも再検査し、callback中の設定変更を閉じる。 |
| `_send_active_request()` | request送信入口と既存`wire-send` commitで再検査。停止用shutdown通信は既存cleanup責任として継続する。 |

製品QProcessの実startは一箇所。エラー／cancel後の再入・restartも同じqueue/startを通る。
Stage B診断、Stage C同期診断は製品の起動入口ではなく、既存の独立した拒否／帰還契約を維持する。
新しいRuntime facade、Adapter、protocol実装、real enable flagは追加しない。

## 明示Fakeの認定

`TtsFakeWorkerLaunch` はコード側の限定recipeで、通常の環境変数／character設定からは作らない。
`contract_tests()` は既存`tests/fixtures/fake_tts_worker.py`、`isolated_smoke()` は既存
`app/smoke/worker_bootstrap.py --fake`だけを選ぶ。interpreter／任意entrypointを指定するAPIはない。
実行Pythonは現在の`sys.executable`、引数は`-I -B -S`付きの固定source、CWDも固定する。
Smokeの環境は既存`SmokePaths`が準備した値のimmutable snapshotと照合する。
契約testのFakeはstdlibのみを使用し、Python環境変数とsite hooksは起動flagで無効にする。

TtsServiceにはrecipe objectの明示注入と全launch構成の一致が必要。
同じ引数だけ、環境のfake指定、任意Python、`WorkerLaunch`の手作りだけでは許可されない。
recipeが存在しても実worker commandへ差替えれば拒否する。判定結果は保存／再利用しない。
既存Fake composition/fixtureをこのrecipeへ接続した。部分起動・start return loss・cleanupの
所有権実装を別ownerへ移していない。

信頼境界はfirst-party repository sourceと実行中のPythonである。敵対的なPythonコード、
interpreter／sourceの差替え、native DLL/I/O、path TOCTOUを完全隔離するsandboxではない。

## failure・receipt・UI

拒否は`worker_not_admitted`の既存`TtsPreloadFailure` / `TtsFailure`等で返す。
公開文言は固定し、秘密、内部path、例外本文を表示しない。
pre-registration拒否は既存canonical receiptで未割当を証明し、架空のgenerationやfinished通知を作らない。
既存workerに割当済みなら、そのgeneration／physical pendingを未割当に上書きしない。
許可されたFakeのallocation後の失効には、既存のdenied-start finalizerを使用する。
process-start commit済みのworkerでdispatchを拒否した場合も、既存force-stopと帰還責任を保持する。

CharacterSessionManagerとOrchestratorの既存failure handoffを使用する。
MainWindowは同期cleanup後のcoordinatorの最新snapshotを読み、対象character名と固定理由をstatus barへ表示する。
遅延・重複failureや古いsnapshotから新activationの表示を上書きしない。次の選択で自分の旧通知だけを解除する。
READY／claim／neutral prepare／Playbackは拒否されたpreloadから開始しない。
text-only再選択と正常なassistant本文、default persistence OFFは維持する。

## 検証と残存事項

GPU-freeの反例・最終結果・commit判断・独立review handoffは
[検証記録](product-tts-admission-verification.md)を参照する。
既知Qt native abort、cross-process timeout、歴史的Stage B分類FAIL、Emergency Recovery FAIL、
全件TIMEOUTは未解決のまま。QProcess帰還を全descendantのexact帰還へ読み替えない。
実Runtime互換性、SilentCipher許諾、実GPU／TTS／Playback／APIは検証していない。
