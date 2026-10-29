# 実TTS初回統合：preflight依存の限定整理

2026-10-30、基準 `eebbaa090c4d974ba877bbd71ef6a453787ba20a`。
bounded-runtime-v2と案Bを継続する。全体architectureを再設計しない。
01/02は消費済み・凍結。02のSTOP発火原因UNKNOWNを保持し、成功扱いにも再実行対象にもしない。
本Taskは実runtime/資産/実DLL/GPU/TTSを扱わず、source CLOSED、実TTS NO_GO。

## 結論：製品に削除すべきpreflight成功gateはない

`app`の実TTS経路は、public-runtime-bounded-01/02、collectorのcandidate/completed/host、
restricted launcherの成功receiptを参照しない。製品が消費するのは、独立レビュー済みの完全な
plan、runtime record/ledger、expected pinと現在の保持identityである。
その材料のproducerを特定preflightに限定するfieldもない。

したがって02成功・02のUNKNOWN原因解明を先行必須へ追加しない。
必要証拠が別の承認済み経路で充足されれば、同じbounded-v2 validatorへ渡せる。
preflight成功要求の除去を理由に、未充填pin、identity差、UNKNOWNの欠落を許す変更はしない。

## 起動前に必要なものと実コード

| 必須の条件・証拠 | 消費するfile/function | 満たしても発行しないもの |
|---|---|---|
| 完全なschema6 plan、固定sourceのexact bytes、期限、command/cwd/environment | `tts_real_entry.RealTtsLaunch.admitted/matches`、`_validate_plan` | 閉鎖sourceへの起動権限 |
| 親/Worker宣言集合、両者の完全なruntime record/ledgerとexpected hash/size/identity | `tts_first_trial_coordinator.check_dependency_sets`、`tts_runtime_trust.validate_runtime_contract/validate_trusted_runtime` | producerの成功receiptによるadmission |
| 各入力のhash、同一HANDLE再照合、祖先保持、creator所有のinspect/read範囲 | `tts_entry_assets.check_item/retain_items/retain_inventory`、`stage_b_dependencies._retained/_snapshot` | 未観測pinの自己採用 |
| 親の事前資格と実行環境、source適用後の再照合 | `NativeBindings.parent_scope/active_scope` | 準備資格からsource認可への昇格 |
| creator/Workerの別HANDLEによる検証、prepared lease、generation/owner | `RealTtsLaunch.verification_scope`、`tts_real_entry.assemble_entry`、`_EntryBindings.dependency_scope`、`worker_runtime_inspector` | 親の結果の借用による独立検証省略 |
| exact module/metadata/plugin探索と有効DLL文脈、一意binding、直接native名照合 | `tts_bounded_runtime.validate_modules/validate_dll_bindings/BoundedRuntimeView` | native内部/既ロード/ABIの完全証明 |
| 固定資産と権利、個人ローカル条件、Sony UNKNOWNの明示、透かし | `asset_inventory`、`tts_personal_contract.validate_personal`、既存entry/LocalWorker生成経路 | runtime信頼からの資産利用許可 |
| Session/claim/prepare/1生成/再生/AppClose、Process/Job/Pipe/Thread/HANDLE帰還、reseal | `coordinate`、既存TtsService/Native owner/音声pipeline | 外側active0による内側exact帰還PASS |

## preflight由来の情報を分ける

| 情報 | 製品で必要な位置付け |
|---|---|
| 選択する最終targetのhash/size、raw identity、PE依存、直接native census、探索とmodule map | 必要な入力資料。既知pinは製品の独立保持で再検証できる。未取得分は別途資料化が必要 |
| METADATA Name/Version、Python version/OS build、元配置の不採用native neighbour | 選択・配布元・OS信頼理由のレビュー材料。数値や全候補件数だけでadmissionしない |
| candidate/completed/host/launcher-result、外側Jobの終了receipt | 当該取得作業の実施・帰還証拠。製品runtime record/保持scopeの代替ではない |
| 02専用owner認可記録 | 02の取得起動に結合した記録。旧枠を別の製品準備実行へ流用しない |
| 旧STOP原因UNKNOWN | 履歴として保存。製品の安全条件に不足する具体証拠とは別で、解明を一律の先行gateにしない |

最終scopeの10,577は旧取得案のsource候補unionで、全件取得成功が製品validatorのpredicateではない。
最終target、runtime ledger/record、親envelope等を含む実際の保持集合が正本になる。
元sourceのidentityをcopy後targetへ転記しない。OS/driverの個別信頼とアプリDLL pinを混同しない。

## 既存保持経路で初回資料を作れる範囲

`retain_items`は、各fileの`check_item`で既知hash/sizeを検証し終えてからsnapshots/inspectを呼ぶ。
既知hashがある入力の現在identityやPEを同じHANDLEから読む能力はある。
しかし現契約の`validate_trusted_runtime`は、そのidentityをレビュー済みrecord内のexpected identityへ照合する。
未充填hashのまま検証後callbackへ進む、callbackで新値をrecordへ埋戻す、保持が成功しただけで信頼する、という操作はできない。

低位の`stage_b_dependencies._retained/_snapshot`は未pin fileの物理readにも使えるが、
それだけでは当該readの認可範囲、候補の独立レビュー、runtime record、source認可を与えない。
既存collectorもこのprimitiveを使っている。単なる別CLIや名称変更による同じpreflightの再作成はしない。

現行順序は `coordinate → parent_scope → prepare(資産copy) → T0 → 外部review/source → GUI`。
`parent_scope`には既知pin/recordが必要で、`prepare`はprivate資産copyを含む。
現行`prepare`を初回public hash取得のためだけに呼ぶことも、初回観測をcreator/Workerへ押し込むことも不可。

## 最小の実行可能な変更案：製品準備に資料化を置く

追記：以下は前Task時点の提案と保証差分。本人の追加承認により、候補だけを保存して終了する限定段階を
Offline実装した。現行の入力/保持/終了契約と結果は[製品準備のruntime候補資料化](real-tts-runtime-input-preparation.md)を参照。
実runtime取得・配置copy・実起動は未承認のまま。下記の差分をadmissionの緩和へ拡張しない。

次の実装対象は、preflightを成功させる修正ではなく、**最終runtime targetと完成recipeを作る製品準備**とする。
ただし下記は新しい認可前read段階を作るため、このTaskの局所改善として自動採用しない。

1. `tts_first_trial_coordinator.NativeBindings.prepare_runtime_inputs`（新規候補）を既存準備frameへ置き、
   `coordinate`の`parent_scope`より前に限定public-runtime資料化段階を設ける案。
   source CLOSED、固定path一覧、最終scope/module map/DLL配置だけを入力にする。
   既存の固定 `runtime-plan.json` のsource/target対応を使い、採用入力や探索先を自動拡大しない。
   `_retained/_snapshot`と既存PE読取を再利用し、候補のhash/size/identityを得る。
   新Host、常駐runner、別認可service、preflight03は作らない。
2. 親の選択Qt/shibokenとVC8 DLLの最終配置が必要なら、**別途承認されたpublic配置準備**と結合する。
   最終targetを新identityで取得する。Workerの既存targetと合わせ、必要な未充填値だけを完成させる。
   保存済候補全体の再取得や第三者AST全走査へ戻さない。
3. 出力は未審査候補だけ。別の本人確認/レビューでpin、record、ledger、recipeを固定する。
   `save_private_recipe`は既存の固定済みrecipe保管に使い、観測値をそのrunのadmissionへ自動昇格させない。
4. その後の `parent_scope`、creator、Worker、BoundedRuntimeView、source/lease/owner/透かし/cleanupは現行のまま。

承認が必要な差分:

| 現状 | 提案との差分・残余リスク |
|---|---|
| 製品親scopeはexpected pin/recordを持つ入力の検証だけ | その前に未pin public入力を読む権限が増える。path/件数/容量/出力・取消の上限を具体固定する必要がある |
| 02の独立producer/本人SID binding/外側VerificationHost | 製品準備でのproducer独立性、本人識別、実行認可を別途指定する必要がある。旧02の消費済み認可は継承しない |
| 02 childの900秒timeout時Job停止要求＋10秒settle観測、外側帰還の独立記録 | 同一creatorの同期readへ移すだけではこの停止監督を維持できない。旧方式でも停止/実帰還/closeはUNKNOWNになり得る。既存取消/UNKNOWN保持の適用範囲と差分を承認する必要がある |
| 元配置の公開候補だけを読む | publicな最終配置copyを含める場合は追加write権限となる。既存file/環境/ACLを修復・変更せず、freshな限定配置だけを別承認する |
| 最終expected pinに対する独立検証 | 維持。未充填許容、同一run自己採用、source/資産/Workerの拒否緩和は提案しない |

必要なOffline受入条件は、public許可以外のpath/資産read拒否、候補がadmissionを発行しないこと、
キャンセル/取得・解放UNKNOWNの既存owner保持、candidate→独立review→固定pinの順序、
final target identity差拒否、DLL一意性、親/creator/Worker/source CLOSEDと全関連回帰である。
単回実機の認可はこの設計/実装承認とは別で、今はどちらも発行しない。

## 実TTS初回生成までの残存blocking

1. 親の最終DLL配置を確定し、必要なら限定public配置準備の承認を得る。現配置の10重複群はBLOCKED。
2. 最終targetの未充填hash/size/identityとPE/censusを資料化し、独立レビュー済みrecord/ledger/recipeへ固定する。
3. 既存の資産・参照権利/個人ローカル・透かし条件、exact source activation/reseal、1生成の実機承認を充足する。
4. 実ABI/GPU/Media/native内部選択は承認済み初回機能試験で評価する。bounded契約が保持する具体UNKNOWNをOffline PASSにしない。

02原因解明、preflight03、全環境再取得、全AST、LocalWorker単体再生成、SQLite Host03を先行必須に追加しない。
前Taskで変更したのは本説明と運用上の依存関係、合成回帰だけ。後続の限定承認を受けた候補資料化でも、
admission/独立保持の通常契約は変更しない。

## 今回のOffline確認

自己回帰 `outputs/preflight-independence-p01`、独立Astra/high回帰
`outputs/preflight-independence-ar01` は各117 PASS、failure/error/guard違反0。
追加2件は、preflight receiptなしの親/Worker資格確認とidentity差/source CLOSED拒否、
fake HANDLE/read scopeでのhash未設定・hash/size差によるcallback未到達と正常到達を確認する。
実file/Native保持互換性の実証ではない。実runtime/資産/実DLL/GPU/TTSは未実行。
レビューで関数対応表と900秒停止要求/10秒settleの記述を訂正した。
