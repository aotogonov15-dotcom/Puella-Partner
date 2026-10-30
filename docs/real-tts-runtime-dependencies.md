# 限定runtime依存台帳とDLL解決契約

Status: **実TTS NO-GOを維持**。schema 5／`prepared-lease-v1`の既存pinと保持scopeへ、
第三者が根拠を照合できる台帳検査を追加する。実runtimeの完成台帳や実行許可ではない。
[First-05依存閉包評価](real-tts-dependency-completeness.md)、[二段階起動](real-tts-prepared-startup.md)、
[Coordinator](real-tts-first02-coordinator.md)の安全契約を適用する。

実選択imageと既存pinの非認可照合、および次の限定観測候補は
[Windows Loader Evidence Bridge](real-tts-windows-loader-evidence.md)を参照する。
実observerは未実装であり、本書のwindows-loader-context blockingは解除しない。

## 対象と不足していた根拠

First-05の23,538 file照合は、宣言された集合の現物一致を示した。
必要な全import／data／DLL／探索先がその集合に含まれることは示していない。
本人Windowsで後に実測した21 selector／31合成ケース・30 hostの正常帰還も、
実runtimeの探索集合やABIの証明へ転用しない。

対象経路はcanonical CPythonの`-I -S -B` bootstrap／recipe保存子、親CoordinatorのQt前後、
Worker entry／preload、固定条件のclaim／neutral prepare／初回generate／SilentCipher encode、終了である。
API、LoRA、remote code、追加trialは対象外。親とWorkerの環境・探索先を混同しない。

台帳は、pin集合の包含確認に加え、**各構文siteと探索先を選んだ根拠**をレビューへ渡す。
構文の全件対応はcall graphの完全性や、その根拠の正しさを自動的に証明しない。
alias、callback、反射、native内部の処理、optional失敗後の経路は引き続き人が追跡する必要がある。

| 分類 | 固定経路から必要となる根拠 | 現在の実値証明 |
| --- | --- | --- |
| Python／遅延import | upstreamのlocal_worker、voice_engine、inference_runtime、codec、tokenizer、watermarkからhelper／package初期化へ追跡。全構文siteにphase・条件・必要pinを対応 | 選択18公開sourceの旧構文台帳は保持。全到達sourceの解決はUNKNOWN |
| stub／package data | librosa→lazy_loaderのattach_stub、`.pyi`のimport名、config、tokenizer／透かしのdata読取と固定資産の区別 | suffixや既知4 stubだけで全集合とは扱わない。未完 |
| metadata／plugin | dist-infoのMETADATA、entry_points.txt、torch.backendsのload／call、探索環境とoptional不在の扱い | 限定rootの選択理由・見える全metadata・plugin先の完成台帳は未作成 |
| native／拡張 | CPython・ctypes・sqlite・torch／torchaudio／torchcodec等のPE import／delay／forwarder、native動的loader | 今回6公開binaryの静的観測のみ。全推移先・動的経路はUNKNOWN |
| 検索directory／環境 | module／data／metadata／plugin／DLLのexact directory、cwd、sys.path、環境の値と不在、既ロードmodule、API-set／KnownDLL／SxS | pin側の環境照合は既存。Windows loader環境との対応は未証明 |
| OSと配布依存 | OS contractはAPI-set等の解決根拠を個別記録。VC runtime、libffi、sqlite、torch等を全System32信頼へ紛れ込ませない | OSやdriverを今回hash／loadしていない。全て未確認項目を維持 |

実行と無関係なfileは`excluded`のsite条件やfile包含理由で区別する。
RECORD未掲載、`.pyi`、metadata、拡張子だけを根拠に省略しない。
保守的にpackage全体を含める場合も、そのpackage root群が全探索先を覆う理由が要る。

## 台帳の形式とpinへの結合

実装は`app/smoke/tts_runtime_dependencies.py`。新しいplan field、認可DB、owner、lease poolは追加しない。
台帳自身を既存の`role=dependency`／`kind=raw`としてpinする。

- Worker固定pathは`<plan.rootの親>/<plan.rootの名前>.worker-runtime.json`。
  fresh trial rootの外に置き、root作成や25資産copyを台帳作成のために変更しない。
- 親固定pathは`<recipe.launch_directory>/parent-runtime.json`。
  `parent_files`と独立宣言集合へ含める。recipe.json自体との循環は作らない。
- 親台帳は全`parent_files`、Worker台帳は既存runtime role
  `interpreter/entry/source/dependency/dll`の全fileと対応する。台帳自身だけを内側集合から除く。
  モデル／音声・権利・固定25資産は従来のasset inventoryで別途検査する。
- 台帳のSHA/sizeは外側pinが保持する。内側で自己hashしない。
  schema 5のsource承認、canonical plan全文、親／Workerの全hash・identity検証を省略しない。
- 旧First-05 pinには新台帳がない。旧pinの再利用では起動前に拒否される。
  今回、実台帳作成、実pin再充填、source適用、Trial作成はしていない。

canonical JSONの最大32 MiB、field集合はexactである。

| field | 必須内容と検査 |
| --- | --- |
| version／scope | `puella-runtime-ledger-v1`、親`parent`／子`worker`。取り違え拒否 |
| files | `path/kind/reason`。全対象pinと完全一致、重複・宣言外・空集合拒否。`.py/.pyi`はpython、`.pyd/.dll/.exe`とinterpreter/dll roleはnative、dist-infoはmetadata、他はdata |
| sites | `path/site/line/kind/target/deferred/phase/state/requires/reason`。sourceごとの`inspect_python(...).sites`の0始まりoccurrence番号を必須とし、同一行同名call／importを潰さず全件照合 |
| searches | `path/kind/reason`。kindはmodule/data/metadata/plugin/dll、exact directory。対象pinへ到達する理由を要求し、全native parentのdll記録を必須化 |
| dynamic | 全nativeごとに`path/state/reason`。PEでは見えないloadをレビューする項目。欠落拒否、unknownはblocking |
| os | 個別`name/reason`。アプリDLLと重複不可。JSONにverified等を追加しても拒否。この版では全てUNKNOWN |

`sites.state`はreviewed／excluded／unknown、`requires`は対象pinへのexact参照である。
reviewed／excludedの理由を人が実source・条件・helper先と突き合わせる。
空のrequiresがbuilt-inや副作用なしを証明するわけではない。
各fileのSHAは既存保持検証で確定し、ASTは同じ保持HANDLEから読む。
active seal sourceは既存`normalized_source`で正規化した本文を解析する。
埋込みplanの長さだけsourceが増えるため、sealed sizeでactive本文を切り詰めない。

## PEとDLL解決

以下は従来契約（通常ledger／trusted-v1／bounded-v2）の条件であり変更しない。
別IDの[保持専用PE v3](real-tts-retained-pe-v3.md)だけが、用途を導出して保持専用の
I386/PE32・ARM64/PE32+を追加解析する。実行/load対象と全PEの依存edge解決は従来条件を維持する。

PE解析はコードをloadせず、借用readerから必要な範囲だけ読む。
AMD64／PE32+のimport、RVA形式delay-import、ordinal、全export forwarderを保守的に取り込む。
machine／magic、header／section／RVAとrawの一意性、終端、文字列、読取範囲を検査する。
PE32、ARM、VA形式delay、切詰め、曖昧section、未解決依存等は対応外として拒否し、空グラフへ変換しない。
循環は全宣言nodeを一度ずつ解析して扱い、再帰展開でloopしない。

各PEは最大100,000 read／64 MiB、台帳内のPE全体は最大250,000 read／128 MiB。
underlying readの前にbudgetを消費し、同一thunkを反復参照する画像でも上限で拒否する。
試験用引数で単体budgetを小さくできるが、上限を拡大できない。
Python sourceは各normalized file最大4 MiB。上限超過を成功や完全性へ丸めない。

DLL basenameはWindowsの大文字小文字を同一視し、宣言`.dll`のexact pinへ一意に対応させる。
同名DLLの複数directory配置、未宣言import／delay／forwarder先を拒否する。
`RuntimeLedger.resolve_dll`は**絶対pathを返すだけ**で、loaderを呼ばず、bare名をそのまま渡さない。
PE edgeの対応は実際にWindowsがそのfileを選んだというidentity証明ではない。
絶対pathで上位DLLを指定しても、推移DLLには既ロードmodule、API-set、KnownDLL、SxS、探索順が影響する。

**nativeを一件でも含む台帳は、この版では必ず`windows-loader-context` UNKNOWNとなる。**
Windows loaderの検証済みhost witnessはまだ実装されていない。
dynamicをreviewedと書いても、PE graphが揃っても、OS boolや合成PASSでもこのblockingを消せない。
`require_closed()`は第三者import／起動前に拒否する。実TTSを通すためのfallbackはない。
今後、実loader条件をどう証明するかを別途レビューし、検証済み根拠と実装を接続する必要がある。

## 親／creator／Workerとguard

| 境界 | 必須順序 | 拒否後 |
| --- | --- | --- |
| 親 | 全parent pin保持・hash→台帳→host()→parent site／第三者import | host／Qtへ進まない。既存CoordinatorのSTOP・保全へ戻す |
| native creator | 既存retain_inventory→台帳→asset inventory／scratch→PREPAREDと継続 | assets_verified／process作成へ進まない。既存frameでleaseを返す／UNKNOWN保持 |
| Worker | source／process match→補助guard→独立全pin保持・台帳→scratch→DLL roots→第三者import | 親の結果を信用してskipしない。未確認ならimport／worker loopへ進まない |

bootstrapがこの検査より前に既にloadしたCPython／stdlib／拡張の安全性を、後から証明したとは扱わない。
検証された台帳は新しいsource authorityにならず、現在sourceと期限のlive照合は残る。

`retain_items(inspect=...)`はhash確認後の同じHANDLEをcallbackへ借用する。
callback中・同creator・同scopeだけのreadで、保存したcallableはcallback終了直後から無効。
offset／size／取消／short read／前後identityを検査し、SetFilePointerExでcursorを退避・復元する。
reopen、CRT descriptor移管、別close owner、GUIでのI/Oは増やさない。
ReadFileの結果不明・予期せぬpending、cursor退避queryの例外・復元結果不明は、
既存`_hold_reported`で同じframeを保持する。queryが既知の失敗を返す場合は通常の拒否である。

product guardは従来のexact pin DLL／extension、DLL directory照合に加え、次を拒否する。

- `ctypes.dlsym`／`ctypes.dlsym/handle`でLoadLibrary系、GetProcAddress、LdrLoadDll系、DLL探索先変更関数、ordinal取得。
- `os.putenv`／`os.unsetenv`による固定環境の変更。PyTorchのPATH fallbackも拒否対象。
- 台帳bind後の宣言外metadata／plugin等directory探索と、native以外のpinのDLL使用。
  exact fresh scratch rootの初期空検査は許可するが、bodyはscratch保持が成立するまで許可しない。
  scope終了時は台帳をunbindし、旧directory／native許可へ戻さない。

Stage B診断profileは変更しない。既取得関数pointer、native内部loader、非audit syscallを封鎖したとは扱わない。
directory名前空間の追加やmetadata libraryが例外を握って不在扱いする全経路も未証明である。
PyTorchのbare VC runtime、直接kernel32.LoadLibrary、torchcodecのFFmpeg探索を単純許可していない。
この差分だけで実PyTorchが動くとは主張しない。

## 今回の公開binary観測

`outputs/rtl-pe02/pe-evidence.json`は、明示した公開binary 6個、5,854,208 bytesを読み取り、
56静的edgeを得た。DLL load・package import・実資産readは0、guard violationは0。
これは非保持の限定静的観測で、First-05 pinとの現物照合や全推移閉包ではない。
最初の`rtl-pe01`はtorchのABI suffixを欠いた`_C.pyd`指定でFileNotFoundになり途中停止した。
失敗directoryを残し、正しい明示名で新Evidenceを作った。Native runnerの再試行ではない。

| 読取対象 | 具体化した依存／限界 |
| --- | --- |
| canonical CPythonのpython310.dll | API-set、kernel32、advapi32、VC runtime等。LoadLibraryW／ExW／GetProcAddress importあり |
| 同DLLs/_ctypes.pyd | libffi-8.dll、python310、OS／VC。動的loader importあり |
| 同DLLs/_sqlite3.pyd | sqlite3.dll、python310、OS／VC |
| torch/_C.cp310-win_amd64.pyd | torch_python.dll、OS／VC |
| torch/lib/torch.dll | OS／VC。これ単独の小ささをtorch閉包の小ささとしない |
| torch/lib/c10.dll | msvcp140、vcruntime140_1、dbghelp、API-set等。LoadLibraryA／GetProcAddress importあり |

これらの先のlibffi、sqlite、torch_python、VC／FFmpeg／CUDA／driver群は今回解析していない。
upstream commit出典UNKNOWN、旧18 sourceの到達網羅性UNKNOWNも維持する。
モデル・参照音声・Sony重みへの新たなreadは行っていない。

## 検証と残る判断

- `rtl-red01`: 基準6685ca0のguard／entryで16 test、12 subtest failure、0 error／0 guard violation。
  dlsym 2イベント×5取得と環境変更2件が拒否されない反例を保存。
- `rtl-p01`: 新合成parent fixtureのkind欠落で31 test中1 error。fixtureを修正し保全。
  `rtl-p03`: 35 PASS。いずれも純合成でNative Worker／Qt／実資産なし。
- Astraの同一行site衝突P2を`rtl-review-red01`の37 test／1 failure＋1 errorで再現。
  occurrence番号を追加し`rtl-p04`は37 PASS。
- AstraのPE総作業量P2に単体・全台帳budgetと反復descriptor回帰を追加。
  `rtl-p05`は38 PASS、0 failure／error／guard violation。
- 全台帳budget共有とguard経由のmetadata／plugin拒否、Stage B非干渉を追加した
  最終自己検証`rtl-p06`と実Astra独立検証`rtl-ar02`は各40 PASS、0 failure／error／guard violation。
  Astraの実コード／文書再レビューは**Offline変更GO、実TTS NO-GO**。2件のP2は修正受入済み。
  Python変更11 fileのAST解析と`git diff --check`もPASS、source seal slotはNoneを確認した。
- parent／creator／childが台帳欠落時に進まないこと、scope外・別creator・変更identity・short read・取消、
  cursor復元UNKNOWN、native／OSの自己申告で閉鎖できないこと、metadata／plugin探索拒否を検証。
  source seal／lease／STOPのowner、schema、各期限は変更していない。

完全planのcanonical化はscopeごとに台帳inspector用を一度、従来の保持検査用を一度とし、
file／PE／構文siteごとに繰り返さない。GUI checkpointで台帳を再parseしない。
First-05規模での新AST／PE保持検証の時間と300秒内達成は未測定であり、期限を拡大していない。

以下はc3c3d24実装時点の未実施記録であり、後続V2実測とfixture補正は末尾へ追記する。
実Windowsでの新read_at／SetFilePointerEx・既存保持scopeの統合、Qt／Fake／prepared leaseの新差分は**未実測**。
`test_windows_retained_pe_inspection_borrows_same_handle_and_expires`を将来の限定host対象として追加したが、
今回は実行していない。旧custody試験の合成active_fixtureは非PE placeholderを使うため、
台帳inspectorを明示stubにしてowner試験と台帳証明を分離した。過去31 PASSを新差分のPASSとしない。

次は、今回の最終commitへ本人の限定Native承認を別途得て、新PE借用ケースと関連custody／lease回帰を
既存guard・VerificationHost・preflightのまま一度だけ確認する案を具体化する。
新規合成Evidence／fixtureのみ、既存180秒／回収確認10秒、失敗・skip・TIMEOUT・UNKNOWNで停止する。
実GPU／TTS／実資産・T0・source適用は0。この確認が成功しても実loader探索の完全性は閉じない。

実TTSの次の判断には、限定runtime全source／metadata／plugin／PE推移台帳、実loaderの探索条件とidentityを
証明する方法、ABI／driverの限定実値証拠、および実Astraの最終レビューが別途必要である。
First-04のcleanup UNKNOWN、旧失敗、First-05の起動前STOPと親帰還を保持する。
First-05のphysical_return:falseを未返却資源の検出にも、実製品物理帰還の実証にも読み替えない。
旧隔離preflightのNamed Pipe client error 5も原因UNKNOWNのままで、再試行・ACL変更はしていない。

## 作業・運用記録

AGENTS.md、2026-10-17開発運用方針(4)、architecture、ADR-0002／0006、採用済み契約を確認した。
Restricted既知条件を守り、verify_repo_state.ps1は読み取り、同等のread-only Gitで開始／終了を照合する。
実効Mainはgpt-6.1-sol／xhigh（推奨highとの相違、開始時からの設定、本Taskで変更なし）。
独立reviewはsession metadataでもgpt-6-astra／highを確認。共有7-day Usageは開始11%→完了前記録16%。
共有枠の増減を本Task単独の消費量と断定しない。最終Git状態／SHAと終了UsageはTask報告へ記録する。

今回の変更は次の14 file。旧Evidenceと既知untracked 5 fileを変更対象に含めない。

| 区分 | file |
| --- | --- |
| 実装 | app/smoke/tts_runtime_dependencies.py（新規）、stage_b_child.py、stage_b_dependencies.py、tts_entry_assets.py、tts_entry_policy.py、tts_real_entry.py、tts_first_trial_coordinator.py |
| 回帰 | tests/test_tts_runtime_dependencies.py（新規）、tts_dependency_offline_probe.py、test_tts_entry_assets.py、test_tts_technical_four.py |
| 文書 | docs/real-tts-runtime-dependencies.md（新規）、real-tts-dependency-completeness.md、architecture.md |

## Windows Native V2とfixture補正（2026-10-29）

本人がcommit `c3c3d24c53bee9047db5d2b35f995b0773076c0a`で承認済みV2を一度実行した。
`outputs/rtl-host-01`は56件収集、40件実行＝39 PASS／1 FAIL、ERROR／SKIP 0、
`-x`で16件未実行。旧31件と新same-HANDLE PE読取り1件も**この実行で**PASSしている。
一方、56件全体のPASSではない。過去の31 PASS、Offline 40 PASSとは別の証拠である。

29 preflightは期待exit、pytest hostは期待0に対しexit 1。
全30 hostでphysical_return=true／job_active=0／host_error=false／observation_errors=0を確認した。
原boundary記録を既存の純粋照合関数でメモリ上だけ再照合し、targetの4 Native Fake group・
12 process記録（3 groupはexit 0、timeout groupは124）、ready=5／finished=4／children=4、
native_without_finally=1／violations=0の整合を確認した。
runnerがexit不一致で停止するため`verification.json`は未生成であり、後から生成していない。
本人の通常PowerShellプロンプトへの帰還確認もある。失敗Evidenceは変更・再利用しない。

失敗は`RuntimeDependencyTests.test_guard_refuses_undeclared_metadata_plugin_search_and_read`。
Native bootstrapはSDK constructor遮断用に`prepare_offline()`でopenaiをpreloadする。
新testがそのmoduleを分離せずproduct guardを設置し、既読込SDKの正しい拒否に到達した。
metadata／plugin探索assertionは未到達だった。Offline probeはprepare_offlineを呼ばないため、
このfixture前提差を見逃していた。Windows DLL互換性不具合と断定しない。

補正は`tests/test_tts_runtime_dependencies.py`内に限定する。
既存product_guardと同じMonkeyPatchのcontextで、openaiとopenai.*の保存済みkey／元objectを
一時分離して復元する。sys.modules全体の差替えやopenai_extra等の広いprefix削除は行わない。
sys.meta_pathはcopyへ設置し、元list objectと内容、find_spec、addaudithook、authorizedを復元する。
元metadata／plugin assertionも同じcontext内に置く。製品guard／NativeTestGuard／SDK遮断は変更しない。

- `outputs/rtl-fixture-red01`：合成SDK preload下で元targetを呼ぶ反例。41 test中1 error
  （同じGuardRefusal）、0 guard violation。旧Native runnerの再実行ではない。
- `outputs/rtl-fixture-p01`：43 PASS、0 failure／error／guard violation。
- 実Astra／highの独立`outputs/rtl-fixture-ar01`も43 PASS、同じく異常0。
  いずれも既存Offline runnerによる16 guard系＋27 runtime testで、Qt／Native Worker／実資産なし。
- 新3回帰は、bootstrap相当の合成SDK preload下で元targetを完走しmodule／constructor／hookの
  identityと類似名の保全を確認するもの、guardによる状態変更後のenter例外・body例外で復元するもの、
  fixtureを使わない既読込SDKのOPENAI／guard_installation拒否を維持するものである。

V2で未実行だった16件も今回Offlineでは実行済みだが、**Native環境での実行は未完了**。
次回候補は本補正commitに対して同じ23 selector、59ケース（旧31＋same-HANDLE 1＋runtime 27）。
新規path候補は`outputs/rtl-host-02`と`C:\onseiAi\PP-RtlHost-02`で、作成・実行は別途承認待ち。
29 preflight＋pytestの30 host、--windows-gui -x、180秒／回収確認10秒、既存guard／SDDLを維持する。
V2の枠・出力先を再利用せず、失敗・skip・TIMEOUT・UNKNOWNなら再試行せず保全する。
Restricted対応のinline Git検査と非管理者token確認を維持し、新commitと新件数に結合した全文を使う。

source sealはNone、所有権／prepared lease／schema 5の変更は0。
実TTS NO-GO、windows-loader-context UNKNOWN、First-04／05のUNKNOWNと旧error 5は維持する。
Main実効はgpt-6.1-sol／xhigh（推奨high、設定変更なし）、独立review実効はgpt-6-astra／high。
本補正Task開始時の共有7-day Usageは20%。終了値とcommit SHAはTask報告に記録する。

## V3 JUnit集計補正と保存済みEvidence再評価（2026-10-29）

本人実行済みV3の基準は`59e958d89bdfd1459475571fb0d3c5f15934db21`。
`outputs/rtl-host-02`では59 primaryと14 subtestがPASSし、30 hostも期待終了・物理帰還した。
pytest 9.1.1のJUnitは同じnodeidのsubtest reportでもpassed統計を増やすため、
testcase要素59に対してsuite tests属性は73となった。
元PowerShell wrapperが両者を59に固定したことがSTOPの原因である。
元wrapper STOP・PASS marker未発行・通常prompt帰還は本人報告として保持する。
旧条件の再計算も拒否となるが、保存console全文を新たに観測したという主張ではない。

元wrapper `outputs/rtl-fixture-plan01/windows-native-v3.txt`は未変更。
SHA256 `2f2d2aaf0dadb290c6b79f1f0a42da690ab0a73d0c56e917056060ace3da46ab`を維持する。
元Evidenceの結果・既存verification.json・単回枠を変更、再発行、再利用しない。

修正は`scripts/native_v3_evidence.py`のread-only再評価に分離した。
既存`native_boundary_proof`を再利用し、hostの時間窓でPID再利用を区分して原記録を再計算する。
全30 hostの期待exit／帰還／Job／error／期限、固定interpreter／bootstrap／cwdと
targetの全引数、preflightの期待拒否、既存target proofの全fieldを照合する。
入力が持つ任意pathをopenせず、固定root内のJSON／XML／boundaryと、検証したPIDのprocess logだけを読む。
read-only評価自身は標準出力へ結果を返し、入力へ書き込まない。

`scripts/native_v3_expectations.json`は元23 selectorと基準test sourceのASTから生成した
59 ID・14 subtest parameterを固定する。結果XML／logから期待集合を逆算していない。
対象6 sourceの生成時SHA256と生成根拠も記録する。
`str(self.directory/'b.dll')`だけは承認済みfixture rootとmethod名へ束縛する。
この期待集合は合成V3の事後評価用であり、新しい実行認可・runtime pinではない。

JUnit判定は次を全て要求する。

- primaryの59 IDが完全一致し、欠落・重複・宣言外を拒否。Runtime 27／same-HANDLE 1も維持。
- headerと全testcaseにFAIL／ERROR／SKIPがないこと。
- collected、各primary report、既知owner＋parameterへ結合したsubtest report、最終summaryが一致すること。
- suite testsが観測primary report数＋subtest report数と一致すること。73固定や下限比較に緩和しない。
- 未知／失敗／skip／重複subtest、foreign path、余分な失敗summary、途中切れ・不正進捗も拒否すること。

既存Offline probeに`--junit-only`選択を加え、pytestを起動せず合成JUnit／log／host記録だけを検証した。
`outputs/junit-v3-p01`は合成commandに-xがないfixture不備で12 test中1 errorとして保全。
修正後`junit-v3-p02`は12 PASS。Astraが見つけた未知outcomeの見逃しとcommand照合不足のP2を
修正し、最終自己`junit-v3-p03`・独立`junit-v3-ar02`は各14 PASS、failure／error／guard violation 0。
通常／subtest集計、FAIL／ERROR／SKIP、重複／欠落／不正集計、subtest owner／parameter、
summary／report／progress、host帰還・argv・proof改変の拒否を含む。Qt／Native Worker／実資産は使わない。

実Astra／highのfocused reviewは2件のP2修正を受入れた。
同じ判定ロジックを保存済みV3へread-only再適用し、自己結果を別の新規
`outputs/junit-v3-assessment01/reassessment.json`へ保存した。独立CLI再評価も一致している。
判定に使用した40入力fileのbytesが評価前後で同じことを検査し、旧wrapperのhashも照合した。
全Evidence subtreeのhash走査や、署名付きprovenanceの認証をしたという主張ではない。

| 判定対象 | 再評価結果 |
| --- | --- |
| 元V3 wrapper | STOP、PASS marker未発行を保持。旧suite-tests条件は不一致 |
| 保存済みV3の合成テスト | VERIFIED：59 primary、14 subtest、suite reports 73、全期待ID一致、FAIL／ERROR／SKIP 0 |
| 保存済みNative証拠 | VERIFIED：30 host、Runtime 27／same-HANDLE 1、原boundaryとtarget proof一致 |
| 実TTS | NO-GO維持 |
| windows-loader-context | UNKNOWN維持 |

この集計補正のためにNative runner・pytest・本人hostを再実行する必要はなく、実際に再実行していない。
製品コード、source seal、prepared lease、owner、guard、ACL／Authorityの変更は0。
First-04／05と旧error 5のUNKNOWNも保持する。
次は実Windows Loaderの証拠設計へ進める。既ロードmodule／API-set／KnownDLL／SxS／探索順、
推移DLLの実選択identity、動的load／metadata／pluginとABIの証明方法を設計する段階であり、
この結果は実DLL loadや実TTS試験の許可にはならない。

## PE読取効率の限定改善（2026-10-30）

基準commit `5805c27dd526c5905973c5c959ee6ed1b2d44ab0`。
本人承認済みAは公開56件の配置/readbackと正常帰還を確認した。
Bは `candidate_pe` / ValueErrorでSTOPし、完成candidateはない。全4 entry枠は消費済み。
PE合計カウンターが128MiB上限直前だったため予算消耗が最有力だが、個別例外条件は未保存である。
以下の合成検証を実Bの原因確定や現物の完走証拠へ置き換えない。

変更は `tts_runtime_dependencies.inspect_pe.string` の読取りだけ。
従来は各DLL名/import symbol/forwarderについて最大4096 bytesを一括要求していた。
隣接する短い名前でも不要な後続bytesを繰り返し読み、合計PE予算を消費する。
128→256→512→1024→2048→残量の非重複chunkで読み、最初のNULで止める方式にした。
cache・実file先行読取・新Host・collector・import/loader・探索範囲の変更はない。

維持する条件:

- PE合計 **250,000 reads / 128MiB**（candidateとruntime ledger双方）。
- 各image **100,000 reads / 64MiB**、1回1MiB以下、実file/range/short-read検査。
- 文字列最大4096 bytes、空/unterminated/space/control/非ASCII拒否。最初のNUL後は従来どおり無視。
- section raw終端とforwarder directory endを越えない。全chunkが既存mapped/readと同じ借用readerを通る。
- import/delay/forwarder/ordinal証拠、source/pin/同HANDLE/失効/owner/cleanup、通常schemaとbounded-v2契約。

長い名前ではread回数が増える。bytes削減を理由に回数上限を外さず、超過要求はreaderへ渡す前に拒否する。
読取予算を物理/論理の別定義へ付け替えず、各callback要求を従来どおり加算する。

### 合成コスト比較

既存parserの対象構造を満たす合成AMD64 PEに短いimport symbolを5,000個詰め、同じimageを7つ処理した。
比較baselineは現parserのstring関数だけを固定した旧10行へ戻した合成版で、第三者runtimeのASTを読まない。
correctnessは比較だけでなく、期待edge/symbolと境界拒否でも確認する。

| 同じ解析証拠を返す1画像 | 旧string方式 | 新方式 |
|---|---:|---:|
| PE bytes | 20,524,454 | 680,486 |
| PE reads | 10,010 | 10,010 |

旧方式は7画像目で合計128MiB上限により拒否された。
新方式は7画像を **4,763,402 bytes / 70,070 reads** で完了した（このケースのbytes削減約96.7%）。
長い名前でcallsが増えるケース、NUL 0/127/128/383/384/895/896/4095、4096超過、section/forwarder境界、
ASCII、short read/例外、image/globalそれぞれのbytes/reads拒否を含めて検証した。
合成比較の `real_stop_reproduced` と `runtime_compatibility_proved` はともにfalse。

自己検証 `outputs/pe-efficiency-p02`、独立Astra/high `outputs/pe-efficiency-ar01` は
各 **150 PASS / failure・error・guard違反0**（従来142件＋新規8件、反復runを合算しない）。
独立コード確認はGO。実runtime、A配置file、GPU/TTS/DLLを新規読取/試行していない。
NativeTestGuardの保護例外も追加していない。

A配置/receipt、旧Evidence、SQLite145行差分、untracked5、remote、source CLOSEDを維持する。
旧plan01のbootstrap pinはこのcode変更へ更新せず、旧command/枠/承認を再使用しない。
今回の承認はOffline変更とlocal commitまで。新しい実機実行手順・再承認案・実測は作成/実施しない。
実TTS NO_GO、Loader/ABIと実Bの個別停止理由の未証明は残る。
