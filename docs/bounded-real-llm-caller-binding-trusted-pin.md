# Current v2 — Credential Enrollment Caller Binding & Trusted Pin

2026-10-22 JST。合成 identity / Dummy credential / Mock clock・認可だけの準備。
**Caller Binding & Trusted Pin Prepared / Independent Review Pending / Real API Not Authorized**。

後続の独立レビューF1/P2に対する[Release Ownership修正](bounded-real-llm-credential-release-ownership-correction.md)で、
登録準備と外側cleanupの同じleaseの二重releaseを防止した。現在はその重点独立再レビュー待ち。
下記の原文未確認・検証結果・READYは当初Task時点の記録であり、今回の修正報告を併せて読む。

正本は [architecture](architecture.md)、ADR-0001/0002/0003/0006/0009、
[Final Offline Wiring](bounded-real-llm-credential-enrollment-final-offline.md)、
[Cleanup Ownership](bounded-real-llm-cleanup-ownership-correction.md) を維持する。
独立した2026-10-17開発方針原文の出典は UNKNOWN。

## Caller と exact attempt

`PreparedLiveExecutionTransport.prepare_credential_enrollment` が既存の invocation cursor から
exact request / snapshot / attempt を取得する。取得 callback より前に、作成した lease を
既存 `_pending_attempts` の同じ state に保持する。lease は service identity と attempt ごとの
一意 token に固定する。解放後も token だけ残るため、別 attempt へ付け替えられない。
token は payload や秘密、実行権限を含まない。

`prepare_owned_credential_scope` は caller / request / attempt が無ければ拒否する。
caller の正本は **service の pending attempt registry**。ContextVar は現在の呼出し位置にすぎず、
単独で所有証拠にしない。検査は次の順序で繰り返す。

1. pending state、cursor、request wrapper、wire request、snapshot、lease、作成元 token の exact identity。
2. source / Project / credential、trial / root / authorization / Store / Conversation / Character の完全条件。
3. 既存 ExecutionGate による発行済み grant の load、既存 product observation と clock。
4. 台帳観測後の owner / Stop / AppClose / selection / 時刻の再検査。

最初の検査で、fallible な観測より先に既存 attempt へ開始 latch を置く。
失敗、同期再入、競合、重複 callback、return loss は再取得・再登録権限にならない。
取得後、digest 準備後、release 帰還後にも同じ所有検査を行い、途中の所有変化では scope を返さない。
最後の exact 検査と完了 latch を既存 lock 内で一体にし、cleanup 要求と完了の順序を確定する。
別 attempt の lease を holder に付け替えても作成元 token が異なれば拒否する。
型・metadata 一致だけで caller 所有権を認めない。任意 subclass の検査 override も受け入れない。

callback / Stop 判定 / 台帳観測を attempt lock 内で呼ばない。同期 cleanup 再入で deadlock を作らない。
取得 frame が active の間の cleanup は、同じ state に要求を残し、先行 release を行わない。
要求後の scope 公開を拒否し、frame 帰還後は従来の cleanup へ接続する。
HTTP / SDK / source close や lease release の結果が不明なら、exact 資源・lease・attempt を残す。
pending cleanup を残したまま新規送信や AppClose 成功には進めない。

登録準備と送信 entry は同じ attempt で兼用しない。提案は登録・発行・spend proof ではない。
純粋な `prepare_credential_scope` は取得済み合成値を扱う構造 helper のままであり、
この関数の成功を caller 認証や正式登録の証拠として使わない。

## 既存 registry からの完全 Mock pin

`ExecutionIssuer.resume_offline(paths, clock=...)` の入力は trial / root locator と固定 plan だけ。
caller が完全 `scoped_conditions` を paths に入れた場合は拒否する。
完全条件は固定 `AUTHORITY_ROOT` の既存 registry preparation から取得する。
既存の `OfflineAuthority.registry / preparation / registration` により、固定保存先と filesystem identity、
registry の row、外部 preparation、root の登録 copy、Store / Conversation / Character を照合する。
これは既存台帳の trust boundary を再利用するもので、新しい認証基盤・OS 権限ではない。

strict parser、承認済み plan、最大24時間、容量期限・revision を検査する。
同じ registry lock 内で登録を確認し、その後、既存 `_load / _conditions / LedgerIdentity` と
外部→root の消費世代照合を再実行する。観測間に登録や ledger が変われば停止し、補修しない。
入力 paths は変更せず、検証された scope / issuer / offline grant を返す。
返された issuer の budget を次の exact request の既存 gate に渡す。
request / attempt は process 内で新たに受理し、旧 runtime authority を復元しない。

`OfflineIdentityPin` の Project 候補や任意 JSON、CLI、INI、環境変数は完全条件の取得元にならない。
root と registry が一致するだけでは足りず、発行済み grant と ledger の登録 hash・identity が必要。
欠落・破損・pending、別 Project / credential / authorization / Store、期限切れを拒否する。
load は initialize / issue / reserve / 自動移行を呼ばず、既消費枠を返却・再発行しない。

従来 record の `not_before` は window 開始であり、実際の発行時刻とは区別する。
既存 grant record に `issued_at` を追加し、発行の clock 観測値を一度だけ publication する。
load はその値を保持し、window 外の値や不正形式を拒否する。
発行 record 全体を既存 registry の同じ trial row の `execution_authorization` に一度だけ結び付ける。
registry の同じ排他・transaction を使い、grant の exclusive publication 後に条件付き UPDATE を行う。
root / external budget connection を閉じてから registry を COMMIT / readback し、正常帰還後だけ返す。
同じ record を再登録せず、grant publication の return loss で registry 結合が欠けた場合も自動採用しない。
元発行時刻を window 内の別時刻へ改変した場合にも、registry の正本と不一致になり拒否する。
既存 preparation / 登録 file と SQLite schema を変更せず、別の認可正本は作らない。
旧 unscoped record の canonical bytes と通常の構造照合は維持するが、発行時刻や registry 結合が無い旧 record を
完全 pin の resume に採用しない。時刻の推測、書換え、再発行は行わない。
永続先は従来の `execution-authorization.json`、完全 scope は従来の registry preparation / 登録 contract。
第二の正本、pin file、新しい cleanup owner は追加しない。

## 封鎖・検証・残条件

二つの source seal はともに単一の無条件 `_deny()`、`_APPROVED_SCOPE` は None。
実 User credential / HKCU / 候補内容を読まず、実 digest・正式登録・有効 real 発行・real 枠・
実 SDK client・API 通信は0。通常 OpenAIChatService への fallback は追加しない。
今回の grant と registry は明示 Mock で、fixed authority の新規 Fake 登録は0。

caller 不一致・付替え・退役・失効・再入・競合・取得中所有変化・return loss、
元発行時刻・期限・revision、登録 / grant / ledger 不整合、別PID load を focused 検証する。
Mock budget / Fake provider で50,000文字を含む instructions 全文、履歴0→1→2、
2送信→既存 AppClose barrier 成功→別PID3送信目、4回目拒否を直接確認する。
この Mock budget 観測を実 SQLite 台帳の耐久性と同一視しない。
外部先行耐久消費・巻戻し・未登録 Store・4回目 draft 保持 / 明示取下げの実台帳回帰は、
新規登録を作らず、保存済み独立証拠を確認する。今回の PASS 件数へは加算しない。
final-only Speech、Stop / Character 切替、constructor / close の exact 保持と AppClose は関連回帰で確認する。

実行コマンド・JUnit・終了コード・途中 FAIL と修正後 PASS・Windows Job の帰還は
`outputs/caller-binding-trusted-pin-20261022/` に保存する。
検証子 process は OS 項目だけを継承し、実 credential / .env / HKCU / 固定台帳 / 実候補 /
network / 実 SDK / GPU / 新規 Fake 登録を guard で拒否する。native DLL 全 I/O の保証ではない。

長path、Startup watchdog、過去native異常、旧600秒TIMEOUT、Qt / clipboard、junction / hardlink、
Editor性能、continuous full suite、実通信時cleanup、実remote main、実model / effort、
独立方針原文、model提供 / Project資格 / 適用単価は UNKNOWN を維持する。
USD1は計画目標で、請求の絶対保証ではない。容量期限は2026-11-19 09:00 JST、
revision は `gpt-5-mini-text-responses-20261020-r1`、実認可windowは開始していない。

## Astra Review Handoff

判定: **Caller Binding & Trusted Pin: READY（offline scope、自主検証済み、独立レビュー待ち）**。
実API実証: **NOT_READY / NOT_AUTHORIZED**。

重点: caller registry と lease 作成元 token の照合、callback を lock 外で呼ぶこと、
取得中 cleanup の先行 release 禁止、開始 latch と return loss、load の真正な registry 起点、
登録 hash / grant / 消費世代の再照合、旧 record の時刻補完禁止、Mock と real の分離。
実 Windows ユーザー観測、取得 / 登録だけの限定 source 接続、real domain への正式な供給と
seal の限定差分は後続の承認・実装・独立レビューが必要。offline loader は real 認可を供給しない。

ユーザー承認は対象 commit、Windows ユーザー、Project / key 対応、非秘密 selection、
実取得 / digest / 正式登録範囲、trial / root / authorization / Store / Conversation / window を固定し、
real 発行 / 3枠 / SDK / 実送信を別操作として明示する。
承認後に容量期限・model提供 / Project資格 / 単価、exact tree と保護対象を再確認し、
一度だけ発行 / readback、2送信→正常 AppClose・全物理帰還→別PID load→3送信目へ進む。
