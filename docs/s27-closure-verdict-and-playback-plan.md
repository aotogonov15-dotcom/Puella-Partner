# S27 終了判定の整理と実再生試験計画

2026-11-17、HERNEWWINGS。今回の承認は終了判定の修正、Fake回帰、独立レビュー、実再生計画の作成まで。
実モデルロード、CUDA初期化、実TTS、実再生、外部API、依存・OS設定変更は実施しない。
基準は `9eed0a0f39e515272a8eb0bd08eb585008e3496e`。過去の実行worktreeと証拠は変更しない。

## 判断と根拠

[前回の実測](s27-real-tts-retrial-result.md)では、終了開始から約2秒でUNKNOWNを記録した後、
約2.22秒でshutdown ACK、ACK後約9.88秒でNativeのexact資源帰還、約12.13秒で全担当の閉鎖を確認した。
これらは証拠ファイル時刻の差で、専用の性能測定ではない。前々回の終了障害の原因は依然未確定。

S1の2秒通知とAudioPipelineの2秒通知は、GUIを無反応にせず未帰還を知らせる観測である。
NativeのACK待ち10秒・ACK後帰還待ち10秒や、S11の全体600秒とは意味が異なる。
新規S11試験では、保存済みの所定1turnを終えて自ら正常closeに入った場合に限り、
**経過時間だけの通知を最終UNKNOWNとせず、同じownerの帰還を待つ**。
今回のユーザー承認に基づく判定の改訂であり、旧実行結果の再判定ではない。

| 観測・条件 | 新規試験での扱い |
| --- | --- |
| 所定turn保存済み、通常close中、経過時間だけの未確認通知 | `close-wait.json`に非最終のWAITINGを一度記録。resultを確定せず、Controller/音声/DB所有を保持 |
| 保存不明・未保存、保存担当close拒否、実際の音声close/参照解放/observer故障、session失敗 | UNKNOWNを記録し、同じownerのcleanupを継続 |
| 全体期限到達・必要証拠の記録失敗 | UNKNOWN。追加admissionを認めず、物理帰還まで責任を保持 |
| 所定保存・生成回数・SafeSink受領、全担当のphysical closure、失敗なし・期限内 | 初めて最終PASSを記録 |
| UNKNOWN記録後に物理帰還 | UNKNOWNを維持し、別の`closure.json`へ帰還を記録 |

`closing_unconfirmed`は保存担当のcloseが帰還を確認できなかった状態なので、時間通知と同一視しない。
GUI表示、2秒値、Nativeの各10秒、S11の600秒、単回消費、保存順序、exact tree/I/O/参照解放は変更しない。
Native timeout後のabort待ちを成功へ読み替えず、close_failed後の同一worker再確認も既存の一回だけとする。
ACK、EOF、Terminate成功、windowが見えなくなったことだけでは正常終了と判定しない。

実装はAudioPipelineの`cleanup_faulted`とControllerの`audio_cleanup_faulted`で実故障を取り出し、
既存`cleanup_unconfirmed`のGUI通知を残す。S11は`phase=closing`、保存確認済み、
Controllerもclosingで状態が`audio_closing`または`closing`、session失敗なしの場合だけ待機観測を許す。
`close-wait.json`は`observation=WAITING`、`final_verdict=false`で、result/closureの
`close_wait_observed`と対応する。実故障・期限・証拠失敗はclosed判定より前に確認する。
新しい観測の記録が例外で中断されてもcleanupを継続し、試験はUNKNOWNとする。

独立レビューで、周期pollだけでは見落とす三つの経路をFakeで再現した。
音声observer例外が同じclose呼出し内で解消される場合、保存担当のclose Future例外が同じpoll内で
再closeへ進む場合、Native timeout後のabort帰還待ち中に失敗通知が遅れる場合である。
対処はS11内に限り、SyntheticControllerで音声故障・失敗状態通知を保持し、
Native close観測では既知のabort失敗を証拠書込みより先にsessionへ保持する。
通常GUIが物理帰還後に現在の故障表示を解消する挙動や、同じ保存担当がcloseする挙動は変更しない。

従来からresultとclosureは二ファイルの原子更新ではない。result保存後にclosure保存が失敗すれば、
戻り値はUNKNOWNでも先に保存したresultだけがPASSの場合がある。単独のresultを成功証拠にせず、
両ファイルとoperatorの返却・必要なNative証拠を照合する。今回このI/O契約を拡張していない。

[S11の単回契約](s11-tts-trial-preparation.md)、[S24の明示MAIN作成](s24-s11-main-compatibility.md)、
[S8の音声・保存責任](s8-fake-audio.md)、[2026-11-02方針](development-policy-2026-11-02.md)を継承する。
過去2回のUNKNOWN、元result/closure、実行SHA、消費済みrootは原状のまま残す。
今回のFake成功を実モデルの終了安定性や実取消成功の証明へ置き換えない。

## 今回の検証

- 最終コードのテスト6ファイルの選択回帰は **211 PASS / exit 0**。operator/gate、Nativeの予算・観測、
  Audioの故障分離、Controllerとの接続を確認した。ログは`outputs/s27-playback-verdict-final.log`。
- 先行する関連12ファイルは305 PASSだが、独立レビュー修正前の結果である。
  最終211件と重複するため合算せず、修正後は影響範囲を絞った。
- 待機中にresultを確定しないこと、同じDB/peer保持、正常帰還後のPASS、待機後の期限到達、
  保存close拒否/例外、音声故障、closedと同じtickの失敗、既知Native timeoutを回帰化した。
  診断書込みのOSError・KeyboardInterrupt・SystemExitでもUNKNOWNとcleanup責任を維持した。
- Astra / Very High指定の別コンテキスト独立レビューは **GO、残るblockingなし**。
  三つの指摘は旧probeを残し、新しいrootで元の再現条件を再実行して解消を確認した。
  それぞれUNKNOWNを保持し、最終的に全ownerが閉鎖した。主担当も最終6ファイルのhash一致を確認した。
  command・exit・log hash・最終sourceとの対応は`outputs/s27-playback-verdict-validation.json`、
  freezeは`outputs/s27-playback-verdict-source-freeze.json`に保持する。
- Fake Nativeの返却証拠は実Win32 receiptではない。今回、実GPU/モデル/TTS/再生/APIを検証していない。
  以前の実試験の成功部分を今回の実測数へ足していない。

## 次の実再生試験の目的と現在の不足

目的は、通常GUIの会話・保存・音声経路を通した固定短文1件について、
透かし付き音声の再生、source解放、Native・音声・保存担当の閉鎖を一連で確認すること。
有料LLMや自由会話、長文、連続生成、音声履歴、通常RealTTSの恒久開放は対象外。

現在のS11は通常Controller系を再利用するが、固定producer＋SafeSinkでありNormalWindowを表示しない。
`TrialPlan`も`real_playback=0`を固定している。既存operatorのplayerを入れ替えるだけでは承認範囲が変わり、
通常GUI実再生を検証したことにもならない。前回のWAVは参照解放後に削除されており、保存済み音声を再生する試験にはできない。

現行GUIのIrodori項目はdisabledで、通常のfactory/entryもCLOSED。
`_QtPlayer`は既定device、アプリ音量0.05固定で、device選択・音量sliderはない。
停止・音声無効化・終了待機は既存実装がある。
通常Fakeの既定応答は複数文なので、単回生成試験にそのまま流用しない。
根拠は `app/normal/window.py`、`app/normal/audio.py`、`app/s11/operator.py`、`app/s11/gate.py`、`app/s1/fake.py`。

したがって以下は**具体的な試験手順と実装条件を定めた候補**であり、現在実行できる固定plan/承認票ではない。
通常入口を開放せず、既存のSyntheticController・NormalWindow・AudioPipeline・NativePeerを組み合わせる
限定GUI試験compositionを用意し、最終SHAとplan hashを確定する必要がある。
旧Owner/issuerや新しいDB owner、一般的な認可サービスは追加しない。

## 実装・固定化する最小条件

- 通常GUIの操作・停止・終了を使い、固定合成キャラクター、既存S11固定入力/短文、MAIN1件、送信1回を制限する。
  producerはローカル固定応答のみ。別文・別設定・再送信・provider変更・追加会話への逸脱を拒否する。
- 新規の試験専用rootでworker/preload/claim/generateを各1回、再生開始を最大1回、shutdownを最大1回に限定する。
  承認対象に実再生を明記し、既存S11の`real_playback=0`契約・消費済みrootは変更しない。
- base/no_ref、seed1234、候補1、既存精度/設定、SilentCipher encodeと返却波形相関を維持する。
  透かしskip、参照/LoRA、再生成、モデル/精度fallback、失敗後の自動再試行は許可しない。
- 実行前に本人が意図する出力deviceを選定し、IDを固定する。限定compositionはそのdeviceへ明示接続し、
  再生直前に同一性と接続を確認する。不在・既定切替・device変更時は中止し、別deviceへ自動fallbackしない。
- アプリ音量は現行の0.05を上限として固定。OS/機器音量は本人が聴取前に小さく設定して確認する。
  数値0.05は音圧の保証ではない。準備中の確認音や自動試聴は追加しない。
- playerのstarted/terminal/released、停止理由、Native各phase、全担当closureを本文なしで記録する。
  証拠I/Oの故障でcleanupを中断しない。NormalWindowの非表示・eventloop終了だけをclosed証拠にしない。
- Fake player/模擬Nativeで、未承認・誤device・二回目拒否、開始直前取消、再生中停止、参照解放遅延/失敗、
  終了中の通知、期限、保存結果不明を検証し、重要な接続差分を独立レビューする。

## 承認後だけ行う一回の手順

1. cleanな実行SHA、operator/plan hash、未使用root、固定source/runtime/assetsのsize/hash、
   GPU identity、対象device、当日承認を照合する。既存のruntimeを使い、依存導入や修復を伴えば停止する。
2. 本人が出力先と小さいOS/機器音量を確認し、停止ボタンを見える位置に置く。
   APIは無効のまま、限定GUIでMAIN作成、音声準備を一回だけ行う。
3. READY後に固定入力を一度送る。初期保存を確認した通常経路で固定応答の閉じた引用1件だけを生成し、
   透かし・WAV検査を通った同じclipを一度だけ再生する。最終本文の保存成功は別途確認する。
4. 通常ケースは最後まで再生する。予期しない出力・音量・破音・無応答では「停止」を押し、再生/生成の取消とsource帰還を待つ。
   中止した同じ試験で再生成・再生し直さない。今回の1件で通常完了と意図的な途中停止の両方を実証したとはしない。
5. 音声を無効化してwindowを閉じ、同じcreator・音声・DB担当の帰還を待つ。
   経過通知だけで正常終了や強制停止とせず、実故障/期限ではUNKNOWNを保存して所有を維持する。
   強制停止が必要になった場合は、その時点のexact processと影響を示して判断を受ける。過去のPID停止承認は再利用しない。
6. 閉鎖後に合成DBをread-onlyで照合する。MAIN1、turn1、SUCCEEDEDの固定本文一致、integrity、
   WAVの参照解放後処理、残留process/Job/I/O、player破棄、証拠の整合を確認する。

## 合否と承認境界

技術的PASSには、固定1件の生成・保存・透かし検査、実playerのstarted→completed→released、
Nativeの正常帰還、音声/Controller/Storageのphysical closure、期限内かつ実故障・証拠不足なしをすべて要求する。
SafeSink receiptや音が聞こえたという感想だけでは代替しない。
本人の「意図した出力先から聞こえた」「破音・途切れ・不快な音量がない」は別欄の聴感評価とし、未回答なら未確認とする。
停止ケースは取消と帰還の結果を別記し、通常再生完了PASSへ読み替えない。

必要な次回承認は、限定GUI接続の範囲と最終固定計画に対するモデルロード・短文1件の実TTS・実再生1回、
対象device/音量、SilentCipher許諾UNKNOWNに伴う今回の限定リスク、既存runtimeの通信抑止の信頼範囲である。
外部API、音声共有、通常RealTTSの恒久開放、環境変更、merge/pushは含めない。
本Task内で承認を発行したり、以前の一回承認を再利用したりしない。

未確認は、実出力先と音量、聴感、実停止、長文/連続生成、負荷時の帰還余裕、peak VRAM、透かしの独立decode/耐性。
特に前回のACK後帰還約9.88秒は設定10秒に近く、余裕が十分とは言えない。
今回の判定整理は待機時間を延ばす変更ではなく、実環境の余裕不足を解消したとも判断しない。
SilentCipher checkpoint許諾UNKNOWN、通常RealTTS NO-GO、旧source/issuer CLOSEDは維持する。
