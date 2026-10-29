# 実TTS最終runtimeの配置・資料化計画

2026-10-30、基準 `e575d28f34eb92e8d3663f2fae975a115f502111`。
今回はOffline補助と操作計画だけ。実runtime読取/copy、実DLL/GPU/TTS、資産操作、source activationは未実施・未承認。
01/02は消費済み・凍結し、02の原因UNKNOWNを維持する。

実施後の追記：本人の別途承認によりAは56件の配置・readbackと正常帰還を確認した。
BはPE解析中にSTOPし、完成candidateは保存されなかった。全4 entry枠は消費済み。
配置/receipt/plan01/Evidenceを保全し、再copy・再実行・修復・削除を行わない。
後続の[PE読取効率のOffline改善](real-tts-runtime-dependencies.md)でも実runtimeを読み直さず、
旧plan01/command/承認を更新・流用しない。以下の操作計画は実施時の凍結契約として残す。

## 確定した対象

正本は保存済みfinal plan、SHA-256
`306f4b75a440aea2a32e1ebf9cfa6123e9ad5f936943f67878f6e9dc3b810cd6`。
新しい候補全体やAST閉包を作り直さない。

| 記号 | 固定絶対path |
|---|---|
| R | `C:\onseiAi\Puella-Partner` |
| P | `C:\Users\aotog\AppData\Roaming\uv\python\cpython-3.10.20-windows-x86_64-none` |
| S | `C:\onseiAi\Irodori-TTS-cuda-demo\Lib\site-packages` |
| T | `C:\onseiAi\Puella-Partner\outputs\real-tts-parent-runtime-v2` |
| U | `C:\onseiAi\Irodori-TTS\irodori_tts`（公開source、STRICT READ-ONLY） |
| F | `C:\onseiAi\Puella-Smoke\dependencies\ffmpeg\btbn-n8.1.3-18-20261015-lgpl-shared\extracted\ffmpeg-n8.1.3-18-g46d899d7a0-win64-lgpl-shared-8.1\bin` |

親952 / Worker10,204のtarget集合は重複810、**unique 10,346**。
旧取得案のunique10,577 source候補とは別集合である。
親module map821 / Worker9,157、保存planのrequired module欠落0は保存資料上の値で、現物互換性の証明ではない。
候補化はtargetのhash/size/identity、PE、METADATA Name/Version、直接native名を取得する。
直接censusは169 directory。未宣言名の本文や新しいsubdirectoryは追加しない。
実行時はexact module/metadata/plugin/DLL viewで制限し、manifest縮小だけでS全体を探索可能にしない。

## DLL10群と56ファイルの配置

| basename | 選択source | 最終target |
|---|---|---|
| vcruntime140.dll / vcruntime140_1.dll | P直下のcanonical interpreter配布物 | Pの同じpath。copyなし |
| concrt140.dll / msvcp140.dll / msvcp140_1.dll / msvcp140_2.dll | S\PySide6のQt配布物 | T\binの同basename |
| msvcp140_codecvt_ids.dll / vcamp140.dll / vccorlib140.dll / vcomp140.dll | S\PySide6のQt配布物 | T\binの同basename |

S\PySide6とS\shiboken6にあるVC重複copyを実行探索範囲へ持ち込まない。
hash一致・登録順・OS分類付替えを選択理由にせず、既存S/Pを変更・削除しない。
T内のQt/shiboken packageにはこれらVC copyを置かず、共通binの8個とPの2個に固定する。
推移native依存、既ロードimage、API-set/KnownDLL/SxS、実ABIはUNKNOWNのまま。

copy対象は `parent.inputs` の `source != target` **56件だけ**。
完全な絶対source/targetは承認bundleの `parent-copy-map.json` に固定する。recursive copyやcopy2は使わない。

| sourceの相対集合（基点S） | target | 件数 |
|---|---|---|
| PySide6の上記VC runtime | T\bin | 8 |
| PySide6のQt6Core/Gui/Multimedia/MultimediaWidgets/Network/Svg/Widgets.dll と各Qt*.pyd | T\site-packages\PySide6 | 14 |
| PySide6\plugins\imageformatsのqgif/qicns/qico/qjpeg/qpdf/qsvg/qtga/qtiff/qwbmp/qwebp.dll | Tの同package相対path | 10 |
| PySide6\plugins\multimediaのffmpegmediaplugin/windowsmediaplugin.dll | Tの同package相対path | 2 |
| PySide6\plugins\platformsのqdirect2d/qminimal/qoffscreen/qwindows.dll | Tの同package相対path | 4 |
| PySide6の__init__/_config/_git_pyside_version.py とsupportの__init__/deprecated/generate_pyi.py | Tの同package相対path | 6 |
| shiboken6の__init__/_config/_git_shiboken_module_version.py | Tの同package相対path | 3 |
| shiboken6のShiboken.pyd / shiboken6.abi3.dll | Tの同package相対path | 2 |
| shiboken6のpy.typedとlib\cmake\Shiboken6の6 cmake files | Tの同package相対path | 7 |

Tと必要subdirectoryは合計13、既存fresh/private directory primitiveでtop-down排他作成・保持する。
親専用配置だけを増やし、既存環境・ACL・PATH・インストール済packageへ変更を加えない。
選択dist-infoはSの固定pathを保持し、metadata viewで対応する。SのQt DLL directoryをfallbackにしない。

## Offlineで補った実行経路

既存 `scripts/run_real_tts_first_trial.py` とprivate Launch/recipeをそのまま使う。
`runtime-parent-layout-v1` は別stageとして追加し、既存 `runtime-inputs-candidate-v1` のtarget-only契約は不変。

`tts_runtime_layout.validate_spec` が固定plan/既知CLOSED source pin/Launch世代と56写像を検証する。
`NativeBindings.prepare_runtime_layout` は既存creator/単回scope、host検査、source/Launch pin保持の中で
13 directoryを `WindowsPrivacy.fresh_directory` により作成する。
sourceは既存祖先保持＋同HANDLEから読み、targetは `exclusive_stream` で排他write/flush/fsync/closeし、
別HANDLEでreadbackする。target single link、新identity、size/hash一致を要求する。
この一致は**転送確認だけ**。観測source hashを信頼pinへ採用しない。

全配置scope/source/recipe/Launch/log/stdio帰還後の公開結果は
`RUNTIME_PARENT_LAYOUT_CANDIDATE`, `outer_returned=true`, native exit0。
保存物 `parent-layout.candidate.json` はUNREVIEWED / admission=false / real_tts=NO_GO。
同じ起動で候補v1、通常parent_scope、資産prepare、T0、source、GUIへ進まない。

`scripts/prepare_runtime_layout_plan.py --prepare-only ...` は保存planとrepo sourceから
2 recipe/copy map/固定command/manifest/freeze recordを作るOffline authoringだけ。
実行mode、runtime discovery、owner発行、既存01/02のentry呼出しはない。
Python exe/DLLの期待hashは既存保存値を再利用し、現物一致の新しい証明にはしない。

## 次に本人が承認する実操作

承認bundleは `R\outputs\runtime-final-preparation-plan01`。
完成commit、manifest/command SHA、2つのfresh Launch絶対pathはfreeze-recordで固定する。
以下のA/Bだけを一括承認候補とし、BはAの実帰還・保存receipt・Git/保護状態を読み取り専用で照合した後だけ実施する。
操作前のread-only照合ではT/両Launchの不存在、Tのvolume空き1GiB+64MiB以上も確認する。
これは配置途中の空きを予約する保証ではなく、不足が明らかな場合は作成前にSTOPするための条件である。

| 操作 | 読取・write・回数・上限 |
|---|---|
| A：親配置 | S\PySide6/shiboken6のexact56 sourceだけを読みTのexact56 targetへcopy、readback。creator1回、保存entry1回。file56、個別256MiB、write1GiB、source+readback2GiB、cooperative900秒、receipt1MiB |
| B：target候補化 | 固定parent/workerのunique10,346 target、直接169 directory。creator1回、保存entry1回。既存v1の15,000file/個別2GiB/read16GiB/60,000entry/PE250,000 reads・128MiB/result128MiB/cooperative900秒 |
| 共通bootstrap | canonical P\python.exe/python310.dll、固定repo bootstrap code、現在recipeとmanifestのhash/ancestor検査。command毎のpin readは128MiB、個別16MiB、manifest1MiB以下。事前・終了後に同じpin照合 |
| Git/保護確認 | 承認commit/branch/root、remoteとpush設定、既知tracked2差分145行/固定SHA、untracked5、旧Evidence/source CLOSEDを本人操作前・A後・B後にCodexが同等の読取専用確認。新たなGit mutationや保護file本文の解析を含まない |

本人の通常・非管理者・非AppContainer・64bit Windows PowerShell5.1 ConsoleHost、2 windowを使う。
1. window Aでlayout-start-command全文を一度実行し、既存 `before_recipe` で待つ。
2. window Bでlayout-save-command全文を一度実行。既存固定entryへcanonical recipeをbinary stdinで渡す。
   `RECIPE_SAVED/outer_returned=true`、exit0、通常prompt復帰を確認してからwindow AでCONFIRMを一度入力する。
3. Aの配置結果・exit0・prompt帰還を報告。Codexが保存物とGit/保護状態をread-onlyで照合する。
   不一致/UNKNOWNがなければ、同じ一括承認条件内で次へ進む。
4. window Aでinputs-start-command、window Bでinputs-save-commandを各一度実行する。
   保存entry帰還後だけAでCONFIRM。Bの候補結果・exit0・prompt帰還後にread-only評価する。

保存commandは固定 `C:\Windows\System32\cmd.exe /d /c` を**binary stdinのfile redirectionだけ**に使う。
任意文字列評価やPowerShell text pipelineでJSONを再encodeしない。新runner/Hostは作らない。
.ps1、.bat、ExecutionPolicy変更、Bypass、IEX/EncodedCommand、Codex代行を含まない。
command自身が強制するのはConsoleHost/PS version・bootstrap/recipe hash・reparse・native exitであり、
Git/remote/既知差分の前後確認をPython内部で実施したと誤記しない。
shell hash照合は実行全体にわたる同HANDLE保持ではない。製品内のsource/copy読取保持と区別する。

1つでも事前拒否・失敗・取消・TIMEOUT・UNKNOWNなら当該単回枠を消費し、Bへ進まない。
4 entry呼出しを超える起動、再保存、再copy、別root、枠補充、修復、追加killは許可しない。
T/Launch/部分fileを保全し、上書き・削除・再作成しない。Tが残ればfresh retryはできず、処置は別判断とする。
保存後のclose失敗でreceiptが存在しても成功としない。
cooperative期限で同期I/Oを強制中断できる保証や旧Job監督はない。UNKNOWN保持は900秒を超え得る。
旧02の固定本人SID保証も継承しない。current-user private ACLと既存非管理者/AppContainer拒否を使用する。
追加の本人SID独立取得/固定記録/旧owner認可の流用は計画に含めない。
既存WindowsPrivacyはprivate ACLの作成・検査にcurrent-user SIDを内部使用するが、SIDを表示・記録しない。

## 候補からpin / ledger / record / 通常recipeへ

候補は入力資料だけ。別レビューでpath/採用理由・PE edge・module/metadata/plugin/DLL対応と配布元を確認する。
配置56 targetはAのtransfer receiptとBの候補をpath/size/hash/最終target identityで照合する。
各fileは順次観測であり集合全体のatomic snapshotではない。両観測の差やsource→target対応の不一致はSTOPし、
新値の自動採用や転送証拠の省略で救済しない。
未宣言PE edge、missing file、binding衝突、pin/identity差など既存のhard拒否を解消してから固定する。
native内部/既ロード/OS-loader/ABIのUNKNOWNは消さず、schema6本人限定契約で具体的対象と理由を記録する。
完全依存証明や実ABI PASSは新たな先行条件にしない。

| 固定順 | 実コードに対応した作業 |
|---|---|
| 1：target pin草案 | 候補をplanへ照合し、別レビュー後に親952/Worker10,204の採用pinを確定する。rawは候補の最終target size/hash/identityを用い、copy前source identityは転記しない。source sealはnormalized pinを使いidentity=null（`_inventory`） |
| 2：ledger | 親は後の実trialのlive private Launch/parent-runtime.json、Workerは `worker_ledger_path(plan)` のroot兄弟path。bounded-v2のfiles/modules/searches/dll_bindings/os/dynamicを記入。ledger自身をfilesから除き、後のrecord pathをfilesへ含める |
| 3：生成制御fileの観測 | レビュー済みcanonical bytesを既存 `exclusive_stream/exclusive` で新規保存し、`_opened(strict_release=True)/_snapshot` の同HANDLE readbackでledgerのhash/size/identityを得る。candidate v1へ任意file例外を追加しない |
| 4：record | `conditions` とparent/worker各profileを記入。inner inventoryはrecord自身を除きledgerを含む。exact searches/native/os/execution/load_flags=0x1100、具体UNKNOWN subjects/reasonを `validate_trusted_runtime/_profile` へ対応させる。ledger観測を別レビュー後にrecord bytesを固定・排他保存する |
| 5：outer pinとrecipe | recordの観測raw pinをplan.files/parent_files双方へ入れる。通常recipeにcopies25/rights/資産pin、dependency_sets、parent_site=T\site-packages、trial paths/argv/cwd/environmentを固定し、別レビューを受けて既存save_private_recipeで保存する |
| 6：既存独立検証 | parent_scope、creator/Workerそれぞれのretain_items/retain_inventoryとvalidate_trusted_runtime、prepared lease、source認可、Session/owner、透かしとAppCloseへ接続する |

record→recipe→recordの循環を作らない。親のlive `recipe.json/launch-created.json` は既存
`_parent_runtime_items` の2 envelopeだけをinner runtime集合から除き、保持/parent noticeには残す。
parent_plan_bindingが許す3生成notice/timestamp以外を可変にしない。
親exact環境はrecord `_execution/check_execution` の固定key/value/argv/cwdを満たす別の実TTS承認対象で、
今回のShell環境をそのまま信頼recordへ採用しない。

上表3〜5の制御fileの新規write/identity観測と、資産25copy/権利確認はA/B承認案には含めない。
必要bytesがA/B後のレビューで初めて確定するため、具体bytes/path/pinを提示して別途承認する。
候補取得が成功しても通常recipe全体READY・source grant・実TTS GOへ昇格しない。

## 解消したblockingと残件

解消：56件のexact配置操作コード不足、配置→候補化の起動手順不足、最終target/census件数と範囲の不明確さ。
残件の優先順は、(1)本人のA/B実操作承認と現物配置/観測、(2)独立レビューと上表のpin/制御文書固定、
(3)既存資産・参照権利/個人ローカル・透かし条件、exact source activation/resealと1生成の実試験承認。
実Loader/ABI/GPU/再生は初回機能試験の評価対象として残す。
02修復/再実行、03、新Host、全環境再収集、全AST、LocalWorker単体再生成は追加しない。

## 検証記録

既存guarded Offline suiteに配置・plan生成の7件を加えた。
最終自己回帰 `outputs/runtime-layout-p04` は **142 PASS**、failure/error/guard違反0。
独立Astra/high `outputs/runtime-layout-ar02` も **142 PASS**、failure/error/guard違反0。
配置helperとplan/固定command/承認境界の独立レビューはGO、blocking findingなし。
manifest前後照合、13directoryの表記、既存privacyのSID内部利用の説明を修正した。
最後のpin read予算はmanifest hash/JSON読取も加算するように揃えた。

preview03はguard違反0でOffline生成し、4 commandのParser.ParseInputエラー0。
これはWindows PowerShell5.1でのnative実起動成功の証明ではなく、commandは未実行。
final plan01は完成local commitを結合してfresh生成し、SHA/recipe/map/commandの監査を行う。
合成target/copy/readback/owner/失効/上限/途中失敗/UNKNOWNと既存bounded-v2/通常契約を検証した。
実runtime/候補DLL/資産/通信は未使用。source CLOSED、旧EvidenceとSQLite145行/untracked5は維持する。
Mainはsession metadataで `gpt-6.1-sol/xhigh`、独立レビューは `gpt-6-astra/high` を確認した。
