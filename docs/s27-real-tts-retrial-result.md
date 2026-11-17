# S27 実TTS再試験・終了確認 — 2026-11-17

HERNEWWINGSで、本人の当日承認に基づくモデルロード・短文1件の実TTS再試験を完了した。
**今回は生成・保存に加え、実NativeとController・音声・DB担当の閉鎖を確認できた。強制停止は不要。**
ただし、終了開始から2秒時点の`UNKNOWN`を履歴として保持し、後着のclosureでPASSへ書き換えていない。
[前回の終了未確認・修正記録](s27-real-tts-result.md)と区別する。

## 実行と根拠

- 実行SHA：`1d4a632f9cd7d6174ddde6c61926a24c44a9bb6d`。
- plan SHA256：`a10c84073b9837732e646777c906030c09c47f9e878c8ca0487315f70a161ff2`。
- 作業先：`C:\Users\aotog\Documents\Codex\worktrees\puella-s27-closure-fix\Puella-Partner`。
- Q：上記の`outputs/s27-closure-preparation-20261117`。当日承認、operator返却、実行記録、`retrial-verification.json`を保存。
- T：上記の`outputs/s27-real-tts-after-closure-fix-20261117-once`。消費済み試験root。`evidence/`と合成会話DBを保持。

実行直前にclean SHA・当日承認・未使用root・53 direct pinsと全57,453ファイルのinventoryを再照合した。
過去CPU/CUDA準備結果を今回の結果へ合算せず、実試験を1回だけ行った。
SilentCipherの限定リスク判断は既に受領済みで、透かし・base/no_ref・既存固定短文・候補1・seed1234を維持した。
実再生・外部生成API・追加生成・強制停止は行っていない。

| 今回の実測 | 証拠と意味 |
| --- | --- |
| 生成 | `result.json`。worker/preload/claim/generate/shutdown各1、SafeSink受領1 |
| 音声 | 48 kHz、mono PCM16、170,880 frames＝3.56秒、341,838 bytes。SHA256 `ddf1ef02ef754273d1e2053867e7a7bcbcd9e936f896da82bc33ff367b187d2d`。前回と同hashだが一般的再現性保証ではない |
| 透かし | 固定したencode完了・非無音・変更波形と返却波形の同一性検査を通過してSafeSinkへ到達。skipなし。独立decodeや耐性評価は未実施 |
| Native | `native-close-returned.json`。returned=true、exit0、failureなし、historical_close_failure=false。exact 4件すべてwait0/exit_event0、Job active0、direct wait0、省略member0、例外証拠既知で0件 |
| I/Oと担当 | 同記録で両EOF・writer完了。`closure.json`でController/audio/storage全closed、evidence_failed=false、deadline_exceeded=false |
| 保存 | 閉鎖後のread-only/immutable SQLite検査でintegrity_check＝ok、MAIN1、turn1、SUCCEEDEDかつ固定本文一致1。照合前後DBhash不変 |
| 再生・保管 | 実再生0。SafeSink解放後のWAV残存0。音声内容の聴取・音質評価は未実施 |

親operatorはclosureを含む結果を返して終了した。wrapperの非zero終了はUNKNOWNを保持した判定によるもので、
Native子のexit0と混同しない。Qの`b-parent-stderr.log`は空で、例外記録は生成されていない。
今回の全phaseと閉鎖後DB/evidenceのbytes/hashはQの`retrial-verification.json`に分離保存した。

## UNKNOWNと今回確認できた終了

次はWindowsの証拠ファイル作成/書込み時刻からの差であり、専用の性能計測ではない。

| JST時刻 | 観測 |
| --- | --- |
| 21:39:06.885 | Native close開始 |
| 21:39:08.884 | 約2秒後、`s11_owner_unconfirmed`をUNKNOWNとして記録 |
| 21:39:09.106 | shutdown ACKを受領 |
| 21:39:18.989 | ACK後約9.88秒でNativeのexact資源帰還を確認 |
| 21:39:19.014 | Controller・音声・DBの閉鎖を記録 |

`result.owner_retained=true`は最初のUNKNOWN時点の履歴であり、現在もownerが残存している意味ではない。
現状は後着の`closure.json`が示す。初回UNKNOWNと後着closureを併記する契約を維持した。
S11の2秒未確認通知と、NativeのACK待ち・ACK後帰還待ち（各10秒）は別の条件である。
ACK後の今回の帰還は10秒の設定に近く、十分な余裕や負荷条件全般での安定性は証明していない。

今回はclose失敗・abort待ち・自動cleanup再確認の記録がなく、通常shutdownから帰還した。
したがって「実環境でclose_failed後の再確認が救済した」とは判断しない。その経路の根拠は既存Fake回帰である。
前回の終了障害の実原因未確定も維持する。

## 判定と次の境界

今回の生成・保存・physical closureの記録整合は、別コンテキストAstra / Very High指定のread-onlyレビューでGO、blocking指摘なし。
実行codeやtimeout、成否判定は変更していない。今回の変更はこの結果文書のみで、重複する全面テストや追加実TTSは実施していない。

現行の正式試験stateはUNKNOWNのまま。今後の新規試験で、2秒通知を最終判定へどう結び付けるかは仕様判断として残る。
通知の意味・Nativeの待機budget・全体の結果を整理せず、UNKNOWNを成功へ置換したりtimeoutを拡大したりしない。
実モデルのpeak VRAM、長文/連続生成、実取消、GPU preemption、聴感品質は未確認。
SilentCipher checkpoint許諾UNKNOWN、通常RealTTS NO-GO、通常入口CLOSEDを維持する。
実再生・通常GUI開放・外部APIはこの承認に含めない。今回のplan/rootは消費済みで再利用しない。
