# Stage C Fake worker 検証記録・Review Handoff

2026-10-17。開始baseline: `71bb329ab015d3f5f1a6d4b5868ee633f2b00530`。
branch: `codex/stage-c-isolated-worker`。実装契約は[Stage C基盤](stage-c-worker.md)。

## 検証の安全境界

実SDK/モデルbackendの親process importを拒否し、plugin autoloadを無効にした許可runnerを使用。
既存 `tests/test_openai_chat_service.py::test_owned_sdk_client_is_created_with_retry_zero_and_closed`
一件は、monkeypatch target解決に実OpenAI SDK importを要するため除外する。
他のAPI/モデル名を使う既存unit testはFake/合成API、cold childの拒否probe、静的source抽出である。
実GPU load、CUDA初期化、Codec dummy encode、実TTS/Playback、実OpenAI SDK/API、
SilentCipher checkpoint、download、環境変更は実行していない。

## 実行記録（失敗を保持）

非機密log/JUnit/host帰還記録はignored `outputs/stage-c-verification/`に保持する。

| 実行 | 結果・意味 |
|---|---|
| 最初の手動Fake | 往復は成功。graceful帰還を先に確認するとreportのprocess件数が0になる保持不備を検出し、cleanup前後のexact evidence保持を修正。最終証拠に使用しない。 |
| `focused-1` | 29 PASS / 2 FAIL。内側異常exit 7と外側redirectorのcleanup exit 124の混同、test用base Pythonのsymlink表記拒否。各processのexit記録と明示した実体pathによるprobeへ修正。 |
| `focused-2` | 31 PASS、15.04秒。初回FAILの取消しではなく修正後の証拠。 |
| `related-1` | 46%の進捗時点で中断、終了summary/JUnit未取得。進捗記号は384 PASS / 5 FAIL / 42 ERROR / 1 SKIP。長い専用rootのStage B path長拒否を含む。完走成功としない。 |
| `path-probe` | 1 ERROR。既存`_short_enough`が250文字以上の合成model pathを拒否することを単独再現。assertion/timeout/guardは変更しない。 |
| collection補助 | repository全体の探索を中断。テスト実行結果として扱わない。全件本実行は`tests`を明示。 |
| `focused-3` | 38 PASS、18.49秒。遅延生成後cancel、artifact回収失敗後の再cleanup、追加protocol不整合を含む。 |
| `full-1-host` | hostの起動前SyntaxError。pytest未起動。helper生成を修正し、元logは保持。 |
| `full-2` | TIMEOUT / host exit 124。3912 PASS / 5 SKIPの進捗、71%付近で停止。終了summary/JUnitなし。選択5525件、実SDK importの1件除外。 |
| `remaining-1` | 1620 PASS、820.81秒、host exit 0。root signaled / Job active=0、total=1501、host帰還822.172秒。通しTIMEOUTの取消しには使わない。 |
| `manual-success` | 3 exact process、各exit 0、両pipe EOF、physical return、output cleanupを記録。製品READYはFalse。 |

許可全件のhostは既存non-debug Job watchdogを再利用し、短い新規専用root
`C:\onseiAi\Puella-Smoke\runs\sc-full-2`を使用する。独立host上限は1200秒であり、
個別test・Stage B/Cの実行/cleanup timeoutは延長しない。実観測は1912.484秒で帰還し、
1200秒閾値に対するwatchdog観測遅延の理由はUNKNOWN。厳密な20分以内帰還を証明しない。
root signaled、Job active=0、Job total=927。hostのroot signaled＋Job emptyは
containmentの証拠であり、各descendantのexact receiptとは区別する。

## 確定したcoverageと終了判定

`allowed-collection.log`の5525 node IDと、通しrunの進捗・補完runを照合した。
重複を除いて **5520 PASS / 5 SKIP / 未実行0 / conflicting結果0**。
関連回帰（Stage B/C、隔離Smoke/path、TtsService、CharacterSession、WAV、AppClose、
shutdown frame）はこの中に **1205 PASS / 1 SKIP** を含む。
新Stage Cはfocused最終38 PASSに加え、補完runでも38 PASS。
全ての関連ケースの検証を完了したレビュー候補としてlocal commitへ進めるが、
**Full allowed suite passed: NO（通しTIMEOUT）** は維持する。
分割coverageは同一processの通し成功やheap/GC/実行順序の安定性を証明しない。

SKIPはWindows symlink権限による既存2件と、既存registration fault testの3ケース。
SDK実importの既存1件は明示除外であり、SKIPと混同しない。
`coverage.json`にnode照合・SKIP一覧・log SHA-256を保存した。
最終read-only inventoryでTask固有host/workerとFake TTS fixture名に一致するPythonは0件。
これは現在の残存検査であり、中断した`related-1`の全descendant exact帰還を
遡って証明するものではない。

## 重点検証と証拠の範囲

Stage C focusedはFakeの5段階往復、遅延、stderr過多、guard拒否、起動失敗、
作成後suspended/assignment後return loss/pipe部分構築、異常exit、hang、途中frame、
過大/不正/重複/遅延frame、ID/generation/claim/handle/output不整合、構造化errorを扱う。

短命descendant、stderrを保持する長命descendant、外側controllerの先行exitを別々に再現。
Job close直前に独立複製した全exact process handleを、owner帰還後に再waitし、すべてsignaled。
直接process生存中のEOFを確認し、EOFからphysical returnを推定しない。
キャンセル後の成功応答を受理せず、WAVが存在する状態でもwriterの帰還前には削除しない。
未知の帰還とartifact unlink失敗は成功reportを返さず、同じownerのcleanup再試行へ残す。
既存artifact sentinelは保持し、製品Session/OwnedWavRegistryへのhandoffを作らない。

既存v4 protocolのfieldと順序はread-only upstream sourceと照合した。
Stage Cの成功はfirst-party Fakeとの互換性の証拠であり、実LocalWorker/Runtimeは未検証。
実VoiceEngineをimportして比較する検証は許可範囲外のままである。

## 維持する未解決事項

P1 Qt native abortの歴史的根因UNKNOWN、P2 cross-process timeoutの歴史的保持主体未同定
（PARTIAL）。今回の結果で解決済みとはしない。`C:CON`/`C:PRN`、TOCTOU/native I/O完全隔離、
敵対的Python/native code、実Runtime互換性、SilentCipher checkpointの利用許諾も未解決。
読み取り不可`.pytest_cache_n1_n2/`、`.pytest_cache_owner_correction/`はUNVERIFIED、ACL変更なし。

保護manifestはuntrackedのまま保持し、変更・stage・削除しない。
SHA-256: `CB72D09DFCC8F69AD0EEBD0C559BCDE2BD473AA885E67A631B8B8CB9787F5604`。
開始共有7-day Usage: **79%使用**。終了値はTask最終報告に記録する。
共有枠の差をTask単独消費量と断定しない。

## Astra High Review Handoff

判定: **Stage C Fake基盤の独立レビューへ提出可。実Runtimeと統合の承認ではない。**
新規blocking findingは自己検証で未検出。通し全件TIMEOUTとwatchdog観測遅延は
未解決の検証残件として必ず引き継ぐ。全件PASSとは扱わず、merge/実Runtimeの許可へ変換しない。重点review:

- `_DiagnosticProcess`の既定NUL経路とStage C pipe経路が同じcreation/Job所有権を維持すること。
- graceful検証後、例外/部分起動、cleanup再入・return lossでもexact証拠と未完slotが残ること。
- 外側/内側/descendantのexit、EXIT debug event、signaled、Job empty、EOFが区別されること。
- cancel時の遅延応答、artifactの削除時期、二重cleanup、未知帰還の成功拒否。
- real選択のpreflight拒否、`-I -B -S`、秘密env非継承、guard、SilentCipher不達。
- 共有Fake変更の製品回帰、default persistence OFF、Session/AppClose/保存契約の非変更。

必要な回帰はStage C focused、既存Stage B native return、隔離Smoke、TtsService/Session/
OwnedWavRegistry/AppClose、許可全件。実worker・GPU・モデル・SDKを使う再reviewへ拡張しない。

## 変更ファイル

- `app/smoke/stage_c.py`: 明示plan、JSONL、pipe、既存tree ownerの同期診断。
- `app/smoke/stage_c_child.py`: Fake専用guard、固定合成要求の制限、fault scenario。
- `app/smoke/worker_bootstrap.py`: Stage C `-I -B -S`入口。
- `app/smoke/stage_b_process.py`: 明示stdio handle指定とCreateProcess application指定。
- `app/smoke/fake_worker.py`: 既存Fake protocolを再利用可能な`serve`へ整理。
- `scripts/stage_c_worker.py`: Fake専用CLI。
- `tests/test_stage_c_worker.py`: 38件の動作・失敗・物理帰還・所有権検証。
- `tests/stage_c_tree_worker.py`: 外側exit/pipe保持/短命descendantの合成controller。
- `docs/stage-c-worker.md`: 実装契約・実行手順・安全境界。
- `docs/stage-c-verification.md`: 本検証記録とReview Handoff。
- `docs/architecture.md`、`README.md`: Stage Cへの入口。
