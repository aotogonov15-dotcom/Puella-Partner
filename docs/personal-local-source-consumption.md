# Personal Local — 承認sourceの永続単回消費 / Offline

後続の合成本人確認と固定namespaceの接続は[consent Offline契約](personal-local-consent-offline.md)を参照。
本書の既存予約方式・過去Evidenceは維持する。本番source/鍵/provisionは引き続きCLOSED。

基準963b84f。合成sourceだけを対象とする。実issuer CLOSED、実認可未発行、source CLOSED、
RealTTS NO-GOを維持する。実承認sourceの提供・実資産・OS制御・承認Cは含まない。
2026-10-17版の独立した開発方針原文は未確認。実在AGENTS、architectureと本人Taskを適用した。

## 信頼境界と既存機構

`SyntheticApprovalSource.approve`は既存固定Fake／NativeTestGuard fixtureに限定された明示factory。
sourceはexact型・既存weak registry・config/spec digestに結ぶ。通常Fake LaunchやJSON、環境変数、
disk receipt、未登録copyはsourceにならない。本番の`source_key(REAL)`は引数やdisk観測前に拒否する。
公開合成鍵・合成sourceから実Worker用権限を得る経路はない。実source provider/pathは追加しない。

config digestはtrial ID、runtime target、asset identity／rights record、本文/settings、各寿命を含み、
spec digestはそれと固定resolver、単回limits、開始／終了期限を結ぶ。
承認IDはsourceが与える32桁hexで、trial root／PIDから導出しない。同じIDは異なるconfig/specでも再利用不可。
factory自体が限定合成sourceの信頼入口であり、実承認を自己申告する設定項目ではない。

永続処理は既存`OfflineAuthority.registry`のidentity/schema/quick_check/BEGIN IMMEDIATEと、
`RequestBudget._publish`のexclusive `.pending`作成、fsync、Windows write-through公開、readbackを使う。
共通registryのroot／base-domainをclassで選べるようにしたが、既存Offline/PreparedRealAuthorityの
固定root・共有base-domain・schema・既存行の扱いは維持する。
新しい汎用認可DB、daemon、process Host、cleanup ownerは作らない。

合成sourceの固定台帳はNative fixture root直下の`personal-local-source-v1`。
各trial rootから独立しており、発行側は保存先を引数や設定JSONで選ばない。
`provision_fixture`は明示した新規fixtureの一度限りの準備専用。issue/current/reopenから初期化しない。
試験ではprivate class seamで新規台帳を各caseへ隔離し、別processにも同じ台帳を固定する。
既存ユーザーデータ、既知SQLite差分、実用の固定外部台帳には触れない。

## 予約から発行まで

1. 固定source domain、exact source登録、config/spec・期限・合成targetを照合する。
2. 既存process内のtrial ID非返却集合を消費する。
3. 外部registryの既存排他を取り、全予約recordとrowの一致・未知artifact不在を検査する。
4. 承認IDのdirectoryを排他作成して非返却の予約intentにする。
5. `source-reservation.json`を既存writerで永続公開し、同じID/root/canonical bindingをregistryへFULL COMMITする。
6. identity・row・recordを確認した呼出しだけが登録済みapproval、trial envelope、exact Launchへ進む。

directoryだけ／pendingだけ／recordだけ／rowだけの状態を未使用と扱わない。不整合時は台帳を修復せず拒否する。
同じ承認ID、trial ID、rootの二重使用を拒否する。最大256予約で追加発行を閉じ、履歴を整理して枠を戻さない。
保存結果UNKNOWN、後続envelope失敗、発行戻り値喪失、取消、失効、GCでも予約を返却しない。
保存先欠落・損傷・アクセス不能を自動初期化や別rootへの退避で回避しない。

同じ内部Launchの`current()`は予約処理を呼ばない。request/queue/allocation/create/resume/wire-send/startedの
既存gateは同じapproval/sourceとその永続recordをread-only照合する。
読取はlock待機0、未知・欠落・不一致は当該sourceを不可逆に失効する。戻った保存先から自動復活しない。
factory／予約では既存のcanonical path検査を行い、登録sourceに親/root/registryの期待identityとmarker bytesを結ぶ。
currentでは固定path、全祖先のalias拒否、同じ実体identity、marker、row、record、exact artifactを毎回照合する。
期待anchorを保持するだけでTrue判定は保持しない。Native pollingでの重複canonical名取得を避け、新しい保持HANDLEやownerは追加しない。
source、approval、Launchは既存effect_scopeと同じRLockを共有し、失効とNative effectを直列化する。
登録済みTrialのNative gateは同じRLock内でadmittedを1回行い、owner/generation/Session/leaseの純fieldを照合する。
Native-first／lease-firstの短絡順を維持し、leaseだけの不成立を新たな不可逆失効にしない。
同じgate内の重複disk読取を除くもので、gate／effect／callbackをまたいだ判定の再利用ではない。
失効は送信／再開を閉じるが、既存ownerのstop、保存、WAV解放、receipt確認、物理帰還を閉じない。

## 保証の前提と限界

本契約のdurabilityは既存writer／SQLite FULLと正常なローカルfilesystemの成功応答・identityに依存する。
最初の排他的directory intentより前の検証・排他取得の確定拒否は、Launchを一切発行しない。
intent以後は後続保存がUNKNOWNでも残存artifact／rowを拒否根拠にする。後続processはdiskだけでgrantを復元しない。
既存初期化・保存機構以上の、電源断耐性、媒体が成功を偽る場合、全台帳とmarkerの一括削除／巻戻しに対する
耐改ざん性は提供しない。意図的に削除して新規provisionした台帳を同じ信頼元と見なす運用は禁止する。
実sourceには、固定保存先のprovision責任とtrust sourceからの再発行禁止を別途承認・レビューする必要がある。

合成crash検証はguard付き子processで、directory intent後／publication後に予約処理を中断してprocess終了し、
別PIDからの拒否を調べる。bootstrap finallyと監督Hostの帰還を維持する合成中断であり、hard killや電源断試験ではない。
Host Job=0は内側Native ownerのACK／pipe／thread帰還の代替証拠ではない。

旧Real、source seal、通常Personal Local複数生成、単回Session/Worker/phase予算、資産lease、透かし、private output、
保存・WAV・AppCloseは変更しない。第三者runtime全file差替え検出／完全なDLL探索固定は旧boundedと同等ではない。
REQUEST原因UNKNOWNは凍結し、AV・scaleも再調査しない。

## 検証記録

focusedの最終記録は`outputs/local-source-anchor-p01`の44 PASS（source/authority43＋単発の純計測1）。
別PID競合・別root・再起動相当の新PID・commit UNKNOWN・合成中断・欠落／破損・不可逆失効を含む。
verificationはvalid、ready/finished=13/13、children=12、violations=0。実Worker／GPU／ABI／実透かしの成功とは扱わない。

Astra Highは発行後pending／未知fileをcurrentが拒否しないP1を指摘。
`local-source-astra-red-p01`は7 PASS/2 FAILで反例を確認し、exact-set検査を追加してfocusedで解消。
再レビューでコード上のblockingは残っていない。Native回帰は結果を別途記録する。

途中runは保持する。`local-source-focus-p01`の37 PASS/1 FAILはテストのsettings field名の誤り、
`local-source-final-focus-p01`の41 PASS/1 FAILは追加fixtureのtrial ID変更に対応するrights再構築漏れ。
どちらも試験fixtureを修正した。`local-source-native-p01`は8件PASS後にHost180秒TIMEOUT。
outer Hostは帰還/Job0だが、末尾inner正常cleanup/ACKはUNKNOWN。分割試験の成功でこの記録を書き換えない。
`local-source-protocol-p01`は4 PASS/1 FAILでstaleケースがREADY前のprocess_start_timeoutとなった。
この根本原因は未確定。タイマーを変えずに、全照合を維持したsource側の重複処理削減を行った。
単発純計測の100回照合は696.5ms→468.5msだが、これはtimeout因果の証明・性能保証ではない。
過去REQUEST／AV／scaleは再調査していない。

`local-source-close-gui-p01`は12 PASS/4 FAIL。取消3ケースはACTIVE前、登録済みGUIは準備画面の遷移待ちで失敗。
`local-source-failure-detail-p01`の限定2件もFAILで、35秒時点INITIALIZING／45秒時点character_loadingの例を確認した。
後者はsource/Launch失効なし、primary_failure未観測で、冷起動やstderr後着の原因へ帰属させない。
同じNative gateの重複admissionを同一lock内の1回へまとめ、`local-source-atomic-focus-p01`で57 PASS。
3gateのsource照合回数、source/期限/owner/generation/Session/lease拒否、元の失効副作用順を含む。
このunitのstop許可確認を、物理的なowner帰還の証明には使わない。統合結果は別に記録する。

最終結果（重複coverageを含むためunique件数の合算ではない）:

| Evidence（outputs配下） | 結果 | 範囲 |
|---|---|---|
| local-source-atomic-focus-p01 | 57 PASS | 永続予約、別PID/root、競合・合成中断・UNKNOWN、欠落/破損、atomic gateの拒否と副作用 |
| local-source-final-native-p01 | 8 PASS | v4/単回handle-only、stale/revision/runtime/timeout、queue/wire/closeでWAV/owner帰還 |
| local-source-final-boundaries-p01 | 8 PASS | create/resume/send/started、identity/部分起動/generation/source故障と内側owner complete |
| local-source-final-gui-p01 | 13 PASS | 登録/非登録GUI2、保存/無再生WAV/解放/AppClose、Qt寿命正常/失敗/UNKNOWN11 |
| local-source-related-p01 | 79 PASS | 通常Local複数chunk/Turn/Session、旧Real単回/CLOSED、既存Fake、Connection、commit UNKNOWN注入到達 |

全最終runはverification.valid=true、violations=0、Host exit0/physical_return=true/Job0。
Nativeのcomplete assertion（ACK一致・pipe/owner thread帰還等）とexact-returnを、外側Hostの帰還と別に確認した。
最終Native runはHost178.438秒と上限180秒に近く、時間的な余裕や実資産サイズでの準備性能を保証しない。
途中の起動/READY FAILを全て原因解明済みとはしない。過去UNKNOWN・途中FAIL/TIMEOUTは元Evidenceに保持する。

Astra Highは実差分と最終Evidenceを独立照合し、修正後の残存blocking 0、限定Offline GO。
追加実行はMainのguard付き合成回帰であり、reviewerの独立test実行は0。
指定Main Sol Very High／review gpt-6-astra High、実効Model/Effortは取得不能。
開始/終了Gitと共有Usage、全runの詳細は`outputs/local-source-consumption-task-p01/report.json`に記録する。
全repository/既知16673-file scale、hard kill、実runtime/実資産/実Worker/GPU/ABI/実透かしは未実施。
実sourceの提供・固定保存先provision・本人の実行承認、資産/権利、OS通信/資源/GPU監督はC前の別条件として残る。
