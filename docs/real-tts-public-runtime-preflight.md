# 公開runtime preflight 01（実行前の固定手順）

本工程は公開ファイルの観測候補を作る。schema6 trust record、recipe、T0、source認可を作らない。
実TTS NO-GO、windows-loader-context UNKNOWNを維持する。
実装は `scripts/trusted_runtime_preflight.py`、親／Workerへの結合契約は
[schema6](real-tts-trusted-runtime.md)を参照する。既存guard、prepared lease、所有権は変更しない。

## 固定対象

`outputs/trusted-runtime-preflight-plan01/scope.json` はFirst-05保存recipeからruntime roleのpublic pathだけを
抽出した固定allowlist。旧hash／identityは現在値へ転用しない。追加は本collectorとschema6 source、
個別OS／driver候補5ファイルとbootstrap/parser source。親8,301／Worker16,659、重複を除いた実ファイル候補23,551件。
scope内のreasonは候補選択根拠であり、宣言集合の完全性証明ではない。

| 範囲 | 必要性・読取方法 |
|---|---|
| `C:\Users\aotog\AppData\Roaming\uv\python\cpython-3.10.20-windows-x86_64-none` 内の列挙済みファイル | Python本体／DLL／stdlib／extensionの固定。root全体の再帰探索はしない |
| `C:\onseiAi\Irodori-TTS-cuda-demo\Lib\site-packages` 内の列挙済みファイル | 親のPySide6/shiboken6/Qt Multimedia/plugins、WorkerのTorch/torchaudio/torchcodec/CUDA配布DLL、transformers/tokenizers、SilentCipher等のsource/data/metadata |
| `C:\onseiAi\Irodori-TTS\irodori_tts` 内の列挙済み公開source | LocalWorker/tokenizer/voice_engine/watermarkの実使用経路。上位Models/reference/outputsへ進まない |
| `C:\onseiAi\Puella-Smoke\dependencies\ffmpeg\btbn-n8.1.3-18-20261015-lgpl-shared\extracted\ffmpeg-n8.1.3-18-g46d899d7a0-win64-lgpl-shared-8.1\bin` の指定DLL7件 | FFmpeg公開配布依存。アプリDLLとして扱う |
| Partner `app`／`scripts` の列挙済み公開コード | GUI/Worker/bootstrap/guard/同一HANDLE検証の固定 |
| `C:\Windows\System32\{kernel32,kernelbase,ntdll,ucrtbase,nvcuda}.dll` | 個別静的hash／identity／PE候補。System32やDriverStoreを列挙しない。nvcudaへ関数呼出しは行わない |

保存recipeの親siteはWorkerと同じ上記site-packagesである。前Task文書のPartner `.venv` Qtという候補記述を、
今回の実行宣言として採用しない。現在の実在・versionは未測定。
各profileのpackage／全pathは固定scopeで確認する。Torch backend autoloadは後の実行環境で0へ固定するが、
今回Torchをimportせず、環境全体も収集しない。今回child環境はSystemRoot/WINDIR/PATHと新規home/tmp、
検証root名だけを親が明示する。credential変数を継承・保存しない。

## 既知の構造的blocking

旧親宣言は10種類のDLL basename重複を持つ。PySide6／shiboken6のVC runtime群、加えてCPythonの
vcruntime140.dll／vcruntime140_1.dllが該当する。Worker宣言は0件。
現行 `validate_runtime_ledger` は同名複数pathを拒否する。今回の観測は全候補を保持し、同hashでも統合せず、
既ロード優先やOS分類への付替えで救済しない。candidateのadmissionは常に
`BLOCKED_PENDING_SCOPE_AND_TRUST_REVIEW`。必要なDLL／探索範囲の選択と根拠は取得後の別判断である。

## 取得と制限

- body読取は固定allowlistのみ。各ファイルで既存dependency_path／_retained／_snapshotを再利用し、
  同一HANDLEでhash、ASTまたはPEを読み、前後のvolume/file-id/size/mtime/link-countを照合する。
  空ファイルも正当な観測対象。reparse／symlink／不正path／short read／identity変化を拒否する。
- 個別ファイル最大2GiB、collectorのcandidate body読取（hash＋解析再読）32GiB、最大30,000ファイル。
  固定Python／repo bootstrapのimport read、固定scopeと前後pinの読取、取得後candidate hash照合は別枠。
  wrapperの対象は全文内の固定path／hashで限定し、任意の追加読取へ拡張しない。
  AST各4MiB／総site 2,000,000、PE合計250,000read／128MiB、candidate JSON最大512MiB。
  上限を実データに合わせて自動拡張しない。
- 追加列挙はallowlistの祖先のうち固定public root以下のdirectoryを直接scandirするだけ。
  新directoryへ再帰しない。System32は列挙しない。全entry最大150,000、上限予約後だけlstat相当を行う。
  新規・未宣言名はcensusへ残し、bodyは読まず、後のinventory選択のblockingとする。
- sourceは全import/from/call site、PEはimport/delay/forwarderとsymbols、METADATAはName/Versionを記録する。
  native表示versionは本collectorでは未解析と明記する。固定のhash／identityと、表示version／ABIの保証を混同しない。
- 公開CA bundleはcertifi/cacert.pemとgrpc/_cython/_credentials/roots.pemの2つだけがPEM例外。
  private key、モデルcheckpoint、音声、WAV、credential／会話本文を対象へ追加しない。
- 各fileの観測は逐次で、全fileが同時に保持された証明ではない。実行時は既存親／creator／Workerが保持し直す。

## 実行・保護・帰還

本人の通常非管理者Windows PowerShell5.1 ConsoleHostから、レビュー済み全文を最大1回貼り付ける。
ExecutionPolicy変更、`.ps1`直接実行、Invoke-Expressionは不要。固定canonical Python `-I -S -B` と
固定entryを使う。collector内部の既存OS file/Job bootstrapはkernel32参照だけを使用し、
公開candidate DLLのLoadLibrary要求、ML import、GPU/CUDA初期化、preloadは0。
これはOS bootstrapを含めて一切OS module参照をしない工程という意味ではない。

実行前後は既存public-pin wrapperのGit／remote／untracked／保護hash／canonical Python2ファイル／token検査を再利用。
既存SQLite2差分はpathと開始hashで固定し、indexは空。sourceはCLOSED。いずれか不一致ならrunnerへ進まない。
実行中の書込み先は `C:\onseiAi\Puella-Partner\outputs\trusted-runtime-preflight-01` のみ。
候補作業領域や実Trialを他所に作らない。旧Evidenceと既知untracked5件を維持する。

親は既存VerificationHostでchild1回を包含。900秒＋回収10秒、期限到達時の既存Job containmentを再利用する。
帰還が不明なら910秒を超えて待機し得る。本人は強制終了・再実行・修復・枠補充をしない。
OS read/close結果不明時は既存保持frameを維持し、外側physical returnで内側の厳密な返却を補完しない。
Job累計数、個別child PID、active0、physical returnは別事実として後からEvidenceを評価する。

started/claimed/boundary/host/host-events/candidate/completedを新規作成する。
失敗時failedまたは未完成startedを保全し、completed/hash/exit/physical/job/errorsが揃わなければSTOP。
取得成功markerも `UNREVIEWED_CANDIDATE_ONLY; ADMISSION_BLOCKED_REAL_TTS_NO_GO` であり実行GOではない。
通常プロンプトへ戻ったことは本人が確認し、保存Evidenceを後から読み取り専用で評価する。

## 信頼記録までの未充填項目

取得hash/identityは候補事実、AST/PEとcensusは静的事実、動的load/OS選択/ABIはUNKNOWN。
parentのDLL重複、censusの未宣言項目、phase/site別の必要性、個別OS/driver分類、探索条件の選択、
本人の信頼理由、後の親/Worker exact environmentは別途確定する。candidateをtrust recordへ自動変換しない。
GPU機種／driver稼働互換性は今回未照会・UNKNOWN。OS buildはsys.getwindowsversion、Pythonはsys.versionのみ。
GPU初期化なしの追加照会が必要なら、固定HKLM公開display-driver fields等の別限定案を先に承認する。
native表示versionはhash固定に必要なauthorityではなく、取得していない表示値を推測で埋めない。
資産認可、Sony個人ローカル条件、SilentCipher利用許諾UNKNOWN、透かし必須、実GPU／TTS単回試験承認は残る。

## Offline検証

合成reader/censusでroot逸脱、private混入、重複・別profile、hash、identity、空file、short read、
時間/総read/name上限、reparse/symlink/special、未認可CLIとguard拒否を検証する。
Native runner・実runtime測定を実施した結果ではない。正式手順・承認案・hashは
`outputs/trusted-runtime-preflight-plan01` に保存する。

2026-10-29自己検証 `outputs/runtime-preflight-p07` は11 PASS、関連schema6回帰
`outputs/runtime-preflight-reg01` は63 PASS。Astra/highの最終独立検証
`outputs/runtime-preflight-ar04` は11 PASS、いずれもguard違反0。
初回fixtureのguard内部state不足、空file、再読予算、列挙上限、collector bootstrap source不足を
修正して再検証した。失敗Evidenceは保全した。最終レビューは限定取得の承認提示準備GOであり、
実測／実TTS GOではない。commit後の期待SHAと最終手順hashを機械的に固定してから本人へ提示する。

## Preflight 01失敗経路の補強（2026-10-29）

保存Evidence `outputs/trusted-runtime-preflight-01` はroot PID23912、exit1、status=exited、
107.156秒、physical_return=true、Job active0／total2、guard違反0。TIMEOUT／terminate記録はない。
旧failed.jsonは固定STOPだけ、candidate/completedは未作成で、内部例外と取得件数はUNKNOWN。
line277は子exit1を受けた親の二次拒否である。旧scopeと旧宣言から過大file/source等を確認しても、
今回最初の失敗を一意に特定できなかった。実runtime本文の再読はしていない。

collector内だけで診断stateを引き回し、既存failed.jsonをexclusiveに1回保存する。
`primary` は固定exception_type／source識別子／source_line、phase、target_kind、target_index、
processed_files、bytes_hashed、bytes_read。path・例外message・source本文・localsは記録しない。
target_indexはfileなら既存scopeの重複を除いたWindowsPath sort順、directoryなら既存directory集合のsort順で、いずれも1始まり。
processed_filesは読取・解析・再照合・同じfile scope返却まで完了した件数。
bytesは成功が確認できたhash/read分だけで、失敗したreadの実IO量を推測で足さない。

file bodyだけでなくnative_readerのyield前とcensus内部でもcleanup前に最初の例外を捕捉する。
同じcensus iteratorを同じ呼出し内でcloseしてから失敗を公開する。cleanup／guard-finishの後続例外は
`secondary`へ最大8件を分離し、最初の例外を再送出する。診断構築が失敗した場合は
`diagnostics_unavailable=true`とし、後続例外をprimaryへ昇格しない。

正常にPython例外が失敗境界まで返り、記録I/Oが成立する範囲では、最初の例外を保存できる。
記録自体のopen/write/flush/fsync失敗は元の例外を置き換えず、再試行・別fileへのfallback・既存Evidence置換をしない。
その場合failed.jsonが欠落／不完全になり得る。native UNKNOWN保持、強制終了、媒体障害まで記録成功を保証しない。
記録の欠落やdiagnostics_unavailableはUNKNOWNのまま扱う。

Job／HANDLE owner、guard、source seal、単回root、900秒と各read上限、schema6拒否条件は変更しない。
旧Evidenceと固定手順・scope・承認枠は保全する。修正後コードを旧手順で実行することはできず、
本Taskでは新たな実機手順／Host／再試行枠を準備していない。

自己検証 `outputs/runtime-failure-p03` は20 PASS、関連schema6回帰
`outputs/runtime-failure-reg01` は63 PASS。最終Astra/high独立検証
`outputs/runtime-failure-ar02` は20 PASS、すべてguard違反0。初回レビューで指摘された
producerのyield前の例外と、census iteratorのcleanup前の捕捉不足を修正して再検証した。
最終判定はOffline failure-path修正GOで、内部原因の確定や実機試行GOではない。
