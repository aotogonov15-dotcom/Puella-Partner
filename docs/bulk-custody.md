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
