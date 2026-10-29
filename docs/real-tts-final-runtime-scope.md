# 初回生成runtime scope・DLL選択・公開現物照合

2026-10-29。基準 `f86c685bce287f4e3f2491d3bb7521939d1305e6`。
`personal-local-bounded-runtime-v2` の取得sourceと将来実行targetを固定するOffline工程。
実runtime読取、DLL試験ロード、実GPU/TTS、source activation、配置変更は実施しない。
sourceはCLOSED。通常schemaとschema 6 v1、各owner/資産/lease契約を変更しない。

## 固定した二つの集合

`app/smoke/tts_final_scope.py` が保存済public scopeの名前から決定的に生成する。
取得scopeはpublicな**元file**だけ。runtime-planは必要な将来target、module map、探索条件を記す。
旧hash/identityを転用しない。copyする場合は新targetを新identityで独立検証・pinする別承認が必要。

| profile | 取得source | 将来保持target | module map | metadata | plugin dirs | DLL binding |
|---|---:|---:|---:|---:|---:|---:|
| 親 | 1,183 | 952 | 821 | 7 | 1 | 50 |
| Worker | 10,209 | 10,204 | 9,157 | 70 | 0 | 74 |

取得unionは10,577 files、直接censusは168 directories。件数は必要性の証明ではない。
runtime-plan.jsonに各元path、target、理由、module名、data-only分類、DLL選択根拠を全件記す。
これは閉包証明や現物pinではない。必要module欠落・重複origin・DLL競合があれば準備を拒否する。

## 採用理由と探索の対応

| 範囲 | 根拠と限定 |
|---|---|
| 親Qt | app/main.py、main_window、tts_service、audio_playerがQtCore/Gui/Widgets/Multimediaとshibokenを使用。QtNetwork/Svg/MultimediaWidgetsとplatform/media/image pluginは同経路の配布依存候補として包含。Qt3D/QML等はtargetへ採用しない |
| 親設定 | Voice/Profile読取のyaml/_yaml、typing_extensions、tomli。固定offline_fake(first_tts_trial=True)なのでOpenAI SDKとその専用HTTP依存を除外 |
| Worker engine | tts_real_entry.assemble_entry→tokenizer/watermark→VoiceEngine→LocalWorker。Torch/torchaudio/torchcodec、transformers/tokenizers/local HF、dacvae/audiotoolsと依存をpackage単位で保守的に選択 |
| decode/透かし | 参照decodeのlibrosa/lazy_loader/pyi、numpy/scipy/numba/llvmlite/soundfile等、SilentCipherとdata/metadata。ML importや生成で実証したとはしない |
| CPython | canonical3.10.20/bootstrap/stdlibの遅延importを保守的に保持。test/idlelib/turtledemo/ensurepip、pyc/wheelは除外。builtin/frozenは既存interpreter信頼 |
| Partner/upstream source | 既存製品composition、認可・保持・終了のsource。upstreamは保存scopeのirodori_tts公開source名のみ。新たなupstream本文読取なし |
| native neighbours | 元のeffective directory内の全保存済native候補を観測対象へ含める。将来targetへの選択と区別し、Qtの不採用moduleを隠して現配置が安全だとは主張しない |

module mapはsource filenameと固定配置から決める。cp310拡張suffixとpackage initを解釈し、
`.py`/`.pyd`同名はCPythonのextension優先を明示し、source fallbackは許可しない。
test/templateや宣言parentのないhelperはdata-onlyとし、架空のnamespace packageを作らない。
Workerのdata-only Python分類91件は通常importの許可ではない。
SciPy `_propack`だけは名称・parent packageからの固定directory・保持child/祖先へ結合した明示namespaceを認める。
これは4個のPROPACK拡張を同じexact mapへ含めるための限定対応で、一般namespace探索は許可しない。
`__main__`は固定entryへ結合する。親のreal-entry sourceは既存activation custodyで別保持する。

runtimeのexact finder、選択dist-info、filtered resources/census、未宣言read/load拒否を使用する。
親site全体をsys.pathへ戻さない。source失効、pin差、owner/creator差、取消、STOP/UNKNOWNは既存契約に従う。
Qt plugin searchはleaf directoryでなく、選択platforms/media/imageformatsを含む親plugins rootへ固定する。
bounded親はQApplication作成前にQCoreApplication.setLibraryPathsで既定値を置換し、作成後にも再設定・一致確認する。
環境値だけでcompiled/default plugin pathを除外できたとは扱わない。Offlineではfake coreだけで検証する。
全第三者AST/call graphを再導入しないため、未宣言の遅延依存・実ABI不整合は実行時STOPへ遅れ得る。

## 親DLL10群の判断

元候補の全絶対pathはruntime-plan.jsonのdll_resolutionに記す。
`P=canonical CPython root`、`Q=site-packages/PySide6`、`S=site-packages/shiboken6`。

| basename | 元配置 | 唯一の選択source | 将来target |
|---|---|---|---|
| vcruntime140.dll | P/Q/S | P | canonical Pのまま |
| vcruntime140_1.dll | P/Q/S | P | canonical Pのまま |
| concrt140.dll | Q/S | Q | 親専用bin |
| msvcp140.dll | Q/S | Q | 親専用bin |
| msvcp140_1.dll | Q/S | Q | 親専用bin |
| msvcp140_2.dll | Q/S | Q | 親専用bin |
| msvcp140_codecvt_ids.dll | Q/S | Q | 親専用bin |
| vcamp140.dll | Q/S | Q | 親専用bin |
| vccorlib140.dll | Q/S | Q | 親専用bin |
| vcomp140.dll | Q/S | Q | 親専用bin |

Pの選択根拠はcanonical interpreter bootstrap、QはQt配布に同梱されたVC runtimeをQt/shiboken processへ固定すること。
OS/driver5 DLLは観測sourceに含めるが、runtime-planでは個別os/driver bindingへ分離し、通常native/DLL探索先に含めない。
hash一致、登録順、OS分類付替え、PATH fallbackを選択根拠にしない。
既ロードmodule・API-set/KnownDLL/SxS・推移native内部の実選択、VCの実ABIはUNKNOWN。

**現配置のままの実TTSはBLOCKED。** P/Q/Sはapplication/DLL_LOAD_DIR/追加探索先に入り得るため、
絶対path指定だけで別copyを非選択にできるという証拠がない。
将来 `outputs/real-tts-parent-runtime-v2` の専用site-packagesへ選択Qt/shibokenを置き、
そこからVC重複copyを除き、共通binへQ由来8 DLLを各1個置く計画を固定した。
Pの2 DLLも有効探索範囲に含め、全DLL bindingの一意性をOfflineで検査する。
これは配置分離の**未実行・未承認計画**。copy機能、環境変数の実変更、既存packageの削除・修復は追加しない。
代替の現配置維持はBLOCKED継続。WorkerはQtを含まず、保存候補にbasename競合はない。

## 次の単回公開現物照合

`scripts/prepare_final_runtime_preflight.py --prepare-only ... --commit <SHA>` は保存scopeと旧wrapperをstdinで受け、
fresh artifactを作るだけ。NativeTestGuardを使用し、実runtime/DB/モデル本文を新規読取しない。
旧wrapperのtoken/Git/remote/保護hash/前後確認を再利用して現source pinを更新する。
新collector modeは `--execute-bounded-preflight`。旧preflightのflag/出力/scope/AST契約は維持する。

固定bundleは `outputs/final-runtime-preflight-plan01`。scope.json、runtime-plan.json、run-approved.ps1、
start-command.txt、freeze-record.json、approval-request.txtを含む。
最終local commit後にSHAを固定し、script/scope/plan hashを記録する。旧枠は使用しない。
本人は通常非管理者Windows PowerShell5.1 ConsoleHostから短いhash付きstart-commandを最大1回実行する案。
ExecutionPolicy変更、Bypass、Invoke-Expression、Codex代行は含まない。policy拒否はSTOP。
手順は今回実行・試行しない。

| 上限・対象 | 固定条件 |
|---|---|
| file | 15,000件、個別2GiB、hash/解析再読16GiB |
| census | 指定168 directoryの直接entry最大60,000。新directoryを辿らず、System32/DriverStoreは列挙しない |
| PE/result | 250,000 reads/128MiB、candidate JSON128MiB |
| 時間/帰還 | 900秒＋既存回収10秒、帰還UNKNOWNでは保持が続き得る。外側Job集計を内側exact帰還へ昇格しない |
| 出力 | outputs/public-runtime-bounded-01のみ、fresh単回。candidate/completed/failedと既存host/guard Evidence |
| 読取 | 固定public fileのhash/同一HANDLE identity/PE、選択METADATA Name/Version、固定directory名、Python version/OS build。全ASTなし |

固定canonical Python/bootstrap、scope/plan/source/保護pinの前後読取はwrapperの明示対象だけ。
未宣言名の本文追加、環境/ACL変更、DLL試験ロード、ML/GPU/TTS/モデル/音声/credential/通信/download/配置copyは禁止。
不一致/上限/失敗/TIMEOUT/UNKNOWN/未完成EvidenceでSTOP、再試行/枠補充/修復/強制終了なし。
bounded censusで直接native名が追加/欠落した場合もSTOPし、先に捕捉したprimary failureを保存する。
取得成功も未審査candidateであり、runtime trust/実TTS GOを発行しない。

## 優先順位と残件

2026-10-30追記：01/02は消費済みで凍結。以下は[製品起動に必要な証拠](real-tts-preflight-independence.md)の
充足順であり、独立preflightの成功・02のUNKNOWN原因解明を製品admissionへ追加するものではない。
旧取得scopeの全件成功を唯一の必須gateとしない。未充填pinやidentity差の拒否は維持する。

1. 親の最終runtime配置と必要なtargetを確定し、承認済みの方法で未充填のhash/size/identity・PE/native名を資料化して計画へ照合する。02再実行・03作成は行わない。
2. 親専用配置を使う場合はcopy対象・新target/identity取得・保持・選択条件への別承認が必要。
3. 最終runtime pin、参照権利/個人ローカル条件/透かし、activation/reseal、単回試験を適用前レビューする。
4. ABI/GPU/Media/native実選択は承認済み初回機能試験の判定対象。UNKNOWNを合成PASSで消さない。

LocalWorker単体再生成、SQLite Host03、全AST/完全閉包証明、全環境再取得は先行必須に追加しない。

## Offline検証と独立レビュー

最終自己検証 `outputs/final-scope-p06`：115 PASS、failure/error/guard違反0。
独立Astra/high `outputs/final-scope-ar06`：115 PASS、guard違反0。
追加独立probe ar05は固定namespace、ar07はQt前後のplugin設定順序/不一致/旧経路を合成検証した。
追加probeには重複があるため115件へ単純加算しない。判定はOfflineコードGO、blockingなし。

初回レビューのOS通常DLL混入と追加native名STOP漏れを修正し、個別OS分離/追加・欠落拒否を再検証した。
p04はfixture pathが短く想定より先に拒否された1 FAIL、p05はtest追加位置のNameError 1 ERRORで、失敗を保全した。
独立ar01はcanonical interpreterにpytestがなく5 ERROR、製品失敗とせず、通常.venvによる後続回帰と区別した。
preview03の準備は保存public入力とrepo sourceだけを読み、guard違反0。生成PowerShellは構文エラー0、未実行。
最終bundleはlocal commit後にfresh plan01へ生成し、freeze-recordと全source/protection pinの一致を別途監査する。
実Qt/native/ML/runtime互換性の検証ではなく、実GPU/TTS/DLL試験ロード・実資産・通信・配置変更は0。
