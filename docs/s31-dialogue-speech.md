# S31 通常GUIの全文保存とセリフ音声連携

2026-11-20。基準mainは `e93066df2c9bd2c41a4f8f03eca14fc05a11aefc`。
通常入口 `app.normal` の送信形式と、全文表示・保存から音声抽出までをオフラインで検証する。
S22のMAIN／SUB文脈とS30の通常音声経路を接続する変更であり、実通信・実TTSの新しい許可ではない。

## 形式と処理

通常リクエストでは、既存のキャラクター設定全文の後ろへ次の形式指示を加える。

- キャラクター自身が声に出すセリフは `「…」`。
- 描写・動作・心の声は括弧の外。他者の発話・引用は、セリフを閉じてから独立した `『…』` に書く。
- 引用の後でセリフを続けるときは新しい `「…」` を開く。括弧は入れ子にせず、語句の強調にも使わない。

プロフィールの原文・保存ファイルを変更せず、口調・性格・記憶・会話文脈の使用を維持する。
形式指示も送信時のpersona、入力byte予算、初期保存のpersona hashに含める。
通常の成功履歴は抽出前の全文を使用し、MAINとSUBの履歴分離・メモの適用範囲は変えない。
上限付近では追加指示の分だけ既存規則による履歴・メモの省略や送信保留が起こり得る。

画面はdeltaの全文を暫定表示し、正常完了時のcanonical全文をSQLiteへ保存する。
音声observerは閉じたセリフ区間だけを既存chunkerへ渡し、生成・再生順を維持する。
全文完了やSQLiteの終端commitを待つ方式への変更ではなく、S8の逐次音声契約を保つ。
セリフ内の句読点による既存の音声chunk分割も維持する。

| 応答の状態 | 保存・表示 | 音声 |
| --- | --- | --- |
| 複数セリフ、描写混在、任意のdelta分割 | canonical全文 | 閉じたセリフを順に処理 |
| 括弧なし、空のセリフ | canonical全文 | なし。描写へのfallbackなし |
| `『…』` の引用 | canonical全文 | 引用内の `「…」` も読み上げない |
| セリフの入れ子、引用の交差・深い入れ子、孤立した閉じ括弧 | canonical全文 | 曖昧になった位置以降の抽出を停止し警告 |
| 閉じていない末尾 | canonical全文 | 未完区間を捨て、先に閉じた区間だけ |
| deltaなしで完成本文のみ | canonical全文 | 同じ抽出を一度だけ適用 |
| delta累積とcanonicalが不一致 | canonical全文 | 当該返答の音声を取消。差し替え本文の再音声化なし |
| 保存失敗 | 完成全文を未保存欄に保持 | 保存再試行でHTTP・音声を重複実行しない |

構文だけで話者の意味は判定しない。他者の発言をLLMがトップレベルの `「…」` に置く等、
指示に違反した意味上の誤分類は残る。引用混在対策後の実LLM再受入結果は後述する。
既定のHTTP模擬応答は入力を反射する試験用fixtureであり、話者判定の品質証拠ではない。
不一致や後半の記法崩れが判明する前に再生済みのセリフを取り消すことはできない。

## 所有権と切替

DB schema、保存担当、非同期終了担当、worker／playerの所有権は変更しない。
MAIN／SUB切替では既存の全音声取消とgeneration照合を使い、古い応答・生成結果を無効化する。
明示取消時には古い記法警告もクリアする。旧HTTP workerの物理帰還後に会話選択を完了する。
旧writerやplayerが保持するWAVは参照帰還まで残し、帰還後に既存担当が削除する。
新しい音声の再生は旧playerのsource解放後とする。

## オフライン受入

[通常GUI受入](../tests/test_s31_dialogue_gui.py)は実際の `NormalWindow` の送信・音声・
MAIN／SUB選択・メモ編集・再保存・終了ボタンを操作するQt offscreen試験。
保存先は試験ごとの隔離SQLite、HTTP/h11にはメモリ内SSEを接続し、
音声の生成・出力leafをFakeにする。実ネットワーク・資格情報取得を拒否するfixtureを使用する。

- 1文字deltaと37 byte以下のHTTP readで、複数セリフ・無括弧・空・未閉・入れ子・孤立閉じ・引用内発話を検証。
- 開き括弧の途中でHTTPを保持し、暫定全文が見える一方で生成0、DBはPENDINGであることを確認。
- canonical-onlyとcanonical差し替えを確認。差し替えでは正本全文を保存し、旧source解放までWAVを保持。
- MAINの旧HTTP readと音声writer／playerを保持してSUBへ移動。旧finalと新workerへの旧generationイベントを注入し、
  全文・音声・履歴の混入がないこと、旧WAVの保持と削除、新再生の待機を確認。
- 同じキャラの設定・共有メモとMAIN→SUB→MAINの成功履歴0/0/1を、実際にシリアライズしたHTTP本文で照合。
- 終端保存失敗では全文保持・切替拒否・保存retryを確認。再送や二重音声化はない。
- 終了後、同じ保存先を新しいcontroller／GUIで開き、全文復元、音声・API OFF、自動生成0を確認。
  再開検証は同一テストプロセス内。Windowsの手動目視や実出音の試験ではない。

S30既存受入も回帰実行し、通常の `_QtPlayer → AudioPlayer` とFake出力で、
PCM／media選択・保存後停止・WAV解放・再開の契約を維持する。
S31初回の切替2件は、試験が保持したHTTP readを解放せず切替完了を待ったため失敗した。
fixtureを修正し、物理帰還前はMAINのままであることを明示的にassertした。製品timeoutを延長していない。

## 検証結果とレビュー

- 修正後の最終関連回帰 **202 PASS**。S31 GUI **17件**、[要求上限とhash](../tests/test_s31_request.py) **3件**、
  S8音声・controller・integration・window、通常entry/controller、S12記憶、S13、S16会話と記憶scope、S22、S30を含む。
- 別の広域回帰は **296 PASS / 6 FAIL**。S9/S10音声・worker、S7 controller/session、通常window、
  Responses／HTTPの回帰はPASS。失敗は旧 `tests/test_s7_entry.py` の6件に限られる。
  基準SHAのtracked-only archiveで同じ6件を無改変実行し、5件の25秒timeoutとliveのstartup AssertionErrorを全件再現した。
  旧probeの保存先QMessageBox差替えが現LaunchDialogへ作用しないこと、未送信draftを残したclose確認への未応答、
  初期MAIN自動作成の前提が原因。後続の入力前send-readiness assertionもS22と不一致。
  S31以前のprobe課題として残し、製品やtimeoutを変更して成功扱いにしない。
  診断は `outputs/s31-baseline-audit/baseline-summary.json` と `baseline-junit.xml`（Git管理外）へ保存した。
- Astra / xhighの独立レビューは修正後 **GO、blocking 0**。初回は引用の交差後の誤抽出（P1）と
  Fake経路の形式指示追加後の256 KiBチェック欠落（P2）を再現。両方を修正し、GUI・局所反例を追加した。
  独立再検証はS31/S8 **63 PASS**、短い括弧列19,531通りを一括／1文字deltaで照合した
  **39,062比較PASS**、Fake／HTTPのpersona上限ちょうど・1 byte超 **4/4 PASS**。
- `git diff --check` と新規文書のローカルリンク確認はPASS。全件テストは未実施。

最終関連回帰の再現コマンド（既存Pythonのみ、保存先は新規の専用pathにする）：

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_s31_dialogue_gui.py tests/test_s31_request.py tests/test_s8_audio.py tests/test_s8_controller.py tests/test_s8_integration.py tests/test_s8_window.py tests/test_normal_entry.py tests/test_normal_controller.py tests/test_s12_memory_controller.py tests/test_s13_memory_practicality.py tests/test_s16_conversation_gui.py tests/test_s16_memory_scopes.py tests/test_s22_send_readiness.py tests/test_s30_normal_playback.py -q -p no:cacheprovider --basetemp outputs/s31-final-regression
```

実装担当は `gpt-6.2-sol / xhigh`、独立レビュー担当は `gpt-6.2-astra / xhigh` を指定した別コンテキスト。
主担当の実Model/Effortおよびbackend identityは取得できず未確認。
開始時の共有週間Usageは17%、完了準備時は19%。Task単独のtoken消費量・占有率ではない。
Git開始時はmain／origin/main／HEADが上記基準SHAで一致し、差分・untrackedなし、正規originでPASS。
作業branchは `codex/s31-dialogue-speech`。実装・テスト・文書だけをlocal commitし、統合操作は別判断とする。
S31の変更と受入は統合候補GO。上記既存S7の6失敗は未解消であり、全回帰greenという判定ではない。

## 実LLMの限定試験の当初案

目的は形式追従とキャラクター・文脈の品質確認。機械的な抽出・保存・所有権は上記オフライン試験で確認する。
合成プロフィールとメモ、専用保存先、Fake音声を用い、**最大3 POST、再試行0**を提案する。
MAINで描写と複数セリフ、空SUBで共有メモと引用、MAINへ戻って前回文脈の継続を各1回確認する。

合格基準は、設定した口調・性格とメモの維持、自分の発話だけが `「…」`、
他者引用が `『…』`、描写が外側にあること、GUI／SQLiteの全文一致、
抽出された発話とFake生成入力の一致・順序、SUB本文のMAIN要求への非混入、正常終了。
失敗・形式不正・保存や終了のUNKNOWNがあれば残りを止め、保存した全文を勝手に変更しない。
実行する場合はモデルの提供状況・料金、対象SHA、固定入力、token／byte／期限、費用、
既存資格情報の利用範囲を別承認前に具体化する。

## 限定受入での引用混在と対策

旧形式指示での限定受入は MAIN 1件目がPASS、SUB 2件目が会話品質FAIL（形式）、
MAIN 3件目は計画に従ってNOT_RUN。正式判定と原証拠は `outputs/s31-llm-20261120-once` に保全した。
SUBの自分のセリフに語句の強調と他者引用の `『…』` が入り、既存の音声抽出は最初の入れ子で停止した。
旧指示には他者引用と入れ子禁止の規定があった。引用の前でセリフを閉じる位置、引用後に開き直す位置、
強調用の括弧を避けることを明示し、書式例を加えた。抽出と保存の実装、旧試験の形式判定は変更していない。

原SQLiteを読み取り専用で開き、2件の確定全文を模擬HTTPの1文字deltaで通常GUIに再投入した。
両件とも画面と隔離SQLiteに全文が一致した。MAINは旧記録と順序が一致するFake音声4チャンクを生成し、
SUBは記法警告を表示しFake音声を生成しなかった。適切に分離した合成例では引用を挟んだ2つのセリフだけを順に再生した。
改訂指示での限定再受入も、MAIN 1件目はPASS、SUB 2件目は会話品質FAIL（形式）、MAIN 3件目はNOT_RUN。
SUBは共有メモと固有情報を反映し、他者の引用を独立させた。本人の発話には発話の括弧がなかった。
確定返答・画面・SQLiteの全文は一致し、Fake音声は0件だった。この再受入の証拠は
`outputs/s31-llm-20261120-quote-reaccept` に保全した。初回と再受入の正式判定はそれぞれ維持する。

## 返答形式の再評価

| 候補 | 利点 | 欠点・リスク |
| --- | --- | --- |
| 現行の括弧指示を再調整 | 既存のGUI、履歴、逐次音声にそのまま接続できる | 2回のSUBで違う記法違反が起きた。発話の括弧が付くかは引き続き生成側に依存する |
| 括弧なしの文をヒューリスティックで話者判定 | 返答の形式を保ったまま読み上げ候補を拾える | 発話と描写・引用の境界を推測するため、既存の安全契約に抵触し得る。日本語の表現ごとに例外が増える |
| 本文と音声用の別フィールドを生成 | 表示用の文章を自由に書ける | 別々の生成内容がずれたり、引用を音声欄に複写したりする。本文と音声の対応を追加検証する必要がある |
| 順序付きの型付き区間を1回で生成 | 各区間の本文を一度だけ持ち、順序と役割を明示できる。括弧はアプリ側で描画できる | JSONの枠が出力予算を使う。役割ラベルの意味上の誤りは残り、確定・表示・音声の接続設計が要る |

採用した方式は OpenAI Responses の [Structured Outputs](https://developers.openai.com/api/docs/guides/structured-outputs) で
`segments` を順序付きの配列として制約する方式。`speech`、`narration`、`quote` と本文だけを各要素に持たせる。
キャラクター設定・メモ・会話履歴の本文と適用範囲は現行を使う。厳格なschemaは構造を制約する。
モデルが `speech` と分類した発言の実際の話者や、口調・記憶の正確さは別途評価する。

[区間検証と描画](../app/llm/structured_reply.py)は、1つの確定JSON文書を全体検証してから、
文章を元の順序でレンダリングし、`speech` の本文だけを順に返す。発話・引用の区切りを表示時に加える。
表示用テキストを音声入力として再解析しない。描写・引用のみは正当な無音応答とする。
表示の役割記号をレンダラ専用とし、本文中の
`「」『』` は全区間で拒否する。役割を誤認する表示や区間境界をまたぐ括弧を作らない。原文にこれらの記号を
含む入れ子の引用を逐語保持する要件が生じた場合は、役割が見分けられる表示方法を別途決める。
未知の役割、重複キー、不完全な文書、役割記号の混入などがあれば区間全体を採用しない。
deltaと確定本文が異なるときは検証済みの確定本文を保存し、音声は0件とする。
[模擬Responses回帰](../tests/test_s31_structured_reply_probe.py)は1文字delta、確定のみ、確定差し替え、バイト上限を含む。

両試験の原SQLiteを読み取り専用で開き、保存済みの4返答を現行GUIへ再投入した。全件の表示・隔離SQLiteで
全文が一致し、初回MAINは4音声区間、再受入MAINは3区間で、それぞれ当時の音声入力と順序が一致した。
初回SUBは警告あり・音声0件、再受入SUBは警告なし・音声0件。試作に同じ4返答を渡すと構造化形式としては
全件拒否した。正式判定・原証拠は保持し、検証記録に会話本文は転記していない。

### 通常GUIに接続した構造化モード

LLM設定の「構造化返答を使う（HTTP接続）」を保存して有効にする。既定と旧設定はOFF。
HTTP模擬と通常OpenAI送信で適用し、ローカルFakeは従来の返答形式を使う。
モードは要求時に固定し、初期保存の文脈hashに入れる。ON/OFF切替、設定保存後の接続再同意、
バックアップ・復元、平文で保存済みの履歴の読み込みには既存の担当を使う。

HTTPでは固定の `text.format` だけを許可し、スキーマも入力byte予算に含める。
既存のエンドポイント、権限、単回送信、期限、再送禁止を使う。Responsesの確定出力は、必要に応じて
推論メタデータを伴う単一のassistantメッセージ・単一の `output_text` を受け付ける。
メッセージ・contentの位置と確定イベントの整合を確認する。明示的な拒否や確定イベント同士の矛盾は失敗扱いとする。
暫定JSONは生成worker内に保持し、画面や音声には公開しない。

全区間の検証後にレンダリングした全文をGUI、SQLite、次回の成功履歴で共用する。
Qtのプレーンテキスト表示と正本を一致させるため、CRLF・CR・Unicodeの行／段落区切りをLFへ、
ノーブレークスペースを通常の空白へそろえる。段落境界を作る特殊文字と文字方向の埋め込み・上書き・分離の制御記号は拒否する。
音声は検証後の `speech` だけを従来のchunkerへ渡す。音声変換の上限に当たった場合はその返答の音声だけを
取り消し、正本と後続の音声処理を維持する。確定後の保存リトライでLLMや音声を再実行しない。

不正・未完・拒否の原応答は生成worker外へ渡さず、本文をファイルやログに残さない。
既存のSQLiteに `FAILED`、空のassistant本文と既存の理由コード（結果不正、未完、その他プロバイダーエラー）を
保存する。画面には本文を含まないエラー理由を表示する。取得済みの利用量は既存usage記録で確認できる。
この選択により、診断は分類と使用量までとなる。原応答の精査が必要な場合は、内容と保存範囲を承認した隔離試験で扱う。

[通常GUIのオフライン回帰](../tests/test_s31_structured_gui.py)は模擬HTTP・隔離SQLite・Fake音声で、
確定前の無音、全文と音声順、失敗理由と本文非公開、切替や取消時の後着拒否、WAV解放と物理終了を確認する。
既存のMAIN／SUB履歴分離、共有メモ、キャラクター指示、復元、平文モードの逐次音声も回帰対象。
旧実験器の `test_bounded_responses_transport.py` は14件PASS、17件セットアップエラーを再現した。
`gpt-5-mini` 用容量情報は2026-11-19 00:00 UTCに失効しており、旧実験器のfixtureが要求前に拒否される。
この試験器の時限条件は保持しており、通常GUIのResponses／HTTPの回帰は別に実行した。
旧製品結合の `test_normal_chat_integration.py` の12件PASS・8件FAILも変更前の `441171f` の隔離コピーで再現した。
対象は旧SDK／sealed transportの容量失効と、旧Responses送信が受付前に止まるケースに限られる。

### 次の限定実LLM受入

同一モデル・新規隔離先・Fake音声のみ・再試行0で、空SUBを1 POSTとする。本人の発話が存在し、
要求した他者引用が独立した `quote` のみに現れ、口調・メモ、全文保存、音声順、正常終了が全て合格したときに、
別の固定計画でMAIN → SUB → MAINを検証する。誤分類、形式不正、費用・期限の超過、保存や終了の不明では停止する。
JSONの枠を含む計画として出力512 tokens、計画入力10,240 tokensを仮置きした場合、
前回と同じ単価で1 POSTの見積もりはUSD 0.009984。実行前にモデル・単価・上限・固定入力を再照合し、別承認を得る。

通常RealTTS NO-GO、SilentCipher正式許諾UNKNOWN、S27〜S30の正式判定・UNKNOWN・
原証拠・保全WAV、S30有線比較INCOMPLETEを維持する。透かし・物理終了契約を変更しない。
引用混在対策では実LLM/API、GPU、実TTS、WPR、外部API試験、依存関係やOS/runtime設定の変更を実施していない。
upstreamはread-only。merge・push・branch/worktree削除は行わない。
