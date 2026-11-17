# S27 単回実TTS結果と終了処理の修正 — 2026-11-17

HERNEWWINGSで本人の当日承認に基づき、固定計画によるモデルロード・短文1件の実TTSを実行した。
**生成・透かし完了検査・WAV検査・会話保存は到達したが、試験全体は終了未確認のUNKNOWN。正常終了PASSではない。**
追加の判断委任を受け残留親processを限定強制停止した。再生成、実再生、外部APIは行っていない。
SilentCipher checkpoint許諾UNKNOWN、通常RealTTS NO-GO、通常入口CLOSEDを維持する。
本人の限定リスク受容は、許諾取得・通常利用・公開/共有/配布許可を意味しない。

## 固定した実行対象

- 実行SHA：`1ea79f5519cafc1bc01c92856cf5faf39acb2999`。
- plan SHA256：`6a83965aba158b9bc42fa674c10204103ea504a90363b086a1885a781cdbb5f6`。
- 旧実行worktree：`C:\Users\aotog\Documents\Codex\worktrees\puella-s27-native-prep\Puella-Partner`（以下W）。
- 準備・追加証拠：Wの`outputs/s27-environment-preparation-20261117`（以下P）。
- 消費済み試験root：Wの`outputs/s27-real-tts-20261117-once`（以下T）。
- 構成と制限：[準備完了メモ](s27-runtime-ready.md)、Pの`trial-plan.json`／`trial-binding.json`。

実行直前にreview済みoperatorの全inventory消費者検証を実施し、57,453ファイルの集合/bytes/hash/link数と49 direct pinsを確認した。
当日承認・clean SHA・未使用rootも再検証した。Pの`approval-approved-20261117.json`を新規作成し、未承認雛形は保持。
その後既存S11/S24 operatorを1回呼び、旧root・旧承認・旧試行枠を再利用していない。

## 今回の実測と限界

| 観測 | 証拠・意味 |
| --- | --- |
| CUDA identity | Tの`evidence/cuda.json`。RTX 5070 Ti、固定UUID一致、native BF16確認 |
| 実行回数 | Tの`evidence/result.json`。start/worker/preload/claim_character/generate/shutdown各1、固定合成turn1、SafeSink受領1 |
| WAV | 48,000 Hz、mono PCM16、170,880 frames＝3.56秒、341,838 bytes。SHA256 `ddf1ef02ef754273d1e2053867e7a7bcbcd9e936f896da82bc33ff367b187d2d` |
| 透かし | 固定codeの`_WatermarkCompletions`がencode1回・非無音・変更された波形・返却波形との同一性を検査する経路でSafeSinkまで到達。skipや別モデルへのfallbackなし。独立した透かしdecode・耐性評価は未実施 |
| 保存 | 強制停止後、read-only/immutable SQLiteでintegrity_check＝ok、MAIN1・turn1・SUCCEEDED1・固定user/assistant本文一致を確認。本文は報告へ出さない。照合前後DBhash不変 |
| 再生・外部API | 実再生0。固定producerとSafeSinkを使用し、実LLM/APIは実行しない。OS全通信遮断を測定したという主張ではない |
| 音声ファイル | SafeSink解放後のWAV残存0。メタデータとhashを保持し、音質・聞こえ方は未確認 |

モデルpreload・生成まで進んだ事実と、一般的なVRAM適合性・peak計測・長文/連続生成・実取消を区別する。
後者は未確認。今回のWAV生成成功を通常GUI開放や実再生承認へ読み替えない。

20:46:14（JST）に試験受付、20:46:26に子preload受付、20:47:06にclaim/generate受付、20:47:09にshutdown受付。
20:47:11に`state=UNKNOWN`、`failure=s11_owner_unconfirmed`、`owner_retained=true`を保存した。
時刻はphaseファイルの作成時刻であり、各演算の厳密な所要時間ではない。
`shutdown=1`は要求枠の消費で、ACKやNative正常exitの証拠ではない。
resultの`normal_exit=false`はoperator全体stateの派生値で、実Native exit codeの観測値ではない。

## 終了未確認と許可済み回復

**コードで確認したこと**：音声/Controllerの終了未確認通知は既定2秒で、Native shutdownの10秒budgetとは別。
shutdown受付から約2秒でのUNKNOWN記録と整合する。期限拡大やUNKNOWNの上書きは行わない。

Native closeが例外を返すとaudio workerは`close_failed`を通知後、同じworkerで次commandを待つ。
実行時S11 operatorはclosing中に既存`retry_cleanup`を呼ばず、この場合は待機だけではclosureへ進まない。
一方、Nativeがexact資源帰還を待ち続けていた可能性も残る。
既存経路はclose例外code・exact snapshot等を永続化していなかったため、**今回の実原因はこの二者に確定できない**。
handled first-chance例外だけで失敗にする契約ではなく、Torchの例外を原因と断定しない。

20:56:50に、停止判断の本人委任後、Pの`b-retained-operator-observation.json`と照合した
実行ファイル・creation FILETIMEが一致する親2件のHANDLEを取得した。
親PID11988へその同じHANDLEでTerminateProcessを1回実施し、launcher PID12168は自動終了。
両exact HANDLE wait0・検査HANDLE解放true。記録はPの`b-authorized-forced-stop.jsonl`。
これは**許可された強制停止の証拠で、Native/Controller/DB所有者の正常closure証明ではない**。
Tの元resultは変更せず、`closure.json`は未作成のまま保持する。
強制停止後のDB確認はPの`b-post-stop-storage.json`と`b-post-stop-fixed-turn.json`に分離した。
元試験のevidence/chat計17ファイルのbytes/hashはPの`b-failed-trial-manifest.json`に保持した。

## モデルを使わない修正と次回条件

実行時のW・plan・証拠・mainを保護するため、同じ実行SHAから別worktree/branch `codex/s27-closure-fix`を作成した。
今回の実試験を再実行せず、次の範囲を修正した。

- S11はaudio workerのclose失敗を観測した後だけ、既存`retry_audio_cleanup`を同じworkerへ最大1回送る。
  Native待機中には再closeをqueueしない。再確認も失敗した場合は自動反復せず所有を保持する。
- close例外は固定whitelist codeだけをGUI側へ伝え、自由文・会話本文・stderrを記録しない。
- Nativeの同creator内で開始/ACK/帰還待ち/abort待ち/帰還の5固定phaseを各1回だけ記録する。
  既存exact snapshotは最大16 member、未取得・省略数を明示し、未観測を正常とみなさない。
- 新規観測の書込み失敗・中断例外はcleanupを止めず、`evidence_failed`とUNKNOWNへ反映する。
  独立レビューの純Fake probeで診断callbackのKeyboardInterruptがcleanup前に抜ける問題を再現し、
  新規診断3境界を修正した。既存result/closure I/O、2秒通知・Native timeout、帰還条件は変更しない。

関連回帰18ファイルは425 PASS／5 SKIP／3 subtests PASS。
最後の観測中断修正後、影響するNativeとS11 operatorの最終回帰は**83 PASS**（KeyboardInterrupt/SystemExit注入を含む）。
これらは重複するため合算しない。SKIPは明示opt-in未指定の実Native試験で、実モデル/GPU/実TTSの追加実行はない。
初回の新worktreeのoutputs親未作成による86 setup ERRORは検証不成立として保持し、準備後の有効runと区別した。
最終source hashは新worktreeの`outputs/s27-closure-fix-source-freeze.json`、
command/exit/counts/対象hashとの対応は`outputs/s27-closure-fix-validation.json`に保存した。
検証要約は実行tool結果からの転記で、raw pytest logは保存していない。
自己レビュー後のAstra / Very High指定独立レビューはGO、blocking findingsなし。
レビュー側も中断例外の追加14ケースを独立実行し14 PASS、最終freezeとの一致を確認した（実装側83件と重複）。
今回の実原因は未確定であり、この修正によって過去のUNKNOWNを解消済みにはしない。

修正後の未承認候補は新worktreeの`outputs/s27-closure-preparation-20261117`へ固定する。
具体的な最終実行SHA・plan hashはその`trial-binding.json`を参照する。
過去CPU04/CUDA02はruntime準備の証拠として原pathをpinし、修正後Nativeの実測とは扱わない。
新しい全runtime inventoryに加え、最終source freeze・Fake検証要約・消費済み実試験のUNKNOWN記録もpinする。
実trial root `outputs/s27-real-tts-after-closure-fix-20261117-once` は候補作成では作らず、承認雛形は全False。

次の実試験には、修正の独立レビュー、修正後SHA・新plan hash・未使用root・当日の単回モデルロード/TTS承認が必要。
SilentCipherの同じ限定リスク判断は受領済みだが、消費済みの実行承認から次の実行枠を自動発行しない。
今回のrootと承認は消費済みで、再利用しない。通常GUI・実再生・外部API・merge/pushは引き続き別範囲。
