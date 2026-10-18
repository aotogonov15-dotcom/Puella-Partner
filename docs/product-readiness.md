# 製品準備状況と Runtime 安定性

2026-10-14、調査 baseline は `0ac024768799a155a605901915d8d9a761eddc1c`。
ADR-0001〜0007、[architecture](architecture.md)、[Product Composition](product-composition.md)、
[Persistent Startup](persistent-startup.md)、[B1/R3](unsaved-data-protection.md)、
[Emergency Recovery](emergency-recovery.md)、[Recovery Completion](recovery-completion.md) が契約の正本。
本書は製品の接続状況・今回の検証・次の作業を記す。通常起動の default persistence は変更していない。

## 機能棚卸し

| 機能 | 実装・接続・利用範囲 | 確認範囲と残り |
|---|---|---|
| 起動・MainWindow・ChatPanel・立ち絵 | legacy と明示 `--persistent` の両方に接続 | 実 Qt event loop、offscreen と Windows platform で fake smoke。デスクトップ操作の長時間実利用は未検証 |
| Character 選択 | 設定 JSON の catalogue をメニューから選択。音声/テキストのみを明示選択 | 重複 ID は全候補を無効化。アプリ内 Character 作成/編集 UI は未実装。JSON loader は作成 UI ではない |
| メイン Conversation | persistent の初回は明示作成。Settings の exact store/Character 対応を使い再開 | 二重 create、UNKNOWN、対応情報欠損を回帰確認。別 Conversation 自動生成/自動 main 昇格をしない |
| サブ Conversation | 同じ Character の既存 ID を明示指定して開く。Settings の main 対応は変えない | lower-level C1B create は実装済み。サブ作成/一覧 UI は未実装 |
| LLM・context | legacy は今回の入力と instructions。persistent は initial COMMIT 後の immutable snapshot を `stream_snapshot_with_metrics` へ渡す | original history から recent-pairs-v1、最大12成功 pair を構築。複数往復/別 process 再開は fake provider。実 OpenAI は今回未実行 |
| Speech/TTS/Playback | legacy は streaming chunk、persistent は canonical final 描画後の final-only Speech。Session/Runtime/source/WAV owner に接続 | real TtsService/QProcess + fake JSONL worker、real AudioPlayer + fake media で保存と再生完了を確認。実 GPU/TTS/音質/音切れは未検証 |
| LoRA・Session 切替 | Character の zero-or-one LoRA を Runtime に固定。別 Character は既存 retirement と再準備。同一 Character の main/sub は有効 Session/Runtime を維持 | 既存隔離 voice-switch probe で identity/LoRA と旧 callback fence を確認。実 LoRA model の適用結果は未検証 |
| Windows Storage/Settings | persistent のみ。Local data namespace の検証、単一 Storage owner、QSettings 専用 worker/排他/readback | temporary SQLite/INI、owner 競合、実 SQLite 読取障害、破損/欠損/形式不正、typed permission injection。実ユーザー保存先の ACL 障害は未検証 |
| 4起動先・画面遷移 | persistent の home（初期値）/前回 Character main/前回 Conversation/Character 選択 | Settings roundtrip、main/sub、未成立/欠損参照、Navigation 再入・late completion・表示確認・再試行を回帰確認。自動再開はテキストのみ |
| Input Admission/B1/R3 | persistent の editor/receipt/revision、held/draft、元保存先固定、未保存本文の確認/copy/export、close 開始前の継続 | 保存待ち・FAILED・UNKNOWN・再入・終了後 late 入力を隔離確認。export/退避を通常保存成功や退出同意に変換しない |
| Emergency/Recovery Completion | persistent の private checkpoint、inventory/send lease、限定 SQL、disposition/readback/exact handoff、明示復旧/断念/rescan/C1AX/30日整理 | 既存製品・別 process 回帰を実行。PENDING 断念の同一起動 gate と次回限定 interruption を維持。一般 B1 marker/R5/DB 全体修復は未実装 |
| AppClose/Qt native lifetime | persistent は Storage/Settings/executor/runtime/file job/callback を barrier に含め、GUI thread で明示 native 破棄後に quit | 実 user closeEvent→app.exec() 帰還、destroyed thread/validity、開始失敗と return loss。永久障害時の必ず終了する policy と終了開始後の再開は提供しない |
| legacy default | 引数なしは `_compose_application`、保存 owner/startup/recovery を生成しない | 今回も維持。legacy の通常送信は可能だが永続保存は無効。persistent の owner-thread finalizer と同じ保証があるとは扱わない |
| その他 | R2 削除 UI、main 付替え、一般 B1/R5、長期記憶、Live2D、音声履歴/WAV retention は未実装 | 今回 scope 外。設計記載や primitive の存在を製品 UI の実装済み証明にしない |

## 今回の修正と再現

1. `PersistentStartup` 内の `SettingsWorker` constructor が thread を開始してから例外を返すと、
   factory が window を返せず、起動エラー UI と通常 AppClose への入口が失われていた。
   開始前の例外と開始後の return loss の両方を隔離 process で RED にした。
   `autostart=False` で exact worker と close guard を先に保持し、完成した GUI graph の `start()` で一度だけ開始する。
   失敗時は送信を閉じて日本語のエラーを表示し、同じ worker の物理帰還を AppClose が待つ。
   worker を再生成/二重開始しない。従来の単独 constructor は既定で即時開始を維持する。
2. `ConversationStore.start()` は実 `QThread.start()` 後の例外を未起動と扱い、動作中の
   thread に `_physical_closed=True` と synthetic 失敗 Future を設定していた。
   実 thread を discovery gate で保持し、この偽終了を RED にした。
   native `isRunning`/`isFinished` の正の lifecycle evidence がある場合は exact owner/Future を保持し、
   既存 Storage run/settlement/close が結果と実帰還を確定する。新しい start を行わない。
   この観測は SQLite 成功、close、排他解放の証拠には使わない。

初回の評価では全 graph rollback が残条件だった。2026-10-15 の独立レビュー P1-A/P1-B を受け、
C1AX の全 Settings record と構築前からの ProductComposition custody/partial/full rollback を
[Startup custody](startup-custody.md)に追加した。独立再レビュー前に default 切替へ進めない。

## 製品 E2E と視覚確認

[追加回帰](../tests/test_product_readiness.py) と [隔離 probe](../tests/product_readiness_probe.py) は、
実 MainWindow、実 `app.exec()`、temporary SQLite/INI、fake provider/JSONL TTS/media を使う。
初回 home で送信不可→Character 選択→可視の明示 main 作成 button→送信 button を3回操作する。
各回に正しい Conversation、0/1/2 pair の元本文 context、2/4/6行の表示、editor clear、
Speech/TTS/Playback 完了、SUCCEEDED 保存を確認する。
実 `window.close()` から通常 AppClose/Qt 破棄/物理帰還を経て別 process を起動し、
同じ main の6行を表示する。自動再開は provider/TTS を呼ばず、明示音声選択後の続きは3 pair と同じ保存先へ保存する。
Settings launch の開始前/開始後例外、native Storage start return loss、permission の失敗表示/送信不可/安全終了も確認する。

各 probe は別 Python thread の `gc.collect()` を繰り返し、正常終了後に window/startup/
Storage QThread/TTS/player/Session/orchestrator/AppClose/root の native validity と destroyed thread を確認する。
Event の gate、Owner observation、実 widget 可視性を同期条件とし、固定 sleep で成功を作らない。
watchdog/`os._exit` は隔離診断専用で、製品の退出 policy ではない。

初回作成画面と再開後の4往復表示を PNG で確認した。Windows platform でも synthetic 3往復、
保存・正常終了を smoke 確認した。offscreen の成功を Windows 実 audio/backend/model の確認とは扱わない。
ログ・PNG・DB は ignored `outputs/product-readiness/` の専用領域にあり、本文を tracked 文書へ転記しない。

性能の参考値（単発、fake、GC 負荷あり）: offscreen 初期 home 約196ms、送信入口の同期 call
約0.74〜1.24ms、最大 GUI tick 間隔約138ms。Windows platform は約408ms、約0.73〜1.35ms、
最大 tick 間隔約220ms。tick 値には強制 GC の GIL 負荷と native 描画を含む。実 API/TTS latency、
モデル準備時間、通常利用の percentile や性能保証を表す値ではない。

## 2026-10-18: 再起動後の Character 切替を含む製品 E2E

`test_full_fake_journey_restart_character_switch_and_return_to_original_main` は既存の
`product_readiness_probe.py`、Provider、FakeMediaPlayer、固定Fake JSONL workerを拡張して使う。
新しい製品Ownerや別E2E基盤は追加していない。実`app.exec()`とMainWindow、
`--persistent`と同じ`compose_persistent_application`へ一時SQLite/INIを明示注入する。
CLI引数解析、実ユーザーDB/HKCU、実API/GPU/TTS/mediaの評価とは区別する。

1. 初回homeから実Characterメニューの音声actionを操作し、可視の明示main作成buttonを押す。
   Aで3回送信し、Fake応答、保存、Speech/Playbackを経て`window.close()`で正常終了する。
2. 同じ専用保存先を別PIDで開く。Aの6行の履歴表示だけではprovider/TTSを呼ばない。
   メニューから音声を明示選択し、3 pairの元contextでAの同じmainへ継続送信する。
3. 実メニューでBを選び、初回mainを明示作成する。Bのcontextは0 pairで送信する。
   Aへ戻ると元mainの8行を表示し、Aだけの4 pairで続ける。最終表示は10行。
   全保存行のCharacter/Conversation別本文・応答・SUCCEEDEDを照合し、ConversationはA/B各1件とする。
4. 各Character切替で新Session/worker generationを確認し、旧SessionのRuntime retirementを待つ。
   音声結果のaccepted request、Runtime、prepared voiceを現在Sessionのexact bindingと照合する。
   Bの準備後とBのSpeech受理callback内で、実際に捕捉した旧provider delta callback、
   旧Speech interactionへのdelta、旧TTS successを再配送する。旧Chatはcancelledとして拒否され、
   表示・Speech受理件数・Playback開始件数を変えない。後続context/保存にも混入しない。
5. 再開後Aの最初と最後のFake mediaのnative破棄を保留する。切替時とAppClose中に5回の
   GUI tickを通じてsource責任、WAV file、registry未完責任が残ることを観測する。
   Fake gateを解放した後だけ切替/終了が進む。quit前にStorage/Settings/Runtime/Playback/WAVが
   回収され、生成WAVの削除、全対象QObjectのGUI thread破棄とGC thread帰還を確認する。

このE2Eで、最初の`QAction.menu()`操作後にGC負荷下でCharacterメニューが消える問題を再現した。
`_install_character_selection`でQMenu wrapperをWindowが保持する局所修正を加えた。
Qt parentageに加えてPython wrapperの寿命をWindowへ結び付ける変更であり、
Session/Input/Persistence/AppCloseのauthority・完了条件は変更しない。
probeのQt slot例外は失敗として保持し、Fake gateの解放後も既存close ownerへ終了を依頼する。
終了コード0だけでcallback中のassertion失敗を成功としない。

probeは実SDK/モデルimportと外部socket通信をaudit hookで拒否する。
既存18秒watchdog/30秒process上限、既存assertion、default persistence OFF、製品real worker拒否は維持する。
初期試行のwatchdog/失敗と修正後の結果はignored
`outputs/product-e2e-character-switch-20261018/`に別名で保持する。
本文はsynthetic fixtureだけであり、tracked文書へ会話本文を転記しない。

再現入口（`--basetemp`は毎回新しい専用pathを指定）:

```powershell
.\.venv\Scripts\python.exe -X faulthandler -m pytest tests/test_product_readiness.py tests/test_main.py -p no:cacheprovider --basetemp outputs/pcs-focused-new -q
```

実行記録は次のとおり。件数はrun単位で、重複を除いたcoverage件数ではない。

| run | 結果 |
|---|---|
| 開始baseline: 既存Product Readiness | 6 PASS、16.67秒 |
| focused-2: 新E2EとMain | 11 PASS、24.62秒 |
| menu negative control | wrapper保持だけを外すと実メニュー消失を検出。通常AppCloseでStorage/Settings/Fake process/WAV/Qtを回収 |
| related-persistence | 2,038 PASS、610.16秒。起動、Navigation、factory custody、Store/Settings寿命、Conversation、Input/Persistence、未保存本文、復旧を検証 |
| related-runtime（補強途中） | 1,465 PASS / 新規assertion 1 FAIL、632.49秒。既存Session/Chat/Speech/WAV/Playback/AppClose/Executor/TTS admission/TTS回帰はPASS |
| focused-final: 相関修正後の最終E2EとMain | 11 PASS、20.39秒。新しい一連E2Eと既存6件を含む。root物理帰還・Job active 0、host/観測エラー0 |

補強途中のFAILは、新規テストがRuntime ID単独の世界的一意性を要求した誤りである。
既存`tests/fixtures/fake_tts_worker.py`は固定のwire Runtime IDを返す。
現在Sessionとのexact binding照合と`(worker generation, Runtime ID)`の組で検証するよう修正した。
元FAIL/JUnit/host記録を保持し、既存assertion、時間上限、製品契約、Fake実装を変更していない。
関連2 runの外側Jobはどちらもroot物理帰還・active process 0、host/観測エラー0を確認した。
製品変更はこの2 runから最終focusedまで同一であり、補強テストの相関条件修正後は対象focusedを再実行した。
音声関連run全体を再実行したPASSとは区別する。自己レビューで未解決の新規blocking findingはない。

本Taskでは変更範囲に合わせたfocused/関連回帰を使用する。通し全件は未実行とし、
過去の全件TIMEOUT/FAIL、native abortとその原因未確定を今回のPASSで取り消さない。
Fakeの一連E2E成立を、実LLM/TTSの製品READYやdefault切替承認としない。
Astra Highの独立レビューではメニューwrapperの寿命、実UI入口、A/Bの保存identityと元context、
旧callbackの再入、media/WAV保留中の切替・quit拒否を実コードと回帰から確認すること。

### Exit-order P2 follow-up

Astra独立レビューはREQUEST_CHANGES。独立focusedの10 PASS / 1 FAILは、旧probeの
`close.is_closing and not store.observe().physically_closed`がStorage先行closeを拒否したもの。
ADR-0002とarchitectureの終了契約では、Storage closeとWAV/source回収は独立したbarrierであり、
Storage完了だけではquitできない。製品のStorage/AppClose policyに変更は加えていない。

probeの終了待機を次の観測へ修正した。

- 自然順序を許容し、Storageの完了/未完と独立して、close開始済み・quit未発生・Window保持・
  exact source/WAV責任保持を確認する。
- Storage先行では、既存participantのclose-job帰還とStorage physical closeを観測した後も、
  source/WAV保留中の5 GUI tickでquitしないことを確認する。
- WAV/source先行では、同じclose-job threadのStore.close entryだけをEventで保留する。
  source/WAVの実回収後もStorage/close-job未完の5 GUI tickでquitせず、gate解放後に正常終了する。
  ownerの状態を直接書き換えず、固定sleepや既存timeoutの延長を使用しない。
- 実`app.quit()`呼出し直前と`aboutToQuit`で、Storage/Settings、保存participant、Chat、Speech、
  queue/player、TTS/Session/activation、WAV/registry、GUI native破棄の完了を別途確認する。
  外側Jobのroot帰還/active=0は隔離回収の証拠であり、この内部終了証拠の代用にしない。
- negative controlはAppCloseの最終barrierを無条件quitへ置換し、各pending状態で呼び出す。
  同じquit assertionと正常E2E oracleがこの退行を拒否することを確認する。
  失敗snapshot/callback errorを保持したまま、Fake gateと元methodを戻し、既存AppCloseで回収する。
  回収後の正常quitを、退行側の早期quit成功として数えない。

自然/Storage先行/WAV先行の各ケースで、同じ別process再開・A→B→A E2E、3/0/4 pair context、
Conversation identity/本文分離、旧callback拒否の検証を継続する。記録は専用のignored
`outputs/pe2p2/`、短い一時rootは`outputs/p2-*`に分離した。
修正前assertionの決定的再現は期待したFAILを捕捉し、通常AppCloseで回収した診断であり、
修正前E2EのPASSとして扱わない。初回修正後focusedは15 PASS（52.38秒）、Job active=0。
最終候補はfocused matrixを含む関連回帰619 PASS（183.95秒）。Storage/AppClose、Input終了、
実Qt寿命、Speech/WAV/Playback、TTS shutdown frame、executor帰還を検証した。
両runともroot物理帰還、Job active=0、host/観測エラー0。source/WAV pendingとStorage pendingの
negative controlは各1ケースで拒否snapshotを保持し、その後の通常AppClose回収を別に確認した。

Astra High向けfocused再レビューhandoff: P2修正候補として提出可。自己レビューで新規blockingは未検出。
`test_full_fake_journey_restart_character_switch_and_return_to_original_main`の3順序と
`test_quit_oracle_detects_early_app_close_regression_and_recovers`の2退行注入を重点確認すること。
Storage close-job帰還とsource/WAV未完の独立性、実quit境界のowner証拠、拒否後回収と外側Jobの区別を
確認する。製品code/終了policyの変更はない。全件通し・旧音声batch全面再実行は未実施。

以前の音声batch 1,465 PASS / 1 FAIL、Astra独立10 PASS / 1 FAIL、長いtemp pathの
manifest作成失敗/watchdog、旧Qt native abort/TIMEOUTなどの記録は保持する。
今回のfocused/分割回帰で過去FAILを消さず、連続全件PASSや実LLM/TTS READYへ昇格しない。

## Qt native abort の評価

過去の `outputs/pytest-full-qt-diagnostic.log` では `Fatal Python error: Aborted` と access violation があり、
Python stack は GUI の fixture `Future.result()` と Storage thread の queue wait を示す。
Qt object の native destruction stack/対象 pointer はなく、この stack だけで犯人 owner は決められない。
[Bridge の寿命調査](ui-speech-bridge.md#qt寿命管理の確認範囲と製品composition) には、旧 close-only fixture の
循環参照が worker GC で QWidget を破棄する hazard と、owner-thread DeferredDelete の回避結果が残る。
元 abort の再現・因果関係は未確定と明記されている。

今回の launch failure/return loss は独立した lifecycle regression を再現・修正した。
修正後の GC/Storage/Settings/QProcess/AppClose overlap で対象 native の GUI thread 破棄を確認した。
「worker が並行しているだけで必ず abort」「正常閉鎖の対象 object が今回 worker GC で破棄される」
という仮説はこの条件では支持されなかった。全テスト順序、既存 fixture の残存 native、legacy graph、
別 timing/Qt backend の native crash はこれだけで排除できない。元 abort の root cause は未確定。

再発時は exact SHA、pytest node/order、Python/PySide6/platform、thread ID、destroyed owner ID と生成 thread、
body-free worker/callback/close generation を記録する。Windows crash dump と native debugger で abort の
native stack/対象 QObject/QThread/QProcess を照合し、同じ順序の prefix→個別 subprocess で絞る。
GC 無効化、assertion 緩和、sleep/timeout 拡大を解決策にしない。

## default persistence 切替の残条件と次 Task

現段階は **PARTIAL**。明示 persistent 経路の正常・回復可能な条件の接続は検証できたが、
startup custody 修正の独立再レビュー、元 native abort、実 API/TTS/実ユーザー設定 smoke が残る。default 切替は実施していない。

| 切替対象/条件 | 次 Task の具体的な作業・合格条件 |
|---|---|
| 独立審査 | Astra High が launch failure、native evidence と物理帰還、既存 ADR/recovery/send lease を実コードから確認。blocking finding を解消 |
| factory 途中失敗 | [Startup custody](startup-custody.md) の41境界、partial/full rollback とC1AX帰還を独立再レビュー。未確定なら送信/quitを閉じる |
| 起動 route | `app.main.main()` の factory 選択を将来切り替える。初期 home、既存4設定、新規/既存 DB、wrong store/main 欠損/PENDING/corrupt/permission を同一 route で検証。失敗時の legacy fallback/別 Conversation 作成を禁止 |
| 送信と保存 | ProductPersistence/Input/Binding を唯一の通常送信経路にし、initial/terminal の exact 保存先、READY/view/inventory/admission を維持。既存通常経路が重複実行されないことを CLI integration から確認 |
| LLM/Speech | 明示経路の original snapshot と final-only Speech を維持。実 API、実 TTS/GPU/LoRA、実 QMediaPlayer は次の明示承認付き smoke。中断/Session 切替/再起動/終了を含める |
| 復旧と終了 UX | UNKNOWN retry 禁止、限定 SQL、partial file/disposition、明示復旧/断念、次回 interruption、gate 再確認、AppClose 未帰還の可視状態を維持。permanent failure の bounded exit が必要なら別設計判断 |
| 互換性 | settings-v1 と DB schema-v1 を変更せず、既存 root/registry/Character ID/VoiceProfile/inline voice を検証。legacy のメモリ会話は移行用データではない。対応情報欠損時の自動 main 選定をしない |
| 段階導入 | 現行 opt-in→承認付き実機 smoke→独立レビュー→別 Task で default route 切替。運用 rollback は次回起動の明示 mode 選択として扱い、失敗した persistent session 中に legacy へ転換しない |
| 最終判定 | exact HEAD 全件 pytest と Windows platform E2E、保護対象/remote/Usage を記録。skip/known flaky/abort と新規回帰を分ける。実 API/TTS 未実行の結果を実機合格へ昇格しない |

## 検証コマンドと Review Handoff

以下の開始状態・件数は2026-10-14の初回起動修正の記録。
2026-10-15のP1×2 follow-upはHEAD `fda8ffb`から開始し、main/origin/mainは`0ac0247`を維持した。
原因、41境界の追加回帰、今回のnative abort follow-upは[Startup custody](startup-custody.md)を参照する。

開始状態は main/HEAD/origin/main/merge-base が baseline に一致し、tracked 差分なし。
保護対象 `scripts/phase_d_prepare_local_manifest.py` の SHA-256 は
`CB72D09DFCC8F69AD0EEBD0C559BCDE2BD473AA885E67A631B8B8CB9787F5604`。
feature branch は `codex/product-readiness-runtime-stability`。既存 pytest cache/ACL は変更していない。
upstream、実 API/GPU/TTS/LoRA 学習、実ユーザー DB へ書き込まず、merge/push/rebase/branch 削除は行わない。

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_product_readiness.py -p no:cacheprovider --basetemp outputs/product-readiness/focused -q
.\.venv\Scripts\python.exe -X faulthandler -m pytest tests -p no:cacheprovider --basetemp outputs/product-readiness/exact-head -vv -ra
```

修正前の launch 3ケースは RED。修正後 focused は native 未起動拒否も含む6件 PASS（13.68秒）。
既存 process baseline は65件 PASS。関連回帰は509 PASS/2 SKIP/1 FAIL（380.13秒）。
FAIL は fixed Windows root の読取テストで、sandbox の Qt GenericDataLocation が通常 Local ではなく
`Packages/sandbox/AC` になるため既存 fail-closed 検査が拒否したもの。同じ単独テストは sandbox で再現し、
通常環境で1件 PASS。production root の検査や assertion は変更していない。
最終 exact HEAD の全件は通常 Windows 環境で実行し、件数・failure/skip/abort・SHA・終了 Usage を
最終実行ログとタスク最終報告で記録する。
既知 Clipboard、TTS の250ms条件、long path、元 abort の assertion/timeout は変更していない。

Astra High への判定依頼: **独立レビュー可、default 切替承認は保留**。
検証点は deferred Settings launch 前の guard custody、開始後例外の同じ Thread と物理帰還、
QThread native lifecycle の正の evidence と `_physical_closed`/Future の分離、初回/反復/再開の
exact context/保存先/描画/Speech、および既存 Navigation/Recovery/AppClose 契約の回帰。
回帰入口は `test_product_readiness.py`、`test_storage_settings_lifetime.py`、
`test_persistent_startup*.py`、`test_recovery_completion.py`、`test_recovery_p1.py`、
`test_product_composition*.py` と全件 pytest。全 composition failure cleanup の追加修正は独立再レビュー待ち。未解決は元 native abort、
実 API/TTS/ユーザー環境 smoke。今回の限定修正が過去 abort の原因修正であるとは判定しないこと。
