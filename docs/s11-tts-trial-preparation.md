# S11 限定実TTS試験の安全修正・準備

2026-11-04。基準main: b591f296a30dc87da7e1f5e96973a177b635ee70。
今回の追加承認は水印検査・一回限定operatorの実装/オフライン検証と、固定GPU読取り診断1回まで。
実モデル・音声生成・実API・キー取得・環境変更・downloadは実施していない。
実モデル実行はNO-GOのまま。Sony重みの個別リスク受容判断も未承認。

## 水印の成功条件

S10候補の非空/個数チェックだけでは、SilentCipherが無音をencodeせず元波形を返すskipを拒否できなかった。
先行合成probeは11 FAIL/6 PASSでこの不足を再現した。

normal entryはencode前の独立float32 CPU snapshotでshape・有限値・正のpowerを確認し、
出力も同shape・有限値・正power・実際のサンプル変化を要求する。
in-place処理でも比較元が変わらず、無音・NaN/Inf・underflow・未変更・短縮を拒否する。

runtime.synthesizeの共通境界に短命なencode完了記録を置いた。
同じ呼出し中の同一watermarkerによる1回のencode完了と、そのexactな音声候補・sample rateを
返却SamplingResultへ相関する。前回の記録、別watermarker、encode後の改変、部分成功、例外後残留は
保存へ渡さない。成功/例外のどちらも記録を破棄する。
既存VoiceEngineの生成/保存/closeとv4 reply形式は維持し、旧Ownerや新しい認可台帳を移植しない。
これはencodeの正常帰還と波形の整合の保証であり、復号検出性能・音質・実モデル成功の保証ではない。

## S11専用の一回限定経路

app/s11は通常Controller→AudioPipeline→WorkerSynthesizer→NativePeer→既存LocalWorkerを使用する。
通常GUI、通常Native/entry、旧source/issuerは引き続きCLOSED。
python -m app.s11もCLOSEDで終了する。環境変数・設定JSON・CLI switchで有効化しない。

最終実行に明示承認されたtrusted operatorだけがrun_approved_trial(plan, approval)を呼ぶ。
これはS5と同様のローカル作業上の境界であり、悪意ある同一利用者に対する暗号認可serviceではない。
approvalのboolやJSON自体を本人同意の証明にはしない。実行SHA・計画hash・当日・clean Git、
Sonyの個別本人判断・GPU metadata・inventory/review・runtime通信抑止の信頼範囲の承認を外側で確認する。
今回このlive関数/contextは呼び出していない。

- planはimmutableなLaunchSpec、明示root、file size/hash、GPU期待identity、固定合成文/settingsを結合する。
- 新規root/非reparse祖先とexclusive・fsync済みstart/worker/各phase記録で枠を先に消費する。
  失敗でも戻さず、同rootの別process再起動でも再使用しない。
- 親子ともpreload→base claim_character→no_ref generate各1回だけを許可し、shutdownは最大1回。
  参照・LoRA・追加生成・モデル/CPU/精度fallbackは許可しない。
- 子は第三者runtime import前に親の同一handoff・期限・file pinsとchild-start消費を確認する。
  CUDA identity/BF16確認は将来承認後の同一子内、モデルロード前だけで行う。
- 固定Fake producerは合成キャラクター・入力・閉じた引用一文だけを既存保存経路へ渡す。
  speakerへ接続しないSafeSinkで通常のWAV検査結果を受領する。実再生・音響品質は対象外。
- 予定外要求、異常、期限後の返答は追加admissionを閉じ、古い結果を採用しない。
  600秒は停止要求/admissionの上限で、GPU/Nativeが物理帰還する時刻の保証ではない。
- S11のNative startだけoptional admission_checkを利用し、資源取得前・CreateProcess直前・Resume直前で
  session/600秒・start10秒を確認する。通常経路の既定NoneとCLOSEDは変わらない。
- UNKNOWN時も同じcreator/peer/ControllerとDB所有を保持して帰還を待つ。
  result.jsonの最初のUNKNOWNを後のcleanup成功でPASSにしない。最終閉鎖は別closure.jsonで記録する。
  evidence I/O失敗・eventloop中断でも所有者を放置しない。

ACK待ち10秒とACK後の帰還待ち10秒は別budget。
Terminate成功・ACK・EOFだけでは帰還とせず、既存exact tree/I/O/release receiptを維持する。
CUDA途中取消の実測は今回のオフライン成功で代替しない。
既存upstreamのtorchaudio.save失敗時soundfile.writeへのlocal保存切替は残り、
モデル再生成fallbackとは区別する。最終保存失敗/不明では停止する。

## GPU読取り診断の結果

固定exe/NVML size/hash/offline NVIDIA署名を確認し、専用coordinatorで承認済み照会を1回だけ開始した。
期限後のCreateProcess/Resume/子孫実行を防ぐ修正と厳密なResume戻り値チェックを独立レビューした後に実行した。

結果はUNKNOWN / OPERATION_UNKNOWN。process作成・再開後に停止要求を行い、exit124、
exact treeの全2 process帰還、active0、全HANDLE wait0、pipe EOF、cleanup完了を確認した。
stdout/stderrはともに0 bytes、NVML image観測なし。原因の発生箇所は保存証拠から特定できない。
過去のNVMLエラーと同じ原因、又はPython版の差が原因とは断定しない。

単回枠は消費済み。追加照会・再実行は行っていない。
現在GPUのCUDA ordinal対応・VRAM・BF16可否は未確認。
NVMLのindex/UUIDが仮に得られても、それだけでCUDA ordinalや実BF16成功を証明しない。
実行コードhash・private結果・asset inventory・旧試験証拠はignored outputsに保持し、Gitに含めない。

## オフライン検証・独立レビュー

- 新S11水印60件＋既存S10 launch35件は95 PASS。
- S11 gate/child/期限のFake回帰53件、operator8件、GPU coordinator19件。
- S10全90件と新S11 140件を合わせ、関連対象は重複を除いて230件。
  統合runで228 PASS。既存stdlib Fake子processを全面拒否guardが遮断した2件は、
  exact Fake entry/argv/environmentだけを許可して個別再検証し2 PASS。
  実Native/モデル/GPU/ネットワーク/資格情報はオフラインrunで拒否した。
- 途中の検証起動はtemp親directory未作成、JUnit host情報取得、Popenの型定義を壊すguardで
  setup/collection ERRORになった。専用tempと報告用合成metadata、型を保つ拒否guardへ訂正した。
  製品timeoutやassertionを緩めて解消したものではない。
- Astra / Very High指定の別コンテキストread-only独立レビューを実施。
  水印相関、期限境界、one-shot、保存/UNKNOWN所有権を重点確認。
  実行前GPU reviewの2期限指摘と主担当のResume値指摘、S11 start期限指摘を修正・回帰化した。
  実モデルの権利や実ABI/GPU成功をレビューPASSへ含めない。

## 実モデル試験へ残る条件

Sonyの公式checkpoint許諾回答は未確認、許諾UNKNOWN。本人によるS11限定の権利上リスク受容判断は未承認。
no_refでもSilentCipherは必要で、水印の迂回では解消しない。
GPUの失敗原因・対象identity/VRAM/CUDA/BF16と、実runtime/DLL inventory/ABIも未解決。
追加GPU診断・環境修正を自動で開始しない。

残件を解消した最終plan/operator hashと実行SHA、モデル/codec/tokenizer/Sony、入力・回数・保存先・期限・
中止/帰還条件を明示し、権利判断と実モデル/GPU実行を別途承認してからだけ進む。
旧Native READY保留、Qtクラッシュ原因未特定範囲、実取消/実音響/物理GPU帰還は引き続き未検証。