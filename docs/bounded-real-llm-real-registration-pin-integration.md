# Current v2 — Real Registration & Pin Integration

2026-10-22 JST。合成identity、Dummy credential、Mock認可だけの接続準備。
実キー取得・digest・正式登録、有効real認可/枠、SDK/実通信は未承認。
二つのsource sealは無条件拒否、`_APPROVED_SCOPE=None`を維持する。

正本は [architecture](architecture.md)、ADR-0001/0002/0003/0006/0009、
[Caller Binding](bounded-real-llm-caller-binding-trusted-pin.md)、
[Final Offline Wiring](bounded-real-llm-credential-enrollment-final-offline.md)、
[Release Ownership](bounded-real-llm-credential-release-ownership-correction.md)。
P2の独立再レビューは2026-10-22の「独立再レビューを実施」でPASS。
元の2反例、保存済み285件、追加メモリprobe7件の評価を確認した。
本変更自体のAstra独立レビューは未実施。

2026-10-17開発運用方針原文を読取り、実在AGENTS.mdと照合した。
品質優先、現在の承認範囲、自律的な実装/自己修正、重要変更の独立レビュー、
Git/実APIの個別承認に矛盾は確認しなかった。方針・AGENTS・設定は変更しない。

## 残差分と再利用

| 区分 | 内容 |
|---|---|
| A 変更不要 | 外部正本台帳、最大3枠、exclusive bootstrap/Store登録、one-shot issuer、exact request、短期lease、release UNKNOWN、cleanup/AppClose、保存/Recovery/Stop/final-only Speech |
| B 未接続だった箇所 | 送信grantを持たない初回登録caller、real domainへのregistry起点の完全pin load、専用compositionからそのloadへの接続 |
| C 今回の接続 | 同じtransport ownerの登録専用呼出し、既存bootstrapへのhandoff、Mock/realに共通のpin復元と既存load、隔離Mock/Store検証 |
| D 後続承認 | 信頼済み実Windowsユーザー観測・source条件、実取得/digest/正式登録、本物のsource pin設定、限定seal差分、発行/実SDK/最大3送信の実操作 |

## grant発行前の登録caller

`PreparedLiveExecutionTransport.credential_registration_caller` は先頭のissuance sealで拒否する。
将来の信頼済み登録sourceから渡す全metadataを既存proposal/configurationで検査し、
取得前に既存`require_scoped_conditions`から独立した完全source pinも必須とする。
digest以外の全条件を照合し、取得後scopeのdigestも同じ独立pinと一致しなければbootstrapしない。
両sealの後にも空pinは拒否する。callerの候補から承認pinを補完することはない。
同じtransport型の登録専用instanceを準備する接続点である。
新しい認可型、registry、保存先、resource ownerは作らない。

登録callerにはexecution grant、RequestBudget、accepted Turn、SDK clientがない。
登録requestはimmutableな既存`ScopedTrialConditions` proposalそのもの。
`unregistered`はStore未作成の構造検査用sentinelで、保存/送信権限にしない。
送信stream/client入口は登録専用instanceを拒否し、UI preflightも閉じる。
登録proposalを製品のaccepted requestへ見せかけたり、Fake grantを発行したりしない。

呼出し元はcallerを保持してから`bootstrap_credential_registration`を呼ぶ。
既存`initialize_scoped_trial`もこのcallerを必須にし、同じbootstrapへ委譲する。
caller無しの旧初期化shortcutから登録準備を省略することはできない。
同メソッドも先頭でsealを検査し、一度限りの開始latchを既存lock内に置く。
既存`_pending_attempts`へexact attempt/token/requestを登録し、既存enrollment callerが
作成元tokenに固定したleaseを、取得callbackより先に同じattemptへ保持する。
ID文字列やContextVarだけでは認定しない。取得前後・digest後・release正常帰還後には、
exact request/attempt/lease/source、Project/credential、期限、cleanup要求を照合する。
取得中・bootstrap中のcleanup再入は既存stateへ要求を残し、先行回収しない。
本来の送信callerは引き続き発行済みgrantと製品ownerを照合する。

scopeが完成しreleaseが正常帰還してから、既存`PreparedRealTrialPaths.initialize`へ渡す。
新規root、外部registry排他、一度限りpublication、既存Store/Settings ownerによる
初回Store/Conversation/Character登録とreadbackをそのまま使用する。
登録結果の完全contract/kind/Characterと、開始時のsource/request/owner/期限を再照合する。
生成されたStore/Conversationは登録結果から得る。登録からexecution grantを発行しない。

失敗・二重呼出し・再入・COMMIT UNKNOWN・return lossは自動修復/再登録の理由にならない。
callerの開始latchと受付閉鎖を維持し、別PIDの重複は既存authorityのexclusive登録で拒否する。
release開始/正常帰還/UNKNOWNの機構は変更しない。UNKNOWNでは同じlease/attemptを保持し、
AppClose observationへ残す。同じleaseを再releaseして完了へ変換しない。

実登録のsourceはまだ有効ではない。SID引数は比較metadataでOS本人確認ではなく、
ローカル候補/proposalの一致は登録許可でもない。実観測、取得/登録だけの限定許可、
取得後scopeと独立承認source pinの結合は、後続source差分で明示レビューする必要がある。
現在はfactory/getter/bootstrapのsealと空pinが拒否する。動的setter/CLI解除は追加しない。

## 別PIDのregistry pin

`ExecutionIssuer.resume_real` はentry sealで入力観測より前に拒否する。
封鎖の内側では`resume_offline`と同じ`_resume`を使い、real型locatorだけを受け付ける。
callerが完全scopeをlocatorへ詰めた場合は拒否する。
trial/root locatorと固定planに一致する既存registryの同じrowから完全scopeを取得し、
preparation、外部登録、rootのcopy、Store/Conversation/Characterを照合する。

scopeはstrict parse、Project/credential/digest、元not_before/expires_at、24時間、
容量revision/期限、固定wire/configurationと照合する。verified pathsを内部で構築し、
本来の`load_real`でsource pin/両seal、既存grant、LedgerIdentity、registry anchorと消費世代を検査する。
元issued_atも必須で、時刻の補完・windowの更新をしない。最後に期限を再確認する。
新しい認可・枠を発行せず、欠落/不一致/pending/UNKNOWNを修復しない。

`compose_scoped_trial`はこのregistry復元を通り、独立source pinとも完全一致するpaths/grantを使う。
source pinは追加制約として残る。実pinの正式登録/供給/承認設定が今回有効になったわけではない。
候補・INI・CLI・任意メモリからscopeの不足を補わず、Mock/Fake domainをrealへ昇格させない。

## 検証範囲と限界

`tests/test_real_registration_pin.py` は、封鎖の内側だけを明示Mockへ置換し、
Dummy getterのexact所有、再入/return loss、異なるidentity/期限/退役/cleanupの拒否、
同じAppClose barrierへのrelease UNKNOWN保持を検証する。
fresh Store試験は固定registryをMockにし、実`TrialPaths.initialize`と既存`finish`を使用する。
子起動だけをin-process Mockへ置換し、Store/Settingsの正常close/Qt破棄と初回登録を実行する。
新規Characterの50,000文字をUTF-8で全文照合する。

real型Mock registryからのloadとFake providerで、2送信・履歴0/1、正常AppClose、
別PIDの同じgrant/window/issued_at/容量revision/消費2、履歴2の3送信目、4回目拒否を検証する。
SDK生成/発行/固定台帳登録は0。別PIDは同じ合成registry観測をtest sourceから供給する。
これは実認可でも、固定外部台帳から全製品graphを通す実2+1でもない。
耐久3枠/root巻戻し、4回目editor draft保持/明示取下げ、final-only Speech/Stop/切替は、
変更範囲に直接関係する既存probe/回帰を別に照合する。

実行command/exit/summary/途中失敗・TIMEOUTは`outputs/real-registration-pin-20261022/`へ保存する。
採用した直接実行は重複なし331 PASS（focused 246、関連71、台帳/editor等14）。
採用runのFAIL/ERROR/TIMEOUT/SKIPは0、関連の53 deselectedはSKIPと区別する。
最初のrunはMockメソッドの引数設定ミスで83 PASS/3 FAIL、診断単独も1 FAIL。
fixture修正後86 PASS、その後の拡充を含むfocusedは244 PASS、source pin検査追加後246 PASS。
途中のまとめrunは既存別PIDテストの開始後に180秒TIMEOUT、199件のcall帰還を観測したが
完了summary/JUnitは得られなかった。単独1 PASS、既存200 PASS、同じ並び244 PASSを確認した。
timeoutは延長していない。初回の根因はUNKNOWNで、後のPASSを解決証明や失敗の相殺にしない。
スタック採取をcall直前に再設定したが、初回の空stackから過去の停止stackは復元できない。
実キーを継承しない子環境、専用home/AppData/temp、Python auditで、HKCU/socket/.env/
実候補/固定台帳/許可外write/GPU/実SDK/新規Fake登録を拒否する。
Python auditはnative DLL全I/OのOS sandboxではない。外側Job回収を正常AppCloseと同一視しない。
既知の長path、Startup watchdog、native異常、旧600秒TIMEOUT、Qt/clipboard、junction/hardlink、
Editor性能、continuous full suiteのUNKNOWNを維持する。

固定条件はResponses / exact gpt-5-mini / text-only / reasoning minimal / truncation disabled /
store=False / retry0 / wire4,096 / I/O60秒 / 通算3 / 同一Store・Conversation / Fake TTS・Media。
製品生成予約32,768 tokensを維持する。容量revisionは
`gpt-5-mini-text-responses-20261020-r1`、期限2026-11-19 09:00 JST。
認可期限は元発行後24時間と容量期限の早い方以内。今回実windowは開始していない。
USD1は計画目標。実model提供/Project資格/料金/API認証成功は実行時未検証。

## 後続の作業と独立レビュー

追加コード/source差分: 信頼済みWindowsユーザー観測、実登録だけを限定するsource条件と
取得後scopeの正式pin結合、本物の完全source pin設定、二つのsealの限定有効化。
新規保存先や第二の認可正本は選定していない。必要になればその前に停止して相談する。

ユーザー承認: exact commit/Windowsユーザー/Project/key/source/trial/root/認可ID/元window、
実取得/digest/正式登録と保存範囲、実発行/3枠/SDK/最大3送信を操作ごとに固定する。
承認後: 容量/実model提供/資格/料金と保護対象を確認し、一度だけ登録/発行/readback、
2送信→正常AppCloseと全owner帰還→別PID同じ認可load→3送信目→4回目拒否/draft明示取下げ。

Astra重点: 登録proposalと製品accepted requestの分離、grantを要しないcallerのexact所有、
登録中cleanup/return lossと既存P2の維持、初回Storeの非採用、registry pinの両domain分離、
元window/issued_at/anchor/消費世代、source pinの追加制約、両sealと実操作0。
Mockの型を本物の有効な実認可と誤認しないこと。

**Real Registration & Pin Integration: READY（封鎖されたoffline接続範囲、独立レビュー待ち）。**
**実API実証: NOT_READY / NOT_AUTHORIZED。**
**Real Registration & Pin Integration Prepared / Independent Review Pending / Real API Not Authorized**。
