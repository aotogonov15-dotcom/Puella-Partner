# 通常GUIの未送信draft処理と送信受付の観測

2026-10-24 JST。Task: Normal GUI — Draft Settlement & Send Admission Recovery。
推奨GPT-6.1 Sol / Very High。実行設定の独立確認は不能。
開始branch `codex/current-v2-bounded-real-llm-prep`、開始HEAD
`2e82b4252bef42a07d320089c11420c0a9e46a0d`。
AGENTS、2026-10-17開発運用方針(4)、architecture、ADR-0001/0002/0003/0006/0007を適用。

## 根因と限定した処理

PersistenceEditorはAppClose時の本文を凍結して保持するが、その凍結本文を解決する操作が
なかった。copy/export/Emergency Backupは保存責任を解放せず、editor.settledは成立しない。
このblock自体は安全条件であり、他のcleanup完了を意味しない。

今回の明示承認に基づき、既存の未保存確認dialogへ、表示中の**未送信editor draftだけ**を
解決する二操作を追加した。受理済みInput/Turn、UNKNOWN COMMIT、Recoveryの保存契約は変更しない。

- 下書きを保存して解決: ユーザーが選ぶ新規UTF-8ファイルへ、既存EmergencyBackupのserial
  file workerとexport処理で排他的に作成する。flush/fsync/close、reparse再検査、作成時と
  readback時のfile identity、原文全体のreadbackを確認したreceiptを返す。workerの物理帰還後、
  元draftへのexact照合を通過した場合だけ、選択したファイルへ保管責任を移す。
- 下書きの明示取下げ: 原文表示と同じrevision/target/contextを捕捉し、既定Noの確認後に再照合する。
  exactな未受理Input draftがあれば同じInput ownerが解放する。受理済み責任は対象外。

これは**通常Conversation DBへの保存ではない**。未送信draftにTurn/request/送信枠を作らない。
DBへ未送信draftを保存するschemaは追加しない。従来のcopy、原文書出し、Backup成功、外部ファイルの
存在だけでは責任を解放しない。保存失敗・readback/return UNKNOWNなら元draftを保持する。
DB COMMIT UNKNOWNは既存ownerに残り、この操作を利用して正常quitさせない。

reservationはdialogを開く前に既存editorが保持する。本文/revision/元target、現activation/selection、
既存Input intent、AppClose凍結状態を再検証する。処理中の通常送信は閉じる。重複・同期再入・遅延
callback・切替・AppClose開始を新しい同意へ読み替えない。プログラムによる後着本文は別の責任として
保持する。native clearの失敗も、残っているeditor本文を消した証拠にはしない。

AppClose後も既存editorの未送信責任だけを解決できる。admission再開、新規Recovery/DB write、
Storage/Settings再起動、終了barrierの省略はしない。file job/notification/UX frame、未完cleanup、
Store/Settings/Speech/Qtの物理帰還と最終generation照合を引き続き要求する。
既存Backupは編集・削除しない。通常の新しいcheckpoint publicationは既存ownerの処理である。
default persistence OFFは維持する。

## GUI送信未受理の調査

保存済み停止記録から、送信ボタン操作1回、完成応答なし、再launch/再送なし、source再閉鎖を
確認した。実試験でどのgateに止まったかは**UNKNOWN**。現在の実GUIへの調査操作はしていない。
コードではChatPanel → PersistenceEditor → InputAdmissionOwner → exact request/adapterへ進み、
Startup/Recovery/Provider/認可等のgateが受付前に拒否し得る。既存の一部早期returnとcanonical拒否は
理由を表示していなかった。これを実試験の原因と断定しない。

権限・source seal・予算・retryを変更せず、editorに本文なしの`last_submit_status`
（disposition/reason）と状態別の日本語通知を追加した。acceptedは受付証拠であり返信・保存成功とは
表示しない。例外本文を出さず、受付不明はin_progressのまま保持する。再送は明示操作だけ。

## 検証と保護

実GUI/起動PowerShellへの介入、実Store/Backup/draft/外部認可台帳への変更は0。実API、credential、実SID/ACL、
GPU/TTS、既存trial再実行は0。テストは合成本文/Mock privacy/Fake Providerのみ。
Native runnerの全子processのCWDを新しいevidence/workへ分離した。fixtureも別rootを使用する。
既存SID/ACL/credential/network/SDK/無guard子拒否に加え、既存outputs・実GUI root・repositoryの
literal `%SystemDrive%`配下へのPython read拒否をcollection前に自己検証する。
Windows GUI検証でもfile dialogはMockであり、Windows shellの保存dialogやclipboardを操作しない。

ユーザーが個別承認したcache DB4件は生成元UNKNOWNのまま、今回のpreflightで**存在のみ**許容する。
4件と親の編集・移動・削除・stage・ignore変更はしない。cversions.2.dbの使用中エラーを維持し、
内容やhandle ownerを追加照会しない。他の想定外差分は停止対象である。
保護manifestはuntrackedのまま、SHA-256
`CB72D09DFCC8F69AD0EEBD0C559BCDE2BD473AA885E67A631B8B8CB9787F5604`。
保護branch tipは`1278bf7f7a8dd61453b483dec698794e6b3e1a09`。

| run（outputs/draft-settlement-以下） | 判定 |
| --- | --- |
| red-01 | 元の終了不能を確認した1 FAIL。新規明示処理APIが存在せず失敗。 |
| focus-01 | 13 PASS / 4 FAIL。テスト側の長いWindows pathのreadを是正。 |
| focus-02 | 新規21 PASS。後続でdisabled UI、visible GUI、Settingsの計4件を追加。 |
| regression-01 | 302件の一括runは180秒TIMEOUT。部分249 PASS / 5 FAIL / 1 teardown ERROR、未完。 |
| final-chat-01 | 107 PASS / 1 FAIL / 1 teardown ERROR。既存SQLite helperのGIL yield不足。 |
| final-close-01 | AppClose 122 PASS、guard valid、自然帰還。 |
| final-storage-01 | 事前拒否probe起動exit1、当該guard証拠なし。target未開始。根因UNKNOWN。 |
| final-storage-02 | 71 PASS / 1 FAIL。既存Storage close待機helperも同じdeadline内でGILをyieldするよう是正。 |
| gui-final-01 | Windows backend / 可視Fake GUI journeyを含む109 PASS。guard valid、自然帰還。 |
| settings-final-01 | Windows backend / 正式draft保存・取下げとSettings帰還、既存Settings遅延2件の計4 PASS。guard valid、自然帰還。 |
| final-storage-03 | 機能assertionは72 PASSだが全体ERROR。意図的os._exitの9 childがfinishedを残さずguardを満たさない。target ready17/finished8/child16、違反0、host自然帰還。完全PASSに数えない。 |
| final-storage-04 | crash/実ACLケースを除く63 PASS。guard ready4/finished4/child3、違反0、自然帰還。 |

最終対象は上記gui-final-01 / final-close-01 / final-storage-04 / settings-final-01の**298件PASS**。
新規draft/受付ケースは25件。この4 runの全targetはexit0、physical_return=true、job_active=0、
guard valid。単一continuous runの完走とは数えない。timeout上限・assertion・製品barrierは緩和しない。
テストhelperのGIL yieldは同じdeadline内で実Storage/observer/close threadへ実行時間を渡すもので、
過去のnative異常・GC・一般的なAppClose不安定性の根因解消とは扱わない。

Native SID/ACLを必要とする1件は合成privacyでは同等検証にならないため対象外。
意図的crashの9ケースも全child finishedを求める既存guardを緩和せず、最終対象から除外する。
これらの実ACL/crash検証範囲をBLOCKED/未検証として区別する。保存時の通常write/readback失敗・
Backup不在・再入・後着本文・COMMIT UNKNOWN・物理cleanupは別の上記caseで確認する。

過去Qt native異常、強制GC、AppClose不安定性、
continuous full suite未検証は今回のfocused結果で解消済みとしない。

静的検証は変更Python14ファイルのAST/hash、source sealのNone/空集合を確認する。
記録は`outputs/draft-settlement-static-final/verification.json`。
開始の共有7-day Usageは67%。終了値とlocal commit完全SHAは最終報告を正本とし、共有枠の差分を
Task単独の消費量としない。独立Astraレビューは未実施であり、以下を申し送る。

## 独立レビューと実GUIの別判断

Astra / Highには、正式file custodyとDB保存の区別、exact同意、accepted責任の除外、再入と後着本文、
UNKNOWN、file worker/notificationと既存AppCloseの最終barrier、送信受付の観測を申し送る。
4件の生成元UNKNOWN、以前の実trial metadata集計不一致、実試験の未受理原因UNKNOWNも残す。

今回のcode変更はimport済み実GUIへ適用されない。既存GUIの収束には、別途、現在のGUI/owner状態の
読取り確認、ユーザーによる書出し原文とreadback一致確認、当該旧版が提供する正式操作の適用可否と
全cleanup帰還の観測について、対象を指定した承認が必要。旧版に正式な解決経路がない場合は
保持して停止する。外部からlease/cleanupを解放する、強制終了する、sourceを再開する操作は含まない。

## P2 Focused Correction（2026-10-24 JST）

Task: Draft Settlement — P2 Focused Correction。推奨GPT-6.1 Sol / Very High、実設定の独立確認は不能。
開始HEADは`1f6984e06cbb5c89ac3cdd558e78c4f216df1f48`、branchは同じ。
Astraの独立レビューで、空欄/空白編集により残るInput draftとeditor本文が異なると、どちらの正式操作も
完了できないP2を確認した。以前の「独立レビュー未実施」は初回実装時点の記録である。

原因は、UXがeditorだけを操作対象とし、editorも残存Input draftと異なる本文を一律拒否していたこと。
AppClose後は通常編集が閉じるため、本文を保持したまま正式解決への経路がなくなっていた。
今回、同じdialogで凍結editor本文と未受理Input draftをそれぞれ選べるようにした。
既存editor reservation/checkpoint、Input ownerの明示取下げ、AppClose barrierを再利用し、新しい状態機械は追加しない。

- editorは凍結時/後着のrevision・原文・元targetごとの本文を保持する。
- Input ownerはexactな自分のdraftとcanonical receiptを保持する。DRAFTまたは拒否で確定した再送だけが解決可能で、
  受理済み/受付不明の責任は対象外。
- 選択した本文と**revision・原文・元targetのすべてが一致**するeditor/Inputの別名だけを同じ同意で解決する。
  異なる本文、同じ本文の別revision、別targetは別の責任として残す。空文字列はeditor本文を持たず、
  空白のみの本文は原文のまま保持する。trim等で同一視しない。
- 原文と元会話を表示し、取下げは対象labelを示す既定Noの確認を要求する。保存先dialogも対象を明示する。
  一方だけの成功で別draftを解放せず、両方の解決後も他のcleanupが未完ならquitしない。
- 正式保存の新規排他作成/write/flush/fsync/close/file identity/原文readbackと、worker物理帰還後のreceipt照合は無変更。
  部分書込み、close UNKNOWN、return loss、COMMIT UNKNOWNを成功へ読み替えない。
- Inputだけの予約中に後着編集が来ても、Input本文をeditorの新しい責任へ複製しない。表示/本文/選択/AppCloseの
  変更、同期再入、遅延callbackは既存checkpointで拒否し、元の責任を保持する。

元Astra probe `review_input_draft_probe_v2.py`は変更せず、開始HEADで再実行した結果を
`outputs/draft-p2-red-01/result.xml`へ保存した（空欄/空白の**2 FAIL**、ERROR/SKIPなし）。
修正後の同じ2反例は`tests/test_draft_settlement_p2.py`に保存した。
元probe内の「別editorの操作を拒否する」という旧動作のassertionを、修正後の成功条件には流用しない。

初回集中run `outputs/draft-p2-focus-01`は27 PASS / 1 FAIL / ERROR・SKIPなし。
失敗はAppCloseが既に選択を解除していた後のclear操作を「対象変更」としたテスト条件であり、
AppClose前の実際の選択変更へ直した。元の2反例はこのrunでも2 PASSだった。

| run（outputs/draft-p2-以下） | 結果 |
| --- | --- |
| final-gui-01 | Windows backend、集中33 + 既存draft25 + Normal GUI20 = 78 PASS。 |
| related-01 | Cleanup/Settings/COMMIT UNKNOWN/Backup/Recoveryの選択した関連18 PASS。 |
| final-gui-02 | 自己レビューで凍結対象のexact別名確認を絞った最終コード。集中34 + 上記既存63 = **97 PASS / 0 FAIL / 0 ERROR / 0 SKIP**。元2反例も2 PASS。 |

最終runは180秒以内の自然帰還（host 99.406秒）、physical_return=true、job_active=0。
guard ready3/finished3/child2、違反0、valid=true。この97件の限定runにTIMEOUTはない。
Store/Settings/Qtの物理回収、他cleanup未完のquit拒否、UNKNOWNの保持、既存Fake送信と拒否理由表示を含む。
追加した別targetの反例は、同じ本文/revisionでも凍結責任を暗黙に解放しないことを合成snapshotで確認する。
Python4ファイルのAST/hashとsource sealは`outputs/draft-p2-static-final/verification.json`。
静的確認用の初回AST collectorは型注釈付き代入を扱わずKeyErrorになり、collectorだけを修正して再確認した。
local commit完全SHAと終了Git状態は最終報告に記録する。

Native runnerは変更せず、各runでSID/ACL・credential・network遮断をcollection前に確認し、
隔離root・独立CWD・合成本文・Fake/Mockのみを使う。実GUI/起動PowerShell/既存Store/Backup/書出しdraftへの介入は0。
保護manifestは上記SHA-256のままuntracked、保護branchも同じtip、DB4件は**生成元UNKNOWN/存在のみ許容**を維持する。
外部認可台帳・identity-candidate・upstream・source sealは変更しない。
共有7-day Usage開始75%。終了値は最終報告に記録し、共有枠差分をTask単独消費とはしない。

Astra重点再レビューには、異なるdraftの双方の独立解決、完全一致別名と同本文/別revisionの区別、
対象確認と遅延callback、残存cleanupによるquit拒否を申し送る。
過去の249 PASS / 5 FAIL / 1 teardown ERROR、TIMEOUT、Qt native異常、強制GC、continuous full suite未確認は
今回の結果で解消扱いしない。実ACL1件・意図的crash9件は今回も未検証/BLOCKED。
DB4件の生成元、旧実GUI送信未受理の原因、以前の実trial metadata不一致もUNKNOWNのまま。
修正は生存中の旧版GUIには適用されず、Real API TrialはNOT_AUTHORIZEDである。
