# Current v2 — Live Trial Scoped Activation Wiring

2026-10-23 JST。限定有効化の接続コードをオフライン実装する。
`_APPROVED_SCOPE=None`、`_APPROVED_OPERATIONS=frozenset()`を維持し、
実Windows SID/ACL、User credential、正式登録、実認可/枠、実SDK/通信は許可しない。
本変更のAstra独立レビューは未実施。
後続AstraレビューのF1/P1（最終pin読取り中の失効見落とし）は
[F1修正](bounded-real-llm-final-pin-race-correction.md)で対応した。修正は独立再レビュー待ち。

正本は[architecture](architecture.md)、ADR-0001/0002/0003/0006/0009、
[Final Scoped Registration](bounded-real-llm-final-scoped-registration.md)、
[Trusted Pin](bounded-real-llm-caller-binding-trusted-pin.md)、
[Release Ownership](bounded-real-llm-credential-release-ownership-correction.md)。
直近AstraレビューはNative Isolation/Final Scoped Wiringのオフライン範囲で
PASS_WITH_NONBLOCKING_FINDINGS、P2再レビューはPASS。新規blocking findingはなかった。
2026-10-17開発運用方針のDownloads内原文も確認した。既存の個別承認範囲は拡張しない。

## 完全pinの供給と認可の分離

新しい認可正本、保存先、schema、grant型、cleanup ownerは追加しない。
登録前の親は、独立した完全source scopeを既存登録callerで照合し、取得値のdigestが
一致してから既存`authority.begin`の同じRegistry rowへPREPARINGを一度だけ公開する。
候補や取得後digestをsource pinとして採用しない。

`ExecutionIssuer._restore_scope`は従来の`_resume`にあったRegistry起点の復元を共有する。
bootstrap子、発行を行う親、再開PIDはtrial/root/fixed planだけをlocatorに使う。
同じ既存Registry rowから完全scopeをstrict parseし、configuration、条件revision、
最大24時間、時刻、容量、canonical root、preparation原本と独立source pinの**全条件**を照合する。
CLI/環境/markerからsource scopeを設定・補完せず、markerはdomain選択だけに使う。
`_APPROVED_SCOPE`は復元結果で書き換えない。同じreview済みsource条件が各PIDでも必要になる。
独立candidateの追加拒否条件も維持する。隔離PATHはSystem32だけなので、既存readerの
Git検査は固定の既存Windows Git（`C:/Program Files/Git/cmd/git.exe`）を絶対pathで呼ぶ。
PATH拡張/環境によるexecutable選択/検査省略は行わず、不在/reparse/実行失敗では拒否する。
既存Git binaryの正規hardlinkは許容する。candidate/root/台帳のsingle-link条件は変更しない。
実候補を読まず、合成candidateとprocess Mockで隔離後の三つのGit検査を確認する。

bootstrapはPREPARINGだけを読み、grant anchorがあれば拒否する。既存初期inventoryが
既存Store/登録を拒否し、fresh Store/Settingsのownerが正常に帰還してからREGISTEREDを公開する。
子自身も封鎖されたWindows observerでpinned userとの一致を検査する。
発行/再開はさらに既存registrationのStore/Conversation/Character/実体identityを検査する。
再開の`_load`は元grant bytes、Registry anchor、issued_at、台帳identity、両予算世代を検査し、
時刻・期限・枠を再発行しない。登録と発行は別操作のままである。

## 二つのsource sealとlauncher guard

source sealは無条件`_deny`から次の厳格な条件へ変更した。
source操作集合は不変の`frozenset`だけを認め、未知操作/型を拒否する。
これは既存source pinに対する追加制約であり、Registryの認可や正規callerの代替ではない。

| 接続点 | 必須条件 |
|---|---|
| `_require_real_issuance` | 明示的な`initialize`または`issue`のsource操作許可、独立完全pin、固定configurationと有効window。private `_issue`にも同じ検査。 |
| `_require_real_entry` | 明示的な`initialize`または`resume`のsource操作許可、同じ完全pin/window。登録取得はinitialize、送信取得はresumeを個別に検査。private `_load`にもresume検査。 |
| 登録/issuer/load | 上記に加え、既存登録caller、exact request/attempt/lease、one-shot/exclusive bootstrap、正式登録/元grant/耐久台帳のphase別検査。 |
| provider/credential entry | 正式real grant、正規ProductExecutionObserver、current request、exact snapshot、pending attempt、lease作成元token、現在owner/Stop/AppClose、耐久消費とreadback。 |
| launcher guard | 同じsource操作と完全scopeを固定。initialize/issueは通信不可。resumeのnetwork eventは同じreal callerの既存検査を再実行。 |

bootstrap前にgrantや送信枠を要求する循環は作らない。正式grant/耐久消費は送信phaseで必須とする。
bootstrap子も同じsource操作/Registry復元/guardを使い、送信できない。
resumeがissue許可を暗黙に必要とした旧private loadの結合を解消し、発行とloadの検査を個別化した。

launcher auditはDNSを固定host/443に限定し、connectは443、UDPは拒否する。
さらにimmutable endpoint、TLS、SDK/HTTP設定と正規requestを既存transportが検査する。
auditだけで任意native通信やTLS/DNSの正当性を保証するものではない。
HKCUはexact caller/owned lease内のEnvironment/KEY_QUERY_VALUE/選択値名だけを認め、
handleはleaseに保持したexact resourceと照合する。列挙、書込み、Machine/Process、展開は拒否する。

CPythonの`winreg.OpenKey/result`はnative open後、HKEY返却前に発生する。
この通知で期限等を再検査して例外にすると、既存leaseへhandleを渡せなくなる。
この通知自体は認可に使わず、返却を妨げない。固定getterが直ちにleaseへ保持し、次の
QueryValue直前と取得/正常close後に再検査する。解放UNKNOWNを再releaseで消す変更はしない。
audit引数と通知順序は[Python公式文書](https://docs.python.org/3.10/library/winreg.html)と
[CPython source](https://github.com/python/cpython/blob/3.10/PC/winreg.c)を確認した。
実HKCU/nativeによる動作確認は未実施である。

`_SCOPED_CALLER`は、既存`_attempt`と同じく実行frameのcursorだけである。
その存在だけでは許可せず、既存pending map、request、exact token、lease、gate/ownerを再照合する。
leaseの追加tokenも同じ既存attemptを指し、第二のownerや永続状態を作らない。
cursor reset後にも未完のlease/attemptは元serviceのAppClose責任として残る。

## 未承認状態の独立遮断

成果物の二つのsource値は空のまま。pinだけ、操作集合だけ、candidate、環境/CLI/INI、
Dummy/Fake/Mock grant、登録rowのID一致だけでは正式entryに到達しない。
既定sealはcandidate/Registry/native/getter/SDKの観測前に拒否する。
通常のgeneric client生成は引き続き`_create_client`が拒否する。
この記述はbounded trial経路の契約であり、従来の通常アプリの認可を新たに変更するものではない。

合成テストのprivate MonkeyPatchはtest PID内だけのsource代替である。
実identityの正式source登録、有効化操作、実grant/枠を発行した証拠として扱わない。
実候補ファイル、保護された固定外部台帳を読取り/変更しない。

## 検証・所有権と残る承認

検証は既存`run_native_isolated_tests.py`を使う。収集/import前のnative拒否、子PIDの同じguard、
内部捕捉後もexit86へ残るlatchを維持する。実I/Oを起こさないcredential/network/SDK拒否probeを
preflightへ加え、これらが不成立なら対象pytestを開始しない。
Product fixtureの合成WindowsPrivacy、Recovery scan/inventory/証明書照合は維持する。

新規回帰はsource操作の分離、欠落/改変pin、別Project/key/user/root/Store、期限/容量、
bootstrap子/再開PID、元issued_at/window/既消費2件、3回目/4回目拒否、exact caller/lease、
guardのphase別拒否、SQLite二重耐久readback/root巻戻しを扱う。
跨PIDのRegistry/消費情報は明示Mock観測であり、正式Registryへの新規登録ではない。
実SQLiteによる耐久部分は別の隔離2台帳で検証する。両者を実API E2Eの証明にしない。
既存release UNKNOWN、COMMIT/return loss、SDK/HTTP部分constructor/close、AppClose、
50,000文字instructions、履歴0→1→2、4回目draft保持と明示取下げ、final-only Fake Speechも回帰する。
実SDK constructorを使う既存テストや新規Fake登録を要するテストは選択から除外する。

command/JUnit/PID別boundary/Job帰還/途中失敗は`outputs/live-scoped-activation-20261023/`に保存する。
途中focused-1は137 PASS/1 FAIL（合成環境変数設定時のcredential禁止fixtureへの抵触）、
focused-2は156 PASS/1 FAIL（正常な受付閉鎖での専用Cancelled例外をtestが拾っていなかった）。
隔離readerの初回は161 PASS/3 FAIL（新設したbinary検査にprivate-data用single-link規則を
誤適用し、既存Gitの正規hardlinkを拒否）。binaryとprivate-dataの検査を分けて修正した。
後続PASSでこれらを消去しない。最終集計とGit SHAは同directoryのtask-reportを参照する。
採用結果は関連回帰366 PASS、最後のroot事前検査/入口補強後のfocused 176 PASS、
handle返却/close UNKNOWNの追加2 PASS、隔離reader修正後164 PASSで、重複を除いた372件がPASS。
FAIL/ERROR/TIMEOUT/SKIPは採用runで0。16 deselectedはPASSに含めない。
関連回帰の親1+子12 PIDはready/finished各1回、禁止到達0、外側Job残存0/physical return true。
最後のfocusedは親1+子4 PID、追加handle回帰は親1 PIDで同じ境界条件を満たす。
commit後も変更経路のfocusedとsource値不変を確認し、その記録を同directoryへ保存する。

既存terminal、winner、消費枠、Persistence既定OFF、R5 VERIFIED_RETAINED/Recovery/Startup、
Exact Stop、正常終了の物理帰還条件は変更しない。
過去の実SID取得回数/ACL永続記録、180秒/600秒TIMEOUTの根因、continuous full suite、
実通信時cleanup、実Windows ACL/native、junction/hardlink実環境等のUNKNOWNを維持する。
native guardは検証済みPython/ctypes経路の検証境界であり、任意native拡張のOS sandboxではない。

試験条件はResponses/exact gpt-5-mini、text-only/minimal/truncation disabled/store false/retry0、
wire4,096/I/O60秒/通算3/50,000文字/Fake TTS・Media/同じStore・Conversation/2+1を維持する。
容量revisionは`gpt-5-mini-text-responses-20261020-r1`、期限は2026-11-19 09:00 JST。
認可期限は元発行後24時間と容量期限の早い方。USD1は計画目標で請求上限ではない。
実行前のモデル提供/資格/料金/容量の再確認を今回のオフラインPASSで代替しない。

実通信に必要なアルゴリズム/ownerの追加は本差分では残さない。なお、独立レビュー後にも
完全pinの正式source供給と必要な操作集合だけの限定更新が、別承認のactivation source差分として必要。
実identityを本commitへ入れず、候補や未知digestから自動生成しない。
実SID観測、隔離rootの実ACL照会/作成、実credential取得・digest確定/照合、完全pinの承認、
正式登録/非秘密metadata保存、一度限りの実認可/通算3枠、実SDK/最大3送信はそれぞれ個別承認を要する。
対象commit、Windowsユーザー、Project/key/取得元、trial/root、元window/authorizationを確定する。
Git merge/push/branch削除は別承認のままである。

Astra重点: Registry復元と独立source比較の循環/補完がないこと、登録と送信のphase分離、
OpenKey返却前の例外とhandle custody、exact tokenの前後照合、source操作分離、Release P2非退行、
跨PID Mock証拠と実耐久部分の区別、未承認source値の維持、Native禁止到達0の範囲を監査する。
