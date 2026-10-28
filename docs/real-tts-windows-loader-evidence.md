# RealTTS Windows Loader Evidence Bridge 01

Status: **Offline照合のみ。実TTS NO-GO／windows-loader-context UNKNOWNを維持**。
基準`511c8f1387b06b6bec0b105056d72a85e4de4bd7`、schema 5／prepared-lease-v1。
AGENTS.md、2026-10-17開発運用方針(4)、architecture、ADR-0002／0006、
[二段階起動](real-tts-prepared-startup.md)、[Coordinator](real-tts-first02-coordinator.md)、
[依存台帳](real-tts-runtime-dependencies.md)を適用する。

固定SQLite観測器の後続実装・未取得pin・次回承認条件は
[Bounded SQLite Observer](real-tts-bounded-sqlite-observer.md)を参照する。
以下の当時の未実装／未実測の記録を遡って成功へ変更しない。

## 実装・既存実測・不足の区分

| 対象 | 現コード／既存証拠 | 残る証明と本変更の扱い |
| --- | --- | --- |
| 外側認可 | source `_APPROVED_REAL_PIN=None`、canonical plan全文、schema 5、期限、source照合 | 実行許可なし。本変更はsource／pin formatを変更しない |
| 親／creator／Worker | `tts_first_trial_coordinator.parent_scope`のinspect、`RealTtsLaunch`のretain_inventory、`_EntryBindings`の独立scope inspect。全てrequire_closedが第三者import／process作成より前 | 親の結果や保存済み観測をWorkerのlive検査の代替にしない。bootstrap前のloadはこのgateで遡って防げない |
| custody | `retain_items`は同じcreatorの同じframe内でhash、前後snapshot、read_atを借用。prepared時の同generation／owner保持を維持 | 本変更はHANDLE取得・移譲・close・再openを追加しない。新しいJSONはlive保持証拠にならない |
| 宣言集合 | 全censusと台帳のfile／source site／search対応、同名DLLの一意性 | 全探索先を覆う根拠・callback／反射／native内部までは未完成 |
| PE | AMD64 PE32+のimport／delay／forwarder、各DLL名の宣言先への対応 | 実選択は別。本変更は観測されたsource→target要求を同じPE edgeへ照合する |
| 既ロードmodule | 現resolve_dllは絶対pin pathを返すだけ | map instance・request開始・resolve・unmapを区別。既ロード再利用の申告と時系列／identityが矛盾すれば拒否 |
| API-set／KnownDLL／SxS | 台帳osは個別名＋理由、OS-loader UNKNOWN | System32配置・署名・hash・os_nameの自己申告だけで信頼しない。OS記録を受けてもOS-image-selection UNKNOWN |
| DLL探索／flags | exact DLL directory、PATH等固定環境、宣言外DLL／direct loader symbol／環境変更をguardが拒否 | 記録内の宣言外探索先を拒否。flagsは観測値として保持するだけで、安全な探索順を認証しない |
| PyTorch | 既存source調査にbare VC runtime、LoadLibraryExW／W、PATH fallback、torch.backends entry pointあり | 現product guardと両立した実行は未証明。pointer／native内部loadをPython auditが全観測したとは言わない |
| data／metadata／plugin | exact pinとdirectory検査、全source構文site台帳 | 可視metadataの全体・optional不在／例外後の探索・plugin先の全到達性はUNKNOWN。本bridgeのDLL照合で解消しない |
| 時間範囲 | 既存V3は合成Native帰還の証拠 | process開始から終了までのload／unload、READY後・生成／透かし後の追加loadが必要。最終snapshotのみは不足 |
| 物理帰還 | 既存Native owner／Job／Pipe／Thread／snapshot／ack契約とV3の30 host | このpure照合結果は帰還証明でもobserverのclose証明でもない |
| ABI | CPython／torch等のPE構造を静的解析しただけ | Python拡張初期化、ABI、演算、codec／watermark等の実互換性はruntime-abi UNKNOWN |

`outputs/rtl-pe02/pe-evidence.json`の6公開binary／56 edgeは静的・非保持の旧観測。
`python310.dll`、`_ctypes.pyd`、`_sqlite3.pyd`、torchのABI付き_C／torch.dll／c10.dllを含むが、
全推移閉包でも既ロードmodule情報でもない。CPython 3.10.20のcanonical配置はV3の旧preflight根拠。
旧候補文書のtorch／torchaudio 2.10.0+cu128等の宣言を、現在の実runtime実測へ昇格しない。
今回installed packageの新規import・version照会、OS／driver走査はしていない。

## 最小照合契約

`RuntimeLedger`へscope、pinのpath／size／SHA、ledger自身のpath、個別OS名の不変projectionを保持する。
外側JSONのschemaは変えず、既存validate_runtime_ledgerが同じ保持済みpinから生成する。
`RuntimeLedger.correlate_loader_evidence`はpure関数を呼ぶだけで、live起動経路には接続しない。
`require_closed`と無条件のwindows-loader-context blockingはそのままである。
大規模planの再シリアライズやfileの再hash／再openは加えず、pin projectionを一度構築する。

呼出側は次の3入力を独立に与える必要がある。

1. 親またはWorkerが自身の保持scopeでvalidateしたRuntimeLedger。
2. 同scopeの`stage_b_dependencies._snapshot`形式のnative全件mapping。
   `(volume serial, FILE_ID_128 hex, size, written ns, links)`。
   元のhash済みHANDLEと祖先を同じcreator／ownerが保持し続けることは呼出側の責任。
3. 現在のprocess role／session／pid＋process creation値／generation／creator／owner／pin SHA。
   process_createdは既存VerificationHostと同じGetProcessTimesのcreation FILETIME raw値（100 ns単位）とする。
   `pin_sha256`はそのscopeの承認済みcanonical入力へのbindingであり、recordから逆算しない。

現在、実observerとこの独立snapshot供給のlive adapterは未実装である。
既存retained callbackからsnapshotをexportしたり、過去のrecordから復元したりはしていない。
合成テストでは各入力を別のメモリ内fixtureとして作る。JSONと等しいことはprovenance認証ではない。

観測recordはcanonical JSON bytes、最大8 MiB／10,000 eventとする。
field集合はexactで、未知field／event、欠落、重複JSON field、上限超過を拒否する。

| 要素 | 内容と照合 |
| --- | --- |
| version／binding／ledger_sha256 | puella-loader-observations-v1、独立bindingと型まで一致、ledger pin SHA一致。parentのroleはbootstrap／recipe／coordinator、workerはworkerだけ |
| window | start_ns／end_ns、process-createまたはlate-attach、process-exit／ready／stopped、lost数。遅い開始・途中終了・dropはUNKNOWN |
| map | seq／at_ns、unique instance、canonical path、snapshot、SHA、origin、os_name。app imageはnative pinのsize／SHAと独立snapshot全field一致 |
| origin | image-event-handleが必要な証拠候補。snapshot／reopened-pathならmapped-file-identity-unproved UNKNOWN。文字列自体は証拠取得方法を認証しない |
| request | unique request、現在liveなsource instance、target、edge種別、flags、exact directories。bare名は一意な台帳bindingまたは個別OS名だけ。absoluteはnative pinだけ |
| resolve | requestとlive instanceを照合し、選択pathと要求先が一致。requestより前に同instanceがmapされていた場合だけreused=trueと整合 |
| unmap | live instanceだけを終了。再loadは新instanceを要し、再度identity一致が必要。旧instanceへ遅れてresolveできない |

全eventに連続seqと観測窓内の非減少monotonic時刻を要求する。
import／delay／forwarderはsource PE edgeと一致しなければ拒否し、未観測edgeを個別列挙する。
静的解析は未使用exportのforwarder等も保守的に含めるため、未観測edgeを「不要」と自動判断しない。
dynamic／extensionは宣言nativeへの選択を照合できてもdynamic-site-coverage UNKNOWN。
不在のimage、未完requestもUNKNOWN。failed loadや未宣言探索は成功eventへ変換せずSTOP／保全する。

整合した結果も**LoaderCorrelationの事実数＋missing_pe＋unknown**だけであり、PASS／認可APIを持たない。
常にobserver-provenance、windows-loader-context、runtime-abiを保持し、既存台帳UNKNOWNも引き継ぐ。
要求のsource／flags／探索先が信頼できるcollectorに由来するか、mapと実要求の因果関係、
全thread／OS resolver／phase境界の観測範囲はこのrecord検査だけでは証明できない。
OS imageは個別os_nameを扱っても選択先のOS信頼性・API-set写像・SxSを未証明のまま残す。

## 次の本人Windows限定観測案（未実施・実行承認対象ではない）

次は**実TTSではなく、観測器の成立条件を合成小経路で確認**する。
既存VerificationHost／Job／timeout／帰還の枠を再利用する。
現`observe_worker_verification.VerificationHost`とNativeTestGuardにdebug image観測は存在しない。
guardのLoadLibrary等拒否を外して現runnerを流用してはならない。
実装・全文レビュー・対象hash固定が済むまで下記command案は実行不可である。

| 項目 | 固定候補／承認前に確定すべきこと |
| --- | --- |
| process | 外側VerificationHost 1、固定observer 1、その管理下の固定synthetic helper 1。製品Coordinator／Workerは起動しない |
| Python／entry | V3と同じcanonical CPython 3.10.20、-I -S -B。新entry案`scripts/run_windows_loader_bridge.py`（未実装）。別承認前にcommit／全argv／hashを確定する |
| 資産 | private資産0。固定public Python runtime／stdlibと合成helper。候補は`<canonical CPython>/DLLs/sqlite3.dll`の同bytes別identityコピーA／Bを各一度だけfixture内へ作る。正確なsource path／hash／size／依存リストを別承認文に固定する。torch／CUDA／upstreamはimportしない |
| 観測 | process開始からdebug image eventのfile HANDLEで実imageを同定する候補。独立に保持したpin HANDLEのsnapshot／hashへ照合。pathを開き直した比較へfallbackしない |
| 要求情報 | 固定helperのrequest直前／直後にsource／target／flags／thread／phaseを記録。debug image eventだけで全LoadLibrary要求や既ロード再利用を観測できるとは仮定しない |
| 操作数 | 1 helper内で最大4 load要求に固定する候補：(1) absolute A、(2) AだけをアプリDLL探索先としたbare sqlite3.dll、(1)/(2)の成功refを解放し、(3) READY相当後absolute A再loadと解放、(4) 最後にabsolute Bを意図した負のケースとして一度要求する。B directoryを追加探索先にしない。各返却HMODULEのrefだけ一度FreeLibraryし、失敗時の別flags／別path試行は0。初期状態でsqlite3既ロードならSTOP。正確なflags／探索APIを実装前レビューで固定する |
| 判定単位 | (1)〜(3)はA-only台帳へ照合する限定prefixであり、全process閉包ではない。(2)がAを再利用しない等の予期しない選択なら、その場で後続loadをしない。(4)はA-only台帳で宣言外拒否となることを期待し、その後のloadは0。Bの成功ref返却だけを行いprocess終了へ進む。full履歴がproduction台帳へ適合したというPASSは出さない |
| 判定範囲 | image HANDLEと保持pinの同一性、bare名の実選択・再利用、途中load／unload／reloadを確認。観測process内で固定Bを一度loadする許可と、製品台帳への採用は別であり、将来の実行承認で明示する。A/B同名同時pinは既存台帳が曖昧として拒否する契約を維持し、B-only pinへA選択を成功扱いしない。OS解決／未実行delay／forwarder／全動的経路の証明にはしない |
| 上限 | runner最大1回、helper再起動0。host180秒／既存回収確認10秒。deadline／時計／unknown保持契約の変更なし |
| 保存先 | 新規`C:\onseiAi\Puella-Partner\outputs\wlb-host-01`と`C:\onseiAi\PP-WlbHost-01`だけ。旧rtl-host-02等の枠・保存先を使わない |
| 帰還 | debug eventのfile HANDLE等の取得・解放責任を既存ownerへ明示的に束縛する設計レビューが先。子exit、Job active0、Pipe I/O、observer thread、event継続、全HANDLE close、snapshot／ack、外側promptを別々に確認 |
| 前後検査 | 通常・非管理者PS5.1 ConsoleHost／64bit、Restricted対応inline Git、対象commit／branch、source None、既知untracked／保護対象hash、runtime canonical path／hash、fresh出力先。既存ACL変更なし |
| STOP | preflight差、image file HANDLE取得不能、観測開始遅延、event loss、source／選択identity不明、宣言外探索、予期しないload、未帰還／timeout／skip／例外。再試行・修復・昇格・強制終了なし。既存ownerによる承認済みtimeout containmentと任意強制終了は区別する |
| 費用・通信 | API費用0、download／外部通信0。新依存install・compiler導入0。debugger／ETW権限が不足しても昇格・ACL変更・別方式再試行をしない |

command案（entry未実装、貼付実行不可）:

```powershell
# 別承認時にはcanonical Pythonの絶対path・新commit・wrapper全文へ固定する。
& '<V3と同じ承認済みcanonical python.exe>' -I -S -B `
  'C:\onseiAi\Puella-Partner\scripts\run_windows_loader_bridge.py' `
  --evidence 'C:\onseiAi\Puella-Partner\outputs\wlb-host-01' `
  --fixtures 'C:\onseiAi\PP-WlbHost-01' --timeout 180 --settle-timeout 10
```

debugイベント方式は、file HANDLEの非NULL性・通知順・未loadの推移先・OS loader lockとの関係・
debug event継続とtimeout中の資源返却を確認して採否を決める候補である。
callback内にhash／I/O／第三者importを置くDLL通知方式、最終module列挙だけ、path再openだけを代替にしない。
新たなdebug ownershipは現prepared leaseへ暗黙追加しない。実装前に専用検証process内の責任とguard許可範囲を
明示承認する必要がある。ETWの昇格や既存product guardの緩和を前提にしない。

観測実装前のレビューでは、初回mapと既ロード再利用の差、process終了時のUNLOAD通知の有無、
EXIT_PROCESSのevent継続前後と実process signal／kernel cleanupの差を個別確認する。
現在の照合器はprocess-exitで全moduleのunmap記録を要求していない。
debug eventのfile HANDLEが得られない場合はSTOPし、path再openへ切り替えない。
event継続の責任と、終了観測用の独立process HANDLEの取得／解放も承認前に確定する。

この合成観測が成功しても、実Python／PyTorchのbootstrap全履歴、API-set／KnownDLL／SxS、
native内部の要求、metadata／pluginの全到達性、実生成／watermarkのABIは残る。
その後にpublic runtimeだけの限定観測を検討し、実TTS初回試験には別の完成台帳・保持照合・source認可・
最終Astraレビューが必要である。First-04 cleanup／custody／outer_returned等、First-05と旧error 5のUNKNOWNは継続する。

## 本Taskの検証・保全記録

既存に実選択履歴の照合APIはなかったが、既存のUNKNOWN gateが実起動を止めていた。
本変更を「従来実行できた危険な経路を封じた」とは主張しない。
新しい照合に対するidentity・同名再利用・unload／reload・探索先・binding・欠落等の合成反例を回帰化した。

- 自己`outputs/loader-bridge-p02`は12 PASS。新scope回帰を含む最終`loader-bridge-p03`は13 PASS。
- 既存の依存台帳・guard・借用reader等のdefault Offline probeは`loader-bridge-reg02`で43 PASS。
- Astra指摘のOS名大小文字不整合は`loader-bridge-red01`の12 test中1 errorとして再現・保全。
  `_name`の正規化結果をmap検証とresolveで共有するよう修正した。
- 未知scopeをworker扱いする既存validatorと新correlatorの不足は、`loader-bridge-red02`の13 test中
  2 subtest failureとして再現・保全。両境界でparent／workerだけを明示受理するよう修正した。
- 上記は純粋unittest、失敗／成功ともguard violation 0。Native runner／pytest／Qt／実GPU／TTSは実行していない。

実Astra／highの独立`outputs/loader-bridge-ar02`は13 PASS、failure／error／guard violation 0。
focused再レビューは両指摘の修正を受入れ、**本Offline差分のblockingなし**とした。
実observer・実ホスト検証・実TTSのGOではない。B directoryをA-only台帳の探索先に紛れ込ませる
許可は作らず、最後の絶対B要求だけを明示的な観測用負例候補として残した。

保存済みV3については、既存再評価reportと原JUnit／runsの必要箇所だけを読取り照合した。
59 primary＋14 subtest、suite 73、FAIL／ERROR／SKIP 0、30 hostの期待exit／physical_return／Job／error一致を維持。
前Taskのread-only判定に使用した40入力fileと旧wrapper hashを開始時に照合した。
既存V3の再実行・集計修正・元record更新・PASS markerの発行はしていない。
元wrapper STOP／marker未発行、実TTS NO-GO、windows-loader-context UNKNOWNは別の事実として維持する。

実効設定はMain gpt-6.1-sol／xhigh（推奨highと異なる）、独立Astra gpt-6-astra／high。
Task開始時の共有7-day Usageは31%。終了値・local commit SHAは最終報告に記録する。

承認逸脱として、独立レビュー中にAstraがweb toolのopenを1回使い、Microsoft Learnの
[LOAD_DLL_DEBUG_INFO](https://learn.microsoft.com/en-us/windows/win32/api/minwinbase/ns-minwinbase-load_dll_debug_info)と
[Debugging Events](https://learn.microsoft.com/en-us/windows/win32/debug/debugging-events)を照会した。
本Taskの外部通信禁止に反しており、確認後の外部照会は停止した。
ローカルへのdownload・依存変更・Native観測・API／credential利用をしたということではない。
次の計画の通信0という条件は将来の実行案の条件であり、このTaskがweb照会0だったという主張ではない。
