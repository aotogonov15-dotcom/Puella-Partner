# Windows Native REQUEST診断（Offline限定）

基準は`1fc41bc`。対象は`test_native_failure_timeout_and_protocol_close_without_restart`の
固定Fake 4条件だけ。過去REQUEST FAILの原因はUNKNOWNで、timeoutや製品動作の修正ではない。
実runtime/Worker/GPU/資産/APIは使わず、RealTTS NO-GO、source/実issuer CLOSEDを維持する。
2026-10-17版の独立方針文書は検索範囲で見つからず、実在AGENTS.mdとarchitecture/所有権契約を参照した。

## 保存と相関

既存`run_native_isolated_tests.py`がfresh Evidence rootごとにUUIDのrun IDを発行する。
`request-diagnostic-context.json`と`runs.json`が同じIDを持ち、試験内の
`request-diagnostics.json`に同じIDとpytest process PIDを保存する。別Hostや環境変数を追加しない。
このID/JSONは診断の相関用で、実Launch認可や資産認可ではない。
codeは`TtsService.generation_failed`から観測し、sourceはその時点のhandler contextである。
sourceを根本原因やWorker内部の実行証明へ読み替えない。取得不能な値はUNKNOWNにする。

| イベント | 記録する事実 |
| --- | --- |
| case / request-call | case番号、固定scenario、公開generate呼出し直前。受付成功とは別。 |
| process-started / send | callback入口での実active request種別、Worker lifecycle/generation、closing/forced-stop。 |
| timer-arm-call / timer-arm-return | 同じtimer ID、役割、元startの引数/interval、active状態。元startへ一回委譲。 |
| timer-fire / timeout-handler | 元Qt callback入口とTtsService timeout handler入口を別々に記録。再arm/先送りなし。 |
| failure-entry / failure-signal | terminal処理入口とsignalの実code/phase。activeが消えていればNONEとし、前のphaseで補完しない。 |
| protocol / process-error / process-exit / response | 実際に通ったhandler context。process exitは整数codeだけ。response payloadは参照・保存しない。 |
| marker / assertion | 親stderr callbackでREQUEST部分文字列を観測した時刻、元assertionの条件値。 |
| owner | 既存poll後のimmutable Native snapshot。追加poll/ACK/停止/解放はしない。 |
| case-end | 既存service_factory teardown後のmarker/assertion観測状態。 |

各イベントは親pytestの単調時計`observed_parent_ns`、同一process内のorder/thread IDを持つ。
timer-arm-call/returnは元startの前後の観測点であり、追加timerや新しいdeadlineではない。
Workerの出力時刻、Native owner内部の事象発生時刻、外側Hostの時計とは無補正で混ぜない。
同じtickの時刻が等しくてもorderでcallback観測順序を区別する。

## stderrと帰還の判定

Fakeの`REQUEST:`は受信記録で、実Irodori WorkerのACKではない。元Fakeの出力位置/flushと
元testの`assert 'REQUEST:' in ''.join(stderr)`は維持する。本文やJSONを解析して記録しない。
observerは一致済みprefixの整数だけを保持する。`late_missing_marker=true`は元assertion条件が
falseだった後に実際の親stderr通知を観測した場合だけで、後着の推測や追加回収waitはしない。
assertion時に既にマーカーがあった場合、その後の別markerを欠落回復と呼ばない。

owner記録ではtree/direct return、stdout/stderr EOF、owner cleanup、thread return、evidence、
delivery pending、sequence/acknowledged、completeを分ける。snapshot ACKとWorkerの正常shutdown ACKは別。
後者は既存TtsServiceの`shutdown_ack_observed`で観測する。falseは正常ACKの証明ではない。
外側Hostのexit/physical_return/Job activeは、既存Host帰還後にrunnerがhost欄へ追記する。
pytest exitが非zeroでも、元の失敗判定を行う前にこの追記を試みる。Host Job0で内側のfalse/UNKNOWNを
trueに変更しない。Host追記不能やrun ID不一致はUNKNOWNにし、既存Host判定は変更しない。
hard abortやHost強制終了でfixture teardownに到達しなければ、現在caseのメモリ内記録を
保存できない場合がある。過去caseの記録やHost帰還で補完せず、そのcaseはUNKNOWNとする。

## 保護と合成検証

記録は既知event/field/識別値のallowlistだけ。未知codeはUNKNOWNとし、raw例外、message、
request ID、本文、reference path、settings、認可情報を保存しない。stdout protocolには書かない。
最大256イベント、保持JSON合計196608 bytes、単イベント1024 bytes、file最大262144 bytes。
上限超過はdrop件数、記録lockの競合は`contended=true`を記録し、欠落情報を成功へ補完しない。
callback内の記録lockは非blockingで取得し、診断のために待たない。
I/Oは既存cleanup後のfixture teardownに限る。
診断の通常例外は元callback/例外/REQUEST assertionを置換しない。元callback/start/pollへの委譲は一回だけ。
Qtやownerは弱参照で識別し、診断からprocess操作、shutdown、資産解放、Qt破棄を行わない。

`test_native_request_diagnostics.py`は実timer待ちなしの合成clock/timer/signal/snapshotで、
arm/fire順序、source/phase、assertion後の合成後着、canary非記録、上限、診断故障と元例外保持、
Host Job0と内側未完了の分離を検証する。合成後着を実Windowsでの自然発生と扱わない。
timer装飾のvars/weakref/属性設定失敗、同じtimerの再arm、元poll例外と診断例外の競合も検証する。
close後は診断を無効化し、残存callbackの元処理はそのまま委譲する。

初回`outputs/request-diagnostics-alone-p01`はfocused7＋元対象4の11 PASS。
同じrun IDで110イベント、drop/診断error0、内側exact-return4組、外側Host exit0/Job active0。
timeout条件ではrequest_timerのarmから6秒後に発火し、handler→generation_timeout→元assertionの順を確認した。
`outputs/request-diagnostics-pair-p01`はfocused7、直前4＋対象4、Qt Lifetime11、新旧TTS関連9の
35 PASS。110イベント、drop/error0、自然なmissing-marker後着0。独立レビューはblocking 0で、
既知RETIRING識別値とtimer故障合成回帰の補強を反映した。独立probe runは追加していない。
最終`outputs/request-diagnostics-full-p01`は元Windows Native28件を元順序で実行後、focused13件を
実行し41 PASS。Host exit0/physical return/Job active0、Native exact-return21組、違反0。
元の故障注入によるsuspended帰還3、bootstrap finally欠落5はexact custodyで照合し、正常ACKへ読み替えない。
検証は計3run（単独1、直前ケース連続1、全module1）で、最大6run以内。Astraの独立追加runは0。
Astra Highは最終XMLの元28件の順序、run ID、112イベント、drop/error/競合0、Host/内側帰還を
実ファイルで独立照合し、最終判定は診断Offline GO、blocking 0。REQUEST問題やAVの解消判定ではない。
full repository suite、16673-file scale、旧Real/Personal Local全件suiteは未実施で、関連ケースだけを選択した。
元REQUEST FAIL、AV、旧AV runのcleanup UNKNOWN、既知scale TIMEOUTは別の未解決事項として保持する。
