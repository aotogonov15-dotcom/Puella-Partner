# Current v2 — Live Trial Local Identity Preparation

後続2026-10-22の [Credential Enrollment Preparation](bounded-real-llm-credential-enrollment-preparation.md)に
credential identity/digestの準備と将来の本人操作を記す。既存Project候補は変更せず、
実キー取得・digest登録・source pin設定を通常CLIから有効にする接続は追加していない。

後続2026-10-22の [Scoped Activation Prepared](bounded-real-llm-scoped-activation-prepared.md) では、
完全source scopeが独立して存在する場合だけ、既存readerによる候補とoffline pinの比較も要求する。
候補からsource scopeは自動設定しない。下記の読取り元・未接続の説明は本工程時点の履歴である。

2026-10-21 JST。ローカル入力の実装と合成IDによる検証だけが対象。
**Local Identity Preparation Complete / Independent Review Pending / Real API Not Authorized**。

## ユーザー自身が別の PowerShell で行う入力

これは後続のユーザー操作である。Codex の実装・Mock 検証中には実行しない。
Project ID の値、候補ファイル本文、実キーを chat や報告に貼らない。
Default project の表示名ではなく、手元の実 Project ID を使う。
キーの入力・取得・存在照会・digest 計算は行わない。

1. ローカルの別 PowerShell を開き、repository に移動する。

   ```powershell
   Set-Location -LiteralPath 'C:\onseiAi\Puella-Partner'
   .\.venv\Scripts\python.exe -B -m scripts.live_trial_identity_candidate create
   ```

2. `Project ID (hidden local input; never enter an API key):` が表示されたら、
   手元の Project ID だけを非表示入力し Enter を押す。値を command 引数、
   PowerShell 変数、パイプ、環境変数へ渡さない。API キーは入力しない。
   入力を非表示にできない端末や redirect された stdin では拒否し、echo 入力へ fallback しない。
3. 成功時は `Candidate present; syntax/conditions valid; UNAPPROVED; no authorization issued.`
   とだけ表示する。終了コードは0。Project ID の値・一部・長さは表示しない。
4. 後から存在・形式・固定条件を確認する場合は次だけを実行する。

   ```powershell
   .\.venv\Scripts\python.exe -B -m scripts.live_trial_identity_candidate check
   ```

   値は表示しない。両 command の失敗は終了コード2で、入力や例外の本文は表示しない。
   実ファイルの `Get-Content`、diff、添付、ログへの転記は不要。

`create` は既存ファイルを上書きしない。途中書込み・readback 不明でも残ったファイルを
自動削除・修復しない。失敗時はそれ以上の操作を止め、値を含めず状況だけを報告する。
この Task は既存候補の置換・新しい保存先・追加の保管責任を導入しない。

## 保存契約と検証の限界

保存先は `C:\onseiAi\Puella-Partner\outputs\live-trial-local\identity-candidate.json` の一つだけ。
CLI に保存先や Project ID を渡す option はない。実装前に既存 `.gitignore` の `outputs/` による
除外と当該ファイルの不存在を確認した。操作時にも repository root・同じ ignore 規則・
非 tracked を確認し、alias/reparse/hardlink は既存 `check_path` で拒否する。
`.gitignore` は変更しない。exclusive create、flush/fsync、exact readback を行う。
同一ユーザーによる敵対的な同時 path 交換への OS sandbox 保証は追加しない。

schema revision は `live-trial-identity-candidate-20261021-r1`。
記録は Project ID、`unapproved-candidate` 状態、既存 `APPROVED_CONFIGURATION` の非秘密条件、
未設定状態、および未承認の最大24時間候補だけである。
API キーの実値・一部・prefix、実キー digest、issuer、grant、real 枠、実行履歴は保存しない。
`credential_digest=not-collected` は未取得状態であり digest 値ではない。
credential identity、trial/authorization ID、real root、Store/Conversation、実行 window は未登録。

Project ID は非空の `proj_`＋1〜128文字の ASCII 英数字・`_`・`-` に限定するローカル形式検査。
空白の除去・補正は行わない。この形式検査と file の存在確認は、provider 上の存在、所属、
キー全体の同一性、利用資格、有効性を証明しない。実通信での確認は行わない。
ユーザーによる既存の末尾一致確認もその証明にはならない。

読戻しは全 field と型、固定値、revision、未承認状態、canonical UTF-8 JSON bytes を検査する。
欠落、余分な認可 field、重複 key、不正値、条件/期限/状態の変更、非 canonical 表現を拒否する。
形式を満たす別 Project ID へ全体を整合的に書き換えた場合の真正性は、この候補だけからは判定できない。
別の署名・正本・保管先は導入せず、コピーや編集後も未承認データとして扱う。

## 既存認可との分離と残作業

候補 reader は入力 CLI、専用オフライン固定 helper と専用 tests からだけ呼ぶ。既存 issuer/bootstrap/transport はこれを import・load
せず、候補を `ScopedTrialConditions` や実 grant として受理しない。
候補から外部正本台帳を初期化・修復・再発行する経路はない。
`_APPROVED_SCOPE=None`、`_require_real_issuance`／`_require_real_entry` の無条件拒否を維持する。
合意条件の固定は、ユーザー承認・認可発行とは別である。

既存条件は exact `gpt-5-mini`、固定 Responses endpoint、text-only/minimal、truncation disabled、
store false/retry 0、通算最大3送信、wire4096/回、I/O timeout60秒/回、合成50,000文字、
同一登録 Store/Conversation、2送信→正常 AppClose→別PIDで1送信、Fake TTS/Media、USD1計画目標。
USD1は課金の絶対上限ではなく、60秒は stream 全体の絶対 deadline ではない。

最大24時間は**認可発行時点からの暫定候補**であり、今回その window を発行・確定しない。
開始/終了日時を補完せず最終承認を待つ。
後続2026-10-22 Taskで、発行から最大24時間かつ容量期限以内という条件が承認された。
既存候補のbytesは変更せず、[Offline Identity Pinning](bounded-real-llm-offline-identity-pinning.md)で
メモリ上に条件を固定する。windowの開始/終了日時と実認可は引き続き未発行である。
容量 revision は `gpt-5-mini-text-responses-20261020-r1`、期限は
**2026-11-19 09:00 JST**。既存 `LiveAdmissionContract`／`AdmissionClock` は期間がこの期限を
超える条件や期限切れを拒否する。候補の24時間を理由に延長しない。

| 区分 | 実API限定試験までの残作業 |
|---|---|
| コード変更・独立レビュー | 実 identity の完全 pin を既存契約へ渡す限定登録方法を確定する。source へ実値を記録する方法は未承認。候補 reader の自動接続や新しい保管先で回避しない。承認後に exact trial だけの最小 pin/seal 差分と専用 process の操作手順を作成し、Fake/Mock 回帰と Astra 独立レビューを行う |
| ユーザー承認 | 実 Project/credential 対応、identity/digest の取得・登録範囲、実行ユーザー、trial/認可/root/Store/Conversation、開始/終了日時と最大24時間候補、対象 commit、容量/入力/費用、実発行・real 枠・User 値取得/使用・実 SDK/通信・通算最大3送信 |
| 承認後の実行操作 | 容量・提供可否・料金と保護対象を再確認し、既存 fresh bootstrap→正規登録→一度だけ発行/readback→2送信→正常終了→別PIDで同じ grant を load→3送信目→4回目拒否/draft保持→明示 draft 処理→正常 AppClose。UNKNOWN では停止し、再送・枠補充・再発行しない |

P3 の具体的な draft 処理は [Final Activation Wiring](bounded-real-llm-final-activation-wiring.md) に補足した。
既存テストが自分の合成 draft を明示取下げする手順が根拠であり、製品の暗黙破棄は追加しない。
保存・cleanup・終了 owner は再実装しない。

## Codex が行ってよいオフライン検証

新規 `tests/test_local_identity_candidate.py` は合成 `proj_SYNTHETIC_local_only` 等と
新規一時 Git fixture だけを使う。実保存先への実 Project 入力は実行しない。
既存回帰は dummy credential、HTTP Mock、新規 Fake 台帳登録だけで検証する。
各 run の command・exit・完了 summary・Job/イベント記録は
`outputs/local-identity-prep-20261021/` に保存する。実行結果は同 directory の `task-report.txt` を参照。
過去の PASS は今回件数に加算しない。途中の FAIL/ERROR/TIMEOUT/native 異常は完了 PASS と別記する。

今回の完了成功 run は重複除外 **78 PASS**（候補39、既存条件/未認可34、Fake分離/cleanup3、
別PID製品E2E2）。2＋1は PID35500→13772、同一 Store/Conversation、履歴[0,1]→[2]、
client/lease/Fake Speechは2→1。4回目draft保持と明示取下げ後の正常AppClose/物理帰還を確認した。
未認可PID18444はclient/lease/Speech0。close失敗の故障試験は既存責任とAppClose blockerを保持した。
全7 runで外側Jobのphysical_return=true、active=0。故障試験の外側回収を正常AppClose成功とは扱わない。

途中3 runは別記する。隔離PATHのGit欠落で1 FAIL/26 ERROR、実hardlink作成権限で1 FAIL、
外部Fake fixture作成権限で1 ERROR。PATHは検証用processだけ修正し、hardlink caseは既存path guardの
拒否伝播をMockで検証した。実hardlink環境の制約が解消したとは扱わない。
外部Fake追加はautomatic approval reviewでも一度拒否され、ユーザーの明示再承認後に5件だけ実行した。
成功runへ途中の12/38 PASSを加算しない。今回runner TIMEOUT/native異常0、pytest SKIP0。
25秒のstack採取にあるTimeout表記はrunner timeoutとは別。continuous full suiteは実行していない。

AGENTS、architecture、ADR-0001/0002/0006/0009と既存 Trial の保存済み Trust Boundary を参照した。
独立した2026-10-17開発方針と Trust Boundary Decision 原文は未特定で出典 UNKNOWN。
旧600秒TIMEOUT、長path、Startup watchdog、native 異常、continuous full suite 未確認を解消扱いしない。

Astra は入力/エラーの非表示、ignore/exclusive/readback、条件改変拒否と真正性の限界、候補からの
実認可昇格不能、未取得 identity/digest、24時間未承認、容量期限、P3、別PID2＋1、cleanup責任を確認する。
