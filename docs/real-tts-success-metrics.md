# B候補資料化の成功時集計

2026-10-30、基準 `f5a58ebb2bae6e863910485f79b6777a532c87b6`。
本人承認の限定Offline改修。既存collectorと既存private logだけを使う。

## 保存する値

`collect(..., with_metrics=True)` は検査済み候補と独立した数値snapshotのpairを返す内部API。
recipe/CLI/envからこのoptionを指定する入口はない。既定呼出しの戻り値と、保存する候補JSONの
version・内容・hash/size/identityは変更しない。新たなruntime契約IDやadmission権限は作らない。

`runtime-input-success-metrics-v1` は次の固定fieldだけを持つ。

| field | 意味 |
|---|---|
| scope | collector-total固定。単体別ではなく選択集合の合計 |
| files / pe_images / names | 完了ファイル数、完了PE数、直接censusの全entry数 |
| read_bytes / fetch_bytes | hash・metadata・PEを含む論理要求bytes / 取得要求bytes |
| pe_reads / pe_bytes | PEの論理要求数 / 要求bytes。cache hitでも課金する |
| pe_fetch_reads / pe_fetch_bytes | PE取得要求数 / bytes。Win32 ReadFile総回数ではない |
| elapsed_ms | collect開始から成功snapshotまで。spec/use、全hash、PE、census、候補構築を含む |
| limits | 現行の単体・累計・総read/fetch・request・cooperative期限の固定上限 |
| status | RECORDED / PARTIAL / UNKNOWN。数値の取得状態でありadmission/帰還の証明ではない |

PEが1件ならPE集計はその単体量でもある。複数件では各PEの内訳・最大値・純PE時間は記録しない。
elapsedはcandidateファイル書込み、source保持終了、log fsync、外側owner帰還の時間を含まない。
成功snapshot用の追加clockの例外・非finite・負値はelapsed=nullでPARTIAL。0を代入して正常測定とは扱わない。
field/type/range/versionを保存前にも再検査し、未知field・任意例外本文/path/SID/資産情報を出さない。
未知versionはUNKNOWN。限界値はcaller入力で上書きできない。

## 保存と帰還

NativeBindingsは全reader/census、source pinの再検証とsource保持終了後にのみ集計を返す。
候補ファイルの書込み内容へ集計を混ぜず、coordinatorの固定public結果へ渡す。
`record_input_success` が既存の `parent-runtime.private.log` に、
`runtime-input-success-record-v1` を一度だけwrite/flush/fsyncする。区切り込み8192bytes以下。
新file、Host、thread、HANDLE、再open、再試行、cleanup workerは追加しない。

recordはrecipe/log/Launch終了前なので `outer_returned=false` 固定。
`metrics_storage=SAVED` は保存だけの証明で、全scope終了後のConsole `outer_returned=true` と区別する。
保存失敗は `metrics_storage=UNKNOWN`、計測PARTIAL/UNKNOWNも固定phase `runtime_input_metrics` のSTOP。
採取済みの未審査candidateと部分logは保全し、既存entryは非zeroを返す。追記再試行・削除なし。
未知のowner解放/BaseException holdは捕捉して成功へ変換しない。
既存のSTOP診断、A配置stage、通常TTS経路の記録・認可・終了責任は変更しない。

## 予算と利用上の限界

単体100000回/64MiB、累計250000回/128MiB、総read/fetch各16GiB、EAT window1024bytes、
全entry/forwarder検査、同一HANDLE identity・creator・取消/失効、source CLOSEDを維持する。
900秒は従来どおりcooperative期限で、成功集計の追加は強制帰還やJob監督を与えない。
記録が増えても論理作業量の余裕は増えない。集計はpin/record/admissionへ自動採用しない。

旧v4単DLLcandidateは成功したが、作業量・elapsedは保存されていない。そのEvidenceと旧枠は凍結し、
この改修で過去の値を復元したり、旧Bの部分結果と合成して全体完備にしたりしない。
将来のB実行には新commit/code pin・固定計画・本人の別途明示承認が必要。
本Taskは実runtime読取・実機試行・GPU/TTS・配置copy・source activationを行わない。

## Offline検証

既存NativeTestGuard/runnerと合成PE/fake kernelを再利用する。
独立した論理/取得traceと集計の一致、5000 EATの5007論理要求/27取得、全entryとhash不変、
複数PE合計、非PE hash/census、clock不明、allowlist、上限境界、取消/identity/creator/UNKNOWN、
保存失敗/short write/fsync失敗、source/recipe/log/Launch終了順を確認する。
新しい診断基盤や検証対象の実ロードは追加しない。

自己focused `outputs/success-metrics-focused-p01/result.json` は39 PASS、fullの最終
`outputs/success-metrics-full-p02/result.json` は223 PASS。独立Astra Highのfocused-ar01も39 PASS、
full-ar02も223 PASS。failure/error/guard違反は全て0、件数は合算しない。
独立レビューGO、blocking findingなし。Main実効gpt-6.1-sol/xhigh、独立gpt-6-astra/high。

初回self full-p01は、既存mockのpair戻り値更新漏れ1件と、base Pythonからpytestを参照できない5件の
errorを保存した。mockを補正し、既存repository .venvのPythonで解消した。独立full-ar01の同じ
pytest参照エラー5件も保存した。install/download、環境設定変更、既存Evidence上書きはない。
