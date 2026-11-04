# S21 テキスト先行版の最終利用確認

基準main：`eca44f64ea307536606a0f3f20391dde95c3ebad`。
確認日：2026-11-04〜05。最新版の開発運用方針、採用済み仕様補遺・S0、
S20の整理結果、S12〜S19の実装と検証記録を基準にした。

## 判定

**条件付きGO**。本人が管理するWindows PC・準備済みPython環境・新しい通常保存先で、
手動管理の記憶メモと明示検索を中心にテキスト会話を使う候補として進められる。
今回の目的に直接関係する製品側のblocking defectは検出されなかった。

今回の判定は、一般配布・長期安定性・実データ移行・実TTSの完成保証ではない。
Qtクラッシュ原因の未特定範囲、HTTP Native構築失敗等の終了UNKNOWNは既知制約として残す。
UNKNOWN時に正常終了と扱わず、元データを保持して同じ資源の終了・保存結果を確認する。
実利用前に利用ガイドを確認し、検証済みバックアップを別媒体にも保管することが条件となる。
S16以降のMAIN/SUBと実APIの最終組合せは今回未実証であり、必要なら下記の最小試験を別承認する。

## Windows通常GUIで今回確認したこと

製品entryは未変更の `app.normal.__main__.main(["--mode","http-offline"])`。
実際のWindowsウィンドウ・標準ファイル選択を操作し、生成backendのみ模擬HTTPへ差し替えた。
起動設定・保存先はS21のGit除外済みoutputsへ隔離した。
ネットワーク・Registry資格情報・秘密環境変数／ファイル・torch importの拒否ガードを設けた。
有料接続の有効化・実キー取得・実API POSTは行っていない。

| 一連の操作 | 確認できた結果 |
| --- | --- |
| ホームから未作成保存先を新規作成 | 既定キャラのMAINを作らず、新しい合成キャラを設定で登録・明示保存し、初回MAINを作成できた |
| MAINの記憶登録と模擬会話 | メモ保存後、MAINの完成返答を保存できた |
| SUB作成・MAIN参照 | 空の独立SUB履歴、MAINメモの参照専用表示、過去会話の出典確認→選択→次の1回へ適用を確認した。チェックだけでは適用されなかった |
| 途中表示と停止 | 非空partialを観測後にStopした要求がCANCELLEDとなり、assistant本文はNULLだった。先の試行では完成が先着したためSUCCEEDEDとなった。後者を取消成功には数えない |
| 生成中のキャラ切替 | 旧要求はCANCELLED、部分本文は非保存。別キャラに旧会話が混入せず、元キャラのMAINへ戻るとMAIN履歴だけを表示した |
| GUIバックアップ→新規保存先復元 | 復元先を一度も開く前に、元保存先・backup/data・復元先の対象9ファイルすべてがSHA256一致。会話2件、turn5件、メモ1件、roles/navigationを確認した |
| 復元先のSUB再開・模擬送信 | SUB自身の成功履歴2往復＋登録メモ1件＋明示選択MAIN参照1件を、実fixture HTTP bodyとの一致で確認した。中断2件は成功履歴に入らなかった |
| 終了・前回会話へ直接再起動 | 起動先を「前回開いた会話」に保存し、別processで同じ復元先・キャラ・SUB・保存本文を再開。追加送信なしで終了できた |

模擬要求は初回5件＋復元先1件の計6件。実APIは0件。
元保存先・バックアップの9ファイルは最後まで不変だった。
復元先には意図した成功turn1件・模擬usage1件のみが増え、既存turn5件は不変。
SUBのrevision/次seq/更新時刻と選択navigationの変更は、その送信・移動に対応する。
最終DBはSUCCEEDED4件／CANCELLED2件／未決着0件、integrity_checkはok、foreign_key_checkは空だった。
プロフィール・メモ・設定・既存usageも一致した。

再開processと直接再起動processはともにexit 0／closed、DB・音声管理のphysical close、
paid/audio OFF、shutdown/conversation UNKNOWNなし、禁止I/O試行0。
模擬HTTP streamのcloseも確認した。これは実Native／GPU資源終了の証明ではない。

### 観測補助の失敗と証拠の限界

初回processでは通常GUI entryが戻った後、観測補助が過去会話参照の `turn_id` を
メモの `id` と同じ形式で扱い、集計でKeyErrorとなりexit 1だった。
初回の資源終了receiptは生成されておらず、正常exit 0の証拠に数えない。
製品コードは変更せず、観測補助だけを修正した。
再開processの1模擬送信と次の直接再起動で、文脈・資源終了の不足証拠を補った。
初回エラー、修正前後のobserver hash、完成先着試行もoutputsに残し、成功結果へ置き換えていない。

最終データ比較の補助でも、追加送信に伴う会話revision等の変化と、
personaの生文字列hash／DB用JSON正規化hashを最初は同一視していた。
読み取り比較を正しい定義へ修正し、各変更を明示照合した。対象データや製品のassertionは変更していない。

Windows操作のUI Automation focus表示には不整合があり、入力対象はスクリーンショットと
入力値の読戻しで確認した。これは製品のGUIフォーカス欠陥を再現した証拠ではない。
模擬返答は記憶を理解する実LLMの品質評価ではない。

## 必要だった改善と既存検証の再利用

製品コード・schema・依存環境・安全契約の変更はない。
不足していた利用者向けの説明を [テキスト先行版の使い方](text-first-guide.md) にまとめた。
READMEから通常入口を案内し、旧 `app.main` の起動節を明確化した。
S7文書のオフライン実装記録と、その後の限定実API確認も区別した。

ガイドは起動、保存場所、MAIN/SUB、記憶参照、HKCUのみの資格情報取得、同意解除条件、
usage不明・参考料金・請求hard capではない制限、保存失敗／終了UNKNOWN、
バックアップ除外対象、新規保存先への復元、DB・起動設定の旧版互換性を説明する。
内部確認および独立レビューで、APIキー案内ボタン名と、有料許可解除・料金制限の表現を実コードへ合わせた。

- S19の対象21 PASS・独立検証36 PASSは、今回と同じ製品コードの既存証拠として再利用した。新規2件は重複するため57件と合算しない。
- S7通常GUIの実API会話・保存・途中表示・停止、S13記憶比較の成功記録を参照した。新しい実API検証を行ったとは扱わない。
- S7以降のHTTP transport・資格情報・SessionRuntimeと、S13以降の送信処理を比較し、変更がMAIN/SUBの選択・履歴・記憶scope側にあることを確認した。
- 今回は上記Windows journey、模擬HTTP body・合成DB／バックアップ比較、文書・参照・diff確認を追加した。
  製品コードを変更していないため、既存の全テストや無関係な製品テストは再実行しない。

## 独立レビュー

別コンテキストで **Astra / Very High指定** のread-only独立レビューを実施した。
指定は `gpt-6-astra / xhigh`、実backend identityは独立確認していない。
実コード、ガイド、既存実API記録、復元比較、修正後processの終了receiptを確認した。
主担当によるWindows操作の観測と、レビュー担当による証拠照合を区別する。

判定は**条件付きGO、製品blocking findings 0件**。
レビューで指摘された同意解除条件と料金制限の文言は修正し、最終文書を再確認した。
実API試験や全テストの形式的再実行は要求されていない。

## 残る制約・追加承認の候補

- S16拡張DBはS15以前と非互換。S12以前の制約も引き継ぐ。Gitだけ戻してもDBは戻らない。
  S18起動設定v2は旧版で読めず、保存先の手動選択が必要になる。
- 記憶は本人管理メモ・文字一致中心の限定検索。自然な自動想起、意味検索品質、完全忘却を保証しない。
- MAIN交代・昇格、AIによるキャラ下書き、素材管理、インストーラー／一般配布、実データ移行は未完成または対象外。
  今回それらを追加する必要はない。
- 長時間運用、実媒体故障・電源断、大規模実データ、別媒体復元は未検証。
- RealTTS NO-GO、GPU診断UNKNOWN、SilentCipher許諾UNKNOWN、旧Native READY保留、その他CLOSEDを維持する。
  音声込みMVPはGOとしない。

有用な追加実API確認は、変更されたMAIN/SUB文脈の組合せに絞る。
候補は通常GUI、合成キャラ1名、登録メモ1件、`gpt-4.1-mini`、
最大3 POST・各256出力tokens・入力8192 bytes・read10秒／要求総期限30秒、
費用目標USD0.05（請求hard capではない）、既存HKCUキー最大3回取得・有料有効化最大1回。
MAIN成功→空SUBからメモ＋明示MAIN参照→MAINへ戻りSUB履歴非混入を確認する。
自動再送・fallback・追加POSTは禁止し、品質・保存・usage・終了に異常／UNKNOWNがあれば中止する。
実行前には最終SHA、固定入力・成功履歴導出規則、計画hash、隔離保存先、
当日の公式モデル提供状況・料金とキー／Project継続性を固定・照合し、別途明示承認を得る。
この候補は未承認・未実施であり、現在の制限や料金を再照合した実行計画ではない。

## 証拠・Git境界

合成DB、バックアップ、observer、UI観測時刻、比較結果はGit除外済みの
`outputs/s21-native-20261104-once/` に保持する。
主な記録は `first-observer-error.json`、`pre-reopen-data-check.json`、
`reopen-exit.json`、`exact-restart-exit.json`、`final-data-check.json`。
会話本文・資格情報・試験outputsはcommitしない。

S21専用branch/worktreeで作業し、既存24 worktree・元repo保護対象7件・047fの3件・試験成果物・upstreamを保護する。
mainは基準SHAから変更せず、merge・push・配布・branch/worktree削除を行わない。
開始・終了のGit確認、保護対象比較、UsageはTask完了報告に記録する。
