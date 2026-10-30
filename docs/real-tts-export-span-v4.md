# Export DirectoryのRVA/raw範囲契約 v4

2026-10-30、基準 `2aae5d6086aaf66df0b5b129569be9e2d9e01148`。
本人が保証差分を承認した限定Offline改訂。実runtime再読・再試行・新Hostを追加しない。

## 版と変更範囲

| 対象 | 新しい識別子 |
|---|---|
| schema 6 runtime contract / record | personal-local-bounded-runtime-v4 |
| ledger | puella-bounded-runtime-ledger-v4 |
| 候補stage / 出力 | runtime-inputs-candidate-v3 / puella-runtime-inputs-candidate-v3 |
| parser内部policy | raw-mapped-v1 |

旧schema 3/4/5、trusted-v1、bounded-v2/v3、candidate-v1/v2、parser既定のsize-limited-v1は変更しない。
旧版はExport Directory宣言1MiB超を拒否する。未識別policyやrecord/ledger取り違えも拒否する。
parser optionは純粋な検査方式指定であり、source/起動/Loader権限ではない。
JSONにskipやpolicy overrideを追加して選ぶ方式は作らない。

v4はv3の用途導出・保持専用I386/ARM64解析を継承し、execute/loadはAMD64/PE32+限定。
新IDは既存の親qualification、GUI view、creator、Worker独立検証へ接続する。
全pin/hash/identity、source認可、prepared lease、generation/owner、探索view、権利/透かしは不変。
source CLOSEDのままではadmissionしない。未審査候補も実TTS GOへ昇格しない。

## 宣言区間と実読取の分離

既存parserは宣言Sizeぶんを一括readせず、40byte header、EAT全entry、必要なforwarderだけを読む。
新policyは1MiBという宣言Size上限を、以下の検査へ置き換える。

1. RVA/Sizeの両方あり・両方なし、最小40bytesを維持する。
2. Pythonの非wrap整数で半開区間 `[rva,rva+size)` を計算し、end<=2**32を要求する。
   end==2**32は可、end>2**32は拒否する。
3. 既存検証済みsectionのraw lengthに対応するRVA区間を並べ、宣言区間全体の連続coverageを確認する。
   最大96区間のmetadata処理だけであり、Size比例の走査・buffer確保・本文取得はしない。
   RVAが隣接していればraw file offsetは離れていてもよい。
   hole、virtual zero-fill、raw tail欠落、既存のRVA/raw重複・file範囲違反を拒否する。
4. 実際のheader/EAT/文字列は従来のmapped/readで個別検証する。
   header40bytesやforwarderがsection境界を跨ぐ場合の既存拒否は残す。
   EAT tableがExport Directory宣言内にあることを新たに必須にはしない。

NumberOfFunctions<=65536、EAT各4bytesの全entry、import/delay/forwarder、文字列4096bytes、
1要求1MiB、単体100000要求/64MiB、累計250000要求/128MiB、collector全read16GiBを維持する。
EAT専用cacheは既存1024bytesのまま、各論理要求と物理fetchを従来どおり前計上する。
予算内に全entryを検査できなければ部分結果をPASSにせずSTOPする。返すedge集合のdedupで検査を省略しない。
export名前表等の未実装解析まで追加・証明する改訂ではない。

## 保証差分と取消・終了責任

失う保証は「1MiB超の宣言を解析前に必ず拒否すること」。forwarder判定区間も新たな宣言範囲へ広がる。
一方で宣言全体のraw coverageを要求する強化が加わるため、小さい宣言でもhole/zero-fillを含む画像は
旧版PASSからv4拒否になり得る。新旧の受入れ条件を完全同等とは扱わない。
範囲不整合の固定reasonはPE_EXPORT_RVA_RANGE/PE_EXPORT_RAW_SPAN等で、任意本文/path/SIDは出さない。

各論理read前の取消/期限確認、cache hitの前後recheck、同一HANDLE/creator/scope/identityを維持する。
追加metadata作業は最大96区間のsort/走査に限定され、宣言bytesの大きさには比例しない。
forwarder文字列も最大4096bytes/最大6 read chunk、EAT loopも最大65536である。
同期ReadFileやUNKNOWN holdを中断する新保証はなく、候補900秒は引き続きcooperative期限。
新HANDLE/thread/process、再open、owner移管やcleanup retryは追加しない。
既存のcursor復元・close失敗UNKNOWN保持を通し、診断失敗をPASSへ変換しない。

## 現物Evidenceと未証明事項

消費済み単DLL診断は、PE_EXPORT_DIRECTORY_LIMIT、observed=5392208、limit_max=1048576、
単体3248要求/235086bytes、collector elapsed=1938msだった。
これは旧契約の早期拒否で、NumberOfFunctions、EAT/forwarderの完走、宣言区間のraw収容は未確認。
v4でも件数65536超や各budget超過ならSTOPする。旧B原因の遡及確定、B完走、ABI/Loader/実TTSは証明しない。
旧23,551件収集・AST閉包・新診断Host・新preflightへ戻らない。

固定plan SHA306f4b75a440aea2a32e1ebf9cfa6123e9ad5f936943f67878f6e9dc3b810cd6は観測scopeとして維持する。
candidate-v3は新しい検査版の未審査資料で、同plan内の旧v2 IDをadmissionへ転用しない。
親/Worker recordはv4/ledger-v4のexact組合せとexecution contextを独立に照合する。

sealを持つentryの変更はv4のbounded経路選択1箇所だけで、_APPROVED_REAL_PIN=Noneを維持する。
このコード変更でraw source hashは変わる。旧pin値、旧recipe、旧command、承認枠は更新・再利用しない。
将来の新planでは新しいcode/source pin固定と本人の別途実行承認が必要。今回は計画も実行も発行しない。

## Offline受入れ

既存NativeTestGuard/runnerと合成PE/fake kernelを使う。
旧拒否、新版大宣言と小EAT、32bit端点、96section、非連続raw offset、hole/zero-fill/tail、
header/forwarder境界、全EATとforwarder位置、budget、short read、取消/期限/identity/cursor UNKNOWN、
版取り違え、source CLOSED、pin不一致、親/Workerの実Viewと失効、decode→coordinate→candidateを確認する。
実runtime/実DLL/GPU/TTS/資産操作/source activationは使用しない。

最終自己full `outputs/export-span-full-p01/result.json` は207 PASS、最新focused
`outputs/export-span-focused-p04/result.json` は30 PASS。
独立Astra Highの `outputs/export-span-full-ar01/result.json` は207 PASS、最新focused
`outputs/export-span-focused-ar02/result.json` は30 PASS。全てfailure/error/guard違反0。
コード/文書レビューGO、blocking findingなし。反復runの件数を合算しない。

合成では5,392,208bytes宣言・1 EAT/1 forwarderの必要readは各対応architectureとも2048bytes未満。
同宣言・65536 EAT/forwarderなしでは65543要求/262494bytesだった。
これはparserだけの合成値で、全file hashを含む実測時間やtorch_cpu.dllの予測ではない。
section table逆順、v3/v4 ledgerの両方向拒否、親qualification中にsite全体をsys.pathへ出さないことも確認した。

初回focused p01は長いforwarder fixtureのdot欠落により、budgetではなく構文拒否となる1失敗。
fixture修正後に通過し、失敗Evidenceも保全した。production上限は変更していない。
Main実効 `gpt-6.1-sol/xhigh`（Very High）、独立 `gpt-6-astra/high`。
