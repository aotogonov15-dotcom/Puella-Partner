# 実TTS準備の照会・証拠出力

本書は手順の再発防止であり、GPU照会・試験の許可、source activation、回数の補充を行わない。
消費済みtrialを再実行しない。実結果・hash・識別情報は既存のprivate evidenceに保持し、Gitへ載せない。

## native依存を照会より前に確認する

GPU照会を行う将来の個別承認では、exeだけでなく、NVML等の実native依存と探索先を先に固定する。
`stage_b_dependencies.check_nvml`はSystem32配置、size/hash、offline Authenticode publisherを
検査する既存機構であり、NVMLをload/initしない。期待pinの存在と、現在の実fileを照合した証拠を区別する。
この関数だけでexeの動的依存全体や実loader解決を証明したことにはしない。

1. 正規exe、exact引数、CWD、環境、検索directory、native依存一覧、OS loaderの信頼範囲を固定する。
2. 既存のread custody・file identity/hash検査を再利用し、必要な署名・探索先の証拠をprivateに保存する。
   PEのimport tableだけでは`LoadLibrary`による動的依存の完全性を証明しない。
3. 不足・UNKNOWNは照会前に拒否する。`native_verified=True`の自己申告だけを代替証拠にしない。
4. 実coordinator/launchと必要pinを独立レビューし、個別承認の成立範囲だけを実行する。
   これは実TTS source適用前の充填済み完全pinレビューを省略しない。
5. 照会を許可された場合も1回の開始を先にdurable記録し、非zero/UNKNOWN/TIMEOUTでは停止する。
   後続copy・T0・workerを進めず、同一ownerの終了責任を保持する。回数を自動返却しない。

OSの通常DLL探索にはexe directory/System32等が含まれるため、PATHの短さだけで失敗原因を断定しない。
exeの絶対path、DLLの存在・version一致も、失敗時に実際にloadされたDLLの証明にはならない。
token/job/sessionや実loader traceが保存されていなければ、ホストと隔離条件の因果はUNKNOWNを維持する。
原因調査のために保護設定、ACL、PATH、driverを無断で変更しない。

## private記録を直接表示しない

`Get-Content`、`type`、`cat`や`rg -n`でprivate manifest/JSONの行をそのままツール出力しない。
全体を文字列化してから正規表現で秘密を消す方法にも依存しない。読み取り前に出力fieldを決める。

保存済みGPU照会とcopy manifestの件数確認には、read-only要約を使う。

```powershell
.\.venv\Scripts\python.exe -I -S -B scripts\summarize_tts_preparation.py <承認済みの証拠directory>
```

このcommandは固定2ファイルの既存JSONだけをbounded readし、固定status・既知exit code・件数・合計sizeを出す。
path/hash/SID/UUID/file identity、stdout/stderr本文、例外文字列は出さず、manifestの参照先を開かない。
不正・未取得recordはUNKNOWNとなる。exit 0は記録読取りの成功でありGPU成功やpin適合ではない。
summaryは観測専用で、認可・custody・cleanup ownerを作らない。元証拠は上書き・削除しない。
手動で元JSONを表示すればこの要約を迂回できるため、ツール操作の遵守と独立確認も必要である。

## 別途承認が必要な診断

静的証拠だけでホストと隔離環境を区別できない場合、旧trialの再試行で代替しない。
新しい診断を提案する際は、exe/native pin、exact query、環境、host/token/job観測範囲、
出力先、単回上限、期限、process帰還、private出力を先に具体化する。
比較のため2条件が必要なら2回と明示し、1回の承認を環境変更や追加照会へ拡張しない。
最初の診断が失敗した場合の次の操作も、承認に含まれない限り停止する。
