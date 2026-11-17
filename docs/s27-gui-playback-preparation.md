# S27 限定GUI接続・Fake検証・実再生準備

2026-11-17、HERNEWWINGS。基準は`ec67399a0e5157d10ee7d26a92cd1697caeb572d`。
本Taskは限定GUI接続の実装とFake検証、実再生計画の固定までであり、実行承認ではない。
実モデルロード、CUDA初期化、実GPU/TTS/再生、外部API、依存導入、OS設定変更を行わない。
通常RealTTS NO-GO、SilentCipher checkpoint許諾UNKNOWN、透かしskip禁止を維持する。

## 引き継いだ判断

- [引継ぎメモ](s27-resume-handoff.md)と保全原本`M:\W\S27-Handoff-20261117\S27-RESUME-HANDOFF.txt`を確認した。
  旧PC原本・保全データ・過去試験rootは読取りのみ。旧S26診断修復や移行システム追加は前提にしない。
- 旧チャット「Implement S1 fake chat」のS27原指示（turn `01a1acd9-2e0c-7602-abb5-85d57996639e`）と
  直前設計評価（`01a1acc7-65d4-7860-b645-81361952a279`）をリモートで再確認した。
  S11/S24を再利用し、生成1件から通常GUIの実再生へ進める方針を継承する。旧PCの承認・パスは流用しない。
- [10/17方針](history/development-policy-2026-10-17.md)の品質優先・成果単位・自律検証・Git境界を継承する。
  [現行AGENTS](../AGENTS.md)と[11/02改訂](development-policy-2026-11-02.md)が明示採用した責任分離と段階置換を優先し、
  旧方針の作り直し回避を全面的な再設計禁止へ戻さない。
- [終了判定の前Task](s27-closure-verdict-and-playback-plan.md)のWAITINGと実故障UNKNOWNの分離、
  短命の故障通知の保持、Native timeout時の早期UNKNOWN、全担当の物理終了条件を継承する。
  過去2回の正式UNKNOWNと後着closureは変更せず、今回のFake成功を過去試験や実再生の成功へ読み替えない。
- 一回制限はこの限定試験の条件であり、[通常GUIの起動中認可](decisions/0010-normal-gui-session-access.md)や
  将来の日常会話へ毎発話の試験台帳を持ち込む判断ではない。

## 接続範囲と責任

通常のNormalWindow、SyntheticController/NormalController、AudioPipeline、NativePeer、下位AudioPlayerを再利用する。
別の会話・DB・生成ownerは追加しない。新規の合成データ用rootだけを対象に、MAIN1件と固定送信1回を扱う。
LLMは固定ローカル応答であり、API同意・資格情報・実通信の経路へ進めない。

初期保存確定後、通常のdelta経路から閉じた引用1件を音声へ渡す。音声生成・再生と最終本文保存は別に確認する。
音声が失敗しても保存済み本文を失わせず、保存結果不明は既存の同一StorageWorkerの責任で保持する。
Stopは取消要求であり、WAV writer、playerのsource参照、QObject、Native/Job/I/Oの帰還証明ではない。
帰還前にDBを閉じたり、新workerや新しい再生を始めたりしない。

従来のS11 TrialPlan v1（`real_playback=0`）と承認は再生許可へ拡張しない。
GUI限定計画は出力device・音量・最大1再生を明記し、全計画hashと実行SHA、親子proof、資産pinを結合する。
通常入口や旧source/issuerはCLOSEDを維持し、計画JSON・CLI・環境変数の存在だけで実行可能にしない。
Fake経路は模擬Nativeと音を出さないplayerを使い、実deviceに接続しない。

無音Fake限定GUIは、既存アプリPythonで次のように起動する。保存先には未使用の絶対pathを指定する。
このCLIには実モデル・実出力を選ぶ引数はない。

```powershell
& 'C:\Users\aotog\Documents\Codex\Puella-Partner\.venv\Scripts\python.exe' -B -m app.s11.gui_operator --fake --root C:\Users\aotog\Documents\Codex\worktrees\puella-s27-gui-playback-prep\Puella-Partner\outputs\s27-gui-fake-manual-once
```

当worktreeをカレントディレクトリにして、MAIN作成→限定音声準備→固定送信→音声無効化→終了と操作する。
入力は固定・読取り専用で、API・キャラクター変更・別の会話・追加送信は限定試験から外す。
Fakeの再生eventは模擬記録であり、実際の音声出力回数は0である。

## 固定する次回試験

| 項目 | 固定条件 |
| --- | --- |
| 対象PC | HERNEWWINGS |
| 出力 | Mi Monitor (NVIDIA High Definition Audio)。本人が今回の質問で選択済み |
| device識別 | Qtのdevice IDを計画に固定。計画作成時はこの1出力だけが存在し、既定出力だった |
| 音量 | アプリgain 0.05。次回の聴取直前に本人がWindows masterを10%に設定し、モニター側も小さい音量であることを確認。今回は設定変更しない |
| 入力・声 | 既存S11固定合成キャラクターと固定短文、base/no_ref、参照音声/LoRAなし |
| 生成設定 | 既存S11の16 steps、seed1234、候補1、既存CUDA/BF16指定。モデル/精度fallbackなし |
| 回数 | worker/preload/claim/generate各最大1、再生開始最大1、shutdown最大1。失敗枠も戻さず、再送信・再生成・再再生なし |
| 透かし | 既存SilentCipher encode完了、有限・非無音・変更波形、返却波形との相関検査を必須とする。skip禁止 |
| 時間 | 全体600秒は受付停止条件。start10/preload180/prepare60/generate180/shutdown ACK10秒、ACK後帰還10秒を変更しない |
| 保存 | 当worktreeの`outputs/s27-gui-playback-20261117-once`を未使用rootとして固定。準備では作成しない |
| 証拠 | 上記rootの`evidence/`に開始・phase・再生・UNKNOWN・closure。合成DBは`chat/`。本文や秘密を通常ログ/Gitへ出さない |

device列挙は今回の読取り確認であり、音声streamを開く試験や聴感確認ではない。
IDの具体値、SHA、plan/operator hash、runtime・source・資産pinは、Git除外の
`outputs/s27-gui-preparation-20261117/trial-binding.json`と固定計画を正本にする。
音量0.05やWindows10%は音圧の保証ではなく、OS/モニターの実設定と聴感は未確認である。

出力device不在・ID不一致・既定出力変更・接続変化では開始せず、途中なら停止する。
アプリから別deviceへのfallbackや音量の引上げを要求しない。OS/driver側の実際の経路切替や音圧は今回未検証で、
実試験ではdevice監視と本人の聴取を別々に確認する。
生成済みWAVはその一回の再生と参照解放のために扱い、音声履歴・後日の試聴用保持は追加しない。

## 承認後の操作と判定

1. 最終clean SHA、計画hash、未使用root、固定inventory、当日承認、対象deviceを照合する。
   旧承認・旧rootを再利用しない。環境の不一致や不足は自動修復せず中止する。
2. 本人がWindows/モニター音量と出力先を確認する。限定GUIでMAIN作成、音声準備、READYを確認する。
   開始前に「停止」「音声無効化」「終了」の操作を確認する。確認音を追加で鳴らさない。
3. 固定入力を一度送信し、検査済みの同じclipを一度だけ再生する。最終本文の保存成功も照合する。
   通常ケースは最後まで聞く。意図しない出力・大音量・破音・無応答では直ちに停止する。
4. 中止・故障・保存不明・期限到達で新しい受付を閉じる。2秒の時間通知だけなら非最終WAITINGとし、
   同じ担当の帰還を待つ。実故障はUNKNOWNを保存し、後の帰還でPASSへ書き換えない。
5. 再生終了後に音声を無効化し、windowを閉じる。全ownerのclosure、source解放、player破棄、Native帰還を確認する。
   強制停止が必要なら、その時点の対象processと影響を示して別判断を受ける。過去のPID停止承認は流用しない。
6. 閉鎖後に合成DBをread-onlyで照合する。MAIN/turn各1、固定本文のSUCCEEDED、integrity、
   所有WAVの処理、各回数、Native/音声/保存の証拠を確認する。

技術的PASSには、固定生成・保存・透かし、実playerのstarted→completed→released、全担当のphysical closure、
期限内かつ実故障・必要証拠不足なしを要求する。単独のresult.jsonやwindow非表示だけでは判定しない。
result/closureの二ファイルは原子的更新ではないため、operator返却と全証拠を照合する既存条件を維持する。
UNKNOWNのresultはその時点の観測を固定する。停止と再生通知が交差した場合、そこでの再生回数0を
未再生の確定証拠にしない。後着通知を含む最終の再生開始・終端・参照解放の集計はclosureで確認し、
個別player証拠と照合する。最初のUNKNOWN本文は書き換えない。

本人の聴感評価は別記する。意図した出力先、聞き取り、破音・途切れ・音量を確認し、未回答なら未確認とする。
緊急停止したケースは取消と帰還を別記し、通常完了PASSへ読み替えない。
一回の短文で通常完了と意図的な途中停止の両方を実証したとは扱わない。

必要な次回承認は、最終固定計画に対するモデルロード・実TTS1件・実再生最大1回、
指定device/音量、SilentCipher許諾UNKNOWNの限定リスク、既存runtime通信抑止の信頼範囲である。
準備用approvalのdecisionはすべて未承認とする。外部API、環境変更、通常RealTTSの恒久開放、音声共有、Git統合は含めない。

実聴感・実取消・長文/連続生成・peak VRAM・負荷時の終了余裕・透かし独立decode/耐性は本Taskでは未検証。
前回の実測でACK後帰還が約9.88秒と10秒設定に近かった点も未解決として保持する。

## Fake検証・レビューの記録

関連7テストファイルのR7は287 PASS。表示/accessibility文言調整後のR8はGUI34 PASS。
記録集計の最終修正後、R10はGUI35件とS11 operator/gateを合わせて **143 PASS / exit 0**。
最終結果・source対応は`outputs/s27-gui-validation.json`と
`outputs/s27-gui-source-freeze.json`に保持する。重複するrunの件数は合算しない。

GUI操作によるMAIN作成・準備・固定送信・無効化・終了のほか、二回目拒否、停止直前/後の通知、
device/default変更、参照解放の遅延/失敗、未帰還output QObject、保存結果UNKNOWN、
Native帰還待ち、全体期限、GUI構築/表示例外、証拠I/O例外をFakeで確認する。
初期の固定入力復元と非同期送信の制限不整合を修正した。中断runやテスト側の期待/注入位置誤りも記録し、PASSへ読み替えない。

無音Fake画面をQt offscreenで取得し、操作と表示を確認した。撮影process内だけ既存のWindows日本語fontを読み込んだ。
font導入・OS設定変更は行っていない。`outputs/s27-gui-fake-preview.png`は模擬通知の画面であり、実再生の証拠ではない。

S27原指示に従ってAstra / Highを指定し、別コンテキストで重要な接続変更を独立レビューした。
選択回帰7件と独自pure Fake probe5条件では、開始拒否・証拠例外でも参照解放と物理閉鎖を保つことを確認した。
最終closure集計差分には、先行UNKNOWN→後着startedと旧S11正常経路の独立2件を追加確認した。
最終code freezeに対する判定は **準備としてGO、残るblockingなし**。実行GOや実再生の成功ではない。
レビュー証拠は`outputs/s27-gui-independent-review-20261117/`に分離し、最終freezeとの差分を照合済みである。
