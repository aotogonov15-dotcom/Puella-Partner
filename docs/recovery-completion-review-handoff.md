# Astra High Review Handoff — Recovery Completion

判定: feature実装を独立審査へ渡す。統合・push・default有効化の承認ではない。
正式な承認範囲は[ADR-0007](decisions/0007-recovery-write-authority.md)、実装契約は[Recovery Completion](recovery-completion.md)。
最終commitとexact HEAD pytest結果はタスク最終報告を正本とする。

## P2 非同期受付queue拒否 是正 Handoff（2026-10-14）

原因: `request_admission`がleaseを登録してからenqueueの拒否を無視し、実jobがないまま
未確定intent/leaseを残した。queue fullでもreceiptがなく、editor/通常AppCloseが進まなかった。
既存EmergencyBackup内のexact job登録証拠をenqueueの戻り値とは分けて保持し、例外時にも実queueを
照合する。未登録だけを終結してInput ownerのcanonical REJECTEDへ戻し、登録済みreturn lossは
同じjob/leaseを追跡する。正式Input receiptがない間はdoneを解放せず、workerの実帰還と通知受領を
別に確認する。同期再入の既存receiptを外側submitが上書きせず、旧completionは新leaseに触れない。
worker/job登録は結果publication喪失にも残す。Thread構築失敗とstart受理不明を区別し、後者は
同じreserved Threadのlate acceptance/実帰還まで保持する。別workerへ無条件にretryしない。
保存責任の移管、新Owner、schema/ADRの緩和、default有効化はない。

未変更のAstra `rereview_probes.py`は修正前、queue fullでreceipt=None/lease残留/quit=falseを再現。
修正後は他の7件がPASSし、当該ケースは旧症状をassertする183行目で先に失敗する。
その時点でcanonical REJECTED/leaseなし/providerなしを確認した。外部probeは編集していない。
新queue full回帰も、修正前HEADの一時Git snapshotでreceipt未確定を検出してFAILした。
[P2製品回帰](../tests/test_admission_queue_rejection.py)に期待契約を取り込み、拒否後の再scan、明示再送、
元target/revision/本文、provider一回/SUCCEEDED一件、全責任解消後の正常終了まで検証する。
callback/return loss/二重クリック/次のlease/cancel/closeは固定sleepやassertion緩和を使わない。

再審査では、lease予約とexact job登録の差、登録途中例外のqueue照合、同期callbackのcanonical receipt、
receipt未確定時のmutex保持、notification return lossと新leaseの分離、AppCloseの実帰還を確認する。
P1-Aのprocess publication排他・最新inventoryと実受付、P1-Bの元Turn registryは全面再設計していない。
P1/Recovery/関連回帰と最終exact HEAD全件の確定結果・SHAはタスク最終報告に記録する。

## P1×2 是正 Handoff（2026-10-14）

原因A: operateは最新inventoryを読んでも操作refsだけの成功を完了とし、cached recovery集合で
READYを判定していた。refs coverage・全historical file digest・最終disposition世代のcertificateを
導入し、handoff後/Store OPEN_NORMALで再照合する。明示sendは同じ既存file workerが共通mutex内で
新照合し、exact InputIntentの正式receipt publicationまでmutexを保持する。GUIはEventを読み、
Input/Binding/registry/core/Storeの既存pure guardで受理する。追加copyは再scan/CHECKし、旧同意へ含めない。
未完recordの再取得はsource file/entry digestのkeyへ固定する。旧断念結果のreturn loss後に同じpayloadの
追加revisionが到着しても、追加copyのCHECKへABANDON結果を合流させない。handoffもdisposition keyを照合する。
非同期sendには元Navigation/viewのgeneration・revision・selection/activation/historyを保持する。
同じBindingのまま実Qt viewが更新されても旧クリックを受理せず、unchanged confirmation refreshとは区別する。

原因B: source別dispositionごとにinterruption ID/timeを生成していた。元Store/Character/Conversation/Turnと
元initial/requestのdigestに結び付けたprivate `.interruptions`へ先に不変commandを保存する。
正当なalias/revisionは同じcommandを参照し、return loss/process競合でも再生成しない。
既存矛盾commandは拒否し、無関係なDB一致copyの確認は継続する。原文/既存terminalは変更しない。

元Astra probeは修正前4 FAIL。修正後はalias/revision/製品再起動の3 PASS。
inventory probeは `open_original() == True` という旧経路の前提で先に失敗するが、実inventory/cached inventoryは
ともに2件、追加copyはNEEDS_REVIEW、gate=false、Store=RECOVERYとなり、provider前に安全拒否する。
外部probeは変更していない。[P1回帰](../tests/test_recovery_p1.py)は安全拒否に加え、READY後・
受付直前publicationで実Binding/provider呼出し/DB件数を検証する。

次回起動のINTERRUPTED、最終disposition、handoff、新Bindingからの実送信とseq=2/SUCCEEDED保存、
Qt owner-thread終了を検証する。Eventによる競合点固定を使い、既存watchdog/assertionは緩和していない。
default persistence sending、schema、inspection-only、UNKNOWN write retry、AppClose authorityは変更しない。
本文なしregistryはcopy整理後も保持し、quotaで停止する。未知/矛盾の既存記録の自動repairは提供しない。

再審査では特に、certificateのcoverage/世代とsource sealの分離、mutex保持と正式Input publication、
late callback/rescan/AppCloseでのexact intent拒否、registry証拠のtarget分離・一意性を独立probeで確認する。
focused/関連/最終exact HEAD全件の確定結果とSHAはタスク最終報告に記録する。

## 独立確認する境界

- ConversationStoreの限定RECOVERY admission、fresh schema/identity/file binding、same-transaction compare→guard→既存initial/terminal primitive。既存INSPECTIONは変更しない。
- TurnPersistenceOwnerのsource seal、元live ticketのexact command/physical duty、新historical record、受理前登録、held resultとjob帰還、UNKNOWNのmandatory settlement。
- RESTORE_PENDING／DB_CONFIRMED／最終dispositionのflush/publication/readback、返答喪失時の同じrecord再取得、最新DB再確認、exact result-ownerとcustody handoff。
- PENDING断念のapplication session境界。Store再試行は次回起動ではない。serialized interruption ID/timeを先に保存し、元terminal保存済みを優先する。
- 元TurnId/seq、v2のrevision/next_seq/predecessor/prefix、PROVEN_NONCOMMIT、provider-derived ABSENT拒否、v1 ABSENT証拠不足の保持。
- C1AXのtyped failure/stage、旧Store/Settingsの実帰還、replacementの受理前登録とreturn-loss再配送。core/Binding/Startup/Settings/AppCloseが同じ新Storeを参照すること。
- publish/disposition/recovery/pruneの共通process mutex、Store→file→SQLのlock順、削除直前の全revision/entry/状態/参照再確認とprune plan中断再開。
- held requestのfence、editorの元revision/input receiptだけの断念、新規入力と未帰還workerの保護、通常Navigation/history再読込、AppClose開始後のreactivation禁止。

## 必要な回帰検証

[focused/E2E/processテスト](../tests/test_recovery_completion.py)と[隔離probe](../tests/recovery_completion_probe.py)を独立に読む。
元Conversation復旧後の次のcontext、DB無変更確認、PENDING/FAILED/UNKNOWN/ABSENT、v1/v2、
COMMIT/Future/disposition/session-handoff return loss、initial部分成功、復旧対復旧/断念/prune、
同一起動の断念と次回中断、再scan/C1AX、30日/quota、Qt owner-thread破棄を扱う。
DB/dispositionが確定しても元providerのphysical return前は送信を閉じ、終了latch対READY昇格、
同じlive Turnのinput aliasとcopyの二重retirementも検証する。
既存Emergency/readback/correspondence、Input/Turn/Navigation、Storage/Settings、AppClose、default legacyも確認する。

## 保守的な保持条件と範囲外

v1のpublisher寿命不明、v2の生存/不明publisher、旧revisionの未解決entry、空sessionの解決時刻不足、
partial/unknown schema/不一致/tombstone/時計逆行ではcopyを残す。quotaで未解決copyを捨てない。
歴史的terminal未生成、ABSENT順序証拠不足、DB全体repair/backup restoreは成功扱いしない。
一般B1 marker/R5 migration、障害中のLLM継続、force quit、終了開始後の再開、default有効化は未実装・範囲外。

blocking findingは再現条件・実コード上の原因・承認契約との差・修正方向・必要な回帰を具体的に示す。
特にDB成功/file失敗/責任handoff未完を一つの成功事実へ畳み込む経路がないか確認する。
