# 保持専用PEと実行・ロード対象の限定契約 v3

2026-10-30。本人が保証差分を明示承認したOffline改訂。
`personal-local-bounded-runtime-v2` を書き換えず、schema 6の別ID
`personal-local-bounded-runtime-v3`／`puella-bounded-runtime-ledger-v3`を導入する。
新Host、preflight、認可service、実runtime取得・配置copyを追加しない。

## 変更する保証と維持する保証

旧契約は保持対象の全 `.exe/.dll/.pyd` をAMD64／PE32+として検査する。
v3は**保持専用**に限りI386／PE32とARM64／PE32+も構造解析して保全できる。
「全保持PEがAMD64」という保証だけをこの限定範囲で外す。
実行・ロード対象のAMD64制約、全保持PEの構造・import/delay/forwarder・依存edge解決は維持する。
対応外形式、不正machine/magic、未解決edge、曖昧RVA/section、切詰め、上限超過はSTOPする。
保持専用を空のPEグラフへ変換せず、未解決edgeをUNKNOWNに丸めて受け入れない。

全対象のhash/size/identity・同一HANDLE保持・親/creator/Workerの独立検証、source認可、
prepared lease、generation/owner、失効、終了責任、権利/透かし、STOP/UNKNOWNを変更しない。
PE単体100,000 reads/64MiB、累計250,000 reads/128MiB、文字列4096bytesを維持する。
他のfile/read/census/result/900秒cooperative上限も維持する。

## 用途の根拠

`tts_bounded_runtime.pe_uses` は次を固定済みの資料から導出する。
任意の `skip_pe`、用途override、拡張子名やbasenameによる例外はない。

| 用途 | 根拠 | 必須PE形式 |
|---|---|---|
| execute | recordのexact execution argv[0]、およびinterpreter role pin | AMD64／PE32+ |
| load | DLL binding、選択module mapのpyd、plugin探索root内のnative | AMD64／PE32+ |
| retained | 上記のいずれにも選択されない保持native | I386／PE32、ARM64／PE32+、AMD64／PE32+ |

複数profileに含む候補は厳しい用途を優先する。実行contextが未設定、選択先が保持集合外など、
用途を確定できない入力は拒否する。保持集合は縮小せず、native名censusにも保持専用を残す。
同名DLLの既存探索・一意binding規則はそのままで、OS分類の付替えやPATH fallbackを追加しない。

`TrustedRuntimeEvidence.allows_native` は従来どおり選択DLL/pyd/OSだけを許可する。
実行はexact argv/cwd/environmentに限る。PE parserの `retained=True` は純粋な解析指定であり、
起動権限や一般的なLoader許可ではない。通常のparser呼出しは引き続きAMD64限定。
native内部のload/syscall、既ロードmodule選択、ABI、GPU互換性は引き続きUNKNOWNであり、
Python側の用途区別をOS隔離・native内部の非実行証明とは扱わない。

## 候補資料化 v2

既存coordinatorに `runtime-inputs-candidate-v2` stageを接続する。
旧candidate v1は旧AMD64拒否を維持する。新stageは既存fieldに `execution_targets` だけを追加し、
選択profileごとに固定canonical CPythonの `python.exe` 1件と完全一致を要求する。
この値は初回経路の予定実行対象であり、製品admissionの代用ではない。
後の製品validatorはpin済みrecordの実際のexecutionとmodule/DLL/plugin条件から独立に再導出する。

保存済みscope/plan SHA
`306f4b75a440aea2a32e1ebf9cfa6123e9ad5f936943f67878f6e9dc3b810cd6`
は**有限な観測対象の宣言**としてそのまま使う。plan内の旧v2 IDを実行認可へ転用しない。
保持target、169 directory、A配置の写像を変更しない。新recipe・新実行承認は本Taskでは発行しない。

新候補のversionは `puella-runtime-inputs-candidate-v2`。
PEごとにmachine/magic、use、根拠、全edge/symbolsをhash/size/identityと併記する。
出力は引き続きUNREVIEWED、admission=false、real_tts=NO_GO、source_activation=false、
complete_profiles=false。観測値のexpected pin自動採用や候補からrecordへの自動昇格はない。
旧source/code pinや消費済みcommandの流用は不可。通常record/recipeの明示レビュー・固定は別工程。

## 実測とOffline検証の区別

消費済みBは3949番目 `setuptools/cli-32.exe` のcandidate_peでValueErrorとなった。
保存されたMachine値・例外本文がないため、exact predicateはUNKNOWNのまま。
本改訂はコードで確認したscope/parser不整合を解消するもので、旧STOP原因の確定ではない。
A配置・旧Evidence・plan03と旧Launchは変更せず、実runtime本文の再読・再試行・再copyをしない。

合成検証は既存 `tests/tts_dependency_offline_probe.py` とNativeTestGuardを再利用する。
I386 OptionalHeaderSize=224、32/64bit thunkとordinal、ARM64/AMD64、import/delay/forwarder、
不正形式、用途の格上げ、全edge解決、pin/identity、予算、旧契約拒否、親/Workerの実View構築・
探索制御・cancel時の返却と失効を確認する。Qt/ML、実DLL、実assetsは使わない。
実runtimeの形式・完走・ABI・実TTSをOffline PASSから証明したとは扱わない。

自己回帰 `outputs/pe-use-v3-p04` は168 PASS、failure/error/guard違反0。
既存150件と用途/形式/統合の18件を同一suiteで確認したもので、反復実行数を合算しない。
初回p01はfixtureのplugin root内配置とsuffixによるinterpreter選択を修正、
p02/p03は実Viewに対するsynthetic directory/Qt境界のfixtureを修正し、失敗Evidenceも保全した。
Astra指摘のView constructorに残ったv2限定条件は修正し、親/Workerの実View回帰を追加した。

独立Astra Highの `outputs/pe-use-v3-ar02` も168 PASS、failure/error/guard違反0でOffline GO。
`outputs/pe-use-v3-ar03` の追加独立probeは3 PASS／guard違反0。
execution未設定/空/保持外、v3 safety source欠落、CLOSED sourceでadmissionしないことを確認した。
ar01のQt fixture不足による1失敗も保全した。未解決blocking findingはない。
Mainの実効session metadataは `gpt-6.1-sol/xhigh`、独立reviewは `gpt-6-astra/high` を起動指定した。
実runtimeの再読・実機試行・DLL/GPU/TTS・source activation・配置変更は実施していない。
