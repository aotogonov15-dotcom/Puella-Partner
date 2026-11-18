# S27 限定GUI受入計画

## 承認する実行単位

HERNEWWINGSの限定NormalWindowで、既存の固定base/no_ref、seed、短文を使う。RTX 5070 Tiでmodel load・固定短文生成各1回、AW920H BTで実再生最大1回、shutdown要求1回。追加生成、再生のやり直し、実行の再試行、device fallback、WPR採取、外部APIは各0回。

承認は新しい実行SHA、GUI計画のSHA256、ローカル証拠先、対象deviceと音量を指定する。既存のAW920H BT端末IDを計画に固定する。開始直前にWindows既定出力と同一IDを確認し、アプリgainは0.05、Windows音量は10%、ヘッドホン側は本人が確認した低音量を条件とする。表示名・ID・既定状態が一致しない場合は開始を保留する。本人確認の結果、音量条件を変更する場合は、その条件で計画を固定し直して承認を得る。

今回の設定は `_NO_DEBUG_HEAP=1` を承認済みS27の子起動ツリーに渡す。既存debugger・Job・exact handle・パイプは従来どおり。Windowsの診断用ヒープ検査が減り、潜在する破損の検出機会と発現時期が変わる点を承認対象とする。親の設定、OS、他の計画は通常の環境を使う。子の独立再構成と完全一致を確認し、同一workerの `IsDebuggerPresent` が真、`NtGlobalFlags & 0x70` が0と確認できた場合だけGPU確認へ進む。

SilentCipherの正式許諾はUNKNOWN。透かしは必須で非公開ローカル実験に限る。通常RealTTS、通常入口と旧source/issuerの開放は別判断。実行直前に本人の限定リスク承認、clean SHA、当日承認、固定runtime/asset hashと完全ファイル集合、独立レビュー、未使用の証拠先を確認する。

## 操作と停止

1. 所定のMAINを作成し、限定GUIで音声を準備する。固定worker一件の環境受理、実効値、CUDA identityの記録を確認する。
2. 音声準備完了後に既存の固定短文を一回だけ送信する。同じrunで透かしencode完了と返却波形相関、受領、再生、保存を観測する。
3. 再生完了と保存を確認して音声を無効化し、GUIを閉じる。shutdown ACK待ちとACK後の帰還待ちは各10秒。全体期限600秒と2秒のWAITING通知は既存契約に従う。
4. 開始条件の不一致、device変化、本人停止、生成・再生・保存・証拠の異常、期限超過で新規admissionを閉じる。同一creatorでJobとパイプの物理帰還を待ち、停止要求後も所有権を保持する。Native戻りが期限を越えた試験はUNKNOWN。停止・回収成功は正常終了の証拠と区別する。

## 受入証拠

技術的PASSは同一runの以下がすべて揃った場合に限る。

- 同じworkerのPID・作成時刻がヒープ実効値の記録とNative帰還記録で一致し、同一creatorが回収する。承認したGPU・CUDA ordinal・BF16が一致。子の終了マーカー7点が揃う。
- 透かしencode・波形相関を満たした固定短文一件。実playerの同一playback IDで `admitted → started → terminal(completed) → released`。本人の聴感は別欄に残し、聞き取りや音量は本人の報告で評価する。
- SQLiteを全閉鎖後にimmutable・read-onlyで確認し、MAINと所定SUCCEEDED turn各1件、integrityが正常、確認前後のDB hashが同一、所有WAV残存0。
- 有効なshutdown ACK、期限内の自然終了、direct/treeの全exact wait 0、全exit 0、Job active 0、stdout/stderr EOF、writer完了。player・Controller・音声・保存の物理閉鎖。強制回収・失敗・観測欠損なし。
- `closure.json` の公開・再読取り後、完成済みの最終 `result.json` を公開する直前に全体期限を確認する。期限判定はこの確定操作の開始時点に置き、Windowsのファイル操作の完了時間は物理終了時間と区別する。計画、内容、期限判定、引渡し結果を照合する。早期UNKNOWNは保持し、後着の回収をclosureへ記録する。

原証拠は計画記載の専用ローカルrootへ保管する。過去8件のUNKNOWNと原証拠はそのまま保持する。今回の受入に成功した場合も、適用範囲はこの短文・出力先・実runtimeの単回試験。従来の利用許諾、連続負荷、実取消、透かしの独立decodeや通常利用の判断は別途扱う。
