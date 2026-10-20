# Recovery Completion 実装契約

2026-10-14。承認基準は[ADR-0007](decisions/0007-recovery-write-authority.md)とAstra architecture Handoff。
通常起動はlegacy送信のまま。製品利用は明示`--persistent`。独立Astra審査前のfeature実装である。

## Authority と責任

TurnPersistenceOwnerが元live ticketまたは新しいhistorical recordを副作用前に登録する。
ConversationStoreの既存QThread、排他、transaction、mandatory settlementが全SQLを実施する。
EmergencyBackupの一つのfile workerがsource/disposition/pruneを担当する。第二の保存Ownerはない。
JSONとdispositionはauthorityを与えず、完全inventory、元source bytes/digest、opaque result-owner token、
Store sessionと元targetの照合を要する。Future完了とは別の、SQL job frame外の帰還証拠を回収する。
INSPECTIONはread-onlyのまま。RECOVERYでは通常write/provider/Settings writeを受け付けない。
SQLite schema/migration/DDLは変更していない。

## 状態と互換性

| DB観測 | 処理 |
|---|---|
| 完全一致 | DB_ALREADY_SAVED。FAILEDも同じ凍結terminalなら無変更で確認 |
| PENDING | 元initial/seqが一致し、凍結terminalがあり、元Conversationの末尾である場合だけ復旧 |
| ABSENT v2 | PROVEN_NONCOMMIT、元revision/next_seq/predecessor/prefixの一致、凍結REJECTED/CANCELLEDがある場合だけ同じTurnIdでinitial→terminalを別transactionで保存 |
| ABSENT v1／UNKNOWN／COMMIT確認済み | 順序・非materializationの証拠不足ならINSERTも不在断念の確定もしない。元live Ownerのexact proven noncommit receiptが残る場合の無変更断念は許可 |
| DRAFT／元target未確定 | DB保存は生成しない。明示断念、原文確認・書出しを利用 |
| 不一致／tombstone／DB・artifact不明 | NEEDS_REVIEW。通常送信を開かず原文を保持 |

v1の読取とexact/PENDING復旧は対応する。v2は元initial Owner由来の順序証拠とpublisherの
PID/作成時刻を加える。history本文やpersona/provider snapshotは退避しない。terminalを再生成せず、
元Turn、本文、terminal op/time/reason/context digestを維持する。providerを再実行しない。

## disposition と明示断念

private `.state`へchecksum付きの不変世代を保存する。RESTORE_PENDING→DB_CONFIRMED→RESTORED、
DB_ALREADY_SAVED、ABANDON_AUTHORIZED→ABANDONED、NEEDS_REVIEWを区別する。
DB確認、flush/atomic publication/readback、既存Ownerへのexact handoffは別工程。
DB成功後のfile失敗やreturn lossでは同じrecordの結果を再取得し、最新DBを再読取する。
未知COMMITは物理settlement後の新sessionで照合し、ABSENTを無条件に再実行しない。

断念の同意はcopyを直ちに削除しない。PENDINGではserialized INTERRUPTED/unclean_exitの
ID/timeを先に永続化し、同じアプリ起動中はStoreを交代してもterminal化しない。
次回起動で元terminal保存済みならそれを優先し、元PENDINGが一致する場合だけ中断を保存する。
その中断自身も次回以降、保存した同じcommandで非変更照合する。異なるterminalを上書きしない。
元Store/Character/Conversation/Turnのkeyと、元initial・orchestration requestのdigestを持つ
private `.interruptions` に一意なcommandを先に不変publication/readbackする。本文は保存しない。
Turn copy、正当なACCEPTED_WAIT alias、複数revisionは同じID/time/contextを参照する。
既存dispositionのcommandは元受理証拠を照合して取り込む。矛盾は拒否し、別targetへ共有しない。
return lossやprocess競合でも同じfileを読み戻し、新しいcommandを生成しない。
元live ticketの結果はRESOLVED_BY_DISCARD。元input receipt／editor revisionとtargetが一致する
custodyだけを解放し、新しい入力、未帰還worker、未完handoffは残す。

## UX、再開、C1AX

復旧画面は「再確認」「元の会話へ復旧」「復旧を断念」「元の会話を開く」「30日整理」を提供する。
現状の操作対象は画面で検出した記録群全体。本文確認・copy・exportを併用できる。
起動と再scanの安全な照合は自動、復旧writeと断念は明示操作。断念済みPENDINGの次回起動処理は
先の同意範囲だけを使う。古い画面callbackは新しい操作世代を更新しない。

gateはdispositionだけで開かない。完全scan、DB再確認、durable file、exact handoff、
PENDING不在、通常READY、新しいBinding/Navigation/history、AppClose未開始を要する。
手動復旧では既存Input/Bindingでheld requestをfenceし、自動送信しない。
RecoveryからStartupへの再入場は[是正記録](recovery-startup-reentry-correction.md)を参照する。
Startupの起動結果・Settings初回読込とcallback frameの帰還後に自動CHECKを開始し、
Recovery開始時のexact Startup effect・view revision・Store session・Settings workerを捕捉する。
OPEN_NORMALの元record/resultの回収・ackと、file workerによる最新inventory再確認、
論理責任・worker・通知の解消後に、Startup自身が同じ通知を一度だけ受理する。
旧StartResultをREADYへ書換えず、通常のtitle/起動先へ戻る。明示「元の会話を開く」は
復旧後のtitleを通過できるが、通常のNavigation/Binding/history検証と本文保護を要する。
UPGRADE_REQUIREDは通知を回収してupgrade待ちを表示するだけで、入場gateとR5明示要求を維持する。
追加copyでinventoryが失効した場合は再scan/current CHECKを必要とし、同じStoreの完了済み
OPEN_NORMALを再実行せず、新しい操作世代・Startup effectに対応する別通知で再確認する。
操作refsは同意時に固定し、scanの有効projection全体のcoverageと全historical fileのdigest、
最終disposition世代をcertificateへ対応付ける。旧refsで追加copyを網羅できなければREADYへ昇格せず、
元の成功結果を保持したまま再scan・CHECKへ進む。追加copyへwrite/断念同意を拡張しない。
return lossの未完recordもsource file名/entry digestのkeyに固定する。同じpayloadの別revision/copyへ
旧RESTORE/ABANDON結果を転用せず、durable dispositionのkeyをexact handoffで照合する。
handoff後とStore OPEN_NORMALで現在性を再検証し、Storeには既存Ownerが封印したinventory capabilityを要する。
READYの表示は送信permitではない。明示送信はexact InputIntentを保持して非同期確認し、既存file workerが
共通process mutex内でcertificateを照合する。GUIはEventをnonblockingに読み、同じintentの正式受理・
Binding/registry/core/Store guard内のpure publicationまでfile workerが排他を保持する。
受付前のpublicationは再照合で拒否され、受付後のpublicationは次の送信で再照合する。
scan/action世代変更、AppClose、通知return lossは古いpermitを再利用しない。GUIでfile I/O/排他待ちは行わない。
非同期受付中も元Navigation/viewのgeneration・revision・selection/activation/historyをpure guardで照合する。
同じBindingでもviewが更新されれば旧クリックは受理しない。確認objectだけの同世代refreshは更新と区別する。
この待機中のfile worker、Input receipt/ack、原文は従来のAppClose barrierへ残る。
非同期受付leaseの予約と実queueへの登録は別事実である。既存EmergencyBackupがGUI owner threadで
実jobと登録証拠を公開し、enqueueの戻り値・例外の後にその証拠とexact queueを照合する。
実jobが登録されなかった場合だけleaseを終結し、InputAdmissionOwnerがcanonical REJECTEDを公開する。
本文・revision・元selection/activationは維持し、queue解消後の明示送信で新intentを捕捉する。
受理済みjobのreturn lossでは同じlease/jobを継続し、同期再入で公開済みのInput receiptを上書きしない。
正式Input receiptがまだない例外/IN_PROGRESSではfile workerのdoneを解放せず、同じintentの確定を待つ。
receipt確定、workerの実帰還、completion通知の受領を別々に確認する。残るleaseもsettledを閉じ、
旧completionの再配送は新leaseを解放しない。GUIの排他待ちや物理帰還barrierの緩和は追加しない。
実workerとexact jobも登録して保持し、結果publicationが失われても実帰還後に同じjobを回収する。
Thread構築失敗は未起動を証明できるため受付を拒否できる。start結果不明は同じThread/jobを保持し、
受付拒否や別workerでの再実行へ読み替えず、late acceptance/実帰還の証拠を待つ。
「元の会話を開く」は通常Navigationを使い、次の会話contextを保存履歴から組み直す。

StartResult.failureはTRANSIENT/PERMISSION/CAPACITY/CORRUPT/SCHEMA/MISSING_DATABASE/VERSION/
RECOVERY_REQUIRED/UNKNOWN、startup_stageはRESOLVE/OWNERSHIP/DISCOVERY/OPEN/VERIFY/COMPLETEを返す。
detail文字列は解析しない。再試行は旧Settings/Storeの実帰還後、固定元DBのidentityとschemaを
再検証し、core/Binding/Startup/Settings/AppCloseへ新Ownerを登録してからstartする。
copyもPENDINGもない場合は空namespaceの完全検証後にREADYへ進む。旧revisionに証拠不足の
本文が残る場合は推測でgateを開かず、個別確認が必要である。

## 排他、30日整理、容量

Windowsの共通process mutexがpublish/disposition/recovery/pruneを直列化する。
Store排他→file排他→Store SQLの順で、Storeからfile workerを待つ循環を作らない。
GUIでfilesystem/SQL/fsyncを待たない。全source/revision/entryのfinal dispositionと最新DB、
30日経過、生存publisher不在、private ACLを再確認したsession全体だけを整理する。
削除直前にもinventory/generationを再読取し、private `.prune`のbody-free planで中断を再開する。
未解決、UNKNOWN、partial、不正形式、読取不可、時計逆行、quota不足では元copyを削除しない。
v1はpublisher寿命証拠がなく、自動prune対象にしない。v2でもpublisherが生存／不明なら保持する。
空sessionや参照元の解決証拠が不足する旧revisionも保持する。これは復旧互換性と別の保守的な整理条件。

本文quotaは64MiB/2048 files/8MiB per file、disposition/planは別の4MiB枠と最終記録のreserveを持つ。
本文なしのinterruption registryも4MiB/8192 recordsと64KiBのreserveを持つ。commandの再生成を防ぐため
30日copy整理後もregistryは保持する。容量不足では新しい凍結を停止し、原文を削除しない。
容量不足は保存・退避未確認として警告し、原文確認・exportを案内する。期限や容量を理由に
未解決copyを捨てない。通常Conversation DB、upstream、既知cacheのACLに触れない。

## 検証と審査入口

[focused/E2E](../tests/test_recovery_completion.py)、[隔離process](../tests/recovery_completion_probe.py)は
元Conversation/seq/本文/terminal、次のcontext、v1/v2、partial initial、COMMIT/Future/file return loss、
復旧対復旧/断念/prune、pending断念とStore retry、rescan、C1AX、retention/quota、Qt/AppCloseを検証する。
既存Emergency/Input/Turn/Startup/Storage/Navigation/Settings/default legacy回帰も実施する。
最終exact HEADの全件結果とcommitはタスク最終報告に記録する。
[P1回帰](../tests/test_recovery_p1.py)はpeer publicationから実send admissionまでの競合、
alias/revision/processのinterruption一意性、return loss、次回起動の実送信・保存とQt終了を固定する。
[非同期受付queue回帰](../tests/test_admission_queue_rejection.py)は実MainWindowのexport待機と
8件のprune操作でqueueを満杯にし、canonical拒否/原文保持/明示再送のprovider一回と元Conversationへの
SUCCEEDED一件、通常AppClose/Qt owner-thread破棄を検証する。enqueue/publication/通知のreturn loss、
同期再入、旧completionと新lease、cancel/close競合はEventとexact job/receiptで検証する。

審査では特にtransaction guard、source seal、disposition→exact handoff、UNKNOWNのsettlement、
同一起動の断念gate、Store/Settingsの登録と帰還、prune直前の参照／generation検証を独立に確認する。
DB全体repair/backup restore、一般B1 marker/R5 migration、障害中のprovider会話継続、
force quit、終了開始後のreactivation、default有効化は範囲外。


未upgrade schema v1の限定Recoveryは[Long Character Prompt v2](long-character-prompt-v2.md)でも維持する。復旧完了後はUPGRADE_REQUIREDとし、別の明示maintenance要求まで通常READYへ昇格しない。モデル容量情報の失効は歴史的commandの保存条件へ追加しない。
