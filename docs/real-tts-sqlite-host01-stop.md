# SQLite Native Host 01 — STOP分析と限定診断補強

状態: **Host 01はTIMEOUT/STOP。再実行しない。実TTS NO-GO / windows-loader-context UNKNOWN。**
実行基準は`1d52afc362a8b14d0f688fffb56cf61182622a7c`。
[Readiness 02](real-tts-sqlite-readiness02.md)の単一member/exact return/所有権を維持する。
schema 5 / prepared-lease-v1、source CLOSED、First-04/05、旧V3の失敗とUNKNOWNを変更しない。

## 保存記録で確定した範囲

本人の1回実行はwrapper exit 1、PRE/POST VERIFIED、通常PS prompt帰還。消費済み枠である。
`outputs/wlb-host-01`は下記8ファイルのみ。コピー先A/Bの存在・各size 1,615,872はdirectory metadataで確認したが、
今回コピーや実runtimeのbytesを再読取/hashしていない。旧記録・今回記録ともreadonlyで保全する。

| ファイル | SHA-256 |
| --- | --- |
| boundary-29988.jsonl | 57a6fb54c9e927c550791b5a55a7715575cc65eadd3accadb49bcecbf937858c |
| contract.json | f4ca749e246632830ca570f4d1fd7e8269b2432b12f7a792e06a686709e99668 |
| host-events.json | f7648d58bb70dc105cf98bbf731bfe2914ebae68aa66f3dbaeb3aba79f8a0d63 |
| host.json | 727b92b4c2b5cf0df1e09698c0ff9eda73763a2f49205e62812584917ecbabea |
| invocation.json | 5fb742b36ea83af1d2ba49077483352dc6baa06b3fdf51a5edc906a95578a6b9 |
| observer-claimed.json | 405c77228e161471ff3d4f55a8d7f6f2df850f04ad6ec63b61eac6a91f2055c9 |
| observer-pending.json | 312e16bf4a1e6349a66bc1be8471b1b76103569ca3b5375da0debab41e62d0b9 |
| observer-ready.json | 405c77228e161471ff3d4f55a8d7f6f2df850f04ad6ec63b61eac6a91f2055c9 |

| 段階 | 判定 / 根拠 |
| --- | --- |
| manifest / entry platform / Git前提 | 契約bytesのSHA一致、entryがobserverを起動してclaim/readyまで進んだ。wrapper PRE/POSTは本人報告。原実測を修復していない |
| observer guard | PID29988のready一行、isolated=1/no_site=1。finished欠落。記録済みviolation 0を正常終了/全audit成功と扱わない |
| source pin / copy | observer-pendingへ進むにはsource retain/identity、copy/PE比較、copy retain、owner構築前段を通る固定制御経路。A/B各sizeも一致。ただしsource/copyのraw snapshot/hash結果そのものは未保存、実測image identityの証拠ではない |
| process / debug | observerのtry/finallyからowner.cleanupが例外を返したことはpending markerが支持する。helper作成・debug event・inner membershipの実際の詳細は未保存。外側累計4からhelper PID/個別帰還を推定しない |
| helper claim / startup / ack | 全て欠落。到達済みとは扱わない |
| 固定4件の明示LoadLibraryExW | コード経路上0件。helper claimはguard install/helper()/startup/ack/要求より前に排他作成され、削除経路がない。observer roleでの当該lookupも許可しない。これはWindows全体のimage-load監査の0件ではない |
| SQLite実image/ABI | UNKNOWN。コピーの存在/静的PE/要求未到達を、Windows loaderが一度もSQLiteをmapしなかった証明へ変換しない |
| cleanup / retained scope | cleanup UNKNOWN markerあり。個別wait、close receipt、process-return、observer-returnなし。成功や返却済みを宣言できない |
| 外側帰還 | 180秒TIMEOUT、root exit124、Job active0、root wait0、CloseHandle成功3件。physical_return=trueはroot＋aggregateの範囲。PS/entry exit1はこの失敗判定の伝播 |

外側rootはPID29988 / creation FILETIME134377222812876689。
started_ns=336535937000000、deadline/ended_ns=336715937000000。
最初のaccountingはactive2/total2、開始2.297秒時点ではactive2/total4、以後timeoutまで同値。
180秒でstop_decision、TerminateJobObject成功1回、active0、root wait258→0、exit124、3close成功。
host_error/observation_errors各0は外側観測処理の結果で、inner cleanup成功を意味しない。
旧公開pin読取の第2memberと同様、今回も未識別memberをconhost/redirectorと断定しない。

## 原因の限界と確定した実装上の不足

**直接のwrapper exit1は、外側TIMEOUT/exit124をentryが拒否したため。**
observerがUNKNOWN保持へ入った根拠は、`_cleanup_and_record`のcleanup例外→`_preserve_cleanup_unknown`
→`_hold_reported`にしか存在しないpending marker。
最初の例外とcleanup例外のclass/位置、inner accounting、pending event、既収集imageは保存されていない。
そのため元のNative不具合・環境不一致・安全拒否のどれかを確定できない。

CREATE image callbackはprocess record登録より先。callbackが失敗すればpendingのままrecords未登録となり得るが、
cleanupは既存の停止後drainで同eventを登録/close/Continueできるため、この順序だけを今回の根本原因としない。
inner total!=recordsならexact returnを出さず保持するが、今回inner totalは記録なし。
外側total4をinner total2と読み替えたり、単一条件を増やしたりしない。

確定した不足は、元errorがメモリ内だけで、images/process-returnの保存がcleanup成功後にしかないこと。
UNKNOWN保持に入るとこれらの証拠を失い、次の判断に必要な失敗位置を残せない。
今回の修正はこの診断不足だけを対象にし、未証明のNative原因を修正済みとはしない。

## 限定変更と安全境界

- 最初の失敗時、固定stage、exception class、repository app/scripts内のcode位置のみを
  `observer-failure.json`へ排他保存し、その後必ず既存cleanupへ進む。例外本文/args/locals/任意の実file path/raw traceback textは保存しない。
- cleanup例外も`observer-cleanup-failure.json`へ保存してから、従来のpending marker/同frame保持へ接続する。
  publisherの失敗でもcleanupやholdを飛ばさない。失敗を成功recordへ変換しない。
- 保存するimage prefixは既存Imagesが検査を通して保持した最大512件だけ。失敗した未検証imageを新たに開かない。
- Job accountingは既存API呼出しが取得したtuple(total,active,terminated)をcacheするだけ。
  診断保存で新Native query、poll、PID reopen、duplicate、close、Job追加、Thread/Pipeを発行しない。
  cacheは時点の補助事実であり、exact return receiptではない。record最大16件の表示上限とtruncatedを明記する。
- CREATE callback失敗の合成回帰を追加。pending→既存停止→同event drainの単回callback/closeを確認する。
- 使用済みHost01の名前空間は採用しない。次の未実行候補だけを`outputs/wlb-host-02`と
  `C:/onseiAi/PP-WlbHost-02`へ固定する。旧manifest/rootは新契約へ通らない。
  最大1回、4要求、180秒＋回収10秒、single member/exact wait、guard/所有権は変更しない。

source seal、prepared lease、generation、product Worker、権利/Authority、upstream、環境は変更しない。
実Native/SQLite/GPU/TTS/公開pin再測定は今回0。失敗Evidence8件も旧wrapper/hashも書き換えない。

## 次の判断

根本原因はUNKNOWNのまま。新codeで実Windows適合やcleanup成功を実証したことにはならない。
次回は診断を保存できる新commit、新manifest/source SHA、新PS全文をレビューし、本人の別承認を得る。
Host02候補は既存の公開source pinを比較入力として再利用し、新規source取得modeを使わない。
上限は同じ4要求で、途中STOPなら枠を補充しない。最大1回、180/10秒、上記2新規rootだけ。
未知member、pin/PE/identity不一致、checkpoint/ack不成立、guard拒否、例外/返却不明はSTOP/UNKNOWN。
旧Host01枠や出力先を再利用せず、旧UNKNOWNを新結果で置き換えない。

新しいfailure evidenceにより初めてcauseを切り分けられる可能性がある、という限定再観測案である。
これは原因解消済みの再試験ではない。本人承認なしでは実行しない。
全件成立しても限定public SQLite診断のみで、実TTS NO-GO / windows-loader-context UNKNOWNを維持する。

## Offline検証・独立レビュー

自己`sqlite-stop-p01`53 PASS、最終`p02`54 PASS。関連`reg01`43 PASS、`bridge01`13 PASS。
実Astra/high独立`ar01`53 PASS、最終`ar02`54 PASS。failure/error/guard violation各0。
例外本文非保存、primary/cleanup双方の記録、publisher失敗時のcleanup/hold、CREATE callback失敗後drain、
cached値と既存Query1回だけの対応、旧Host01 namespace拒否を合成検証した。
独立判定はOffline診断補強GO、blocking findingなし。実機原因修正済みやNative実行GOの判定ではない。
新manifest/PS全文はcommit結合後に別artifactとして固定・レビューする。

Main実効gpt-6.1-sol/xhigh（推奨Very High）、問題解析Astra/xhigh、最終独立レビューAstra/high。
開始共有7-day Usage57%。終了値はTask完了記録に保存し、差分をTask単独消費と断定しない。
全agentでWeb/API/download禁止。既存venvのpure probeのみを実行し、旧canonical pytest未配置6 error記録を変更しない。
Restricted前提のためMainはverify_repo_state.ps1直接実行を避け、実在source確認後の同等readonly Git検査を使用する。
