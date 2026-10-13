# Astra High Review Handoff — Recovery Completion

判定: feature実装を独立審査へ渡す。統合・push・default有効化の承認ではない。
正式な承認範囲は[ADR-0007](decisions/0007-recovery-write-authority.md)、実装契約は[Recovery Completion](recovery-completion.md)。
最終commitとexact HEAD pytest結果はタスク最終報告を正本とする。

## 独立確認する境界

- ConversationStoreの限定RECOVERY admission、fresh schema/identity/file binding、same-transaction compare→guard→既存initial/terminal primitive。既存INSPECTIONは変更しない。
- TurnPersistenceOwnerのsource seal、元live ticketのexact command/physical duty、新historical record、受理前登録、held resultとjob帰還、UNKNOWNのmandatory settlement。
- RESTORE_PENDING／DB_CONFIRMED／最終dispositionのflush/publication/readback、返答喪失時の同じrecord再取得、最新DB再確認、exact result-ownerとcustody handoff。
- PENDING断念のapplication session境界。Store再試行は次回起動ではない。serialized interruption ID/timeを先に保存し、元terminal保存済みを優先する。
- 元TurnId/seq、v2のrevision/next_seq/predecessor/prefix、PROVEN_NONCOMMIT、provider-derived ABSENT拒否、v1 ABSENT証拠不足の保持。
- C1AXのtyped failure/stage、旧Store/Settingsの実帰還、replacementの受理前登録とreturn-loss再配送。core/Binding/Startup/Settings/AppCloseが同じ新Storeを参照すること。
- publish/disposition/recovery/pruneの共通process mutex、Store→file→SQLのlock順、削除直前の全revision/entry/状態/参照再確認とprune plan中断再開。
- held requestのfence、editorの元revision/input receiptだけの断念、新規入力と未帰還workerの保護、通常Navigation/history再読込、AppClose開始後のreactivation禁止。

## 必要な回帰検証

[focused/E2E/processテスト](../tests/test_recovery_completion.py)と[隔離probe](../tests/recovery_completion_probe.py)を独立に読む。
元Conversation復旧後の次のcontext、DB無変更確認、PENDING/FAILED/UNKNOWN/ABSENT、v1/v2、
COMMIT/Future/disposition/session-handoff return loss、initial部分成功、復旧対復旧/断念/prune、
同一起動の断念と次回中断、再scan/C1AX、30日/quota、Qt owner-thread破棄を扱う。
DB/dispositionが確定しても元providerのphysical return前は送信を閉じ、終了latch対READY昇格、
同じlive Turnのinput aliasとcopyの二重retirementも検証する。
既存Emergency/readback/correspondence、Input/Turn/Navigation、Storage/Settings、AppClose、default legacyも確認する。

## 保守的な保持条件と範囲外

v1のpublisher寿命不明、v2の生存/不明publisher、旧revisionの未解決entry、空sessionの解決時刻不足、
partial/unknown schema/不一致/tombstone/時計逆行ではcopyを残す。quotaで未解決copyを捨てない。
歴史的terminal未生成、ABSENT順序証拠不足、DB全体repair/backup restoreは成功扱いしない。
一般B1 marker/R5 migration、障害中のLLM継続、force quit、終了開始後の再開、default有効化は未実装・範囲外。

blocking findingは再現条件・実コード上の原因・承認契約との差・修正方向・必要な回帰を具体的に示す。
特にDB成功/file失敗/責任handoff未完を一つの成功事実へ畳み込む経路がないか確認する。
