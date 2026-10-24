# Stage C — Candidate Reader停止の修正と次回承認条件

2026-10-24 JST。開始HEAD `c3ba87b9bafb237bcee54a35d6792209a96018de`、
branch `codex/current-v2-bounded-real-llm-prep`。同一Stage Cのオフライン修正である。
実helper再実行、実T0、SID/credential取得、完全pin実確定、source有効化、登録/発行/GUI/APIは行わない。

## 原因と証拠の範囲

根因は**CONFIRMED（fresh processの合成因果再現）**。
Windows版PySide6初回importがprocessのPATHへpackage directoryを追加し、Candidate ReaderがそのPATHを
Git子環境へコピーしたため、System32のみを要求する`PreparationAudit`が正規readを拒否した。

実helperの順序は、固定env設定→guard設置→最初の`rev-parse HEAD`→依存import→candidate reader。
依存は`emergency_files`→`conversation_store`→PySide6へ到達する。
installed `.venv/Lib/site-packages/PySide6/__init__.py`のWindows処理がPATHをprependする。
Candidate Readerの`_git`は当時processのSystemRoot/WINDIR/PATHを継承し、guardの固定envと不一致になった。
`subprocess.Popen`のauditはWindows CPythonの`CreateProcess`より前にある。

修正前のfresh合成再現`outputs/candidate-reader-red-01`は2 FAIL。
同じ依存初回import→実`read_offline_pin`/`read_candidate`/`_git`→dispatchを通し、最初の1回で
`env_matches_fixed=false`、`PREPARATION_DENIED`、T0未開始を記録した。
subprocess.runだけをMockにし、その実引数/envをWindows CPythonのcanonical audit形式で実guard callbackへ渡す。
**実Popen/実Git子の実行ではない。** native Git child、実helper、実SID/credential/API、clockは0。

過去processの保存診断は`CANDIDATE_READER / NOT_STARTED_CONFIRMED`までで、当時の拒否event/env/直接exitcodeは
未記録である。今回の再現から原因を確定したことと、当時の直接観測は区別する。
旧報告のUNKNOWNを上書きしない。過去のhelper直接exitcodeとprocess tree物理回収は未観測のまま。
今回のsynthetic hostの帰還PASSを過去のcleanup証明へ転用しない。

以前の52 PASSは依存import済みの環境とsubprocess/audit Mockを使い、この初回importの副作用を隠していた。
旧PASSはその範囲の証拠として維持し、今回の反例も保存する。

## 最小修正と拒否条件

- Windows Candidate ReaderのGit子envだけを新しい固定3値から構築する。Qt側の親PATHは変更しない。
- absolute Git executable、4種類のexact read allowlist、cwd/env一致、候補の正規形式/改変/identity拒否を維持する。
  新しいGit command、任意subprocess、Git書込み/config変更/fetch/push/checkoutは許可しない。
- `PreparationDenied`は環境不一致の固定booleanだけを保持し、`failure_facts(error)`は固定の
  `GIT_ENVIRONMENT_MISMATCH / BOUNDARY_REFUSED / UNCLASSIFIED`を出す。argv/env/本文/秘密/例外文は出さない。
- helper templateのexceptはそのerrorを診断へ渡すだけ。旧private helper/evidenceは変更しない。
  source seal/認可/予算/所有権/T0 contractは変更しない。

fresh probeだけはNativeTestGuard設置後、`prepare_offline()`より先に固定test fileを実行する。
通常のpreparation importはPySide6を先にloadしてしまうためである。native/credential/network/保護先guardは維持する。
この経路ではSDK constructor/WindowsPrivacyのMock差替えは未実施で、固定probeはそれらを構築しない。
実GUI/実Git子/OS sandboxの検証とは主張しない。

正常reader、不正candidate、親env汚染、fresh child env、Git異常returncode、TimeoutExpired/OSError、
時計未呼出し、candidate bytes不変、安全な診断、helper合成main、既存pin容量/非認可境界をfocused検証する。
大規模GUI/保存/Speechはowner変更がないため再実行しない。runtime wrapper/launcherの次回path変更は定数だけ。

## T0と消費済みhelper枠

`a3cdc7b08abe47c8a083815a6ba72f5e`のT0は同一frame診断により**未開始確認済み**。
helper実行許可1回は消費済みであり、T0未開始から自動復活させない。既存invocation/phase marker、
旧証拠・台帳は保持する。現在の契約のまま同trialを再起動することはできない。

ユーザーが別途、単回上限への例外・追加回数・別evidence・旧marker非変更を明示し、対応差分をレビューすれば、
同trial再承認を設計する余地はある。しかし現契約の維持ではなく、今回は実装も実行もしない。
**新trialを推奨**する。既存の一回限定helper/fresh root/新規Registry登録をそのまま使え、
multi-attempt stateや再開loader、旧証拠の修復を追加する必要がないためである。

## 次回の一括明示承認案（未承認）

| 項目 | 対象 |
| --- | --- |
| Repository/branch | `C:\onseiAi\Puella-Partner` / `codex/current-v2-bounded-real-llm-prep` |
| HEAD | 本書を含む最終local commit SHAを最終報告で指定し、そのSHAへ新承認 |
| Trial | `af1430b4f7194f9d9260395f86ab36d1` |
| Root | `C:\onseiAi\PuellaPartner-NormalGui-20261024-Response03` |
| Evidence | `C:\onseiAi\Puella-Partner\outputs\send-recovery-real-run-03` |
| 現状 | 未登録、root/evidence/Authority trial directory未作成、T0なし |

新候補はUUIDと公開source定数の非実行準備のみ。helper/wrapper/launcherを同じ新evidenceへ固定し、
helper HEAD placeholderは未充填のまま。実root/private evidenceを作成せず、実登録や認可を発行しない。
旧a3/ef/それ以前のtrial、grant、送信枠、T0を再利用しない。

次回承認はこの最終HEAD/新trial/root/evidenceを指定し、以下を一括で含める。

1. 未登録/未認可/未消費、Git/protection、親正規化/reparseを確認し、新指定pathだけを本人/SYSTEM private DACLで
   新規作成・検査する。既存ACLの修復/変更はしない。trial rootは正式initializeまで作らない。
2. 独立metadataの4項目/provenanceを引継ぎ、現在のWindows identity、同Project/既存Userキーの有効性・Responses権限、
   exact model資格を承認済みの正規経路で照合する。秘密値の表示/ログ保存、新キー、fallbackは使わない。
   現在のユーザー確認は同一Stage Cの証拠として保持する。相違/未確認があれば停止する。
3. approved HEADだけをprivate helper copyへ充填し、hash/差分を照合する。helper最大1回、T0 clock最大1回。
   marker exclusive公開/fsync/readback→clock→同じwindow公開/fsync/readback→完全pinの順を維持する。
   起動直後の実行attempt、直接exitcode、帰還、固定診断も記録する。再実行で観測を補わない。
4. 期限は`min(T0+2h, capacity expiry=2026-11-19T00:00:00Z)`。容量revisionを維持し、window reset/延長なし。
   **充填済み完全pin・操作別source activation/reseal差分を適用前にGPT-6 Astra / High独立レビュー**し、blocking0だけで進む。
5. initialize最大1、issue最大1、枠1、通常Windows Qt GUI起動最大1、Responses実送信最大1。
   sourceはinitialize/issue/resume各singletonと再閉鎖を既存2定数だけで行う。
   credentialは既存HKCU User REG_SZの正式registration lease最大1/send lease最大1の照合・解放だけ。
6. exact `gpt-5-mini`、合成50,000文字Character/入力最大1,024 bytes、text-only streaming、minimal、
   store=False/truncation disabled/retry0、出力4,096 tokens、I/O60秒、Fake TTS/Media。
   実行直前に公式料金・Project利用資格を確認する。計画USD1以内で、確定請求額の保証ではない。
7. Completed表示→SUCCEEDED保存→final-only Fake Speech→正常AppClose/全物理回収を照合し、sealを再閉鎖する。
   UNKNOWN/TIMEOUT/不一致/保存失敗/cleanup未完で停止。再送/再initialize/再issue/再認可/枠補充/自動trial置換なし。

## 記録

最終`outputs/candidate-reader-focused-03`は**64 PASS / FAIL0 / ERROR0 / SKIP0**。
guard ready/finished 3/3、child2、違反0、valid=true、host exit0、physical_return=true、Job active0、10.047秒。
`focused-01`の56 PASSと`focused-02`の63 PASS（次回target retarget前）も履歴として保持する。
修正前`red-01`の2 FAILは環境不一致を示した反例であり、後続PASSで消さない。今回TIMEOUTはない。
continuous full suite、実Git child、過去のQt native異常/強制GC/旧GUI未受理原因/cleanup/P3の未確認事項を
このfocused結果で解消扱いしない。新trialは未承認のままで、実LLM応答の成果は未達である。

開始共有7-day Usage 12%。推奨GPT-6.1 Sol / Very High、rootの実設定は独立確認不能。
独立レビューはGPT-6 Astra / Highを明示dispatchする。backendの独立証明とは区別する。
テスト最終件数、途中FAIL、Astra判定、commit、終了Usageは最終報告と新しいcorrection evidenceへ保存する。
旧private evidence、trusted metadata/candidate、外部台帳、保護manifest、DB4、保留branch、旧GUI、upstreamは変更しない。
