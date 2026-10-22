# Current v2 — Credential Enrollment Release Ownership Correction

2026-10-22 JST。Caller Binding独立レビューのF1/P2だけを修正する。
**Release Ownership Correction Complete / Independent Re-Review Pending / Real API Not Authorized**。

[Caller Binding](bounded-real-llm-caller-binding-trusted-pin.md)と
[HTTP/SDK Cleanup Ownership](bounded-real-llm-cleanup-ownership-correction.md)、
ADR-0001/0002/0003/0006/0009の所有権・保存・終了条件を維持する。
2026-10-17開発運用方針の添付原文を今回読み、AGENTS.md・現行設計・最新の実装/独立レビュー記録と照合した。
過去の個別Taskへの言及は今回の承認を拡張しない。方針文書・AGENTS.md・設定・履歴DBは変更しない。

## 根因と同じattemptでの修正

登録準備helperの直接`lease.release()`は、transport attemptの`release_started`を更新していなかった。
最初のreleaseが副作用後に例外を返すと、外側`_finish_client_attempt`が同じleaseを再releaseし、
二度目の正常帰還で未確認責任を消していた。scopeを公開しないだけではAppCloseを守れない。

両経路を既存transportの`_release_attempt_lease`へ集約する。既存`_attempt_lock`と
`_pending_attempts`の同じexact state・leaseを使い、新しいowner・registry・永続先は作らない。

| attemptの事実 | 意味と許可 |
|---|---|
| `release_started`未設定 | 未開始。同じ所有者だけが開始できる。 |
| `release_started=True`、confirmed/unknownなし | 呼出し中。重複cleanupは解放を再実行せず、完了とも扱わない。 |
| `release_confirmed=True` | そのexact呼出しの正常帰還をownerが記録済み。後続cleanupは同じ証拠を使う。 |
| `release_unknown=True` | 例外/return loss。exact attempt・lease・資源を保持し、新規受付を閉じる。再releaseしない。 |

開始を副作用前にlock内で記録し、release自体はlock外で呼ぶ。正常帰還とUNKNOWNも同じstateと
cleanup generationへ記録する。登録準備の最後のexact照合は正常帰還済みの場合だけ完了を許可し、
その前の照合はrelease開始済みを拒否する。正常release後にStop・時刻・owner照合が失敗しても、
scopeを公開せず、外側cleanupは記録済みのreleaseを繰り返さない。

外側cleanupはHTTP/SDK回収の正常帰還とreleaseの正常帰還の両方を確認し、登録準備frameも
activeでない場合だけ既存mapからstateを除去する。release中の同期再入は既存cleanup要求へ合流する。
正当に遅延した同じreleaseの正常帰還は完了証拠になるが、例外後の二度目のrelease、
値の消去、`is_closed`、Future完了、worker帰還、request registry退役を代用しない。
UNKNOWNを解消する新しいretry/recovery APIは追加しない。

## 保存・送信・AppClose

未完責任はContextVarのresetとrequest registry退役後もserviceに残り、既存adapterの
`pending_cleanup`と`obligation_generation`へ合成される。既存AppCloseの
`persistence.execution` barrierがStore close/quitを拒否し、通知喪失時も再観測できる。
UNKNOWN中の新規stream・登録準備・入力preflightを拒否し、未送信editorを保持する。

後着cleanupは既決semantic winnerとterminal command/COMMITを変更しない。
消費済み3送信枠を返却・再発行しない。登録準備はprovider送信/枠消費ではない。
二つのsource seal、未設定のreal pin、保存/Recovery/Startup/default persistence条件は維持する。

## 検証と申し送り

Astraの元の二つのprobeを変更せず新規証拠directoryへコピーし、開始HEADで2 FAIL、修正後2 PASS。
outer-finally/AppClose経路の観測はrelease 2→1回、pending cleanup 0→1、state消去あり→なし、
新規受付あり→なし、Store close/quit各1→0、AppClose settled true→false。

`tests/test_credential_release_ownership.py`で正常帰還、解放前例外、解放後return loss、
再入/重複通知、同じ呼出しの遅延帰還、HTTP部分構築/close不明、正規product observerと
Stop/AppClose競合、terminal COMMIT/request退役後の責任保持、実editorのdraft保持を回帰する。
Fake Windowを使う遅延試験では、実MainWindowと同じservice受付閉鎖をfixtureから明示する。
test専用のUI/Store teardownを製品の正常AppCloseやUNKNOWN解消の証明とは数えない。

caller/lease照合、別PID Trusted Mock Pin、履歴0→1→2・2＋1・4回目拒否、
孤立SQLiteでの外部→root耐久消費/readback、final-only Fake Speechを直接関連回帰に含める。
固定外部台帳への新規Fake登録は行わず、Mock registry/Mock budgetと実耐久部分の証拠を区別する。
全コマンド、JUnit、途中FAIL、終了コード、外側Windows Job帰還は
`outputs/credential-release-ownership-20261022/`に保存する。

採用結果は既存focused 183件＋最終release回帰17件、関連71件、元レビューprobe再実行14件の
**285 unique PASS / FAIL0 / ERROR0 / TIMEOUT0 / SKIP0**。独立再レビューの結果とは区別する。
修正前2 FAILと、追加回帰初回13 PASS / 1 FAIL（FakeWindowのservice受付閉鎖配線不足）は保持する。
集計補助の初回はannotated assignmentのAST未対応で失敗し、parserを修正して再集計した。
既存の長path等のUNKNOWNはこのPASS件数で相殺しない。

推奨GPT-6.1 Sol / Very High。実設定のexact確認はUNKNOWN。独立Astra再レビューは未実施。
重点は共有release証拠、完了前のscope拒否、registry退役後のexact保持、再入/遅延帰還とAppClose。
実Windowsユーザー観測、実取得/digest/登録、real pin供給、実認可・SDK/API試験は別途承認とレビューが必要。
長path、Startup watchdog、過去native異常、旧600秒TIMEOUT、Qt/clipboard、junction/hardlink、
Editor性能、continuous full suite、実通信時cleanup、実remote main等の既知UNKNOWNは継続する。
