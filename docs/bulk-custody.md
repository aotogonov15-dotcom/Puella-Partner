# Bulk custodyの有限資源保持と準備失敗の表示

既存のcaller／ExitStackがread custodyを所有する。認可、完全pinの対象、source seal、
TtsService、Native tree owner、Session、AppCloseの責任は変更しない。

## 保持方式

`retain_items`は各ファイルを従来と同じGENERIC_READ／FILE_SHARE_READのみで開き、
Win32 HANDLEを保持する。bulk経路では`open_osfhandle`／`fdopen`へ移管しない。
全祖先のreparse／identity確認とdelete共有拒否、role別hardlink規則を維持する。
各ファイルのhash、size、identity、更新時刻、link数、終了時の再検査を省略しない。
字句名は全件確認し、祖先はtop-downで全HANDLEを取得して`_facts`で実体を確認してから
leafを開く。既存`dependency_path`本体は変更しない。bulk内だけ、同じ祖先の未保持walkを
各ファイルで反復する代わりに、この保持済み祖先とleafの前後検査へ集約する。
deny-deleteだけをreparse不変の証拠にせず、全祖先の実体とleaf最終canonical path一致も確認する。
metadataは同じHANDLEへのFileIdInfo／FileBasicInfo／FileStandardInfo等から得る。
更新時刻の比較形式は従来のUnix nanosecondsを維持する。

読取りはscopeごとの固定上限バッファを順次再利用する。readerはHANDLEのownerではなく、
独立したclose／CRT descriptor／filenoを持たない。重複scopeは別HANDLE・cursor・bufferを
持ち、共有seekや寿命の干渉を作らない。pin対象の重複を暗黙に除去しない。
通常hashは分割読取り。source seal正規化に必要な制御データの連結は、既存の要求長の
範囲内で行い、モデル全体の一括読取りには使わない。

保持HANDLE数とmetadataは依然としてファイル・祖先・scope数に比例する。
「有限化」は定数個のOS HANDLEで済むという意味ではない。
短時間だけ使う既存`_opened`のstream／CRT handoff契約は維持する。

## 失敗と所有権

既知のinvalid handle、hash／metadata不一致、cancel等は、取得済み資源を既存ExitStackで
回収して拒否する。native callの帰還不明、予期しないpending read、close不明では、
同じframe／HANDLEを保持する。close再試行、二重close、正常帰還への読み替えはしない。

Coordinatorはparent custody、asset準備、config custodyを開始前に固定phaseとして公開する。
bulk custodyのUNKNOWNは固定理由を既存publishへ通知してから既存holdへ進む。
publisher自体が失敗してもhold契約は解除しない。例外本文、private path、hash、本文は公開しない。
外側launchの通常例外も固定phase・分類・source lineを返す。これらは診断であり認可ではない。

真に帰還不明の処理を、timeoutだけで安全終了に変える設計ではない。
既存の総起動10秒制限やT0／レビュー／source適用順序を変更しない。
合成custodyのCPU時間は実資産hash・CreateProcess・モデルpreloadを含む総起動時間の証拠ではない。

## 検証範囲

合成8,290件／16,673件以上、重複scope、CRT移管禁止、scopeごとのbuffer上限、
既知失敗時のHANDLE帰還、UNKNOWN時の保持と単回close、読取り・metadataの整合を検証する。
既存のリンク／source差替え・期限・cold import・ログ保護・Native／Qt／Fake回帰は影響範囲を選ぶ。
過去の通常ホスト回帰は再利用し、隔離環境で成立しないNative通信をPASSと扱わない。
実GPU／実モデル／実TTSの起動性能・ABI・音響結果はこのオフライン検証の対象外。

## 合成テスト内の性能計測

計測実装は`tests/test_tts_bulk_custody.py`内に限定する。製品・runner・guardを変更せず、
既存VerificationHostの`run(..., timeout=600)`で合成検証の外側watchdogを設定する。
180秒固定のrunner wrapperと製品の起動10秒は変更しない。通常ホスト実行は別承認である。

`metrics.json`は合成fixture内に保存し、JUnitには要約値だけを残す。結果・ログはGitへ
追加しない。fileごとのpath、HANDLE値、identity、digest、本文は計測データに含めない。
実fileは各14 bytesで、実モデル容量やGPU／TTSの性能を代表しない。

### 時間の境界と集計

- `case/case_total`はfixture生成からpost確認まで。export／JUnit flush／pytest起動は外側。
- `case/fixture`、`case/setup`、`case/work`、`case/post`を分ける。
- `outer`と`overlap`それぞれでadmission（元contextのenter）、body、release（exit）を分ける。
  外側bodyの包括時間は内側scopeを含む。内側時間を外側bodyへ重ねて足さない。
- 各rowの`inclusive_ns`は子呼出し込み、`exclusive_ns`は直接の子の時間を除いたもの。
  合計に使うのは専有時間だけで、正常計測ではその総和が`measured_root_ns`と一致する。
  phaseの専有時間には未分類の製品Python処理と計測処理が残り、純製品CPU時間とはしない。
- 既存`admission_seconds`は診断用prefixを含む旧開始点から外側bodyまで、
  `verification_and_release_seconds`は旧開始点から外側exit帰還までを維持する。
  新しいadmission rowやcompleted進捗書込み込みのwork wallとは境界が異なる。

時計は`perf_counter_ns`で、日時・T0とは独立した経過時間である。scopeの実行threadだけを
集計し、別threadの呼出しは委譲を維持して件数を別記録する。kernel CPU、OS cache／security
filter／guard内部の割合、最終exportは分離計測できずUNKNOWNとする。

### 委譲と計測項目

CreateFileW、GetFileInformationByHandleEx、GetFinalPathNameByHandleW、ReadFile、CloseHandleを
既存guardのcallableへ一度だけ委譲する。argtypes／restype、戻り値・例外を転送する。
Snapshot／祖先facts／content検証／reader／hash create・update・digestは包括・専有を区別する。
Native rowはguard／FFI／待機を含むcallableのwall時間であり、Win32 kernel単体時間ではない。
Native観測範囲は既存`paths._kernel32`の列挙したcallableである。fixture生成などの
Python file I/Oや他のDLL呼出しを網羅するtraceではなく、欠落rowをOS I/Oなしとは読まない。

ReadFileの要求byte、成功時の返却byte、hash投入byteを別記録する。要求byteをdisk読取り量と
呼ばない。`python_exceptions`はPython例外の件数であり、全OS失敗の件数ではない。
例外の伝播を各入れ子rowで観測するため、row間の例外件数を合計して独立した失敗数としない。
非該当byte欄はNOT_APPLICABLE、時計／観測失敗はUNKNOWNとし、未測定を0で補わない。
件数の計上自体が失敗した場合は件数・欠落rowの意味もUNKNOWNとする。
COUNT_ONLY対照には時間を付与しない。単回close、未返却集合空、CRT移管試行0の検査は維持する。

所有件数の追跡、Proxy dispatch、lease追跡、固定間隔の進捗JSON書込みを区別する。
計時のために元処理を再実行せず、計測故障でも元処理の結果／cleanupを置換しない。
保持contextの寿命をAPI呼出しstackと混同せず、元enterとexitを各一度呼ぶ。

### 計測負荷の対照と限界

同じguard内で、no-op直接呼出し／件数のみ／計時／Native形式Proxy／時計pairの小規模対照と、
別のfresh 16-file集合を使うCOUNT→TIMED→TIMED→COUNT対照を記録する。
これらにはcache・負荷・順序の影響が残る。純Native workloadの計測overheadはUNKNOWNであり、
対照差を大規模実測から差し引いた「補正済み起動時間」は作らない。
新しい大規模測定は計測有効の値として示し、過去の値への速度改善主張に使わない。
