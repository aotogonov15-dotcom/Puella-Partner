# 実TTS起動経路の四技術差分

2026-10-25 JST。四技術差分の基準 `fd2af33e70b14fd59e4d5d4cb296411aa2221966`。
[前Task](real-tts-entry-assets.md)で残った四点を限定オフライン範囲で修正する。
実source sealはNone、実TTS/GPU/API/credential・実モデルload・資産copy・環境変更は未認可である。
既存TtsService owner、Session、WAV、native transport、AppClose、資産custodyの帰還条件を維持する。

## pin構造検証の重複除去（2026-10-26追補）

基準は `f31f6f719745bcebf43b36a1e05285dd49a4318c`。実First-02の準備起動枠は
消費済みのまま保持する。旧Launch／trialの再実行、T0開始、source適用、実資産の全件再hashは行わない。

### 確認した負荷と期限

候補6,279行に対する最低25,116回は、hash回数ではなく停止確認callbackの保守的な下限である。
`retain_items`の各file、`check_item`の入口・streaming block／EOF・出口、祖先・inventory走査で
Stop／起動期限／現在sourceを照合する。そのcallbackの`admitted()`が同じcanonical JSONのdecode・
全行のschema／role／path／rights／transition／scratch制約まで毎回検証していた。
以前の候補では、これだけで12回／10.017秒となった。

以下は既存cold契約の記録である。別途採用された[二段階起動契約](real-tts-prepared-startup.md)の
準備済み起動10秒と区別し、この過去の判断・測定結果は変更しない。

起動10秒はcreator開始時の既存期限で、全file／pin JSON／祖先・launch directoryの物理検証、
CreateProcess、GUIからのResumeを含む。TtsService側のstart timerも維持する。
静的検証やhashを期限外へ移して成功扱いにする変更は行わない。

### 最小変更と安全性

`RealTtsLaunch`が同じimmutable `plan_bytes`の完全な非物理検証に成功した後だけ、
private frozen factsとしてwindow・command・cwd・environmentを保持し、確定後は再利用する。
constructorは従来どおりbytes型だけを検査し、closed sourceはdecode前に拒否する。
並行した初回callerは同じcompileを重複実行し得る。厳密な単回実行や認可receiptは追加しない。

現在sourceは各callbackで読み直し、exact `bytes`型と完全内容一致を要求する。
完全一致済みの同じimmutable source参照が現在値なら、参照同一性が内容一致の証明になる。
別objectは全bytes比較へ戻り、`None`・異なる内容・mutable bytes・bytes subclassは拒否する。
compile後にも現在sourceと`started_utc <= now < expires_utc`を再確認する。
matchesはexact command／cwd／environmentと、比較後のlive admissionも確認する。
成功admission、時刻、認可、file hash、physical custodyはcacheしない。

事前準備で検査できる不変bytesを再利用するが、実fileの成功判定を期限外へ移す案は採用しない。
同じnative creator frameで全対象のhash、source slot、identity、single-link条件、
非reparse／正規名と祖先handleを従来どおり検査・保持する。
書換え・rename／置換拒否、scope退出時のidentity確認、UNKNOWN保持、live witnessの
generation／launch object結合、解放前の無効化、OS thread帰還とackは変更しない。
親と子のcustodyを省略せず、ACL事前検査だけをTOCTOU対策と扱わない。

候補集合が必要最小の依存閉包であることは未証明だが、性能のために対象を削減しない。
親Qtと子Workerの実到達source／stdlib／DLL／package dataの完全pinは次回適用前レビューで充填する。
追加owner、Authority、cleanup機構、試験runner、期限延長は製品へ追加しない。

### 検証と残る限界

既存NativeTestGuardをcollection前に有効にし、既存VerificationHostでtreeを回収した限定検証を使用した。
合成6,279行・25,116回の実callbackは、coldなlaunch factsの初回完全検証を含めて
1.219秒、完全構造検証1回だった。実資産や実file保持の速度測定ではない。
source差替え、compile中失効／例外、時刻逆行、exact target変更、caller dict変更、
静的検証後の合成file改変拒否、authorize同期callback後・Resume前の再照合を確認した
（focused-06: 22 PASS／0 FAIL／0 ERROR／0 SKIP、guard違反0、host物理帰還・job active 0）。

途中結果はignored `outputs/tts-pin-performance-01`に保存する。
full runner事前検査は既存Fake named-pipe作成で停止した。limited-02はlog先指定漏れをguardが拒否、
limited-03はtest path指定誤り、focused-05は既存GUI無I/O testのbootstrap import順依存と
global Path monkeypatchによる報告ERRORで停止した。testはcoordinatorと同じ事前validator import順を
明示し、対象launch factsをcoldに保ったまま監視hookをreport前に戻すよう修正した。
limited-04の199 PASS／7 FAIL（hardlink作成4件のWinError5、既存native／GUI assertion3件）も保全する。
related-07は6 PASS／7 FAIL。coordinator／通常Fake GUIの拒否は、fixtureがrepository内であることを
SmokePathsが正しく拒否した試験設定エラーと確認した。repository外の新規tempを使うrelated-08も
fixture子directory作成エラーで1 PASS／16 ERRORとなり、GUI／native回帰は今回成立していない。
権限・guard・SmokePathsを変更して通さない。途中FAIL／ERRORを後続PASSで解消したとは扱わない。
診断時の既存runtime path出力逸脱もlocal記録へ残す。

Astra実subagentのxhigh設計評価とhighコード審査は、code＋focused限定Offline GO、blocking 0。
CPU改善は実起動10秒、実ABI／GPU／model／Media／cleanup成立の証明ではない。
実hash／handle取得を含む総起動時間、native pipeとhardlink fixtureの現環境不成立、continuous full suiteは
未確認として残す。実試験には新たな対象commit／trial／fresh領域／上限への明示承認と、
実値完全pin・activation／reseal全文の適用前最終Astraレビューが必要である。

## cold childのcustody import境界（2026-10-25追補）

`-I -S -B`の新規childでは、`_EntryBindings.dependency_scope`が資産保持へ入る時点では
site-packagesをまだ追加しない。`fresh_private_directory`のmodule-level importが
`emergency_files → conversation_store → PySide6`へ進むため、完全pinを充填しても
第三者依存の設定前に失敗するP1があった。

`check_private_dacl`は`_acl`内、`_native_path`は`fresh_directory`内の初回使用前だけに
importする。TTSが保持に使う既存`_facts`／`_close`／`_hold_unknown`はstdlibだけで利用できる。
site-packagesや第三者importをcustody前へ移さず、DACL判定・handle所有権・UNKNOWN保持・
release順・source seal・認可・保存・AppCloseの契約を変えない。

回帰は既存Native Isolation guardの固定probe入口を使う新規childで行う。
親pytestのimport状態を継承せず、test discovery用siteパスもcustody前に除く。
実`retain_inventory`／`retain_scratch`と製品の依存パス設定順を通し、設定後の合成libraryと
Qt importをpositive controlにする。Qtはこのprobeの確認用であり、実TTS childの必須依存を
自動的に増やす根拠ではない。候補・認可のtest stubは合成scopeだけで、実source sealはNoneのまま。

実行用pinは修正後に到達するsource／stdlib／package code・data・metadata／必要DLLへ絞る。
この修正により到達しなくなるQt／SQLiteの連鎖をTTS childへ残す必要はない。
guard自身のstdlibを含むprobeの観測一覧も、実workerの完全・最小閉包とは扱わない。
実モデル・GPU・ABI・JIT・参照decode・透かし・実Media・完全pin・start期限内成立は別の未検証事項である。

## 1. 完全pinの自己参照

旧schema2はcanonical planをsource literalへ埋め込み、その有効化後sourceのraw hashをplanへ戻すと循環した。
schema3では全fileの`kind`を必須とし、raw以外は唯一の固定source
`repo/app/smoke/tts_real_entry.py`、role=source、kind=sealだけを許す。
ASTでmodule-level plain assignmentが唯一であることを確認し、canonical literal bytesの値範囲だけをNoneへ正規化する。
それ以外の全bytes（他のcode・空白・commentを含む）のsize/hashを検査する。
slotは検証対象から消さず、**保持中fileのliteral値＝canonical(plan)＝loaded source pin**を別途完全一致させる。
候補作成時のみsealed Noneを扱い、実parent/childのretentionはactive値を必須とする。
重複/annotated/chained/dynamic assignment、別path/kind、slot内外改変、不変bytes/hash不一致を拒否する。
manifest/JSON/envからこのsource-owned sealを有効化する入口はない。
pin JSON自身を`files`へ入れることは禁止する。親・子の既存retention scope内で、source-owned
canonical bytesから導出したsize/hashとpin JSONを照合し、そのfile/祖先handleも保持する。
hardlink/reparse/欠落/改変を拒否し、早期の未検査pathからのbody readを削除した。JSONはexact readのみ、書込不可。

## 2. activation / resealの結合

自由な非空文字列を廃止し、schema3の両fieldはversion/target/slot/normalized source hash/
canonical-plan-bytesへのbinding/前後状態からなる固定recipeとする。
recipeは完成diffを自己包含しない。`render_changes()`がsealed sourceと完全planから、active/resealed全postimageと
activation/resealのraw unified diffを決定的に生成し、`verify_changes()`が全bytesを再導出して照合する。
完成postimage/diffのraw hashは外側evidenceへ保存できるが、inner planに戻して循環させない。
実sourceへの適用機能・自動解除・新しい認可台帳は追加しない。
後続の実承認後、充填済みpinと生成された実diff全文をAstra/highが適用前にレビューする条件を維持する。

## 3. GUI応答性とlive custody witness

旧`admitted()/matches()`はGUIの各admission/Resume/wireで全fileをhashした。
GUI側は不変canonical bytesの構造、現在のsource seal・期限・exact command/env/settingsの照合に限定する。
file.stat、refs読取、directory走査、native path照合、hashはGUIでは実行しない。

全fileの物理検証は**既存native creator thread**でCreateProcessより前に行う。
既存`retain_inventory`でfile/祖先handleを保持し、source slotも再検査する。
CWD/home/tmp/import roots/evidence/SystemRoot/PATH等の全launch directoryも物理検査・保持し、GUIから移した検査を落とさない。
dedicated root/fileの最小path深さは維持する。SystemRoot/WINDIRとそれらに完全一致するPATH項目だけ、
`C:\Windows`相当の2 componentを許し、reparse/正規名/identityの物理検査と保持は省略しない。
全検証完了後だけexact native slot/generation/launch object/plan bytesに結合したlive witnessを公開する。
保持fileをclose/reopenした結果を成功cacheとして流用しない。
CreateProcess/Resume/wireでは、現在のsource・期限・Stopとlive witnessを既存Product lock/資源lockで再照合する。
authorize等の同期callbackが返った後にも、Resume直前で再照合する。lockを保持していても時刻・失効は進む。
論理的な予約受付だけを、検証済みの物理起動・Session READYと扱わない。

検証時間も既存start 10秒内に含め、延長しない。streaming block前後・各file/走査・CreateProcess/Resume前に
cancel/期限を確認する。遅いI/Oが帰還していない場合は未完を保持し、同期joinでGUIを止めない。
失敗/Stop/失効/UNKNOWNは枠を戻さず、同じcreator frame・TtsService slotが回収する。
tree/pipe/native handle帰還後、asset scopeを閉じる**前**にwitnessを無効化する。
scope/native owner OS thread帰還と最終snapshot ackまで既存physical barrierを維持する。
childもentry scopeで資産を再検証・保持してからGPU依存importへ進む。parentの検証をchildの自己申告で代替しない。

Windows fixtureで属性only handleでは空directoryのrenameを拒否できないことを観測した。
TTS directory保持は`FILE_LIST_DIRECTORY|READ_ATTRIBUTES`（`0x81`）、share read/writeのみとした。
同じ既存custody契約を使うfresh-directory helperも、parent `0x20081`／新規directory `0x120081`へ
LIST_DIRECTORYの1 bitだけ補う。追加readが拒否されても属性onlyへfallbackしない。ACL内容・owner・作成回数は変えない。
共有helperは合成NativeModelで確認し、実SID/ACLでの新規作成は実施していない。
[MicrosoftのCreateFile共有契約](https://learn.microsoft.com/en-us/windows/win32/api/fileapi/nf-fileapi-createfilea)
と[MS-FSAの共有検査](https://winprotocoldoc.z19.web.core.windows.net/MS-FSA/%5BMS-FSA%5D-200304.pdf)を参照した。

## 4. generation専用scratch cache

`cache/torch`と`cache/numba`だけをgeneration専用scratchとして明示する。
両directoryは新root準備時に作成済みであることを要求し、entry/parentが勝手に既存領域を修復・再利用しない。
初回に空であること、全祖先とdirectoryの非reparse/canonical identityを検査・保持する。
childのpolicyはこのscope中だけscratch read/writeを許し、close前に無効化する。
次generationで内容が残っていれば拒否し、自動削除やadoptはしない。

全pinned roles、entry/interpreter、import/DLL roots、reference、rightsはscratchとdisjointであることを必須とする。
保護HF hub/Models/assets/licensesと全pinの書込拒否は維持する。
scratch各accessでもreparse/alias/hardlinkを拒否し、後発linkで保護資産へ逸脱しない。
read/write双方のopenは両方の契約を満たす必要がある。
scratchのimport search pathとctypes DLL loadを拒否し、code/DLL/checkpointのbody openも許可しない。
許可suffixは`.nbc/.nbi/.json/.lock/.tmp/.cache/.txt/.log`に限定する。
installed Numbaの`core/caching.py`をimportせず静的照合し、stdlib TemporaryFileの`tmp`＋8文字probeと
`.nbi/.nbc.tmp.`＋16桁hexのatomic write名も限定して許可する。任意temporary名へ拡張しない。

`.nbc`は機械コード、`.nbi`等はpickleを含み得る。拡張子が内容を安全にするとは主張しない。
これは**空scratchへ同じgenerationの信頼済みpinned依存が生成したJIT再読**を認める契約で、
外部/persistent cacheや任意inputを信頼する機能ではない。
Python auditは引き続き補助境界であり、native全syscallのsandbox/TOCTOU耐性を証明したものではない。
未対応の実依存要求が判明すれば停止し、global cacheや任意file読取へ広げない。

## 検証と後続の残件

既存Native Isolation runner、Windows実Qt、固定stdlib Fake Worker、合成identity/pin/source/file/Mock clockを使用する。
追加runner、Worker/cleanup service、return observer、新規Trial Authorityは作らない。
slot/recipe/postimage改変、source保持、scratchの既存file/後発link/import/DLL/asset転用拒否、
遅いhash中のQt timer、Stop/失効/revoke/timeout/部分失敗、scope close中のquit拒否と同owner帰還を確認する。
最終件数・途中失敗・実Main/Astra設定・実spawn/followup・保護比較・commitは
ignored `outputs/real-tts-technical-four-01`を正本とする。

| Run | PASS / FAIL / ERROR / SKIP | 対象 |
|---|---:|---|
| focused-08 | 151 / 0 / 0 / 0 | pin/diff/custody/cache、実Qt中の遅いhash・Stop/失効/UNKNOWN帰還、fresh helper Fake API |
| focused-10 | 1 / 0 / 0 / 0 | 最後の浅いSystemRoot/PATH整合差分だけを再確認 |
| related-09 | 12 / 0 / 0 / 0 | native部分起動、Session READY/切替、Resume取消、Stop、通常GUI/Fake Media/AppClose、物理帰還 |

上記はguard valid・違反0、28 preflight＋target全hostの物理帰還/job active0を確認した。
related-09のnative return group10・suspended3・without-finally1をexact native証拠で評価し、
child finally未実行をfinally成功へ読み替えない。pytest SKIPとTIMEOUTは0。
途中runはfocused-01=66 PASS、four-02=28 PASS、focused-03=94 PASS、native-04=93 PASS、
focused-05=95 PASS、focused-07=107 PASS。重複実行を一意なtest数として合算しない。
focused-06は**105 PASS/1 FAIL**（空directoryのrename保持不足）で、その実失敗を保全する。
native-04のcold-import probeはdeselected。無変更の実依存cold importやcontinuous full suiteは確認していない。

実サブエージェント`/root/astra_tts_four_fixes`を`gpt-6-astra`/`high`で明示spawnした。
spawn call `call_e5c3fe11a97b4340a8fd4cee7a7cea72`、子turn_context各回も同model/effortを確認した。
既存creator ownershipを維持する条件で、directory検査の移管漏れ、authorize後の期限/失効再検査不足、
浅いSystemRoot/PATH、pin JSON保持の指摘を修正し、同agentの重点再レビューで
**限定Offline PASS、blocking 0**。独立probe・編集・commitは行わず、実コード・証拠を独立に読んだ判定である。
Mainも実turn_contextで`gpt-6.1-sol`/`xhigh`を確認した。

| 区分 | このTask後に必要なこと |
|---|---|
| 技術 | 四点の実装・Fake検証・独立レビューは完了。実試験の完全inventory/対象SHA/root/evidenceの充填とrawdiffの適用前最終レビューは実承認後に行う |
| 許諾・参照音声 | Sony checkpointの対象revisionと適用許諾、参照話者の同意・conditioning/複製/生成物/保持範囲。根拠取得までUNKNOWN、実行不可 |
| 実GPU環境 | GPU/VRAM/BF16、DLL/ABI、実モデルsharing、Runtime/neutral prepare、JIT要求、透かし、実波形・Media・物理cleanup。今回のFake成功では証明しない |

既存の実試験上限（worker/Runtime/各phase/generate/play各最大1、本人確認後最大60分候補、
API/credential0、既存短いphase期限優先）、適用前の実Astra/high最終レビュー、新たなユーザー実承認を維持する。
Sony/参照権利、pin不一致、通信要求、OOM/TIMEOUT/UNKNOWN、保存/cleanup未完では新処理停止・保全。
同ownerのcleanupだけを継続し、再生成・再起動・T0延長・枠補充を行わない。
過去FAIL/ERROR/TIMEOUT/Qt native異常/強制GC、continuous full suite未実施、cold fixture 7件/13 Gitfixture未確認、
Response05原因UNKNOWN、P3、2026-10-17方針の独立原文所在UNKNOWNは解消したと扱わない。
