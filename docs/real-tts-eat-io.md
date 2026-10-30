# EATの物理取得と論理作業量

2026-10-30、基準 `fb586a30c5d7ff75044a6942ed8afd95a87c505b`。
実runtime本文、旧B、実DLL/GPU/TTSには触れず、合成PEだけで評価する。

## 計数と検査の境界

`pe_reads` はparser→collectorの論理要求数。成功したReadFile回数やdisk I/O回数ではない。
単体parserは100000回/64MiB、collectorとproduct validatorは累計250000回/128MiBを、要求前に制限する。
collectorの `read_bytes` はhashと論理解析要求の合計で16GiBまで。
1要求1MiB、文字列4096bytes、EAT65536entry等の構造上限も維持する。

通常の借用readはcreator/scope/cancelと前後identityを確認し、同じHANDLEでcursorを退避/seek/復元する。
identity snapshotはそれぞれ4回のGetFileInformationByHandleExと1回のGetFinalPathNameByHandleWを使う。
_NativeReader.readはshort-positiveならReadFileを反復する。従って1論理要求=1 ReadFileとも限らない。
OS cacheより下のdisk I/O数、実時間、native内部の挙動はこの計数から導けない。

## 限定実装

parserのoptional `eat_read` は各entryの**同じ4byte要求**を受け、EAT残量/raw section/単体残byte予算内の
exclusive endだけを渡す。各entryのmapped検査、単体課金、解析順、forwarderの文字列/edge検査は維持する。
通常のparser・product validatorは引き続き既定経路であり、cacheは候補collectorだけが使用する。

collectorは既存read_file frame内に最大1024bytesのEAT専用windowを一つだけ持つ。
先読みはEAT以外のpadding/data、raw section末尾、残予算へ広げない。window間の先読みは非重複。
hash/import/delay/forwarder等の読取へcacheを使わない。
各論理要求は従来のpe_reads/pe_bytes/read_bytes課金と期限・取消確認をそのまま通る。
hitでも元readerの前後recheckを行い、creator/scope/失効/取消/同一identityの検査を省略しない。
missは既存raw_readへ委譲し、cursorの復元・UNKNOWN hold・HANDLE終了責任を変えない。

物理取得を論理予算へ後払いしない。次の追加カウンターをI/O前に計上し、**同じ上限を独立に適用する**。

| カウンター | 対象と上限 |
|---|---|
| pe_fetch_reads | 借用readerへのPE取得要求。単体100000/累計250000まで。ReadFile総回数ではない |
| pe_fetch_bytes | 先読み全量を含むPE取得要求bytes。単体64MiB/累計128MiBまで |
| fetch_bytes | hash等も含む全取得要求bytes。16GiBまで |

各論理要求につきfetchは最大1回で、hitは0回。fetch回数上限を論理回数より緩くしない。
要求数は失敗前に計上される場合もある。各fetchのshort readも従来どおりSTOPする。
新しい物理予算reasonも固定許可listに限定し、数値以外の例外本文・path・SIDを出力しない。
単体開始/停止/差分のfetchカウンターも既存STOPに含める。

予算が小さければwindowを縮め、少なくとも4bytesも取得できなければ実I/O前に拒否する。
完走時は全entryを同じ順序で処理するため、EAT取得bytesは旧4byte要求の合計と同じであり、
他の読取も不変。論理・物理双方の上限内だった正常入力へ新たな拒否を持ち込まない。
途中invalid/cancel/予算STOPでは、まだ解析していないentryの取得済みbytesが残る場合がある。
物理byte予算が先にSTOPし、旧経路と診断reason/カウンター/検出時点が異なることはある。
これを未検査entryの解析済み・PASSへ変換しない。

windowはPEごとのfresh tokenで失効し、parser終了時に消去する。
保存したcallbackを次のPE中・終了後・別creatorから呼んでもcacheやreaderへアクセスできない。
新owner、Host、process、file、認可・admission権限は追加しない。
既存share READのみの保持・snapshotという脅威モデルを維持し、kernel/driver/管理者を新たに隔離したとは扱わない。

## 合成結果と限界

5000entryの合成AMD64/ARM64 PEを旧経路と比較した（fake kernelの全readは一度で全量を返す条件）。

| 測定対象 | 旧 | 限定cache |
|---|---:|---:|
| 論理要求数 | 5007 | 5007 |
| fake kernel ReadFile | 5007 | 27 |
| PE中のcursor操作 | 15021 | 81 |
| PE取得要求bytes | 20350 | 20350 |
| 前後identity確認 | 同数 | 同数 |

I386はoptional headerが16bytes短いため20334bytes。論理要求数と削減比は同じ。
回数/bytesは合成callbackとfake kernelで測定する。OS runtimeや実ReadFileによる現物測定ではない。
全entryでsnapshot確認を残すため、ReadFile/cursor要求の削減比を速度向上率として扱わない。
旧4byte経路とcache経路の論理列・PE facts・hash/identity・候補内容の同等性を照合する。
不正構造、全対応architecture、forwarder、raw sectionの分割/非整列、short/partial read、
取消/期限/creator/identity、予算境界、cursor UNKNOWN、scope/token失効も合成で確認する。

旧Bの223742/250000回とtorch_cpu.dllの具体原因UNKNOWNは変わらない。
後続72 PEに410要求/PEを仮定すれば253262回になる条件計算もそのまま。
この改修でB全体の回数予算不足を救済したとは主張しない。
実B再試行は現時点で推奨せず、旧command/承認枠は再利用しない。実TTSはNO_GO。

EATを1回と数える単純bulk化、hitの検査省略、物理先読みの未課金は採用しない。
回数STOPを解消するには、実際の必要作業量と時間・取消上界を根拠にした別の限定判断が要る。
今回それを承認・実装したとは扱わない。旧停止理由は新しい診断codeを使っても遡及確定できない。

## Offline検証と独立レビュー

自己回帰 `outputs/eat-work-budget-p04/result.json` は193 PASS、
最新の末尾/境界entry forwarder追加を含むfocused `outputs/eat-work-focused-p03/result.json` は18 PASS。
独立Astra Highの `outputs/eat-work-budget-ar01/result.json` は193 PASS、
追加focused `outputs/eat-work-budget-ar02/result.json` は18 PASS。いずれもfailure/error/guard違反0。
レビューGO、blocking findingなし。反復runの件数を合算しない。

改修前baseline p01は183 PASS。p02は比較fixtureのEAT識別flag差による巨大な失敗diff生成を中断し、
部分Evidenceを保全した。p03と初回focusedはI386期待bytesをAMD64と同値としたfixtureの1失敗。
I386の16bytes差を修正後に通過し、失敗Evidenceも削除・修復しない。これらは実機Trialではない。

Mainの実効metadataは `gpt-6.1-sol/xhigh`（Very High）、独立は `gpt-6-astra/high`。
保護SHA61件、A56件のsize/mtime/reparse、SQLite145行、untracked5件、source CLOSEDを確認した。
A本体・実runtimeの再読、B再試行、DLL/GPU/TTS、環境変更、source activationは行っていない。
新しい実機recipe/command/承認枠は作成せず、旧固定code pinや消費済み承認は再利用不可。

現物が次に必要なら、既存 `validate_spec` が許す部分候補の範囲で停止対象だけのreason/単体作業量を
確認することを別途判断できる。全体予算を分割・補充したことや、profile完備の証明には使わない。
今回その現物操作を承認・実行したとは扱わない。
