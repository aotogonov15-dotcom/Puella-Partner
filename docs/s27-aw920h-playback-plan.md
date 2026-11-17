# S27 実再生先の変更 — AW920H BT

2026-11-17、HERNEWWINGS。ユーザーの出力先変更指示により、
[限定GUI計画](s27-gui-playback-preparation.md)のMi Monitorを、今回の試験では
**ヘッドホン (AW920H BT)** に置き換える。旧計画と過去の記録は保持する。
実生成1件・実再生最大1回の承認範囲は継続するが、最新指示に従い、
更新後の本人確認が済むまで実モデルロード・実TTS・実再生を開始しない。

## 変更点と固定条件

- 接続経路はWindowsのAW920H BT出力からヘッドホンへ直接出力する。
  Mi Monitor経由の有線接続案は今回使用しない。
- 既存アプリPythonの`QMediaDevices`による読取りで、AW920H BTが既定、Mi Monitorが非既定であることを確認した。
  列挙だけであり、`QAudioOutput`の構築、音声stream、確認音、CUDA初期化は行っていない。
- QtのAW920H BT device ID全文と観測日時を、新しい
  `outputs/s27-gui-aw920h-preparation-20261117/device-selection.json`に記録する。
  名前だけでは照合せず、既定出力・列挙内の一意性・実playerの出力IDを既存機構で確認する。
- アプリgain **0.05**、Windowsの当該出力音量 **10%**を維持する。
  ヘッドホン側に独立の音量調整があれば低めにする。設定値は音圧の保証ではない。
  Mi Monitorについての過去の音量確認を、AW920H BTの確認として流用しない。
- 固定MAIN1件、固定短文、base/no_ref、16 steps、seed1234、候補1、CUDA/BF16、
  各操作回数、全体600秒、既存のNative終了budgetは元計画と同じ。
  新しい試験枠は増やさず、未使用の`outputs/s27-gui-playback-20261117-once`を引き続き使う。
- 外部APIなし、透かし必須・skip禁止、通常RealTTS NO-GOを維持する。
  SilentCipherは非公開ローカル実験で利用可能という今回の作業上の仮定だけを採用し、正式な許諾UNKNOWNは変更しない。

Bluetoothの切断、再接続、出力profileの変更をQtの出力変更通知や再生異常として検出した場合、
または既定出力の変更・device ID不一致がある場合は、既存の停止条件を適用する。
Bluetooth内部のすべての経路変更を検出できると保証するものではなく、聴感確認を別に行う。
途中で復帰しても再開・再生成・再再生はしない。
別profileや別deviceへのfallback、マイクの有効化、driver・依存・OS設定変更は追加しない。
音量が小さすぎる場合も、その場で音量を上げて再試聴する枠はない。

## 計画・証拠の結合

アプリコードとテストは`010a4192c32d9265000383f2369541693aecbe2b`から変更しない。
既存のsource freeze、Fake結果、独立レビュー、runtime inventoryは、当時の証拠として再利用する。
新しい計画のexecution SHAは本補遺を含むclean commitに固定し、plan hash・出力ID・承認情報を結合し直す。
具体的なSHAとpinは新しい準備フォルダーの`trial-binding.json`を正本とする。

旧inventoryの`execution_sha`は当時のコードの由来を表し、新しい実行SHAへ書き換えない。
コードが同一であることをGit差分とsource freezeで照合する。
57,455ファイルのruntime inventoryは今回の出力変更だけのためには全面再作成せず、
承認後の既存candidate入口で実行直前にファイル集合・hash・既存hardlink数を再照合する。
これは過去検証の再利用であり、現在の全runtimeを再検証済みとする意味ではない。

元計画との差分は出力deviceと、新しい準備資料・operator・検証器を指すpinに限定する。
launch、試験root、モデル・生成条件、gain、回数・timeout、保存・終了条件の一致を検証する。
旧Mi Monitorのplan hash／承認は新計画には使えない。
新approval templateは未有効のまま保持し、JSONの存在を本人確認や実行許可の代わりにしない。

## 本人確認後の単回試験

開始直前に、Windows既定出力がAW920H BTであり、その出力音量が10%、ヘッドホン側も低音量で、
本人が一回の音声を聞ける状態であることを確認する。
その後、当日の承認、clean SHA、全pin、未使用rootを照合し、通常GUIの限定接続で
MAIN作成→音声準備→READY→固定送信1回→保存と再生完了・source解放→音声無効化→終了を行う。

判定条件は元計画を維持する。技術的PASSには、生成・透かし・本文保存、
実playerのstarted→completed→released、全担当のphysical closureと必要証拠を要求する。
異常音・意図しない出力・無応答は停止し、通常完了と扱わない。
UNKNOWNは後着closureでPASSに書き換えず、途中のresultと最終closureを別々に確認する。
本人の聴感、Bluetooth固有の遅延・途切れは技術的イベントとは別に記録する。

今回の準備だけでは、実モデル・生成・再生・聴感・Bluetooth経路の実動作は未確認である。
追加の生成・再生、意図的な切断／途中停止の実機試験には理由と回数を示した別承認が必要。

## 確認の範囲

出力ID・既定出力不一致、変更通知、最終開始判定、旧承認拒否、親子proof、
実outputを構築しないadapter選択を対象に、既存Fakeテストを絞って実行する。
新計画の検証結果・差分レビュー・Usage・実Model/Effortは新しい準備フォルダーに保存する。
既存の287件／143件の合格を今回の実行件数や実再生の成功として報告しない。
