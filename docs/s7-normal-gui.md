# S7 通常GUIのOpenAIキャラクター会話

2026-11-03。基準main: `739895f480f82be318181088d903dd0c4c6dbf5a`。
[開発方針](development-policy-2026-11-02.md)、2026-11-02製品仕様補遺、PUELLA-S0-20261102を基準とする。
本Taskは実装とオフライン検証まで。S7の実API・実キーによる確認とGit統合は別承認である。

## 起動・操作

既存のPython環境から新しい通常GUIを開く。

```powershell
.\.venv\Scripts\python.exe -m app.normal
```

引数なしでは「新規作成」「既存の通常会話を開く」「キャンセル」を選ぶ。
新規には存在しない子directory名を指定し、再起動時には同じ保存先を開く。
専用markerとDBが一致する保存先だけを使う。未知・不完全なdirectoryや旧DBを自動採用せず、
AppData・旧バックアップ・実データへ自動接続しない。
保存先は画面に表示し、起動失敗の例外本文やpathをerrorログへ転記しない。

既存の明示起動も使える。再起動では `--create` を外す。

```powershell
.\.venv\Scripts\python.exe -m app.normal --data-dir C:\PuellaScratch\normal-synthetic --create
.\.venv\Scripts\python.exe -m app.normal --data-dir C:\PuellaScratch\normal-synthetic --mode openai
```

既定はFake。OpenAIを選んで起動しても接続は無効で、同意は未選択、送信できない。
通常の操作は次の順序になる。

1. キャラクターを選び、必要なら作成・編集する。
2. 「LLM設定」でモデル、入力/出力上限、期限、この起動中の要求上限を保存する。
3. 接続先をOpenAIへ変更し、送信範囲・料金・適用済み設定を確認する。
4. 同意checkboxを選び「この起動中だけ接続を有効化」を押す。
5. 入力し、送信する。streamを表示し、完成した返答を保存する。

有効化だけではキーを読まず、HTTP clientも作らない。実際の送信時にのみ処理する。
「停止」は現在の要求だけを止め、物理帰還と保存の決着後に本人が次を送れる。
「接続を無効化して停止」は許可も失効させ、再開には再同意を求める。
設定保存、接続先変更、終了、Windows中断・復帰、APIエラー、資源終了未確認でも有料送信を無効にする。
無効化済みの状態で受けた復帰通知も、チェック済みで未使用の同意を解除する。
再起動後の送信許可を保存・自動復元しない。

## S6からの契約変更と構成

[ADR-0010](decisions/0010-normal-gui-session-access.md)に変更理由を記録する。
S6の通常GUIは外側operator guardがないと有効化できなかった。
S7では新しい通常入口だけが `SessionRuntime` を構成し、GUIの明示有効化を当起動中の許可とする。
S6の `Runtime()` / `require_live_approval`、S3/S5の限定gate、旧source・issuerは変更しない。
CLI引数、環境変数、モデル設定、marker、過去の試験記録は送信の許可にならない。

会話の単一担当は従来どおりNormalController/S1 ConversationController。
保存は既存StorageWorker/Storeと共通DB排他、HTTPとstreamはS2/S3、下位native witnessはS5を再利用する。
SessionRuntimeは許可と失効epochだけを持ち、会話・保存・復旧の新しいOwnerを増やさない。
試験の固定2枠、永続issuer、SHA/計画hashを通常送信のたびに要求する仕組みは持ち込まない。

各要求は初期保存確定後、現在の許可epochと取消Eventを固定する。
workerが見るのは純粋なPythonのepoch/取消状態で、Qt controllerのcallbackはbind時のGUI threadだけで確認する。
無効化後に再有効化しても、古い要求・資格情報source・通信streamは有効に戻らない。

## 資格情報と通信

参照元は現在のWindowsユーザーの `HKCU\Environment\OPENAI_API_KEY`、型はREG_SZに限定する。
Windows User環境変数として保管された既存キーであり、Credential Managerや暗号化vaultではない。
キーの値をGUIへ表示・入力・保存しない。モデル名や会話欄へ貼り付けないよう案内する。
起動・有効化・status表示では存在確認も行わず、キー・権限は「未確認」として扱う。
新規キー発行、永続転記、環境/ファイル/CLIへのfallback、確認用APIは追加しない。

要求ごとに既存WindowsUserSessionCredentialsの所有・clear・close契約を使う。
normal専用wrapperはOpenKey前、QueryValueEx前後、MemoryCredential公開前に要求の有効性を再確認する。
OpenKey待ち中に無効化された場合は、戻ったhandleを所有者へ渡して閉じ、値を読み進めない。
既に開始・受理したnative操作を瞬時に止めたり、全Python/OSコピーを物理ゼロ化したりする保証はない。
読み戻った値は失効時に公開せず、正当な終了責任の下でclearする。
失効はhandle/streamの解放を禁止しない。終了再試行は同じ所有物のcloseだけであり、再取得やPOSTではない。

通信先は `https://api.openai.com/v1/responses` に固定する。
stream=true、store=false、background=false、toolsなし。自動retry、redirect、proxy、fallbackは使わない。
native connect/TLS/read/writeの前にも要求epochと取消/期限を確認する。
keyの欠落・不正・読取不可、401/403、429、接続・server・形式・期限エラーは安全な文言で案内し、
有料送信を無効にする。本人の新しい送信操作まで自動再送しない。

## 保持する保存・停止・終了の保証

ユーザー発言のDB保存確定を確認してから生成する。
キャラクター指示、適用済みモデル設定、同会話の直近成功履歴（最大8往復）を要求へ固定し、
入力bytesの上限内で古い履歴から除く。失敗・取消・未保存finalを成功履歴へ混ぜない。
キャラクター設定編集は次の要求から使い、保存済み本文を書き換えない。

partial deltaは表示だけで、完成全文だけをassistant成功履歴へ保存する。
finalを先に受理した場合、後の停止・無効化・終了でもその保存責任を消さない。
取消が先なら遅れたfinalを採用しない。切替は旧要求を止めて決着させてから次を開く。
完成保存失敗はコピー・同じ保存の再試行・明示破棄で救済し、LLMを呼び直さない。

無効な接続状態と、以前の資源が終了したかを別に表示する。
closeを再試行できる所有物には「通信資源の終了確認を再試行」と表示し、保存の再試行と区別する。
native構築前の失敗では資源が返されず、既存witnessのUNKNOWNを保持する。
時間経過や無効化を終了証拠にせず、正常終了を宣言せず、無効なcleanup再試行や追加POSTも行わない。
read/総期限は停止・受理の制限であり、OS DNS等を含む物理帰還のhard deadlineではない。
未帰還時には保存を決着した後、本人による手動の異常終了が必要になる場合がある。

Qt controllerはQApplicationの親所有を維持し、worker側GCによるQObject破棄を避ける。
S6で観測した危険条件の修正は維持するが、元のaccess violationの発生命令まで特定したとは扱わない。

## 設定・利用量・参考料金

全キャラクター共通の非秘密settingsだけを専用保存先へ保存する。
未適用draftと適用済み設定・見積を区別する。不正設定は黙って上書きせず、修復には明示確認を求める。
モデル提供状況・Project権限はrequest時のprovider結果で確認し、モデルを自動置換しない。

既定 `gpt-4.1-mini` の参考単価は2026-11-03確認の入力USD0.40、出力USD1.60、
cached input USD0.10／100万tokens。[公式モデル情報](https://developers.openai.com/api/docs/models/gpt-4.1-mini)
2027-01-14の[廃止予定](https://developers.openai.com/api/docs/deprecations)と確認日の古さは警告する。
単価不明モデルは金額不明とし、古い単価を価格保証や有効期限gateにしない。

要求上限は初期保存後のLLM生成開始で消費し、失敗・停止でも返却しない。
停止・provider切替・再有効化で戻らず、再起動ではリセットする。当起動中の要求上限であり、
実POST回数、永続予算、課金の強制上限ではない。FakeはLLM要求枠を消費しない。

usageはS6の本文を含まないreceiptへ記録し、providerと模擬の参考料金を分ける。
未取得・不正・中断・読取不能をUSD0扱いせず、既知小計と不明分を表示する。
usage記録失敗は警告し、正常に保存された完成会話を失敗として消さない。確定請求額とは扱わない。

S6の別承認による限定試験は基準SHAで4 POST、成功3・取消1、正常終了であった。
provider usage取得は3件、取消1件は不明だった。S7はこの結果を活用するが、
通常GUIのS7コードを実APIで確認済みとは扱わない。S5/S6試験原本は変更しない。

## 検証と次回の実API承認

オフライン検証では実Registry・socket/DNS・秘密env/file・旧Owner/TTSの利用を拒否したfresh processを使い、
実際の通常入口、同意・有効化、複数ターン、キャラ/設定、stream停止、保存、終了、再起動を確認する。
遅延OpenKey/Query/Closeと失効、古いepochの再有効化拒否、native UNKNOWN、Qt GUI所有を別に検証する。
旧CLIのOpenAI即時拒否と必須data-dirは、S7の「CLOSEDなGUI表示」「明示保存先選択」へ意図的に置換し、
それぞれ資格情報・送信の副作用がない新しい入口検証でカバーする。
最終コードの関連回帰はS1〜S5の505件PASS（109.48秒）、S6/S7通常経路の174件PASS（32.63秒）、計679件。
二つのPython processへ分けて実行した。独立Astraレビューはオフライン実装としてGO。
レビューで、完成保存失敗と通信close失敗が重なると保存barrierのため許可失効へ進めない問題を再現した。
保存状態とは独立して資源UNKNOWNを観測してepochを失効させるよう修正した。
未保存完成文の保持、同じ保存/closeの再試行、再POST/再キー取得なし、救済後の再同意を回帰と独立probeで確認した。
最終commitはS7完了報告と照合する。

次回の通常GUI限定実API試験では、別途次の具体条件を確定して承認を得る。

- S7の最終実行SHA、専用の新しい合成保存先、送信するCharacterProfile/入力/成功履歴の範囲。
- 既存HKCUキー取得・メモリ使用、同じProject/Organization/課金設定の継続性、モデル権限確認の扱い。
- GUI同意・有効化と各送信を本人または承認されたGUI操作で行う範囲。試験終了時の無効化・資源終了確認。
- 候補は `gpt-4.1-mini`、最大4 POST、各64出力tokens、入力8192 bytes、read10秒/総30秒、
  費用目標USD0.05。権限・価格・廃止予定は実行直前に再確認する。
- 成功保存・usage・物理帰還を確認して次へ進み、認証/権限/保存/終了失敗・UNKNOWNで残りを中止する。
  4件目で初deltaまたは生成開始2秒の停止を候補とし、完成先着を取消実証に数えず5件目を追加しない。
- 再送・fallback・追加API・実ユーザーデータ・TTS/GPUを含めない。取消usage欠落は不明として報告する。
- native終了未確認の場合の待機・本人対応。正常終了の偽装や自動的な強制終了は認めない。

本Taskはこれらの実行承認、常時有効化、旧Native READY/RealTTSの解放を含まない。
