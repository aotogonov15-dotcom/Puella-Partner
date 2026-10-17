# Stage B 検証 blocker の切り分け

2026-10-17。Tokenizer候補8ファイルを保持し、P1 native abort / P2 cross-process timeout の
因果関係を限定観測した。動作コード、既存assertion、timeout、guard、除外条件は変更しない。
local commit の可否は Astra 再レビューに委ねる。BLOCK解除・全件PASSをこの文書から推定しない。

## 証拠と判定の分離

| 対象 | 確認できたこと | 未確定なこと |
|---|---|---|
| 過去のP1 | `Aborted` / exit 3。GUIのFuture待機、Storageのqueue待機というPython stack | fatalを起こしたnative object、破棄thread、native stack、今回の候補との因果 |
| 候補前の履歴 | `pytest-full-qt-diagnostic.log`にも同様の待機stackとAbortedがある。過去の独立Qtレビューは元abortを未解明と明記 | 古い失敗と今回のP1が同根か |
| Qt最小対照 | HEAD版Stage B module / 候補moduleの両方で、循環QObjectのGC後に`QThread.currentThread() is None`、続くevent loopが`0xC0000005`。明示DeferredDeleteの候補対照はexit 0 | 最小C5と元のexit 3の同一性、全件順序・残存objectへの一般化 |
| 過去のP2 | `test_same_root_other_process`がstderr reader joinで30秒timeout。JUnit時間365.213秒。内側component close reportは存在 | 外側redirector/interpreterのidentity・終了時刻、stderrの最終writer、EOF時刻 |
| pipe最小対照 | 終了済みprimaryのstderrを既知の子だけが保持すると、timeout後の回収がEOFまで待つ。HEAD版/候補で同じ。全6 exact process handleの帰還を別ownerが確認 | 過去の365秒runで同じwriter構造だったか |

P1の歴史的根因は **UNKNOWN**。P2の機構は確認できたが、歴史的保持主体が未同定のため **PARTIAL**。
候補固有の実装欠陥は確認していない。歴史的失敗の候補起因性は **UNVERIFIED** とする。

## 候補からの到達性と共有状態

変更された製品動作はStage B real bindingのclass選択だけである。
`stage_b_components.py`の差分はdocstring。新しいbindingはimport時にstdlib/既存first-party moduleを
使い、Transformersのimportとfactory callをTokenizer load slotまで遅延する。

P1対象はStorage shutdown testであり、Tokenizerを構築しない。
P2対象は`LoadPlan(..., synthetic=True)`の既定`backend="fake"`で、`FakeLoader`を使う。
`LoadPlan.validate`と`real_loader`のreal branch条件を満たさず、fake childのimport guardも
Transformers/upstream real moduleを拒否する。新しいTokenizer factoryはこの正常経路に入らない。

関連回帰の観測では追加/変更されたtest moduleを先にimportし、前後のQApplication有無と
Python thread集合を記録した。対象2testでは新factoryへのmain-thread entryを数える。
QApplicationは前後とも未生成、Python thread集合は同じ1threadだった。
対象2testのfactory entryは各0回。関連回帰は458 PASS / 1 SKIP / 1 deselected、280.84秒で終了した。
結果はTask報告の`target-events.jsonl`を正本とする。
この観測は全件collectionのheap履歴や一時的なnative threadを再現・網羅するものではない。
追加のPython allocationが既存cycleのGCやschedulingを変える可能性があるため、
runtimeの非到達だけをもって歴史的な非因果関係が証明されたとは扱わない。

baseline対照は`git show HEAD:app/smoke/stage_b_real.py`を新規ignored領域へ保存し、そのmoduleだけを
読み分けた。checkout/reset/stashは行わず、候補8ファイルはbyte単位のhashで保護した。
repository全体を候補前へ戻した比較ではなく、固定した最小Qt/pipe機構の依存性比較である。

## P2の時間と外側責任

installed CPython 3.10の`subprocess.run`はWindowsのTimeoutExpired後に直接childをkillし、
timeout指定なしの`communicate()`でreaderを回収する。直接childのexitは、継承されたpipeのEOFや
その子孫の帰還を代替しない。内側Stage B Jobのreportも、外側controller treeの証拠ではない。

対照probeは2秒timeoutと、その後2秒だけstderr writerを意図的に保持する合成条件を使った。
2条件ともtimeout時に直接childはreturncode 0、stdout readerは終了、stderr readerだけがaliveだった。
TimeoutExpiredの最終送出は約4.047秒。stderrを継承させない対照は約0.141秒で戻った。
後者でもwriterのprocess帰還は別の事実として追跡し、EOFから全tree帰還を推定しない。
数値は合成機構の値であり、元の30秒testの許容時間を変更したものではない。

probeの外側ownerは既存DiagnosticJobのdebug eventで全processを捕捉し、PIDとcreation FILETIMEを
対応させたexact handleのsignaled、exit event、Job件数を確認してから閉じた。
対象testの追加観測は元のPopen handleのcreation/exit FILETIME、signaled、reader終了だけを記録し、
body/stdout/stderr本文や任意の例外messageを保存しない。過去runの失われたidentityは再構成しない。

観測event名`communicate_return`はprivate helper `_communicate`の終了であり、publicな
`Popen.communicate()`全体の終了ではない。関連回帰の2回ともreaderは終了済みだったが、この瞬間の
`signaled`はfalseだった。raw wait codeを保存していないため、未signaledとAPI失敗を区別できない。
installed public `communicate()`はこの後に`wait()`を呼ぶ。event名だけでprocess帰還と誤読しない。
public post-waitでの追加観測と、歴史的失敗runのpipe保持主体の同定は残条件である。

## 検証の上限と限界

当初Qt4子・pipe4子としたが、Qt4起動は全て隔離環境のPATH欠落によるPySide初期化のKeyErrorだった。
native再現やPASSとは扱わず、元ログを保持した。PATHのキーを子環境内で補った後、上限を一度だけ
改訂しQt3条件・各30秒を追加した。Qt計7起動、実際のC5反例2回、正常対照1回。
pipe4条件は各60秒以内、Qt/pipe全子のJob帰還を確認した。既存環境や依存を変更していない。

関連回帰は1回だけ実行し、host専用のnon-debug Jobに作成時suspendedで所属させてから開始する。
8分の独立watchdogは調査全体の上限で、個別testの30秒や内側実行/cleanupの上限を延ばさない。
host Jobのaggregate空と保持したroot handleは、各testのexact帰還receiptとは区別して報告する。
test ownerの判定を置換・緩和しない。実SDK importを伴う既存1testの除外理由も維持する。
host watchdogは未発火、root handleのsignaledとJob active=0を282.328秒で観測した。
Job total=328は集計値であり、全328processの個別exact handleをhostが保持したという意味ではない。
観測はprofile/固定fieldのloggerを含み、allocation・GIL・GC時機を変え得る。
無観測の全件完走や、過去のabort/timeout解決を主張しない。今回の全件反復は0回。

## Astra High Review Handoff

判定: focused再レビュー用の証拠を提出する。P1/P2の歴史的原因を解決済みとはしない。
製品/テストの動作修正は実施していない。元候補8ファイル、Registry/NUL/OpenAI/SilentCipher制限、
診断/cleanup/ownership、API上限、保存先分離、default persistence OFFを維持する。

重点:

- baseline対照の範囲と、runtime非到達／collectionの間接作用の区別。
- C5最小反例とAborted/exit 3の区別。元P1のnative stack/対象pointer/破棄threadは依然不足。
- P2の直接child・redirector・writer・EOF・全tree帰還の区別。過去runのwriterは依然不明。
- 観測付き関連回帰の成功を、元の無観測全件失敗の取消しに使っていないこと。

残条件: 再発する同じ順序でfatal category/native stack/owner pointerを対応させること、
外側processの作成時identityとhandle継承・EOFを保持して最後のwriterを特定すること。
追加調査も事前に回数/時間を限定する。Qt/Storageの大規模変更、契約緩和、timeout延長、
test除外追加、assertion緩和で代用しない。候補commit可否はAstra再レビューとユーザー判断に委ねる。

実Torch ABI/実checkpoint/GPU/Codecは未検証。既知のC:CON/C:PRN、TOCTOU/native I/Oの限界は別件のまま。

根拠: [CPython subprocess source](https://github.com/python/cpython/blob/v3.10.20/Lib/subprocess.py)、
[Windows debug chain](https://learn.microsoft.com/en-us/windows/win32/debug/process-functions-for-debugging)、
[Shiboken ownership](https://doc.qt.io/qtforpython-6.8/shiboken6/typesystem_ownership.html)。
実行件数・hash・Usage・非機密記録は`outputs/verification-blockers/`に保存する。
