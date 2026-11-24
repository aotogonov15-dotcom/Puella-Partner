# S46 実LLMと登録音声の限定試用

S31は同じキャラクターのMAIN → SUB → MAINを構造化返答・模擬音声で、S45は固定返答・登録音源による実音声で確認済み。S46は、実LLMの構造化返答、文脈、本人発話の読み上げを一緒に確認する。2026-11-24 JSTの4回目の限定総合受入は**正式PASS**。 [S31の判定基準](s31-structured-product-sequence-acceptance.md) · [S45の完了記録](s45-managed-voice-sequence.md#限定実機受入の完了) · [S46の結果](#限定総合受入の完了)

## 試用条件

| 項目 | 条件 |
| --- | --- |
| 会話 | S31製品要件の固定3入力と合成プロフィール・共有メモを使う。MAIN → 空SUB → 同じMAIN、送信履歴は0・0・1件。引用と本人発話の区別、同じ口調、MAINで選んだ内容の継続、SUB固有情報の分離を確認する。 |
| 接続 | `https://api.openai.com/v1/responses` へのテキストPOST最大3件、HKCU読取最大3回、再試行0。各送信は通常GUIで本人が送信範囲と料金に同意して操作する。録音と生成WAVはPC内で扱う。 |
| モデル | `gpt-5.4-mini-2026-03-17`、`reasoning.effort=none`、標準tier、Structured Outputs、`store=false`。各512出力tokens、HTTP本文上限8,192 bytes。 |
| 費用 | 1件につき10,240入力tokensを計画に使い、キャッシュ割引なしでUSD 0.009984、3件でUSD 0.029952。運用上限USD 0.05。使用量と残りの計画額を次の送信前に照合する。 |
| 音声 | 同じ本人の録音を新しく隔離コピーする場合は事前に許可を得る。同じ声を準備するのは1回。確認済みの本人発話を1〜2クリップに収め、1クリップ240 UTF-8 bytes以下、合成・再生開始は各最大6回。上限を超える返答は保存した状態で音声処理を停止する。低音量と実出力先を直前に確認する。 |
| 停止 | 境界時刻はS31と同じ全体600秒、閉鎖開始540秒以内を基本とする。上限超過、承認切れ、送信結果の不確実性、形式・会話品質・請求・保存・音声・終了の不一致で停止。消費済みの枠は再利用しない。 |

固定入力は[S31の製品受入計画](s31-structured-product-sequence-plan.json)のものを再利用する。2026-11-23 JSTに、公式の標準単価が入力・キャッシュ済み入力・出力の順に100万tokensあたりUSD 0.75・0.075・4.50であることを照合した。当日もモデル権限、請求先、単価、運用上限を照合する。運用上限はアプリの送信前チェックで扱う。 [OpenAI公式モデル・単価](https://developers.openai.com/api/docs/models/gpt-5.4-mini)

## 音声に渡す条件

S46では、構造化返答の確定時点で本人発話をメモリ内に保留する。既存の保存担当が全文を成功保存し、画面の全文、確定返答、当該送信の使用量を照合する。接続をCLOSEDに戻し、本人発話と描写・他者引用の意味上の分類も確認してから、同じターンの許容クリップだけを再生する。会話を切り替えて元に戻した場合も、失効した音声操作は再利用しない。後続送信は直前の全文保存・使用量照合・再生完了・WAV解放の確認後に開く。試聴では確認操作に要した時間と音声生成待ちを分けて記録する。

隔離先は新規の `outputs/s46-llm-registered-voice-once/` とする。応答全文は隔離SQLiteに保管する。証拠にはターン・会話ID、発話ハッシュ、使用量、再生件数、観測時刻と終了結果を残す。録音と生成WAVは証拠や送信本文に載せない。生成WAVは参照解放後に処分する。一時録音コピーは本人の許可に従い、試聴と結果確認が終わるまで隔離保管する。準備用とGUI登録先の両方を対象とし、物理終了後に原本と区別して処分する。

## 準備の範囲

模擬HTTP・模擬Native・無音playerを使う通常GUI回帰では、有料接続の同意、現在の登録音源と準備済みハンドルの再利用、全文保存と音声承認の順序、MAIN／SUBの履歴、資源の閉鎖を一連で確認する。 [模擬受入](../tests/test_s46_voice_rehearsal.py)

関連回帰216件、Windows版Qtの対象回帰11件がPASS。Astra / xhighの独立再レビューはGO。生成前に、未確定の構造化文書、引用混入、発話過多、使用量欠損、画面・保存済みターンIDの不一致、切替で失効した返答、期限超過、模擬peerに届く発話の差異を拒否した。正常経路では旧WAVの参照解放前に後続送信を開かないことも確認した。実作業はSol / xhigh。 [関連回帰](../outputs/s46-voice-rehearsal-final.xml) · [Windows版Qt](../outputs/s46-voice-rehearsal-windows-final.xml)

## 実機の限定入口

S46専用の入口は、実行commit、計画のハッシュ、録音、検証コード、専用保存先を照合する。本人が実行当日に承認し、Personal / Default projectへの請求、対象モデルの利用権限、標準単価と上限USD 0.05、出力先と低音量を確認した場合にだけ開く。既存のHKCUキーは送信操作後に読み取る。実送信本文と返答の双方で標準tierを照合する。準備コマンドの実行や計画ファイルの読み込みで実機入口は開かない。 [計画固定](../scripts/prepare_s38_reference_demo.py) · [親子ゲート](../app/s11/paid_voice_gate.py) · [限定GUI](../scripts/s46_paid_voice_trial.py)

1. 登録音声を有効にし、入力欄の上にある「次の固定入力を準備」を押す。準備から30秒以内に送信先・対象データ・概算を読み、同意して接続を有効化し、「送信」を押す。送信操作前に期限が過ぎると、接続と同意は解除され、同じ場所に未送信の理由が残る。試用時間に余裕があれば「同じ固定入力を準備し直す」を押し、改めて内容を確認して同意する。
2. 返信が保存されて接続がCLOSEDに戻ったら、入力欄の上の評価項目と返信を見比べる。適合する場合は「内容を確認したので本人発話を再生」、不適合や判断困難な場合は該当する項目を押す。停止後は追加送信しない。
3. 再生完了とWAV参照解放を確認すると次の入力を準備できる。次の準備と通信に必要な時間を確保できない場合は、理由を表示して「試用を終了」を案内する。3件の確認後も「試用を終了」を押す。終了が未確認の場合は通常GUIの終了再確認を使い、それまで物理所有者を維持する。終了再確認でPOSTや合成は再実行しない。

親子は試用の識別子、保存済みターン、発話順とハッシュ、準備済み参照ハンドルを照合する。直前クリップの再生完了とWAV参照解放が後続の生成条件となる。試用の技術PASSは、課金・保存・再生・終了証拠を再読した結果として記録する。実際の聞こえ方、声の自然さと待ち時間の体感は、試聴後の本人所見で判定する。

## 限定入口のオフライン検証

関連回帰455件、Windows版Qtの対象回帰17件がPASS。模擬HTTP・模擬NativeでMAIN → SUB → MAINの全文保存、履歴0・0・1件の分離、標準tier、最大6クリップの順序と参照解放、使用量と正常終了を確認した。tier不一致、本人の不適合判定、再生取消、過去のPOST証拠の消失で停止した。通信資源の終了確認が一度失敗した場合は、通常GUIで同じ所有者を再確認し、追加POST・合成なしで終了した。 [模擬受入](../tests/test_s46_paid_voice_operator.py) · [関連回帰](../outputs/s46-paid-voice-offscreen.xml) · [Windows版Qt](../outputs/s46-paid-voice-windows.xml)

実装はSol / xhigh。Astra / xhighの独立再レビューはGOで、対象54件がPASS。レビューの指摘を受け、期限・承認日を親子の要求引渡し直前にも照合し、有料の段別証拠を最終判定前に再読する。S45以降の標準ライブラリキャッシュ2件は、固定済みソースからのメモリ内再生成でバイト一致を確認した。S46の計画だけに追加キャッシュ341件の固定値を使う。実LLM・実GPU/TTS・実再生は未実施。

## 初回の限定実機結果と送信準備の改善

2026-11-24 JSTに実行commit `5919e580d5654d4aafaae4ae4361b3571b6c6267` で限定試用を1回実施した。初回MAINは構造・会話品質・保存・音声の判定がPASSで、本人発話2クリップの実再生と参照解放を確認した。本人はヘッドホンで聞こえ、気になる点はなかったと回答した。SUBを開いてから送信準備が30秒で失効し、従来の実行器がウィンドウを閉じた。正式結果はUNKNOWN、SUBと最後のMAINはNOT_RUN。1 POST・HKCU値読取1回・再試行0。入力627・出力71 tokens、推計USD 0.00078975。SQLiteとNativeの終了を照合し、原証拠を保全してS46の一時録音コピー2件を処分した。

原証拠は初回実行worktreeの `outputs/s46-llm-registered-voice-once/evidence/` に保管。 `result.json` のSHA-256は `7efa4d5de5726f74c6294f129abaceaad0da8384aca716459bc8be4a4c83f5bd`、`closure.json` は `dc9301381eabaf1e47c9a9be63dd6c500732cac13161a739b9c0019fc1cad09d`。46ファイルを照合した `outputs/s46-llm-registered-voice-preparation/live-partial-run-audit.json` は `6fead26fb6578812d7dd9edea2e35890c1201301b79b83927d9df1a72592be79`。

新しい実行器は、送信操作前の期限切れを検知した時点で準備を失効させ、接続をCLOSEDに戻す。同じ会話と固定入力を画面に残し、未送信の理由を表示する。期限切れの準備でPOST、キー読取、ターン保存、音声生成の枠は消費しない。送信操作後の記憶確認中に期限が過ぎた場合や、送信受理後のエラー、当日の承認・試用全体の期限では停止する。再準備には次の30秒とリクエストの制限時間を確保できること、その後の送信には新たな本人同意が必要。初回の正式結果はそのまま保管し、次の限定実機試用は別の計画と隔離先を使う。 [期限切れの回帰](../tests/test_s46_paid_voice_operator.py)

改善後のS46・S36回帰67件、S31単独回帰39件、Windows版Qtでの期限切れ回帰6件がPASS。Astra / xhighの独立再レビューはGO。期限切れと同時の接続・送信操作、記憶照会中・失敗後の停止、試用の残り時間不足を確認した。混合回帰では既存のS31評価が別々の2回で1件ずつUNKNOWNとなり、S31単独回帰では再現しなかった。Windows版QtではS45でも記録した例外通知 `0x8001010d` が出た。終了コードは0、原因は未確定。実装はSol / xhigh。 [S46・S36](../outputs/s46-arm-expiry-verified-regression.xml) · [S31](../outputs/s46-arm-expiry-s31.xml) · [Windows版Qt](../outputs/s46-arm-expiry-final-windows.xml)

## 2回目の限定実機結果と次の確認

2026-11-24 JSTに実行commit `a927f6b007370916e649a1c524909ba9d773732f` で、SUBの送信準備を意図的に失効させた。ウィンドウと入力が残り、接続CLOSED・同意解除・未送信の案内を本人の画面で確認した。再準備と再同意後のSUB送信は1回。最初のMAINとSUBは構造・会話品質・保存・音声がPASSで、引用と描写を除いた本人発話4クリップの再生・参照解放を確認した。本人は両方の音声が聞こえ、気になる点はなかったと回答した。

正式結果はUNKNOWN、最後のMAINはNOT_RUN。新しい入力の準備には、開始後540秒の終了開始期限までに準備30秒と通信30秒が必要。SUBの最後の解放時点が開始後488.562秒で、準備可能な480秒を過ぎていた。本人が「試用を終了」を選び、SQLiteとNativeの終了を確認した。2 POST・HKCU値読取2回・再試行0、入力1,268・出力174 tokens、推計USD 0.001734。原本を照合し、S46再確認の一時録音コピー2件を処分した。

原証拠は `puella-s46-llm-registered-voice-r2` worktreeの `outputs/s46-llm-registered-voice-once/evidence/` に保管。 `result.json` のSHA-256は `1fb6c56412abb0eb4a06fbba9cff8e43532960f8feca929fbcdefb21e71e3db2`、`closure.json` は `7e4cf1ae2f15487873abe010d7972a8cb2027b7940b7ade81d04992cd90af63a`。62ファイルを照合した `outputs/s46-llm-registered-voice-preparation/live-r2-audit.json` は `f55d45e6d2d6d8da8ec498dea0cb89022cd1e0c52cc01b09b3999d260ccef263`。

時間切れの案内が最下段にあり見つけにくかったため、案内・準備・返信の確認・終了を入力欄の近くに配置した。残り時間不足はボタンと一緒に表示する。次の実機確認はMAIN → SUB → MAINを続けて行い、確認済みの30秒失効は意図的に再現しない。接続、費用、継続・分離の見方を起動前に確認し、最後のMAINで1件目の記憶とSUBの非混入を評価する。送信回数・費用・終了期限は従来の固定条件と同じで、別の計画・隔離先と当日承認を用いる。

今回のS46・S36回帰70件、Windows版Qtの対象10件がPASS。模擬GUIで、入力欄近くのボタンによる3件の完了、SUB解放後の残り時間不足、境界をまたいだクリックの拒否を確認した。Astra / xhighの独立再レビューはGO、対象15件がPASS。Windows版Qtで既知の例外通知 `0x8001010d` が再度出た。終了コードは0、原因は未確定。実装はSol / xhigh。 [関連回帰](../outputs/s46-inline-controls-regression.xml) · [Windows版Qt](../outputs/s46-inline-controls-windows.xml)

## 3回目の限定実機結果と短い発話のまとめ方

2026-11-24 JSTに実行commit `4b61e6578dade73c01c30af1cb41c6c0d6562804` で通し確認を実施した。最初のMAINはPASS。本人は再生が聞こえ、入力欄上の操作で迷わなかったと回答した。SUBは構造化された全文を保存し、本人の発話1区間と他者引用1区間を区別した。従来の分割器で本人発話が18・60・72 UTF-8 bytesの3クリップになり、1応答2クリップの上限で停止した。SUBの合成・再生は0件、最後のMAINはNOT_RUN。正式判定はUNKNOWN。2 POST・HKCU値読取2回・再試行0、入力1,280・出力181 tokens、推計USD 0.0017745。SQLite、Nativeプロセス、WAV参照の終了を確認し、原本を照合して今回の一時録音コピー2件を処分した。

原証拠は `puella-s46-llm-registered-voice-r3` worktreeの `outputs/s46-llm-registered-voice-once/evidence/` に保管。 `result.json` のSHA-256は `d507807b7248998af72df851e48d625343d5d9b1c272aced7b8af1c163a13347`、`closure.json` は `22f01c85a123861d1a3389267677ad340626928fda602b789767c050211ab546`。50ファイルを照合した `outputs/s46-llm-registered-voice-preparation/live-r3-audit.json` は `114b9854c3250b0137a061151392e433c5d6e8ca01b380738f1a74d585189b4d`。

S46では、既存の分割で候補が3件以上になったとき、同じ本人発話区間内の隣接候補を240 UTF-8 bytesまでまとめる。元の文字列の区間を使い、文の順序と途中の空白・句読点を保つ。別の発話区間、引用、描写はまたがない。確認済みのクリップ列をそのまま音声処理に渡し、段の記録ではSQLiteの全文と実際に処理した順序を再照合する。応答あたり2・試用全体6クリップの上限、既存の親子プロセスの照合と終了期限を維持する。3回目のSUBの保存済み返答は読取専用のオフライン確認で150 bytesの1クリップになった。通常GUIとS31では従来の分割を使う。修正後の音声の聞こえ方と最後のMAINは次の限定実機確認の対象とする。

模擬GUIで、短い3文のSUBを1クリップで処理し、最後のMAINまで保存・再生・解放することを確認した。別々の発話区間から3件が必要な返答や、1件240 bytesを超える候補は合成前に停止した。音声・関連回帰132件、S31の52件、Windows版Qtで対象3件がPASS。Astra / xhighの独立レビューはGO。実装はSol / xhigh。過去3回の原証拠158ファイルを再照合した。 [関連回帰](../outputs/s46-bounded-clips-regression.xml) · [S31](../outputs/s46-bounded-clips-s31.xml) · [Windows版Qt](../outputs/s46-bounded-clips-windows.xml)

## 限定総合受入の完了

2026-11-24 JSTの実行commitは `fb5bcfa87865748ea5aaad0e50642dc2a4f059dc`、計画SHA-256は `000f87da80897995bf425f827bebe6fb563091fa73399566f4d53d16cefa56d5`。実行はAW920H Bluetooth、Windows音量10%、アプリゲイン0.05の隔離GUIに限る。各送信と再生判断は本人が操作した。

| 段階 | 構造・会話品質・技術 | 履歴と保存 | 本人発話 |
| --- | --- | --- | --- |
| 最初のMAIN | PASS | 送信履歴0件、GUIとSQLiteの全文が一致 | 2クリップを再生・解放 |
| SUB | PASS | 送信履歴0件、別会話に全文を保存 | 案内係の引用1区間と描写を除き、2クリップを再生・解放 |
| 最後のMAIN | PASS | MAINの成功履歴1件を送信し、最初に選んだ持ち物が一致。SUBの合言葉の非混入と全文保存を確認 | 従来の3クリップを2クリップにまとめ、再生・解放 |

実APIは3 POST、HKCU値読取3回、再試行0。全体で入力2,017・出力293 tokens、推計USD 0.00283125。音声生成・再生開始は各6件で、生成WAVの残存は0件。SQLiteの整合性、音声workerを含むNativeプロセス4件の物理帰還、GUIとNativeの終了コード0を照合した。全体231.531秒。

本人の聴感は「すべて聞こえた。気になる点はなかった」。この報告は実行器の技術判定と分けて照合記録に残した。まとめ処理が実機で発生したのは最後のMAIN。3回目に停止したSUBの同じ返答は読取専用のオフライン照合で確認済み。

## 正式判定と原証拠の一覧

各実行worktreeの `outputs/s46-llm-registered-voice-once/evidence/` に `result.json`・`closure.json` などの原証拠を保管する。表の照合記録は同じworktreeの `outputs/s46-llm-registered-voice-preparation/` にある。

| worktree名 | 正式判定 | MAIN → SUB → MAIN | 照合記録 | 原証拠 |
| --- | --- | --- | --- | ---: |
| `puella-s46-llm-registered-voice` | UNKNOWN | PASS → NOT_RUN → NOT_RUN | `live-partial-run-audit.json` | 46件 |
| `puella-s46-llm-registered-voice-r2` | UNKNOWN | PASS → PASS → NOT_RUN | `live-r2-audit.json` | 62件 |
| `puella-s46-llm-registered-voice-r3` | UNKNOWN | PASS → UNKNOWN → NOT_RUN | `live-r3-audit.json` | 50件 |
| `puella-s46-llm-registered-voice-r4` | PASS | PASS → PASS → PASS | `live-r4-audit.json` | 78件 |

4回目の `result.json` のSHA-256は `483c04b395428f9105d86f587c51236114bb9c1d64e96a77aad101b78b7c16ea`、`closure.json` は `920d5d14a5a910bf1c26b7351bb0d28bb6e2f5b871be348a954080d9da1b745a`、`live-r4-audit.json` は `98b5bf921468316d00e7c01939131fe6f20badf5d2cf5fd0d211f4144acf70f9`。全4回の236ファイルと各正式判定を再照合した。一時録音コピーは各回2件の処分と原本の保全を記録しており、会話本文・録音・認証情報はGitの外に保管する。

## main統合候補と日常利用への次のTask

統合前のローカル `main` と追跡参照 `origin/main` は `8973722de7058fff276629026b9229f25648d0e8`。統合差分に含まれるのは、S40〜S46の登録音源管理と保存・復元、透かし候補の調査、通常GUIから使う接続部品、限定試用と回帰、文書。最後の実機検証済みcommitに続く完了整理は文書だけ。基準の `main` は候補の祖先にあり、ローカルの履歴上はff-only統合が可能。統合とpushは別承認で行う。

統合準備の関連回帰は、参照音源管理、標準起動の実音声CLOSED、S44の子起動、S45の再生・停止・終了、S46の有料接続と音声の許可境界を含め114件PASS。Astra / xhighの独立確認で累積差分と標準起動の権限境界を確認し、判定はGO。完了整理はSol / xhigh。 [統合候補の回帰](../outputs/s46-main-candidate-regression.xml)

このPASSの範囲は、固定3入力、1キャラクター、1台のWindows PCと1出力先、1起動中の限定会話。自由入力による長時間利用、複数キャラクターの実音声切替、音声を使った翌日再開、出力の切断・復旧は実機未検証。途中停止の実機確認は固定応答のS45で実施した。S46での透かしの独立検出は未実施。通常RealTTSはNO-GO、SilentCipher正式許諾はUNKNOWN、S30有線比較はINCOMPLETE。S7の過去6 FAILや他の既知失敗は別記録として保管する。

次の優先Taskは**通常GUIで登録音声を使う日常運用の受入準備**。S46の固定入力・試聴用UIを外した普段の導線で、起動時の音声OFF、本人の明示有効化、音声だけの停止、キャラクター切替、終了・再起動後の会話再開を、まず模擬HTTP・模擬音声と隔離保存先で通す。保存に成功した返答は音声が使えない場合も保持し、物理帰還が未確認なら追加生成を閉じて既存の終了再確認を使う。通常起動に実音声の接続を渡す承認と利用条件を設計し、実機パイロットの範囲・停止条件を別途固定する。
