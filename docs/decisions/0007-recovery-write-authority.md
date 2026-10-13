# 限定 Recovery Write Authority と復旧完了

Status: Accepted — 2026-10-13 のユーザー明示承認。Astra の「復旧書込み権限の設計レビュー」を正式化する。

## Decision

保存の論理責任は既存 TurnPersistenceOwner、SQL・排他・transaction・必須 settlement は既存
ConversationStore、退避・disposition・prune は既存 EmergencyBackup / EmergencyFiles が持つ。
第二の保存 Owner / Navigation authority を作らない。Conversation SQLite v1 schema は変更しない。

ADR-0003 の限定例外として、検証済み退避から凍結 initial / terminal command を歴史的保存のために
読み戻すことだけを許す。旧 ticket / request object / original history / provider snapshot / runtime
authority は復元しない。同一起動中は元 ticket の責任を継続し、再起動後は既存 core 内に新しい
historical recovery record を作る。inspection-only / INSPECTION / UNKNOWN receipt は変更しない。

RECOVERY は通常 READY と別の限定状態である。通常 write / create / Settings write / provider は
閉じる。固定の元 DB を単独所有し、identity / schema / integrity / FK / domain / migration checksum /
file binding / artifact inventory を確認する。旧 owner / Settings worker / SQLite の settlement と
物理帰還が不明なら交代しない。追加 repair / hot journal / maintenance / 未知 artifact は許可しない。

## 保存・順序

受理証拠を副作用前に既存 Owner 内へ登録する。対象は source generation / digest と元
store / Character / Conversation / Turn に固定し、JSON / disposition 単独を authority としない。
照合と変更は同じ Store transaction 内で行い、UPSERT / REPLACE / 既存 terminal の上書きは禁止する。

完全一致は DB_ALREADY_SAVED（FAILED の一致も同様）。PENDING は initial 完全一致、凍結 terminal
あり、未解決の末尾 Turn と証明できる場合だけ既存 terminal primitive で更新する。terminal 未生成の
copy から winner を作らない。不一致・tombstone・未知 / 不完全証拠は NEEDS_REVIEW のまま保持する。

v2 は元 initial Owner が取得した保存前 revision / next_seq / 先行 Turn ID・seq / prefix digest と
materialization 証拠を保持する。本文 history / persona / provider snapshot は複製しない。
ABSENT の INSERT は v2 の元順序と非 materialization、現在 DB prefix / revision / next_seq の一致を
確認できる場合だけ。同じ TurnId と凍結 command を使い、initial / terminal は従来どおり別 transaction。
初期 COMMIT 確認済みなのに ABSENT、provider 由来結果なのに ABSENT、v1 の証拠不足 ABSENT は拒否する。
UNKNOWN は無条件 retry せず、物理 settlement 後の新照合と限定 predicate の成立を要する。

## disposition・断念・再開

本文なしの世代付き disposition は source / entry digest / target / 操作 / DB確認 / 同意範囲 /
解決時刻を持つ。RESTORE_PENDING / DB_CONFIRMED / ABANDON_AUTHORIZED / NEEDS_REVIEW と、最終
RESTORED / DB_ALREADY_SAVED / ABANDONED を分ける。DB COMMIT と file は非原子的である。
DB確認 → durable disposition publication / readback → exact handoff の順で完了する。
return loss は同じ record / file を照会し、DB write を配送の代わりに繰り返さない。

断念は原文を直ちに削除せず、DB行を削除・巻戻ししない。exact consent と最新 DB / request / attempt /
target を再検証する。確定保存済みを優先する。不在を確認できれば無変更で断念できるが、UNKNOWN を
NOT_MATERIALIZED に読み替えない。PENDING の断念は同一起動中 ABANDON_AUTHORIZED とし送信を再開しない。
同一起動はEmergencyBackupのapplication sessionで識別し、Storeの再試行・交代を次回起動と扱わない。
ABSENT断念の非materialization証拠はv2または元live Ownerのexact proven noncommit receiptを要する。
全物理条件成立後の終了は可能。次回起動で再検証し、同じ PENDING が残れば限定的に
INTERRUPTED / unclean_exit を保存する。interruption ID / 時刻は前もって一度だけ永続化する。
元 winner は退避へ保持し、元 live ticket は RESOLVED_BY_DISCARD とする。異なる terminal は拒否する。

gate 解除には通常 READY、PENDING / recovery / maintenance 不在、完全 inventory と最終 disposition、
関連 live 責任 / late COMMIT / handoff 解消、新しい Binding / Navigation の履歴再読込、AppClose 未開始が
必要。disposition、export、同意、空 checkpoint 単独は条件を代替しない。held / draft を自動送信しない。

## 排他・整理・終了

P1是正（2026-10-14、契約の緩和なし）: 操作refsと最新inventory/disposition世代のcoverageを照合する。
handoff/READY後の明示sendも、共通file排他を保持したfile workerの新照合とexact Input受付を順序付ける。
追加copyを旧同意へ含めず、古い結果だけでは通常送信を許可しない。同一元Turnのalias/revisionは
元initial/request証拠に結び付けた不変のbody-free interruption registryを参照し、ID/時刻を再生成しない。

Store 排他取得後、file worker が共通 process 間排他で source / disposition を固定し、Store に限定
command を渡す。SQL は Store QThread だけが実行する。Store が file worker を待つ循環を作らず、
GUI で lock / SQL / fsync を待たない。publication / disposition / recovery / prune は同じ file 排他と
期待 generation で順序付ける。競合する復旧・断念は一方だけを受理する。

最終解決確認から30日後、最新 disposition / 全 entry / 参照 / 未完責任を削除直前まで確認して整理する。
旧 revision の未解決 copy を再出現させない。unresolved / UNKNOWN / partial / unreadable / 未知形式は
期限・quota で削除しない。本文なしの prune 進行記録で crash 後を回収する。時計異常では延期する。
disposition 用容量は本文 quota と別枠とし、通常 Conversation DB は整理しない。private ACL / 原文整合性を維持する。

DB保存、file保存、handoff、論理解消、物理帰還は別事実。mandatory settlement、Storage / Settings
排他、executor post-return receipt、Qt owner-thread、AppClose 最終 generation barrier は維持する。
AppClose 開始後の新規復旧・reactivation、force quit、UNTRUSTED B1退出、R5 / DB repair / restore は追加しない。
default persistence sending は引き続き disabled。

## 検証

状態別、v1/v2順序、元 row / seq / frozen payload、部分成功・return loss、復旧対復旧 / 断念 / prune、
再起動・rescan、C1AX、30日 / quota / 時計、Input / Navigation handoff、AppClose / Qt physical return、
legacy default を実 MainWindow / 一時 SQLite / fake provider / 隔離 process で検証する。
