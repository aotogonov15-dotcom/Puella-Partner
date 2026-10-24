# 通常GUIの保持したマウスクリックと送信受付

2026-10-24。開始HEAD `1bf22c731a0d5f4ce3b7cf644127cfcda1a5aba0`、
branch `codex/current-v2-bounded-real-llm-prep`。同じStage C内のオフライン修正。
AGENTS、2026-10-17開発運用方針(4)、architecture、ADR-0001/0002/0003/0006を維持する。
実API再開、新trial、実SID/ACL、実credential、helper/T0、正式initialize/issue、source有効化は対象外。

## 確定した観測と未確定の過去原因

Response04の既存 `gui-send-state-0004.json` / `0005.json` の保持されたeventsには
`mouse_press` / `mouse_release` が各1件ある。`clicked` / canonical receiptは0件。
診断のdroppedは0、providerはreal_bounded、押下・解放時のsend/input/受付/起動readyはtrue。
最終observerはobservation_failed=false、ChatWorker0、Completed0、Store Turn0、
内外送信枠未消費を確認して正常AppClose・物理回収・source再閉鎖済み。
この原証拠は編集せず、今回の保護baselineからもhash/size/mtimeを比較する。

当時のeventにはマウスボタン、範囲内の解放、button-down、途中のEnabledChangeがない。
したがって「クリックしていなかった」「下記の取消が実際に起きた」とは断定しない。
**過去実試験の原因はUNKNOWN。現在コードの不具合と再現機構はCONFIRMED**として区別する。

## 再現した機構

未送信editor本文があると、navigation reconciliationはneeds_attentionによりshowを計画する。
同じchat pageでも `_view()` は `_run_effect()` でsend entryを閉じ、
`QStackedWidget.setCurrentWidget()` を呼んでから再開していた。
ボタン押下中にこの定期処理が走ると、`QPushButton.setEnabled(False)` がnativeの押下状態を取り消す。
解放時には再度enabledでもisDown=falseなのでclickedが発生せず、editor.submitにも入らない。

修正前の隔離Windows Qtで、連続したpress/releaseは1受付・1 SUCCEEDEDになる一方、
間に実startup.advance()を挟む場合と180ms実イベントループを回す場合は、
down true→false、press/releaseのみ、intent/provider/Turnすべて0を再現した。
従来のQTest.mouseClickは同じcallback内でpress/releaseを続け、定期処理が割り込む間隔を検証していなかった。

## 最小修正と境界

`_view()` は既に同じwidgetならnative setterを呼ばず、捕捉したeffectの現在性だけを再照合する。
実際の画面切替には従来どおり `_run_effect()` を使い、callback前後のsend閉鎖・世代検査を維持する。
button-downの復活、clickedの生成、直接submit、再試行、権限・保存・終了barrierの変更は行わない。

既存read-only診断にはbutton_down、mouse_buttonの固定enum、pointer_insideのboolだけを追加する。
本文、座標、ID、秘密、例外本文は記録しない。診断失敗はUNKNOWN、eventFilterは常にFalseで入力を消費しない。
canonical receiptの通知中には従来どおりplain slotsだけをコピーし、UI/Store照会は追加しない。

## 検証と安全条件

既存native runnerを変更せず、collection前と全子PIDでSID/ACL・credential・network・SDK・
unguarded child・保護path拒否を自己検証する。独立CWD、合成identity/本文、Synthetic Privacy、Fake Providerのみ。
完全GUI E2Eはrepository外の新規合成fixture、Windows backend、Fake Speech/Mediaで実施する。
file dialog/同意はテスト内Mock。実Userキー・外部Authority・過去trialに接続しない。

- 元の単一tick反例と180ms保持の反例、連続click control。
- 実画面遷移とAppCloseで押下取消・新規送信拒否、同期callback中の拒否、draft正式保存・終了。
- 右クリック・範囲外解放・途中disableを区別する診断、失敗時UNKNOWN、本文なし、receipt lock中のleaf観測。
- 実Windows QtのFake応答表示、request/initial/terminal、SUCCEEDED Store、final-only Fake Speech、
  正常AppCloseとStore/Settings/client/WAV/worker/Qtの物理回収。
- 無認可Realとsealed transportの拒否、draft保存/取下げを既存E2Eで照合する。

実行記録は `outputs/mouse-click-recovery-01/` と各runのevidenceに保持する。
初回はrunnerの独立CWDに相対test pathを渡しcollection exit4（0 collection）。
修正前再現は1 PASS / 2 FAIL、自然帰還。修正後focus-01は10 PASS / 5 FAILで、
5件はrepository内fixtureがSmokePathsの既存安全条件に拒否されたもの。
fixture指定だけをrepository外に直し、安全条件を緩めない。途中結果を後続PASSで消さない。
最終コードのfocus-03は15 PASS、関連startup/normal chat/draft回帰は95 PASS、
既存navigationのABA/再入/stale/close重点8ケースは8 PASS。最終selectedは重複なし118 PASS。
各runでguard valid、違反0、host自然帰還、Job active 0。focus-02の15 PASSは重複加算しない。
最終run・レビュー・commit・Usageは同じevidenceの最終報告を正本とする。

continuous full suite、過去Qt native異常/強制GC、旧fixture13 ERROR、P3通知対象の曖昧さは未解消。
Fake GUIの成功を実Windows DACLや実APIの成功と混同しない。
今回の修正が過去実試験の唯一の原因だったという証明もない。実試験は新たな明示承認まで停止する。
