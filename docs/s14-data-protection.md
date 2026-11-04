# S14 データ保護・バックアップ・復元

基準 main: 71396d5e1898af2fea7196244245fc57fae376af。2026-11-04。
現行開発運用方針、採用済み2026-11-02製品仕様補遺、S0、S12/S13を基準とする。

## 通常GUIでの使い方

1. 会話・保存を完了し、音声を無効にして終了を確認する。キャラクターの未保存変更は先に保存する。
2. 「バックアップ・復元」から「新しくバックアップ」を選び、未作成のフォルダー名を指定する。
3. 成功はコピー完了だけでなく、形式・全ファイルのSHA256・DB/JSON整合性の検査後に表示する。
4. 「バックアップを検証」で、保管後や別媒体へコピーしたフォルダーを検査できる。
5. 復元は「新しい保存先に復元」から未作成の別フォルダーへ行う。現在の保存先の上書き・結合はしない。
6. 復元後は現在のアプリを終了し、再起動時に復元先を選択する。
   起動画面にも「バックアップから復元」があり、元DBが利用できない場合でも新しい保存先を復元して開ける。

未送信入力、未保存のGUI設定やキャラクター編集はバックアップに含まれない。
未保存完成返答や保存結果が未決着の状態では操作を開始できない。
設定・会話・キャラクター切替は処理中に受け付けない。バックアップ途中のStopで成功を偽装せず、処理担当の帰還を待つ。
終了要求が来ても、同じ保存担当の接続と排他は処理が完了するまで保持する。
時間がかかる場合の「終了未確認」と、実際のthread/接続終了を区別する。

## 保存形式と対象

バックアップformat 1は、manifest.json と data/ からなる一式のフォルダーである。
manifestには保存先識別、形式version、作成時刻、全ファイルの相対path・byte数・SHA256、除外項目を記録する。

- data/normal-chat.json
- data/conversations/conversations.sqlite3（会話と記憶メモ）
- data/characters/*.json
- data/settings.json、data/selection.json（存在する場合）
- data/usage/*.json（存在する場合）

ファイルの存在しないoptional項目を、別の利用者設定から補わない。
キャラクター設定内の外部asset参照は文字列として保持するが、参照先のモデル・音声等は同梱しない。
APIキー、起動中の有料接続同意、生成音声cache、lock/tmp、旧Recovery/旧backup/sandbox、その他の未知ファイルは対象外。
自動バックアップ、暗号化、クラウド転送、選択取込み、複数保存先の結合は行わない。
バックアップは機密な会話と設定を含むため、アクセスできる人と保存媒体を本人が管理する。
同じディスクだけでは故障・誤削除に備えられない。検証済み一式を別媒体にも保管する。

既存StorageWorkerの所有権を保持し、未決着書込みなし・トランザクションなし・DELETE journal・sidecarなしを確認して、静止したDBをコピーする。
DBを含めた全ファイルの固定hashを先に取得し、既存ファイルへ上書きできないxbでbyte列をコピーする。
コピー後のhash・read-only schema/domain検証と元ファイル集合/hashの再照合までを同じ保存担当の操作として実行する。
出力先をSQLiteの書込み接続で開かないため、途中で別の既存DBや付随ファイルへ差し替えられても、そのDBを書き換える入口を持たない。
正式な会話/メモID・本文だけでなく、snapshot時点のDB byte列と暗黙ROWIDも保持する。
単一所有者と書込み静止の契約を外して、任意の稼働中DBを単純コピーする機能ではない。
参照: [SQLite公式のtransaction中コピーに関する注意](https://www.sqlite.org/howtocorrupt.html#_backup_or_restore_while_a_transaction_is_active)。
補助JSONはコピー前後のファイル集合・hashを比較する。通常GUIからの変更はidle/busy境界で停止する。
コピー先を全検証してからmanifestを最後に公開し、公開後も再検証する。
バックアップ元の会話や記憶本文を変更せず、LLM/TTS/旧Recoveryを呼ばない。

## 復元と失敗時の保全

元バックアップをread-onlyで検証し、固定したmanifestと各ファイルのhashを使って新しい保存先へコピーする。
新しい保存先も全ファイル・DB/JSONを検査し、元を再照合してからnormal-chat markerを最後に公開する。
既にある出力先、現在保存先と包含関係にある出力先、リンク/reparse/hardlink、相対path逸脱やcase衝突は拒否する。
途中失敗した新規フォルダーは削除せず残す。公開前には完了印がないため、有効なバックアップ/通常保存先として開けない。
完了印公開以降の確認に失敗した場合はUNKNOWNであり、成功にも単なる「未保存」にも読み替えない。
出力を確認せず自動再実行・上書き・初期化しない。元の保存先/バックアップは維持する。

復元前にNormalStore.openを呼ばない。起動によるPENDING裁定、記憶DDL追加、選択保存、catalog同期を検証の副作用にしない。
SQLiteヘッダ、store identity、exact DDL、migration情報、全integrity/FK/base domain、全キャラのmemory domain、
profile/settings/selection/usage JSONを検査する。未知schema/DDL、破損、sidecar、未決着DB turnを拒否する。
sourceは可変なlive storeとしてではなく、hashで固定したartifactとして扱う。
各copy byte・コピー先validator・source再照合により、途中変更から混在した復元を成功扱いにしない。
sourceへの別mutexは作らず、起動画面のthreadへ新たなNative解放責任を増やさない。

保存済みusageのpending/unknownは、料金0や成功として捨てず原文のまま保護する。
復元後の既存UsageLedgerはpendingを未確認/中断として表示する。DB turnのPENDING拒否とは別の契約である。

## DB互換性

| 対象 | S14での扱い |
| --- | --- |
| 通常経路base schema 2 + S12 memory version 1 | 全件検証して復元 |
| 記憶tableが両方ない旧通常schema 2 | read-only検証して復元。次回通常起動で復元コピーだけに記憶構造を追加 |
| 記憶table片方欠落・metadata/行不正 | 拒否。空の記憶へ置換しない |
| DB v1、未知の新version/DDL、旧経路・S1 sandbox | 自動変換せず拒否 |
| S12以前のアプリでS12以後のDBを開く | 追加tableをschema driftとして拒否する既存仕様を維持 |

DB user_versionは2のまま、memory metadata内のversionは1である。
旧アプリ向けのdowngrade/完全変換は提供しない。Gitを戻すだけでDB形式は戻らない。
旧版を再利用する場合は、対応する旧保存先・旧バックアップを別途保持する。
このTaskは合成データでの検証であり、実ユーザーデータの移行・復元は実施していない。

## 対応上限と残る制約

全対象100,000 files、DB 2 GiB、合計4 GiB、manifest 32 MiBを上限とする。
上限では切り捨てず拒否する。個別JSONにも既存validator由来の上限がある。
大規模DBでの実測、外部媒体・NAS/クラウド同期・電源断・実ディスク故障は未検証。
file fsyncと読み戻しを実行するが、媒体の物理耐久性や電源断時の保存保証そのものは証明しない。
hashは破損/変更検知であり、署名や出所の真正性を保証しない。信頼できるバックアップだけを選択する。
Qtクラッシュ原因未特定範囲と、旧Native終了UNKNOWNを解消したとは扱わない。
実API/キー/GPU/TTS・環境変更なし。RealTTS NO-GO、GPU診断UNKNOWN、SilentCipher許諾UNKNOWN、
旧Native READY保留、その他CLOSED、Irodori/upstream read-onlyを維持する。

## 検証

対象core、GUI一式操作・復元後再起動、保存担当の待機/終了、破損/非対応/リンク/競合/途中失敗、
関連会話・記憶・設定・保存回帰を合成データで検証する。
主担当の自己レビューと、別コンテキストAstra / Very High独立レビューを区別する。
最終件数とレビュー・修正・再検証はS14完了報告およびこのworktreeのoutputsに記録する。

## 独立レビューで修正した出力処理

初期のConnection.backup出力には、空ファイル作成とSQLite再openの間の差替えで、別の既存DBへ書き込むP1反例があった。
後検査のpartial判定では既存データを保護できないため、ファイル/親directoryの3反例を修正前FAILとして保持した。
検討したVACUUM INTOは既存非空DBを拒否したが、差し込まれた出力sidecarを削除する反例があり採用しなかった。
最終方式は上記の静止確認と非上書きbyte copyであり、出力SQLite書込み接続・ATTACH・VACUUM・新しいNative所有者を追加しない。
反例修正・回帰・独立再レビューの最終結果は完了報告に記録する。

最終主担当検証: core 72件＋通常GUI/保存/会話/記憶/設定/使用量の関連320件、重複なし392件PASS。
WindowsのFake通常GUIで入口・対象説明・操作ボタンの表示と終了(exit 0)を確認。一式操作は実Qt controls＋合成ファイルの対象テストで確認した。
独立レビューの指摘修正後の判定は最終完了報告とoutputs/astra-s14-review-20261104に保持する。
