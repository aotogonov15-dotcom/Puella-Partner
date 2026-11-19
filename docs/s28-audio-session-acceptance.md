# S28 同じMAINでの連続音声・停止・再開

基準 `c67f745227f692d6127e267ebaafa8a33e0ee484`。既存の通常GUI、S9の固定Fake workerとS8の無音playerを使用する。S27は固定GUI単回受入の技術PASSで完了し、過去8件の正式UNKNOWN、SilentCipherの正式許諾UNKNOWN、通常RealTTS NO-GOを引き継ぐ。 [S27 完了引継ぎ](s27-completion-handoff.md)

## オフライン受入

合成専用の空の保存先で、通常GUIからMAINを1件作成し、Irodori Worker模擬を明示有効化する。既存のメモリ内HTTP模擬から1返答につき区切り1つを返し、同じMAINで3件を送る。2件目はテキスト保存が確定して再生が始まった後に、GUIの「停止」で音声だけを取り消す。無音playerの参照解放を保留し、解放通知まではWAVと保存担当が保持され、解放後にWAVが削除されることを確認する。次の返答に旧音声が混入しない。

受入では3件の再生IDについて `completed / cancelled / completed` とそれぞれの解放を照合する。同じ固定Fake子プロセスとpeerで `preload ×1 / claim_character ×1 / generate ×3 / shutdown ×1`、各生成のruntime generation・character session・WAVパスの対応を確認する。GUI終了後に子のexit 0と全pipe・I/O thread、音声thread、player、保存担当の帰還、WAV残存0、SQLite整合性を確認する。同じQtプロセスで新しい通常GUIと保存担当を構築し、同じMAIN・3件の `SUCCEEDED` ・画面の履歴一致・音声自動起動なしを確認して再度閉じる。実機では別プロセスでのアプリ再起動と実デバイスの出音を確認する。 [通常GUI回帰](../tests/test_s9_integration.py) · [S9 Worker](s9-tts-offline.md)

## 限定実機計画（未承認）

S28専用の限定経路と合否検証器を備える。実行前に最終実行SHA、固定計画SHA-256、runtime全件の在庫照合と以下の本人承認を必要とする。HERNEWWINGSのS28作業ツリーのローカル準備資料は `outputs/s28-audio-session-preparation/` に置く。`candidate.py` のCLIは照合のみ。承認後の信頼済み呼出しでのみ、当日承認型を渡して実行する。S27の実行入口と承認は固定1件専用で、意図的な再生停止もS27では失敗に当たる。S28は別の限定経路で扱い、通常RealTTSとS27の入口・回数・正式判定を維持する。 [S27 限定GUI受入計画](s27-gui-acceptance.md)

| 項目 | 固定条件 |
| --- | --- |
| 実行環境 | HERNEWWINGS・RTX 5070 Ti・CUDA ordinal 0・BF16、S27と同じローカルbase/no_ref、モデル・codec・設定・seedを最終計画でpin照合。透かし必須。SilentCipher正式許諾UNKNOWN下の非公開ローカル実験に限定。`_NO_DEBUG_HEAP=1` は当該S28子起動ツリーのみとし、診断用ヒープ検査が減る影響を別承認に含める。 |
| 再生先 | AW920H BTの端末IDを固定し、再生開始直前にもWindows既定出力と照合する。Windows音量10%、アプリgain 0.05、ヘッドホン側は本人確認済みの低音量。デバイス切替・fallbackなし。 |
| 回数 | MAIN明示作成1件。モデルロード・preload・character claim・worker各1。下表の固定送信3件・生成最大3件・再生開始最大3回。2件目の意図的な停止1回、worker shutdown 1回、初回GUI終了・別プロセスでの再開と終了各1回。再試行、追加生成、追加再生、自動送信、実API、WPRは各0回。 |
| 期限 | 実行開始から別プロセスの再開と終了まで総上限600秒。起動・生成・終了の各段階上限は固定runtimeの既存値に従い、shutdown ACK待ち、ACK後の物理帰還待ちは各10秒。期限切れは新規受付を閉じ、同じcreatorが既存の回収経路を継続する。 |
| 保管先 | 実行する専用worktree内の未使用 `outputs/s28-audio-session-live-once/`。正式判定、試験専用DBと読み取り照合結果、音声・終了証拠をローカルに保持する。未透かし波形は保存せず、一時WAVは既存所有権経路で参照解放後に削除。 |

| 送信順 | 固定合成入力 | 固定返答のセリフ部分 |
| --- | --- | --- |
| 1 | 最初の合成入力。 | 最初の合成返答です。 |
| 2 | 音声だけ停止する合成入力。 | 少しゆっくりで大丈夫ですから机の上に置いた青いしおりを手に取って昨日読みかけた本の続きを一緒に開いてみましょう。 |
| 3 | 停止の次の合成入力。 | 停止後の合成返答です。 |

返答は既存模擬プロバイダから、表の各セリフを1対の `「」` で囲んで返す。2件目は本文の `SUCCEEDED` 保存、同一クリップの再生開始、生成側の出力帰還が揃い、再生終端前のときだけ「停止」を1回押す。自然完了が先なら停止検証は未成立と記録し、3件目へ進まず終了する。既定出力や音量の不一致、想定外の再生・停止・保存・帰還、証拠欠損、期限超過でも追加の送信を止める。回収と正式判定は別に記録し、期限超過や証拠欠損によるUNKNOWNを後着の回収で書き換えない。

合格は同じPID・作成時刻、runtime generation、character sessionによる3生成と、別々の再生IDに対応する開始・所定の終端・解放の確認が条件。保存は同じMAINの3件すべての `SUCCEEDED` とSQLite整合性を読み取り確認する。workerの自然終了は有効なshutdown ACK、正確なJob・プロセス全帰還、全exit 0、空のJob、両EOFとwriter完了、音声・player・Controller・保存担当の閉鎖で照合する。別プロセスで同じMAINを開き、履歴が一致し、音声・生成の自動起動なしで閉じる。正式判定を終了証拠のハッシュで結び付ける。

音の聞こえ方は技術判定と分けて記録する。OS・ヘッドホンの音量は本人確認項目とし、アプリは端末IDと既定出力を照合する。発話末尾の自然さとAW920H BTへの末尾の到達は未確定。違和感の比較に同一WAVの保管や追加再生が必要になった場合は、透かし済みの別管理コピーと回数を別の承認範囲として定める。 [S27の音声終端とWAV現存確認](s27-completion-handoff.md#音声終端とwavの現存確認)
