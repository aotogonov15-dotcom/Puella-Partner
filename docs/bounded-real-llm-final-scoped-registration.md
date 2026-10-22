# Current v2 — Final Scoped Registration & Activation Preparation

2026-10-22 JSTの中断時は安全境界違反によりBLOCKED、未commitであった。
2026-10-23 JSTの隔離修正・オフライン再検証は末尾の再開記録を参照する。独立レビューは未実施。
実Windows SID/HKCU値/キー/digestの取得、正式credential登録、有効real認可/枠、実SDK/実通信は未承認。
最初の検証runで、既存editorテストのEmergencyFiles/WindowsPrivacyが実Windows SIDを取得した。
native経路の遮断不足であり、実SID取得0というacceptance criteriaを満たさない。
実キー/HKCU値/実digest/正式登録/有効real認可/SDK/実通信への到達は確認していない。
`_APPROVED_SCOPE=None`と二つの無条件source sealを維持する。24時間の実windowは開始しない。

正本は[architecture](architecture.md)、ADR-0001/0002/0003/0006/0009、
[Real Registration & Pin Integration](bounded-real-llm-real-registration-pin-integration.md)、
[Caller Binding](bounded-real-llm-caller-binding-trusted-pin.md)、
[Release Ownership](bounded-real-llm-credential-release-ownership-correction.md)。
開始HEAD `a0475a8852d2f5f2a18a7c60247a5c2015eaac2b`のAstraレビューは
PASS_WITH_NONBLOCKING_FINDINGS。本変更の独立レビューは未実施である。
2026-10-17開発運用方針原文は、直近実装報告が示したDownloads内の原文を読み、実在AGENTSと照合した。
方針は今回の実操作・Git統合の許可を追加しない。

## 実装前分類と最小差分

| 分類 | 根拠と扱い |
|---|---|
| A 変更不要 | one-shot issuer、登録専用caller、exact request/attempt/lease、既存registry/Store/bootstrap/load、耐久3枠/readback、root巻戻し拒否、release UNKNOWN、HTTP/SDK cleanup、保存/Stop/AppClose/final-only Speech。直近独立レビューと実コードで確認した。 |
| B 未接続 | WindowsユーザーはSID引数同士の比較だけで、完全scopeへの固定とWindows User getter内のOS観測照合がない。専用launcherのinitializeもcallerなしで呼んでいた。 |
| C 今回 | 必須SIDを既存immutable scope/registry pinへ結合。固定Windows観測経路を既存User getterの前後へ接続。完全source pinから登録callerを生成し、launcherが保持してbootstrapへ渡す。既存cleanup observationが未完なら同じframe/callerを保持する。 |
| D 後続承認 | 実ユーザー観測、Project/key所属確認、実digestの独立確定、完全source pinの正式供給、登録だけ/発行/送信の操作別限定source差分、実登録/発行/SDK/最大3送信。 |

新しいauthority、永続先、schema、resource owner、認可型は追加しない。
scopeの厳密field集合は更新するため、SIDのない古い完全pinは拒否する。既存記録の補完・migrationはしない。
通常のFake台帳や保護された既存登録を変更しない。

## Windowsユーザーと既存lease

`ScopedTrialConditions.windows_user_identity`は必須のcanonical SID文字列で、既定値を持たず、reprに出さない。
revision 1、48-bit authority、最大15個の32-bit subauthorityを構造検査する。
これは文字列の妥当性検査であり、本人観測・承認・Project所属の証明ではない。
登録準備のapproved/observed引数もこのscopeと一致しなければ取得前に拒否する。

固定adapterの`_read_windows_user_value`は、entry sealと独立完全scope、leaseのProject/key/scopeを照合し、
OSのユーザーidentityをキー読取り前と正常close後に照合する。不一致/観測例外では値を返さず、digestも登録も行わない。
OS観測はCLI/INI/env/呼出し元のSIDから選べない。取得元は引き続きHKCU Environmentの
`OPENAI_API_KEY`のREG_SZのみ。Process/Machine/.env/REG_EXPAND_SZへのfallbackはない。

native観測のwrapperもentry sealを先頭で検査する。封鎖の内側にはsystem32限定DLL bindingと
`GetTokenInformation`によるTokenType/TokenUser照合を準備する。effective-tokenのpseudo-handleを使い、
impersonation tokenは拒否する。handleを新規openせず、SIDも固定長bufferの範囲内だけで読む。
この方式は[GetCurrentThreadEffectiveToken](https://learn.microsoft.com/en-us/windows/win32/api/processthreadsapi/nf-processthreadsapi-getcurrentthreadeffectivetoken)、
[GetTokenInformation](https://learn.microsoft.com/en-us/windows/win32/api/securitybaseapi/nf-securitybaseapi-gettokeninformation)、
[SID形式](https://learn.microsoft.com/en-us/openspecs/windows_protocols/ms-dtyp/f992ad60-0fe4-4b87-9fed-beb478836861)を参照した。
実Windows tokenによる動作確認は行っていない。実観測自体にも後続承認・独立レビューを要する。

credentialの秘密値は既存lease内に留め、identity/key selection/digestと区別する。
getter呼出し前のexact caller/request/attempt/token、lease作成元、登録one-shot latch、
取得後/digest後/release後の再照合は既存処理を再利用する。
release UNKNOWN時のexact lease/attempt、既決winner/terminal/消費枠を変更しない。
Python文字列やSDK内部copyのzeroizationを保証しない。

## 登録launcherと完全pinの再開

`scoped_registration_inputs`はissuance seal → 独立完全source scope → 既存安全readerによる追加制約 →
Windows User source選択 → 既存登録caller生成の順に進む。生成時にはSIDもキーも取得しない。
候補はProject等の追加拒否条件であり、承認source pinを補完しない。新しい保存先・setterはない。

専用launcherは返されたcallerをlocal frameに保持してから固定native観測を行い、exact callerを
`initialize_scoped_trial`へ渡す。登録自体は既存transport ownerが所有済みleaseを使って処理する。
成功/失敗ともadmissionを閉じ、`observe_client_cleanup`が未完の間は同じcallerを保持して待つ。
この待機は観測だけで、release再実行・新しいowner・正常終了の推測を行わない。
KeyboardInterruptも物理帰還の証拠にならない。UNKNOWNを正常終了として返さない。
cleanup観測・admission閉鎖の中断/照会例外でも同じcallerを保持し、観測失敗を責任0へ変換しない。
子Store/bootstrapの物理帰還は既存の所有者の責任であり、この親frame待機と混同しない。

登録とgrant発行は別操作である。登録成功後でも実認可発行を自動で呼ばない。
SDK/HTTP constructorへ進まず、登録専用callerは送信できない。
別PIDは既存registryの同じrowからSIDを含む完全scope、元issued_at/window/容量revision、
登録Store/Conversation/Character、grant anchor、固定外部台帳identityと既消費枠をloadする。
既存source pinとの完全一致を要求し、欠落SID・改変SID・別Project/key/trial/Store/期限を拒否する。
再起動時に発行時刻・期限・grant・枠を再生成しない。

## 封鎖と後続の順序

| 接続点 | 今回の状態 |
|---|---|
| `live_execution._require_real_issuance` | 単一の無条件`_deny()`。正式登録、real issuer/枠を許可しない。 |
| `live_execution._require_real_entry` | 単一の無条件`_deny()`。SID/User key getter、real client/provider entryを許可しない。 |
| `_APPROVED_SCOPE` | None。実Project/key/digest/SIDをsourceに転記しない。 |
| launcher `offline_guard` | initialize/issueのHKCU/socket等の拒否を維持。今回の接続を実行許可にしない。 |

両sealを単に削除しても実試験readyにはならない。通常OpenAIChatServiceをtrial認可の代替に使わない。
Dummy用のprivate Mock差替えはテストprocess内だけで、製品の有効化手段ではない。

| 区分 | 実API実証に残る作業 |
|---|---|
| 追加コード/source差分 | 実identityをGitへ載せずに既存正規registry/source条件へ正式供給する限定diff。登録だけの許可とgrant/送信許可を分離する既存sealの限定条件、launcher offline guardの許可範囲を承認対象へ限定。bootstrap子PID/resume PIDの同じ完全scope照合。独立レビュー。新規永続先が必要なら実装前に相談する。 |
| ユーザー承認 | exact commit、Windowsユーザー、Project/key/source対応、trial/root/authorization/元window、SID観測/キー取得/digest確定/正式登録と非秘密metadata保存範囲、real認可/3枠、SDK/最大通算3送信を操作別に承認する。今回の準備はこれらを許可しない。 |
| 承認後の実行時操作 | 実model提供/Project資格/料金/容量期限を独立確認。限定取得で未知digestを独立確定し、完全pinを承認してから登録・一度だけ発行/readback。2送信→正常AppCloseと全owner物理帰還→別PID同一grantの3送信目→4回目拒否・draft保持・明示取下げ。partial/UNKNOWNでは停止、再登録/再発行/枠補充/自動再送なし。 |

未知digestをbootstrapから承認pinへ自動採用しない。完全pinを取得前に要求する現契約を維持する。
実digestの確定操作とそのpinの承認を先行させる必要がある。候補のProject値だけでこの順序を省略できない。

合意済みResponses/exact gpt-5-mini/text-only/minimal/truncation disabled/store false/retry0、
wire4,096、I/O60秒、通算3、合成50,000文字、同一Store/Conversation、別PID2+1、Fake TTS/Mediaを維持。
製品予約32,768 tokensとは別。USD1は計画目標で請求上限ではない。
元発行後24時間と容量期限2026-11-19 09:00 JSTの早い方以内、容量revisionは
`gpt-5-mini-text-responses-20261020-r1`。60秒はstream全体の絶対deadlineではない。

## 検証とAstraへの申し送り

`tests/test_final_scoped_registration.py`自体は合成SID/native buffer、Dummy credential/Mock HKCUだけを使う。
正当照合、異なるuser/Project/key/attempt、native失敗/impersonation/不正buffer、SIDの欠落/改変、
登録前後の照合、caller保持、release UNKNOWN/return lossと再release禁止を検証する。
既存のcaller/release/registry別PID2+1、50,000文字/履歴0→1→2、4回目draft保持、
台帳root巻戻し/予算0Store拒否、HTTP部分constructor/close、Stop/切替/final-only Speechを重点回帰する。
隔離Mock以外の新規Fake登録は0。実APIのE2Eを証明したとは扱わない。

command/node/exit/summary/events/Job帰還は`outputs/final-scoped-registration-20261022/`に保存する。
途中設定runの1 FAILは、既存テストのsource文字列assertionと開始HEADのレビュー済みrevision importの矛盾。
純粋pin照合中の候補reader/credential検証/issuer呼出し0という観測可能な契約へ修正した。
途中FAILと修正後PASSは別集計する。
関連editor probeのFAILと単独診断は、追加したnative遮断により既存WindowsPrivacyのSID取得が
拒否され、recovery identityがincompleteになる停止である。最初の96 PASS runにはこの遮断が
なかった。そこに含まれる既存editorテストは実WindowsPrivacyをMockせず実行され、SIDを取得した。
実SIDの値をGit/文書/logへ転記していない。取得回数は未計測。新規fixtureへのnative privacy/ACL操作0も
主張しない。最初の単独診断には存在しないobserveメソッドを使う診断コードの誤りもあり、修正して記録した。
以後は実行を停止し、証拠と未commit差分を保持した。再開するなら、まず既存WindowsPrivacyも
隔離fixture専用Mockへ置換し、native SID/ACL経路を全run開始前から遮断する必要がある。

Astra重点は、SIDがapprovalやProject所属証明にならないこと、native queryとHKCUの前後順序、
完全pin欠落時の拒否、trusted sourceからの登録caller生成、親initializerのUNKNOWN保持、
既存Release Ownership P2の非退行、別PIDの元window/issued_at/2消費の保持、seal/実操作0である。
native実機確認、正式実registry、実通信時cleanupは未検証。
180秒TIMEOUTの停止phase/根因UNKNOWN、旧600秒TIMEOUT、過去native異常、Startup watchdog、
Windows長path、Qt app-data/clipboard、junction/hardlink、長文Editor性能、continuous full suiteを維持する。
後続PASSで解消扱いにしない。

2026-10-22中断時の判定（履歴）:

**Final Scoped Registration & Activation: NOT_READY（安全境界違反、未commit）。**
**実API実証: NOT_READY / NOT_AUTHORIZED。**
**BLOCKED**。

## 2026-10-23 Native SID/ACL Isolationによる再開

保存済みのWindows SID Boundary独立調査を根拠に、既存差分を維持して再開した。
新規native observer、getter前後の照合、登録専用callerの保持、UNKNOWN待機は既存exact attemptと
lease/cleanup ownerに接続したままであり、第二のownerや一般state machineを追加していない。

### 合成privacyとRecovery

`tests/synthetic_windows_privacy.py`のfactoryは、当該新規test rootだけを操作するクラスを作る。
元WindowsPrivacyを継承せずconstructorも呼ばない。SIDは固定合成値であり、SID/ACL APIを使わない。
nativeのprivacy証明を合格扱いにするのではなく、root内の合成所有に置き換える。
reparse component、file/directory種別、link数、同じpathのdevice/inode変更を拒否する。
長pathは既存の`_native_path`を使う。link数の反例は合成statであり、OSのhardlink作成権限は要求しない。

product fixtureと同fileの直接MainWindow/Speech組立てでは、Store/composition前にこのFakeを設定する。
EmergencyBackup、scan worker、inventory、mutex、digest/correspondence/disposition/証明書照合は実処理を維持する。
通常のREADYを待ち、破損checkpoint・未知partialで非READYになることを検証する。
`recovery_ready`への代入、scan省略、Emergencyの無条件無効化は行わない。

### 収集前・子PIDのguard

`scripts/run_native_isolated_tests.py`は新規証拠rootとrepository外の新規fixture rootを要求する。
Windows CPython 3.10の検証専用runnerであり、既存rootは上書きしない。
`native_test_bootstrap.py`を`-I -S -B`で起動し、site/.pth、ctypes、app、pytestより前にaudit guardを設定する。
実行環境はSystemRoot/WINDIRだけを継承し、HOME/LOCALAPPDATA/TEMP等は隔離先へ固定する。

ctypes DLL loadはkernel32に限定し、token/SID/ACL/security等の関数解決、借用handle・ordinal、
raw native call、native process起動経路を拒否する。HKCU/network、実candidate/固定外部台帳への読取り、
root外へのPython書込み、permission変更、新規Fake登録、SDK constructorも拒否する。
テスト内で拒否例外を捕捉してもlatch/JSONLと終了code 86に残し、pytestのPASS表示だけを採用しない。

子Pythonは同じbootstrapへ接続し、元の対象script/moduleと引数をguard成立後に実行する。
環境条件の欠落、別executable、shell、直接の未隔離CreateProcessは起動前に拒否する。
CPython内部の`_winapi.CreateProcess` audit引数にU+0002を観測したため、その文字列には依存せず、
Python wrapperで実引数と環境を検査したexact frameだけ内部eventを許可する。
参考: [CPython audit events](https://docs.python.org/3.10/library/audit_events.html)。

対象テストに先行するprobeは、正常なguard成立、SID/ACL DLL、各native symbol、ordinal、
raw library load、未隔離子PID、子PID内の捕捉済み拒否、収集時の捕捉済み拒否を別processで検証する。
終了codeだけでなく、期待する拒否境界・対象DLL/API名・ready/finished/child数まで照合する。
そのどれかが不明なら対象テストを開始しない。対象runでも全子PIDの拒否記録と帰還記録を集計する。
既存VerificationHostのJob帰還は外側の回収証拠であり、製品AppCloseの正常帰還を代替しない。

このguardは、調査したPython/ctypes/native呼出し経路の検証用であり、敵対的なnative拡張を
任意実行するOS sandboxではない。異なるPython版・新しいnative取得経路・未隔離executableへ
この証明を拡張しない。実Windows ACL/native wrapperの実機妥当性も未検証である。

実行例（fixtureは承認済み作業領域内のrepository外の新規絶対pathを指定する）:

```powershell
.\.venv\Scripts\python.exe -I -S -B scripts/run_native_isolated_tests.py `
  outputs/native-isolation-unique-run '<新規fixtureの絶対path>' `
  tests/test_native_privacy_isolation.py tests/test_final_scoped_registration.py `
  tests/test_real_registration_pin.py tests/test_credential_release_ownership.py
```

### 証拠と継続UNKNOWN

再開時の証拠は`outputs/native-isolation-final-scoped-20261022/`に保存する。
開始日は22日、終了側の作業日は23日JSTである。旧`outputs/final-scoped-registration-20261022/`の
ログ・失敗・インシデント証拠は変更しない。新しいPASSは過去の実SID取得を取り消さない。
実SID取得の事実はCONFIRMED、初回取得回数・過去fixtureの全影響・ACLへの永続記録はUNKNOWN。
それらを実SID/ACL再照会で調べない。実キー/実digest/有効real認可/実API通信とは区別する。

途中のrunner不備、repo内fixture拒否、合成hardlink試験の権限拒否、長path対応不足、
未隔離Git子PIDと直接Speech fixtureへのnative拒否も保存する。権限変更やtimeout延長で解消しない。
新規Fake登録を要するテストは今回の対象から除外し、独立PASS済み範囲の全面再実行は行わない。
最終runの完全command・JUnit・境界記録・Job帰還は同証拠先の`final-regression/`を参照する。
同runは320 PASS / FAIL 0 / ERROR 0 / TIMEOUT 0 / SKIP 0、16 deselectedである。
対象runの10 process（親1＋子9）は全てguard ready/finishedを記録し、禁止到達は0。
全hostは`exited`、Job active 0、physical return trueであり、外側強制回収を正常終了と数えない。
通常AppCloseの製品資源・worker帰還は、別に実MainWindow/Storeの回帰で確認した。

Astraではguard成立前のimport、関数解決/別PID/例外捕捉後の拒否記録、合成privacyのroot/identity、
Recovery非READYの維持、SID scopeとgetter前後順序、親caller/UNKNOWNの責任保持を重点監査する。
180秒/旧600秒TIMEOUTの過去根因、Startup watchdog、実ACL、junction/hardlink実環境、
Qt app-data/clipboard、長文Editor性能、continuous full suiteは継続UNKNOWNである。

Native SID/ACL Isolation: **READY（検証した経路・合成環境の範囲）**。
Final Scoped Registration & Activation: **READY（オフライン範囲）**。
実API実証: **NOT_READY / NOT_AUTHORIZED**。
**Native Isolation & Final Scoped Wiring Complete / Independent Review Pending / Real API Not Authorized**。
