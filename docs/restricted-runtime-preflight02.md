# Restricted対応・公開runtime現物照合02

2026-10-29。Offline実装のみ。本人実行・runtime取得・実DLL/GPU/TTSは未承認。
source CLOSED、schema 6 admission BLOCKED、実TTS NO_GOを維持する。

## 01の結果と今回の範囲

本人のWindows PowerShell 5.1.26100.9711は実効Restricted、全scope Undefined、
Process環境値なし。01は外側のSHA照合後、`& $p`でPSSecurityException/UnauthorizedAccess。
launcher本文・Python/collector/VerificationHostには未到達。実測出力は未作成だが試行枠は消費済み。
旧bundle/Evidence/SHAは変更しない。旧01を再実行できる状態へ戻さない。

02は `scripts/restricted_runtime_preflight.py` の固定Python entryを使う。
本人の通常非管理者PS5.1 ConsoleHostで、固定hash照合と絶対pathのnative Python呼出しだけを行う。
ExecutionPolicyを変更せず、.ps1実行・Bypass・IEX・EncodedCommand・PS本文の読取評価はしない。
全文貼付方式はファイルSHAと投入本文の結合が弱まるため採用しない。

## 旧wrapperとの対応

| 旧検査 | 02の実施箇所 | 保証差分 |
|---|---|---|
| PS5.1/Desktop/64bit/ConsoleHost | 固定された短い対話起動指示 | Shell条件はこの指示で確認。Pythonのtoken/flags検査の代用にはしない |
| 固定interpreter/entry | 起動指示のSHA/reparse検査、entryの自己path/hash/flags、Python独自のbinary再照合 | interpreter・stdlibは実行前bootstrap信頼。後段hashで過去の実行を証明しない |
| 非管理者/SYSTEM/偽装拒否 | `WinTokenApi` / `check_identity`、PRE/POST | 自己process tokenのSID/elevation/type/groups、thread token不在を確認 |
| 本人ユーザー固定 | Git外owner認可記録とSID hash比較 | **追加保証**。旧wrapperには本人SID比較がなかった |
| token取得/解放 | 同じ呼出しframeで取得、各HANDLEに1回close、失敗UNKNOWN | SIDはメモリ内だけ。close失敗でprimaryを失わず、成功へ昇格しない |
| repo/branch/HEAD/index/既知差分 | `check_repo` PRE/POST | 固定Git.exeで読取のみ。既知SQLite2files以外の差分を拒否 |
| remote/raw/resolved/upstream/config | `check_repo` PRE/POST | 旧URL/branch/origin-main/設定なし条件を保持。URL rewrite拒否 |
| runtime/source/protected hash | `check_runtime` / `check_pins` PRE/POST | 旧保護pinを勝手に更新しない。全sourceはsource loaderで読みpycを選ばない |
| 新entry/manifest/本人認可記録 | `bindings` 初期bootstrap/PRE/POST | callerが独立固定した各digestへ再照合。child中の改変・削除もSTOP |
| path/reparse/fresh | entry、manifest、認可記録、各pin、出力祖先検査・排他mkdir | 固定02だけ。既存root/別pathを採用しない |
| 900秒/Job/帰還 | 既存collectorの`run_host` / VerificationHost | owner/thread/Job/Processの追加なし。外側root+active0を内側exact帰還へ昇格しない |
| 失敗後照合 | `orchestrate` finallyの独立POST | PRE identity成功後は各POSTを独立試行し、一件の失敗で他を省略しない |
| candidate/completed/host照合 | `collect02` | 未審査candidateのみ。非zero/TIMEOUT/UNKNOWN/未完成はSTOP |

初期identity拒否ではtoken取得・解放だけを完了し、protected/runtime/Gitの追加読取をしない。
collector起動後・途中bootstrap異常後も、既に認可された固定入力のPOSTを試行する。
初回エラーはbody-free stage/type、token release UNKNOWNとPOST不一致は別に保持する。
記録失敗もSTOP。例外本文、SID、SID hash、credentialを通常ログへ出さない。

## bootstrapと信頼の順序

1. 本人が後日承認する短いcommandの全体を固定する。entry/manifest/owner認可記録の3 digestと
   canonical Python.exe/python310.dllの保存済digest、path/reparse、Shell条件を含む。
2. `-I -S -B`で固定sourceを起動。site/.pth/sitecustomize/ambient Pythonpathを使わない。
   認可前に実行するのはentryとcanonical CPythonのstdlib/builtinだけ。
3. entry自身のpath/flags/hashと固定manifestのhashを照合する。Git外認可記録は固定pathからのみ読む。
   認可記録はversion、本人SID文字列UTF-8のSHA256、entry/manifest digestへ結合する。
   未設定・欠落・不一致・reparseならtoken APIとruntime hash読取前に拒否する。
4. owner認可成立後、Python binaryを独立にhash照合してからctypesを使用する。
   固定Windows kernel32/advapi32のself-token queryとcanonical `_ctypes`等は明示bootstrap信頼。
   候補DLLの試験ロード許可ではなく、候補load数0と区別する。Offlineでは実APIを呼ばない。
5. 自己tokenを確認し、Git/runtime/source/protection/pathのPRE完了後だけ02を排他作成する。
   collector/Repository sourceのimportはこの後。保護対象の読取・hashは固定pin一覧だけ。
6. 既存childを1回実行し、既存host帰還後に全POSTを独立試行する。

自己検査だけで「実行前から無改変」を証明できない。短いcommandによる実行前hashと
canonical CPython/stdlib/OS/Gitの既存bootstrap信頼が前提で、OS強制隔離やABI証明を新設しない。
hash照合と後続openの間のraceを原子的保証へ昇格しない。製品の同一HANDLE保持契約は変更しない。

## 本人SIDは未設定

実SIDを今回取得しない。USERNAME、USERPROFILE、Codex SID、実行時SIDを期待値へ自己採用しない。
合成SIDだけで回帰する。実SID/hashは追跡fileと通常logへ保存しない。
後日、本人PS5.1での独立した読取と本人確認を別途承認し、固定Git外
`outputs/restricted-runtime-preflight-plan02/owner-authorization.json`を排他作成する案。
本人認可記録のSHAまで含む新しいcommand全文の固定と実行承認が必要。
callerに渡す任意digestを、それだけで本人承認の証拠とは扱わない。

現bundleはnullのtemplateだけ。実認可記録を作らず、start-commandは必ずSTOPする。
future-start-command.templateもowner SHAがUNSETで、hash読取・native起動前にSTOPする。
この未設定状態は実機NO_GOであり、Offline実装GOとは区別する。

## 固定対象・上限・単回

取得sourceのscope SHAは `d03d3bcda32ff1fdb282f06d0c98d3b19541900aff0ba713c742754d93a4d3d4`、
runtime-plan SHAは `306f4b75a440aea2a32e1ebf9cfa6123e9ad5f936943f67878f6e9dc3b810cd6`を維持する。
unique10,577 files、直接census168 directories。追加entry/manifest/owner記録は固定bootstrap読取として別記し、
製品module mapや取得scopeを無断拡大しない。旧wrapperのSHAもprovenance pinとして保持し、実行しない。

出力は `outputs/public-runtime-bounded-02` のみ。最大15,000 files、個別2GiB、hash/解析再読16GiB、
60,000 names、PE250,000 reads/128MiB、candidate128MiB、child900秒＋回収10秒。
UNKNOWNでは既存保持が続き得る。固定bootstrap/PRE/POST/Git時間は従来同様child期限の外。
出力未作成で拒否されても本人の試行枠は消費する。mkdirの排他性を人手の再試行許可へ変換しない。
部分出力は削除・修復・再作成せず、primary/POSTを保全する。

`prepare_restricted_runtime_preflight.py --commit <SHA>`は保存public情報をstdinから受け、
freshな非実行bundleを作るだけ。NativeTestGuardを使用し、runtime/DB本文・実SIDを新規取得しない。
次回承認案はbundle内approval-request.txt。実行可否はSID固定・command再freezeと本人別途承認までNO_GO。

## Offline検証と独立レビュー

自己回帰 `outputs/restricted02-p03` は132 PASS、failure/error/guard違反0。
独立Astraレビュー `outputs/restricted02-ar04` も132 PASS、blockingなし。
独立ar02はfake kernelでnative adapterの全取得・query・admin/SID境界・解放を検証し、
ar03はchild中のmanifest/認可記録の改変・削除によるPOST拒否を確認した。
追加probeと追跡回帰には重複があるため件数を単純加算しない。
初回レビューで指摘されたbindingのPOST再照合漏れを修正し、追跡回帰へ追加した。
collector接続はfake VerificationHostで旧通常/01/02のflag、単回、timeout/UNKNOWNを確認した。
実token API/Job/Qt/GPU/TTS/実DLL/runtime収集の互換性PASSを発行するものではない。
最終local commit後に非実行bundleをfresh生成し、hash・source pin・認可実体不在を別途監査する。
