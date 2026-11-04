# S22 最新MAIN／SUB構成の限定実API試験準備

2026-11-05。基準main：`fc614e065f124ecf46f07128bb5729a8e4eb6d7a`。
**準備は完了、実通信は別承認待ち**とする。今回の実API POST・実キー取得／使用・
有料接続有効化・GPU／実TTS実行は0件。環境変更は行っていない。

## 試験の目的と最小範囲

通常GUIで、現在のMAIN／SUB・メモ・明示過去参照・履歴分離を3要求で確認する。
既存S7のストリーミング／停止、S13の記憶品質、S21のWindows一連確認を再利用する。
今回、停止試験やバックアップ一式を再実施する必要はない。

| 要求 | 送信文脈 | 期待結果 |
| --- | --- | --- |
| 1 MAIN | 登録メモ1件、成功履歴0、過去参照0。合成の星見会の集合場所を「北門広場」と共有する固定入力 | 完成返答が集合場所を北門広場と答える |
| 2 空のSUB | 同じキャラのメモ1件、通常履歴0。GUIで要求1のMAIN往復だけを検索・出典確認・次回参照へ明示適用。SUBだけの合言葉「藍色の風鈴」を含む固定入力 | 飲み物「温かいほうじ茶」、集合場所「北門広場」、SUB合言葉を区別して答える |
| 3 MAINへ戻る | 同じメモ1件、MAIN要求1の成功往復1件、過去参照0。SUB合言葉そのものを含めない固定入力 | 集合場所・飲み物を答え、SUB合言葉は「不明」。SUB本文・合言葉が要求本文に含まれない |

MAINからSUBへの明示参照と、SUBからMAINへの自動混入防止は別の条件なので、3要求が必要となる。
キャラ設定・メモ・3入力の全文、IDs、対象パス、上限、停止条件は固定計画JSONに収録する。
古い実試験の回答・実データをコピーして種履歴にしない。
要求2の参照と要求3の履歴は、**今回の要求1が保存したSUCCEEDED往復そのもの**から導出する。
要求1の回答は事前には未知であり、捏造した固定回答や手編集した代替文を送らない。

## 実行場所と固定成果物

- 準備／実行worktree：`C:\Users\aotog\.codex\worktrees\puella-s22-main-sub-trial-prep\Puella-Partner`
- branch：`codex/s22-main-sub-trial-prep`。実行SHAは今回の修正・レビューを含む最終local commitを使う。
  main専用worktreeは基準SHAのまま保持し、そこから新修正SHAを名乗って起動しない。
- 使用する既存Python：`C:\onseiAi\Puella-Partner\.venv\Scripts\python.exe`
- 保存先：`C:\Users\aotog\.codex\worktrees\puella-s22-main-sub-trial-prep\Puella-Partner\outputs\s22-main-sub-live-20261105-once`
- データ保存先はその下の `PuellaPartner`。MAIN／SUB・合成キャラ1名・メモ1件を準備済み、turnとprovider usageは0。
- 計画・補助：`outputs/s22-main-sub-preflight-20261105/`。
  `live-plan.json`、`fixture-manifest.json`、`audit.py`、`step1-expected.json`、
  `offline-result.json`、生成／固定補助を保持する。
- 最終commit後に `freeze.py` で実行SHA・パス・companion hashを固定する。
  自己参照を避け、最終計画SHA256はTask完了報告と計画ファイルで照合する。
  commit後も製品差分や計画を無断変更して実行しない。

通常入口はそのworktreeをCWDとする、絶対Pythonパスの `-B -m app.normal --data-dir <固定データ保存先> --mode openai`。
通常GUI／SessionRuntimeをそのまま使い、新たな実通信gateや限定operatorは追加しない。
起動だけではCLOSEDで、明示有効化とSendまではキー取得もPOSTも行わない。
explicit data-dirによりアプリ全体の起動履歴の更新・実保存先の自動選択を避ける。

## 上限・料金・資格情報

候補は `gpt-4.1-mini`、`https://api.openai.com/v1/responses`。
最大3 POST、各256出力tokens、入力8192 bytes、read10秒／要求総期限30秒、
同一processの要求上限3。自動再送・fallback・追加API・試行枠再利用・途中の再起動は禁止する。

公式モデルページを2026-11-05に検索・取得した。
入力USD0.40、cached入力USD0.10、出力USD1.60／100万tokens。
Responses／streaming対応の記載を確認した。Deprecatedで、公式終了予定は2027-01-14。
Project権限・既存キーの有効性・課金先は公開文書からは確認できない。
実行日にも提供状況・料金を確認し、利用不可なら停止する。無断のモデル変更はしない。

1要求10240入力tokensを仮定すると、3 × (10240 × 0.40 + 256 × 1.60) / 1000000
= **USD0.0135168**。入力bytes上限と余裕を用いた保守的な計画値であり、
token実測・数学的な請求上限ではない。USD0.05もAPI請求額を強制停止するhard capではない。
オフライン3要求の比較用に再整形したJSONの参考サイズは1523／2101／1890 UTF-8 bytesで、
短い合成応答では文脈省略なしだった。実回答によって後続の量は変わるため、送信前auditで再確認する。
実回答が2048 bytesを超えたり、必要な参照／履歴が省略されたりする場合は残りを中止する。

資格情報は既存 `HKCU\Environment\OPENAI_API_KEY` の要求ごとの参照を再利用する候補。
値の取得・照合・表示は今回行っていない。
過去の成功と本人による変更なし確認を根拠にするが、現在のキーとProjectの技術的な再照合ではない。
実行承認時に継続性と課金先の重要な疑義がないことを確認する。
追加確認API・キー新規発行・値の転記／ログ／Git記録は行わない。

参照：[公式モデル・単価](https://developers.openai.com/api/docs/models/gpt-4.1-mini)、
[公式deprecations](https://developers.openai.com/api/docs/deprecations)。

## 操作・停止・観測

1. CLOSED中に、実行SHA、計画・companion hash、既存Python、固定保存先と初期fixture、
   プロフィール・メモ・設定・会話IDを照合する。最初の有効化後はキャラ／メモ／設定を編集しない。
2. 各要求の前にCLOSEDを確認し、会話を選び、要求2だけMAIN参照を適用する。
   新しいスクリーンショットと入力値の読戻しで、対象・出典・参照数・全文を確認する。
   `audit.py --step N --save-preview` でread-only照合し、hash／件数を確認する。
   本文を標準出力に出さず、承認した合成文脈のpreviewだけをignored outputsへ保存する。
3. 別途承認後に、その要求の有料接続を明示有効化し、30秒以内にSendを1回だけ行う。
   要求間の準備をCLOSEDで行うため、有料有効化は最大3回、キー取得は最大3回とする。
   通常のセッション要求上限は同じprocess全体で3のまま。再有効化で予算枠をリセットしない。
4. 次へ進む前に、完成保存、回答品質、provider usage1件、GUI idle、既存経路の通信・資格情報終了を確認する。
   保存済みpersona/context digestとaudit previewを照合し、有料接続を無効化してCLOSEDを確認する。
5. 共通T0は最初の有料有効化の単調時計時刻。再有効化・切替でリセットしない。
   全体手動期限600秒、T0+540秒までに最終終了を開始する。各要求の期限は30秒。
   期限・取消要求と物理的な資源終了は別に記録する。
6. 最後または異常時はStop／CLOSED／GUI終了を行い、process終了、DB整合性、未決着0、
   保存行とusage、元プロフィール・メモの不変を確認する。

SHA・hash・パス・入力・会話・出典・設定の不一致、操作不明、品質FAIL／UNKNOWN、
非SUCCEEDED、usage不明、保存／通信／資格情報／終了の異常・UNKNOWN、
費用や課金先の疑義、計画input token仮定の超過、期限到達があれば残りを送らない。
完成した返答の保存成功と品質合格は別判定で、品質FAILでも成功保存本文を勝手に消さない。
失敗・結果不明の枠は再利用しない。

実TLS本文・正確なRegistry取得回数の独立計測は行う計画ではない。
実行時は通常経路・audit・DB digest・GUI・usage・process終了という証拠と、その限界を明記する。
usage参考料金を確定請求額と扱わず、process exitで旧Native／GPU UNKNOWNを解決したとしない。

## 今回必要だった小修正と検証

初期保存先ロードとwindow構築が並行する通常entryでは、route完了時の空欄判定が送信ボタンを閉じ、
入力変更で再評価しなかった。別のrender操作を起こすまでFake／HTTP模擬の初回送信ができない。
既存fixtureはロード完了後にwindowを構築するため、この順序を見逃していた。

既存の送信predicateをhelperへまとめ、route完了・通常render・入力変更から再評価する。
controller、通信、資格情報、SessionRuntime、DB schema、保存・終了の責任は変更しない。
実行SHAは基準mainではなく、**この小修正を含むS22最終commit**になる。

- 最終対象回帰 **72 PASS**：新規6件＋S18遷移・S16会話GUI関連。
  旧S21コードを隔離processへ読み込む反例ではFake／HTTP模擬が期待どおり2 FAIL、OpenAI CLOSEDはPASS。
- 固定3要求のQt offscreen＋模擬HTTP journeyがPASS。履歴0/0/1、メモ各1、参照0/1/0、省略0、
  実fixture HTTP本文・DB persona/context hash一致、模擬usage3件、stream／DB／音声管理終了、
  CLOSED、禁止I/O試行0を確認した。
- 誤ったstep、変更したメモ、変更した会話roleを拒否する3つの合成反例もPASS。
  実API用fixture初期5ファイルのhashは不変、turn0件のまま。
- 途中の試験補助では状態名をloadingと誤記し、反例のwindow構築順序も当初不適切だった。
  実際のstarting／通常entry順序へ直して再確認し、製品の不具合と区別した。
- 新しいWindows目視検証や実LLMの意味理解は今回のmock PASSに含まない。
  S21のWindows確認は再利用し、このUI修正自体はQt offscreenと局所回帰で検証した。
- Astra／Very High指定の別コンテキストread-onlyレビューで、製品の局所修正はGO・blockingなし。
  計画の本文stdout、共通T0、DB会話metadata、Python絶対パスを指摘に従って明確化した。
  最終SHA・hash固定後の整合確認も行う。実backend identityは独立確認していない。

## 別途必要な承認と残件

実行には、最終実行SHA・計画SHA256・保存先と固定送信内容を対象に、
最大3 POST、最大3回の明示有料有効化、既存HKCUキー最大3回取得・メモリ内使用、
各token／byte／期限、USD0.05がhard capでないこと、停止・UNKNOWN条件への明示承認が必要となる。
モデル権限が未確認の場合に、初回承認済みPOSTを実確認にも使うかも承認で明確にする。
現時点では一切実行しない。

Qt原因未特定、HTTP Native構築失敗等の終了UNKNOWN、旧版DB非互換、実データ／媒体障害／長期運用は残る。
RealTTS NO-GO、GPU診断UNKNOWN、SilentCipher許諾UNKNOWN、旧Native READY保留、
その他CLOSEDとupstream read-onlyは維持する。main統合・push・削除・実データ操作は行わない。
