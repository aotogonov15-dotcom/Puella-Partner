# Response05 Fake Speech未配送の調査

2026-10-24 JST。基準commit `4817f30452e2496c1e891a7064b74540833bec36`。
**Response05の未配送原因はUNKNOWNを維持する。製品Speech不具合も、本人の選択誤りも確定していない。**
今回は通常GUIの保存・終了成功を引き継ぎ、実API再送、実資格取得、新trial、source有効化を行わない。

## 通知・生成・再生の条件

1. `PersistenceChatBridge`はsemantic SUCCEEDEDとcanonical final envelopeを照合し、exact UIへ受領させる。
   terminal保存の耐久完了は別責任であり、Speech開始条件と混同しない。
2. bridge/Inputが未終了、Stopなし、exact selection/request/fenceが現在であることを各callback後も確認する。
3. `ProductPersistence.voice_for_request`がaccepted requestの凍結済みplanからvoiceを解決する。
   text-only planではNoneとなる。画面の表示名や音声選択の本人申告はplanの機械的観測を代替しない。
4. `begin_interaction`はexact Chat/activation authority、SessionとTTS sourceのprotected READYを要求する。
   bridgeはそのinteractionの所有を確認した場合だけ、canonical finalを一度feedしfinishする。
5. pipelineのchunk配送、TTS accepted/result、queue、player開始は別段階である。
   finalが渡ったことだけで生成・再生成功にはならない。取消、artifact/source/WAVの物理解放も別責任である。
6. UI/Bridgeだけの完了ではquitできず、既存AppCloseが全ownerの物理回収を確認する。

voice不在、開始拒否・例外ではテキスト完了を維持する既存契約がある。
`speech_sent`は試行終了を示し、配送成功の証拠ではない。
詳細は[bridge契約](ui-speech-bridge.md)と[Product Speech READY](../app/models/product_speech_start.py)を参照する。

## 保存されたResponse05証拠との照合

既存`outputs/send-recovery-real-run-05/normal-gui-final-verification.json`および直近実行報告を読み取り専用で確認した。
Completed1、Store SUCCEEDED1、exact finalのGUI表示・保存一致、正常AppCloseと物理回収全16項目true。
feed、生成要求、生成WAV、再生開始はすべて0。最終集計も0であり、途中captureだけの見落としでは説明できない。

accepted requestの音声plan、voice callback結果、bridge live、begin拒否位置は未記録だった。
したがってchunkerや生成・Mediaだけの問題と断定できず、以前のレビューPASSも未配送原因の確定証拠にはならない。
会話本文や秘密値を本書へ転記せず、旧証拠への診断追記・書換えも行わない。

## 最小変更とオフライン確認

- `SpeechDeliveryObservation`は最後の試行1件の不変・本文なし診断。accepted planのtext-only、固定stage、
  voice解決、正常begin帰還値と直後の所有確認、feed/finishの正常帰還、例外のboolを記録する。
  Noneは未観測であり不受理の証明ではない。診断は再送・取消・保存・終了判断に使用しない。
- 既存observerは診断を今後のresponse JSONに併記する。配送・生成・再生の既存独立カウンタを維持する。
  新認可基盤、Speech再試行、fallback、Stop/cleanup緩和は追加していない。
- Windows実Qt/Fakeで実`compose_smoke`とQMenu音声操作、既存main再開、合成50,000文字Character、
  旧会話と無関係な6文字finalを使用する。65秒Fake応答待ちも同じGUI event loopで確認する。
  text-only対照では同じ保存・表示・正常終了とfeed0が成立し得ることを確認する。
  これはResponse05の内部状態の推定や本人申告の否定を意味しない。
- bridgeの安全拒否、voice例外、begin/feed/finish return loss、Stop・切替・再入・終了を回帰する。

## 検証中に判明した集計不備

初回focused試験はpytest60 PASS、host exit0・物理帰還trueだったが、runnerの最終隔離集計はERRORとなった。
WindowsがpreflightのPIDをtarget子processへ再利用し、同じ`boundary-PID.jsonl`へ追記した。
既存path集合差による集計がその追記を除外し、ready4/finished4/children4となったことを実ログで確認した。

集計を既存のfile別行offset方式へ揃え、再利用logのtarget追記を回収する最小修正を行う。
新規のviolationは検出し、preflightの意図的拒否は混入させない。消失・切詰め・不正JSONは拒否する。
Native guard、拒否条件、host帰還、各ownerの責任は変更しない。初回ERRORを後続PASSで消さない。

## 検証・レビュー・保護の記録

Task証拠先は`outputs/fake-speech-recovery-01/`。旧trialの実rootではない。
全試験は既存Native Isolationをimport前に成立させ、network/SDK/credential/SID/ACLを拒否する。
実TTS/GPUやupstream importは行わない。Astraの実subagent呼出し・model/effort・最終handoffは同証拠先へ保存する。
最終関連回帰は197 PASS（FAIL/ERROR/TIMEOUT/SKIP各0）。runner exit0、host物理帰還true、
残job0、隔離ready5/finished5/children4/violation0でvalid=true。
音声3経路はfinal feed各1、生成・Fake再生はdirect各2、短文・65秒待機各1。
全4経路でStore1、exact GUI/保存一致、Qt loop0、quit/physical全16項目true。
text-only対照のobserver exit2は期待値として残し、音声配送成功とは扱わない。

先行probe2 PASS、初回focused60 PASSと隔離集計ERROR1、Astra独立probe9+5 PASSも別々に保持する。
最終レビュー判定・local commit・保護比較・共有UsageはTask報告と実行記録に記録する。

旧実root/証拠、Authority全entry、candidate/trusted metadata、保護manifest、既知DB4、保留branchを維持する。
DB4は存在のみを確認し、内容読取・stage・変更はしない。Irodori-TTS/Aratakoおよび旧GUI保全への変更操作はない。
実Windows DACL/実API/実音声の今回検証、continuous full suiteは未実施。
過去のFAIL/ERROR/TIMEOUT、Qt native異常、強制GC、13 Git fixture ERROR、P3の継続記録は解消扱いにしない。
