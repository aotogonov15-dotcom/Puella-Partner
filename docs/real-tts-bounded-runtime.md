# 個人ローカル初回TTSの限定runtime契約 v2

本書のv2は維持する。保持専用PEの形式を限定追加する別IDの
[v3契約](real-tts-retained-pe-v3.md)は、実行/loadのAMD64制約と既存の全edge解決を維持する。

2026-10-29。案Bの限定改訂をユーザーが採用。**Offline実装。実source CLOSED、実TTS NO-GO。**
schema 6の `runtime_contract.id=personal-local-bounded-runtime-v2` とrecord.versionで明示選択する。
schema 3/4/5と `personal-local-trusted-runtime-v1` の意味は変更しない。
前TaskのSol/Highと独立Astra/xhigh評価を採用し、全第三者sourceの全AST site照合を新経路の必須条件から外す。
LocalWorker、Session、prepared lease、Native owner、保存・音声・AppCloseは既存経路を使用する。

## 安全保証と差分

全pinのhash/size/identityと同一HANDLE保持、親/creator/Workerの独立検査、PE import/delay/forwarder、
source認可/期限、資産保護、個人ローカル条件、Sony利用許諾UNKNOWN、透かし必須を維持する。
generation/owner、300/5/10/600/1200秒、Job/Process/Pipe/thread/HANDLE/WAV/Mediaの帰還責任も維持する。
候補・record・module map自体に起動権限はない。

失う検出能力は「全第三者sourceの全import/call構文箇所を列挙・照合し、不足を起動前に発見すること」。
選択後の構文エラー、未宣言の遅延import/optional入力は実行時STOPへ遅れ得る。
module mapはcall graphや依存閉包証明ではない。native内部のload/syscall、既ロードimageの実選択、
OS/driver/ABI/GPU互換性、透かし耐性、OSレベルの通信隔離はUNKNOWNを維持する。
新契約でも `dependency_closure=UNKNOWN` / `windows_loader_context=UNKNOWN` を出力する。

## recordとledger

外側record、inventory、identity、searches、native、os、unknown、execution、load_flagsの形式はv1と共通。
record hashの自己参照はなく、親recipe/launch-createdは既存別保持のまま。
追加安全source `app/smoke/tts_bounded_runtime.py` をplanへ必須pinする。
新ledgerは `version=puella-bounded-runtime-ledger-v2`。v1の `sites` を持たず、以下を持つ。

| field | 内容 |
|---|---|
| files/searches/os/dynamic | 既存分類・完全pin対応・理由・具体UNKNOWN。nativeの保全対象も含む |
| modules | `name,path,package,reason`。絶対pathの `.py`/`.pyd`、packageは固定init。全dotted parentも明示する |
| dll_bindings | `name,path,reason`。このプロセスでロード可能なDLLの唯一の絶対path |

modulesの各originは保持pinに含め、そのparentをmodule searchへ宣言する。
metadata searchはsite全体でなく個別 `.dist-info`。一般namespace package、zip/pyc-only、未知custom finderは
対応外として拒否する。後続の最終scopeでは、SciPy `_propack`だけを固定parent/保持directoryへ結合した
明示namespaceとして独立レビューし、限定対応を加えた。一般的なnamespace探索は追加しない。
CPython builtin/frozenは既存interpreter信頼の範囲。`os.path=ntpath`、`typing.io/re`は固定stdlib objectと
保持されたbase moduleへ一致する場合だけ既ロードaliasとして扱い、一般namespace例外を作らない。

## 探索と保持の対応

親は準備中にparent_siteをsys.pathへ追加しない。source適用後の既存admission/active custody内、
最初のQt import前からGUIの全物理帰還までBoundedRuntimeViewを使用する。
Workerは自分の独立保持・asset/scratch・loader成立後に同じviewを使用する。

view中はsys.pathを空にし、meta_pathをexact module finderだけへ限定する。未宣言名のfind_specは不在、
通常importはModuleNotFoundErrorとなり、後段PathFinderへfallbackしない。openaiは明示拒否する。
source loaderは常にsourceを読むため、既存pycを選択しない。既ロードmoduleのorigin/fullname/package pathも照合する。
metadataは選択distributionだけを返す。不採用のoptional metadataは本文を読まず仮想view上の不在とし、
宣言済fileの読取異常は例外にする。resources/metadata/loaderの捕捉済callableもview終了後は拒否する。
runtimeのlistdir/scandirは保持fileとその祖先だけを公開する。未pin readや探索逸脱、runtime変更、
外部通信/credential/外部processのPython audit経路を拒否する。親のStore等は当該root/evidenceで従来ownerが操作し、
資産/notice/runtimeの変更は許可しない。native内部アクセスをこの補助guardで全観測したとは扱わない。

same-HANDLE再照合は保持creatorだけが行う。別threadはview生存と現在source/期限を照合し、親HANDLEを借用しない。
既存Native creator/Workerは自分の独立保持を使う。view終了は既存AppCloseの全owner帰還後であり、
退出時の元frame再照合/UNKNOWN保持を変更しない。新しいcleanup ownerや監督threadは設けない。

## DLLの配置と選択

保持しただけのDLLはbare名bindingにも直接load許可にもならない。
有効探索範囲は宣言dll directoriesに、interpreterのapplication directory、選択pyd/DLLのDLL_LOAD_DIRを必ず含める。
同名の別pathがその範囲にあれば拒否する。離れた保持専用候補の重複は許せるが、load許可は与えない。
WorkerのAddDllDirectoryはledgerに記した範囲だけ。親も追加directory/loader symbolを制限し、
ctypes bare名を固定絶対pathへ変換する。登録順、hash一致、OS分類偽装、PATH fallbackは救済に使わない。

初期view成立時とPythonで観測できるextension/ctypes load前には、実dll directoryの直接native名を
**非filter列挙**で保持集合と比較する。未pin名を仮想viewのfilterで隠して通さない。
次回公開取得にも同じdirectoryのnative名censusと、必要候補の全保持を要求する。
namespaceの追加競合とnative内部loadを完全に防ぐOS隔離ではなく、これらは具体UNKNOWNとして残す。

## 次回取得の候補scope

後続の[最終scopeと取得手順](real-tts-final-runtime-scope.md)で、以下の初期候補から取得source/
将来target/module map/DLL選択を具体化した。本節の1,459/10,702件は初期候補の履歴である。

`tts_bounded_scope.select_saved_scope` は保存済First-05由来public scopeの**名前だけ**から候補を選ぶ純粋処理。
現物を読まず、旧hash/identityを転用せず、pinやadmissionを発行しない。

| profile | 採用する候補と理由 |
|---|---|
| 親 | 固定CPython/stdlib・Partner source/bootstrap、QtCore/Gui/Widgets/Multimedia/Network/Svgとplatform/media/image plugins、shiboken、YAML/typing/tomli。固定Fake LLMのためOpenAI SDKとその専用HTTP依存は除外 |
| Worker | 固定CPython/stdlib・entry/LocalWorker/VoiceEngine、Torch/torchaudio/torchcodec/CUDA配布依存、transformers/tokenizers/local HF、dacvae/audiotools、参照decodeのlibrosa/numpy/scipy/numba/soundfile、SilentCipherと関連data/metadata。package内は保守的に包含 |
| 両方 | 選択moduleのpackage init、lazy_loaderのpyi、選択dist-info、個別OS/driver、FFmpeg。依存追加は固定scope更新レビューを要する |

`__pycache__`/pyc/wheel archiveは実行viewへ選択しない。モデル/checkpoint/参照音声/credentialはpublic scope外。
Qtの不要moduleを外しても、同一dll directoryのnative名が見つかれば保全候補へ追加する別レビューが必要。
候補選別だけでDLL閉包を完成としない。

保存scopeによる初期候補は親1,459/Worker10,702件。親は既知VC runtime同名10群が残る。
これは固定探索条件を決める前のBLOCKED候補である。実runtimeの新規取得は本Taskで0。
選択path、bootstrap既ロード状態、必要なら公開runtimeだけの限定配置分離案を先に確定する。
現環境のcopy/install/ACL/探索設定変更はしない。配置分離が必要なら対象と影響への別承認が必要。

親の分離を検討する場合の具体候補は、fresh Launch内に選択Qt/shiboken/module/data/pluginを置き、
VC runtimeを各packageへ重複配置せず、DLL名ごとに選択した公開配布物を単一のruntime directoryへ置く方式。
canonical CPythonのapplication directoryに必要なVC runtimeはその既存pathを優先して選択条件へ含める。
選択根拠は配布元・version・依存要求・探索文脈であり、hashが同じだからという救済はしない。
copy後は新identityで独立pinし直す。この配置案は未実行・未承認であり、本実装にcopy機能はない。

次回取得はこの候補から確定した絶対path/種類/読取上限/個別directory census/専用fresh Evidence/timeout/単回条件を
固定レビューしてから本人承認を得る。取得対象はpublic fileのhash/identity/PE、選択metadataとmodule名/出典対応、
実行環境snapshotに必要な公開値のみ。全第三者AST台帳は不要。欠落や追加native名は停止し、自動拡大しない。
実source適用/資産/実GPU/TTS承認は別工程。旧preflight枠・旧T0・旧Evidenceを再利用しない。

実行方法は本Taskでは変更しない。将来、固定runnerのhash確認と短いConsoleHost起動指示へまとめられるが、
実行host/権限/Job/帰還条件を固定した新手順と本人承認が必要。Codex代行への自動移行はない。

## Offline検証

既存NativeTestGuard付き `tests/tts_dependency_offline_probe.py --bounded-runtime` を再利用する。
合成file/PE/identity/ownerだけを使用。新規Native Worker、Qt、実DLL試験ロード、GPU/資産/通信は0。
scope選別は `--bounded-plan-stdin` へ既存public scope JSONを入力する。guardの保護read例外を追加しない。
詳細な結果と途中失敗はTask専用outputsに保存し、旧Evidenceを変更しない。

2026-10-29最終自己検証 `outputs/bounded-runtime-p09` は84 PASS、failure/error/guard違反0。
独立Astra/high `outputs/bounded-runtime-ar05` は84 PASS、追加独立境界検証 `ar06` は6 PASS、各guard違反0。
追加6件には重複境界があるため合計を独立ケース数とはしない。最終判定はOffline実装GO、blocking findingなし。
scope/same-HANDLE/source失効/creator lease/親Worker独立保持/metadata/resources/同名DLLと退出を合成検証した。
既存Qt/Native実統合・GPU/TTS/実再生は本Taskの禁止範囲として実行していない。

途中p01はfixtureのmetadata root不正で10 ERROR、p03は旧minimal loader fixture互換で2 ERROR、
p04はfixture再構築でnative行不足の1 ERROR。修正後に再検証し、各失敗Evidenceを保持した。
p05は80 test自体が通った後、保存scope読取を既存guardが拒否したため工程全体は失敗。
このrunの先行result.jsonのpassed値を最終有効結果に数えない。guardの例外を増やさず、
明示stdin入力へ改めたp06は80 PASS/guard0、親1,459/Worker10,702の候補生成のみを確認した。
