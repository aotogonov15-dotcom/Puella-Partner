# 実TTS製品準備：runtime入力の候補資料化

本書のcandidate v1は維持する。[保持専用PE v3](real-tts-retained-pe-v3.md)の別stage
`runtime-inputs-candidate-v2`は固定execution_targetsから用途を導出し、保持専用PEも既存範囲の構造・edge解析を省略しない。

[固定STOP診断](real-tts-stop-diagnostics.md)は既存のprivate logを再利用し、拒否reason・単体counter・elapsedを保存する。
旧Evidenceは更新せず、診断結果をadmissionや実TTS GOに昇格しない。

2026-10-30、実装基準 `84f3fd87713e19bd0ebfdd5408e2bf1c547a837b`。
本人が[preflight依存の限定整理](real-tts-preflight-independence.md)の保証差分を前提に、
既存coordinatorへの候補資料化段階、Offline実装・独立レビュー・local commitを承認した。
**実runtime取得、配置copy、実DLL/GPU/TTS、資産操作、source activationは未承認。**
01/02は消費済み・凍結。02のSTOP原因UNKNOWNを変更せず、成功や原因解明を先行必須にしない。

後続の[最終runtime準備計画](real-tts-final-runtime-preparation.md)では、56件だけを配置する別stageを
Offline実装した。本書のcandidate v1はcopyせず、最終targetだけを読む意味を維持する。

## 変更範囲

`tts_first_trial_coordinator.coordinate` は、別stage `runtime-inputs-candidate-v1` だけを
通常の `parent_scope → prepare → source → GUI` より前で扱う。
`NativeBindings.prepare_runtime_inputs` が公開された最終targetの候補を保存したら、その起動を終了する。
親/creator/Workerのadmission、prepared lease、資産copy、LocalWorker、Session、音声pipelineは変更しない。
新preflight、Host、runner、認可serviceは追加しない。既存CLIのprivate recipe保存/読取/Launchを再利用する。

| 入力field | 固定条件・意味 |
|---|---|
| `stage` | `runtime-inputs-candidate-v1`。通常recipeやschema 6信頼記録と別形式 |
| `preparation_id` | 小文字hex32桁。Launch名と同一generationに結合 |
| `launch_directory` | repo直下 `outputs/real-tts-inputs-<preparation_id>`。既存fresh/private Launchが所有 |
| `closed_source` | `app/smoke/tts_real_entry.py` の既知raw hash/size pin、role=source。最大1MiB、CLOSED必須 |
| `runtime_plan` | 保存済みfinal planのcanonical全文。下記の製品固定SHAに一致必須 |
| `profiles` | `parent` / `worker` の重複なし昇順subset |
| `targets` | 選択profileの `inputs[].target` から明示した重複なし昇順subset。raw表記も完全一致 |

plan SHA-256:
`306f4b75a440aea2a32e1ebf9cfa6123e9ad5f936943f67878f6e9dc3b810cd6`。
`tts_runtime_inputs.validate_spec` はこの固定値を用いる。
recipeから期待SHAやroot、上限、探索例外を差し替えない。
canonical recipeは16MiB以内で、既存 `--save-recipe` の排他保存・readback・ACL確認を通す。
この文書は実recipeや起動指示を発行しない。具体的なtarget subsetと実行は後の別承認で固定する。

## 読取scopeと保持

`tts_runtime_inputs` はpureなspec検証と借用reader処理だけを持ち、import時のruntime収集はない。
固定planの**target**を読む。`source`は対応の検査だけで、target欠落時のfallback/copyには使わない。
親の将来分離配置がなければ、そのtargetはSTOP。Worker等の既存targetだけを選ぶ部分資料化も可能だが、
出力は常に `complete_profiles=false`。全10,577 source候補の取得を要求しない。

許可rootは固定CPython、固定site-packages、公開 `irodori_tts` source、固定FFmpeg、
Partner app/scripts、将来の親専用runtimeだけ。さらに固定planのexact targetで絞る。
モデル/音声/checkpoint/credential、旧Evidence、OS/driver本文は採用しない。
private assetを読む `prepare`、第三者module import、DLLロード、全AST/import-site走査は呼ばない。

1. 生存中private recipeのexact canonical bytes、creator thread、Launch、未使用状態を確認する。
   試行開始後は失敗でも当該Launch所有者で使用済み。recipe scopeの作り直しで再試行できず、
   scope終了時に借用資格を失効させる。
2. 製品既存の `host` 非管理者/AppContainer拒否を実施する。sourceのメモリ値がNoneであることを確認する。
3. 既知source pinと自分が生成した `launch-created.json` のpinを `retain_items` で保持する。
   hash確認後の同一HANDLE callbackでsource slotのNoneを確認する。
4. 各targetは `retain_items([], directories=(parent,))` で祖先を先に保持し、
   `_retained/_snapshot` の同一HANDLEからhash/identity、必要なPE/metadataを読む。
   readerは当該creatorの生存scopeだけで利用できる。各read前後と終了時にidentityを再照合する。
5. 選択native/METADATAの直接親directoryのみ、祖先保持下で直接entryの名前/種別を確認する。
   再帰探索や追加名の本文取得はしない。追加/欠落native名は固定planの選択profileに照らしてSTOP。
   限定FindFirst/Next/Closeを同じgenerator内で所有し、FindCloseのBOOLも確認する。
   取得/列挙の例外やclose false/例外は既存UNKNOWN保持へ渡し、closeを再試行しない。
6. file/census scope返却後にsource/Launch pinを再照合し、private Launchへ
   `runtime-inputs.candidate.json` を排他保存する。source保持、recipe、Launch、log/stdioの返却後だけ
   公開結果 `RUNTIME_INPUTS_CANDIDATE` / `outer_returned=true` を返せる。

候補には観測path/hash/size/identity、PE import/delay/forwarderとsymbol、METADATA Name/Version、
直接native名を保存する。METADATAはLF/CRLFのheaderを扱い、Name/Version各1件・非空を要求する。
状態は `UNREVIEWED`、`admission=false`、`source_activation=false`、
`real_tts=NO_GO`、依存閉包/Windows loader contextはUNKNOWN。
候補はruntime record/ledgerの形式を満たさず、通常validatorにそのまま渡しても拒否される。

## 旧取得方式との保証差分

| 項目 | 本段階の保証・限界 |
|---|---|
| 認可前read | 承認された追加境界。未知hashのpublic targetを候補化する権限だけ。通常admissionの未pin許容は追加しない |
| pin/独立保持 | 通常の既知pin検証は無変更。候補をレビュー後にexpected pinへ固定し、後の親/creator/Workerが独立保持・再検証する |
| 本人識別 | 製品既存のprivate Launch/ACLと現行user所有を再利用。02の固定本人SID bindingは継承しない。別ユーザー実行を固定SIDで拒否する保証は本段階にはない |
| producer独立性 | 同一creatorの同期readへ限定。旧VerificationHostの独立した取得・帰還receiptは発行しない |
| 時間/停止 | 900秒のcooperative deadline。同期Windows I/Oの強制中断、旧Jobによるtimeout停止要求/回収10秒の代替保証はない。UNKNOWN保持は時間を超えて続き得る |
| HANDLE/終了 | 既存の祖先/leaf/recipe/Launch所有者が帰還まで保持する。取得/解放UNKNOWNは既存holdへ入り、成功・二重close・追加killへ変換しない |
| 信頼・資産・生成 | source認可、権利/透かし、prepared lease、Session/generation/owner、Job/Process/Pipe/HANDLE帰還は通常経路に残る。候補保存により省略しない |

上限はruntime file15,000、個別2GiB、hash/解析再読16GiB、直接entry60,000、
PE解析合計250,000 reads/128MiB（各PEは既存parser上限も適用）、候補JSON128MiB。
これと別に、既知source/Launch pin、private recipe、製品bootstrapの限定readが必要。
追加名、reparse/alias、pin/identity差、期限、短いread、PE/metadata不明、保存/返却失敗はSTOP。
固定phase/件数/容量と例外分類だけを既存STOP結果へ添え、例外本文やSIDを公開しない。

保存後にreleaseでSTOP/UNKNOWNとなった場合、候補fileが残ることはある。
fileの存在を成功receiptへ昇格させない。停止したrunのfileは保全し、再試行/修復/上書きしない。
schema 3/4/5、schema 6 v1、bounded-v2のadmission predicateは一切変更していない。
第三者全ASTを外した検出能力の差、native内部/既ロードmodule/ABIのUNKNOWNも維持する。

## 次に必要な具体作業

1. **親の最終配置準備**：既存planが指定するQt/shiboken/VCのfreshな分離targetについて、
   exact source→target、書込み範囲と新identity取得を別承認する。現配置のDLL10群BLOCKEDは残る。
   この実装にはcopyや既存配置の修復機能を追加していない。
2. **必要targetの候補資料化**：既にあるtargetと新targetを区別し、未充填値だけを選ぶ。
   exact recipe、CLOSED source/code/interpreter SHA、fresh Launch、読取/出力/上限、所有者と停止の差分を
   レビューしてから単回の実行を別承認する。旧02のSID認可/枠/手順を流用しない。
3. **独立レビューと固定**：観測値を別工程でplanへ照合し、module map/metadata/plugin/DLL/OS個別理由、
   expected pin、runtime record/ledger、通常recipeを固定する。元source identityをcopy後targetへ転記しない。
4. 既存資産/権利/透かしとexact activation/resealを確認し、製品LocalWorkerの1生成試験を別承認する。
   実ABI/GPU/再生はその初回機能試験で評価し、Offline PASSで代用しない。

02の原因修復、preflight03、全環境再取得、全AST/完全閉包の再導入、別LocalWorker再生成は追加しない。
今回の合格は資料化コードのOffline成立までで、上記実操作の承認ではない。

## Offline検証・独立レビュー

既存 `tts_dependency_offline_probe.py` / NativeTestGuardを再利用し、保存済み公開planのみstdinで渡す。
対象file/read/HANDLE/token/ACL/stdioは合成・fake。guard保護例外の追加はない。

最終自己回帰 `outputs/runtime-inputs-p08` は **135 PASS**、failure/error/guard違反0。
固定保存planの親/Worker/両profile target集合もpureに検証した。
独立Astra/high `outputs/runtime-inputs-ar02` も **135 PASS**、failure/error/guard違反0。
最終の取消再照合・単一component拒否は追加assertとp07/p08で確認し、独立コード再レビューGO。
既存117件と新段階18件を同一suiteで確認したもので、反復runの件数を合算しない。

固定plan/範囲逸脱/重複、source pin/CLOSED、thread/generation/失効/単回、同一HANDLE/祖先、
取消/容量/期限、METADATA、PE、native追加/欠落、部分保存/外側返却失敗、UNKNOWN保持、
候補の通常record拒否と通常親scopeの先行維持を検証した。
初回Astra指摘のpath確認の一時HANDLEを除去し、列挙HANDLEをFindCloseのBOOL確認へ修正した。
FindFirst/Nextの空/終了/error、close false/exception、limit/cancel/途中closeはfake kernelで確認した。
実OS APIの新経路、実target/ABI/実GPU/TTSの実証ではない。

p01はfake readerの引数不足、p02はactive source fixtureの長さ不整合で各1 ERROR。
修正後に通過し、失敗Evidenceも保全した。旧01/02のコード/Evidenceやguardの保護範囲は変更していない。
実効設定はsession metadataで Main `gpt-6.1-sol/xhigh`（Very High）、独立 `gpt-6-astra/high` を確認した。
実runtime/DLL/GPU/TTS/資産/通信/配置copy/source activationは未実施。
