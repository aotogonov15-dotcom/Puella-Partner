# 実TTS起動経路の四技術差分

2026-10-25 JST。四技術差分の基準 `fd2af33e70b14fd59e4d5d4cb296411aa2221966`。
[前Task](real-tts-entry-assets.md)で残った四点を限定オフライン範囲で修正する。
実source sealはNone、実TTS/GPU/API/credential・実モデルload・資産copy・環境変更は未認可である。
既存TtsService owner、Session、WAV、native transport、AppClose、資産custodyの帰還条件を維持する。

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
