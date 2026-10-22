# Current v2 — Credential Identity Enrollment Preparation

2026-10-22 JST。実credentialの取得・登録を有効にしないオフライン準備。
**Credential Enrollment Preparation Complete / Independent Review Pending / Real API Not Authorized**。

本書の未実装接続は後続の [Final Offline Wiring](bounded-real-llm-credential-enrollment-final-offline.md)
でMock/Dummyに限定して追加した。本書は準備段階の記録であり、実取得・正式登録・本物のpin供給は引き続き未承認。

## 調査結果と最小差分

| 区分 | 実コード・既存レビューからの判断 |
|---|---|
| A: 再利用 | `windows_user_credential` のUser専用getter、`SelectedCredentialLease`、`ScopedCredentialAdapter`、`ScopedTrialConditions`、`OfflineIdentityPin`、既存issuer/外部耐久3枠/Transport/cleanup/AppCloseを再利用する。Scoped Activationの独立判定は保存済み2026-10-22報告でPASS |
| B: 不足 | 取得済みの値からdigestを作り、取得元のselection・Project・完全条件へ結合する副作用のない準備処理がなかった。実取得・正式登録・source完全pinの供給方法は引き続き未有効化 |
| C: 今回の差分 | `credential_enrollment.prepare_credential_scope` と合成値だけの回帰を追加。既存scopeを返す純粋関数であり、getter/callback、保存、issuer、source pin設定、CLI接続はない。新しい認可型・サービス・state machine・cleanup ownerを作らない |
| D: 別途承認 | 実User値の取得、実digest生成、正規登録への保存、完全pin供給の最終差分、二つのsealの限定変更、有効real発行/送信、実SDK/通信。独立レビューとユーザーの操作別承認が必要 |

参照: [現在設計](architecture.md)、ADR-[0001](decisions/0001-activation-authority.md) /
[0002](decisions/0002-physical-ownership.md) / [0003](decisions/0003-persistence-orchestration.md) /
[0006](decisions/0006-executor-owned-physical-return.md) / [0009](decisions/0009-long-character-prompt-v2.md)、
[Final Activation Wiring](bounded-real-llm-final-activation-wiring.md)、
[Scoped Activation Prepared](bounded-real-llm-scoped-activation-prepared.md)。
repositoryのAGENTSとREADME開発節を適用する。独立した2026-10-17開発方針・Trust Boundary Decision原文は未特定であり、存在や内容を推定しない。

## 準備関数の契約

入力は、既存の安全readerから得るメモリ上の `OfflineIdentityPin`、独立に用意した完全条件record、
取得元が選択した `CredentialSelection`、既に取得された文字列値の四つ。
今回のtestsでは全て合成値を使い、実候補も実getterも呼ばない。
recordは既存 `ScopedTrialConditions` の **credential_sha256以外の全field** を必須とし、
digestの持込み・上書き、欠落・余剰field、selectionの不一致を拒否する。
空値・文字列以外・UTF-8変換不能、Project/条件revision/設定/最大24時間の不一致も拒否する。
既存strict parserとoffline pin比較をそのまま使い、暗黙defaultはない。

値のUTF-8 bytesから既存と同じSHA-256を一度計算し、全検査が通った場合だけ既存scope型を返す。
入力record、候補、`_APPROVED_SCOPE`、filesystem、台帳は変更しない。
callbackを受け取らず、credential取得を認可する機能もない。
成功したscopeも **未認可の提案** であり、source pinの代わりにならない。
失敗・途中中断では静的な `NOT_AUTHORIZED` だけを表示可能とし、元例外の表示chainを抑止する。
永続書込み自体がないため、準備失敗による部分登録・自動修復・再発行もない。

この関数を通常CLIや設定から呼べる実credential登録commandは追加しない。
既存 `initialize` / `issue` / `resume` は先頭のsealで拒否し、実User getterの直接呼出しもwinreg import前に拒否する。
二つのsealは引き続き無条件拒否、正式完全pinは `None`。候補やFake/Mockはreal権限にならない。

## 本人操作による将来の取得・登録手順

次は **後続差分の実装・独立レビュー・明示承認の対象** であり、現在実行できる手順ではない。
実キーをコマンド、引数、履歴、PowerShell変数、パイプ、chatへ入力する手順は設けない。

1. ユーザーが対象commit、実行するWindowsユーザー、Default projectの実Project ID、非秘密の
   `key_selection_id`、trial/認可ID/root、条件revision、絶対windowを確認する。
   既存Project候補は安全readerで内部参照するだけで、修正・再作成しない。
   Platform表示名や末尾一致は、キー全体の同一性・所属・利用資格の証明として扱わない。
2. 独立レビュー済みの限定ローカル取得操作をユーザーが明示承認する。
   取得元は **Windows User `OPENAI_API_KEY`だけ**。既存getterのHKCU `Environment` /
   `REG_SZ`契約を使い、Process/Machine、REG_EXPAND_SZ展開、`.env`、別fileへfallbackしない。
   取得操作を通常CLI設定だけで開くことは今回の差分ではできない。
3. 後続の取得接続は、既存exact leaseを既存の責任保持経路で先に所有してからgetterを呼び、
   正常handle close帰還後に値をメモリ内だけで準備関数へ渡す。
   constructor/close不明時のlease/attempt保持を迂回する独立cleanup ownerは作らない。
   **この登録時の取得接続は未実装**。送信時の既存adapterはreal grantと耐久消費後にだけ取得でき、
   登録準備をそのgrantの代わりに渡してはならない。
4. 完全scopeを正規認可契約へ渡す最終接続で、既存 `PreparedRealTrialPaths` の
   `scoped_conditions` と初期登録へ結合する。既存 `RequestBudget._publish` の
   exclusive publication/readbackと既存台帳照合を使い、別pin fileや秘密情報サービスを作らない。
   保存先と情報は次節の既存契約の範囲だけ。既存登録・pending・未知readbackを採用/上書き/修復しない。
5. 別PIDでも完全scopeを供給する信頼済みsource接続は、後続の限定source差分で具体化しレビューする。
   この準備関数はscopeをsourceへ自動設定しない。登録recordやcandidateだけを承認根拠に昇格しない。
   実Project/digestをtracked sourceへ埋め込む操作は今回行わず、必要ならその前に承認を得る。
6. 正式登録とreal発行・使用は別操作とする。取得・登録だけの承認で送信しない。
   その後の承認済み試験は、既存手順の一度だけ発行/readback → 2送信 → 正常AppClose →
   別PIDで同一Store/Conversationの3送信目 → 4回目拒否とdraft保持 → 本人の合成draft明示取下げ。
   不明状態では停止し、再発行・枠返却・自動再送しない。

手順3〜5を実行可能にするコードと実値供給の最終差分は未承認・未実装である。
保存先や安全契約の拡張が必要になった場合は実装前に停止する。
READYはこのオフライン準備の判定であり、実登録や再起動時の実pin供給の完成判定ではない。

## Identity、digest、保存範囲

| 値 | 意味 / 登録先 |
|---|---|
| Project ID | 実Projectの識別子。既存ignored候補は未承認の非秘密データ。表示名と区別する |
| credential identity | `CredentialSelection(project_id, key_selection_id)`。キー値・末尾・digestと別。既存contract/request/source selectionの完全一致が必要 |
| 秘密値 | User getter→所有lease→照合/SDKの短命メモリだけ。CLI引数、stdout/stderr、log、Git、SQLite、INI、候補、台帳へ保存しない |
| digest | `credential_sha256`。既存scopeのfieldとしてtrial rootの `.puella-bounded-trial.json` の `scoped_conditions` と、既存正規登録のcontract（rootの `.puella-trial-registration.json` と外部台帳の `registered.json`）に含まれる設計。新たな保存先は追加しない。今回はダミーをメモリで計算するだけで実登録0 |
| 認可 | 別途発行する正規grantと外部耐久消費。digest一致や準備scopeからは発行・昇格できない |

`ScopedTrialConditions.verify_credential` はselectionを先に比較し、UTF-8 SHA-256をconstant-time比較する。
contract照合はtrial/root/認可ID/credentials/conditions revision/window/instructions/wireを拘束する。
Store/Conversationは初期登録・issuer/gate・request snapshotが別途照合する。
取得時の別キー・変更・rotationは元digestと不一致になり、古い登録のままSDK entryへ進まない。
値が変わらない失効、Project所属、利用権限、有効性はオフラインでは判定できない。
同じキー文字列を別identityで自己申告することの真正性もdigestは証明しない。
そのため本人による対応確認と後続の明示承認を省略しない。

この方式は実値の長さ・prefix・末尾を証拠として収集しない。
Python文字列のzeroization、SDK内部copy、debugger/localsを含む任意dumpの消去保証は追加しない。
通常の例外文字列・traceback表示は静的であるが、Pythonの抑止された `__context__` やframeを
任意にinspectするプログラムへの秘密隔離を保証するものではない。既存の安全境界を維持する。

## Pin、期限、所有権

OpenAI Responses / exact `gpt-5-mini` / text-only / reasoning minimal / truncation disabled /
`store=False` / retry0 / wire4,096 / I/O timeout60秒 / 通算最大3 / 合成50,000文字 /
同一Store・Conversation / 2＋1別PID / Fake TTS・Mediaを維持する。
USD1は計画目標。容量revisionは `gpt-5-mini-text-responses-20261020-r1`、
期限は2026-11-19 09:00 JST。実認可期限は発行から24時間と容量期限の早い方以内。
今回は実認可を発行せず、期限カウントを開始しない。

`ExecutionGate.consume` のgrant/request/owner/clock/selection検査と外部先行消費が、
実行時のcredential callbackより先に成立する。取得前後・constructor後・SDK entry前に再検査する。
`SelectedCredentialLease` のhandle保持、Transportのattempt、pending cleanup、既存AppClose blockerを再利用する。
close不明を再試行・完了扱いにせず、消費/lease/attemptを保持する。
Stopはexact requestへ接続し、正常AppCloseはclient/lease/worker/Store等の物理帰還を必要とする。
準備関数はこれらのownerを構築・変更しない。

## 検証と独立レビュー

今回の証拠は `outputs/credential-enrollment-prepared-20261022/` のtask-reportとrun別記録に保存する。
最終は重複除外124 PASS（新規準備44、既存scope/pin46、取得元/lease34）。全run exit0、
pytest FAIL/ERROR/SKIP0、runner TIMEOUT0、Job physical_return=true / active0、audit拒否記録0。
途中の取得元runはfixtureをrepository内に置いたため隔離規則で1 FAIL・33 PASSとなり、
許可済みrepository外fixtureへ移した最終runで34 PASS。製品の隔離規則は変更していない。
集計helper初回は誤ったprobe名でERRORとなり、実在pathへ修正して成功した。
初回runとhelper ERRORを保存し、最終PASS件数へ混ぜない。
実候補の内容・実User値・HKCU・既存外部台帳の内容へアクセスせず、新規Fake登録も行わない。
新規準備関数、既存scope/pin/選択lease/User Mockの範囲を直接回帰する。
子環境はOS項目allowlistのみとし、User/HKCU/network/実candidate/固定台帳をaudit guardで拒否する。
Python auditはnative DLL全I/Oに対するOS sandboxではない。

外部耐久3枠、別PID2＋1/4回目draft、final-only Fake Speech、constructor/close/Stop/AppCloseの
製品E2Eは、変更していない既存コードと保存済みAstra独立PASSの完了証拠を読み取り専用で照合する。
今回の新規直接実行件数へ加算しない。追加Fake登録を必要とするE2Eの再実行は今回行わない。
途中FAIL/ERROR/TIMEOUTは最終PASSと別記録にし、既知の長path、Startup watchdog、native異常、
旧600秒TIMEOUT、Qt/clipboard、junction/hardlink、Editor性能、continuous full suiteはUNKNOWNを維持する。

Astra重点: scope返却だけで権限を与えないこと、既存digestの上書き拒否、selection/Projectの取り違え、
rotation/不一致/欠落/改変、表示例外の非露出、実取得callback0、pinと二つのseal不変、
新規保存先/cleanup ownerなし、後続の取得・正式登録・再起動pin供給の未実装範囲を評価する。
**実API実証は NOT_READY / NOT_AUTHORIZED。実キー使用・有効認可発行・実通信・Git統合は禁止。**
