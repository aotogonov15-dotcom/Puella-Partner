# Personal Local Real TTS — First Trial Preparation

本書は655fec1時点の準備・提案記録。後続の明示承認で案Bを限定採用した現在契約は
[契約Bの限定採用](personal-local-tts-contract-b.md)を参照する。実試験・実資産アクセスは引き続き未認可。

2026-10-25 JST。基準 `c2762a53b1a9786709ae60efc7ecbc183f2a3af6`。
本人専用PCの個人ローカルMVPを対象とし、公開・共有・配布・販売を行わない。
**承認範囲内の準備完了対象 / 実試験NOT READY・未認可。**
Irodori/SilentCipherを維持し、[四技術修正](real-tts-technical-closure.md)と既存TtsService/Session/
native transport/asset custody/WAV/AppCloseを再利用する。Sony-free変更は行わない。

## 個人用途と現在の拒否契約

用途を狭めることと、第三者の許諾が確認できることは別である。
[前評価](real-tts-first-trial-readiness.md)のSony checkpoint許諾UNKNOWNを維持する。
個人利用が法律上許可/禁止されるとの断定も行わない。

| 項目 | 現行A（維持・今回の実装） | 変更候補B（未承認・未実装） |
|---|---|---|
| Sonyの事実 | license UNKNOWN。schema3のrights.sony=trueを満たす根拠がなく拒否 | license UNKNOWNをそのまま記録する |
| 実行判断 | 適用許諾の根拠確認後、source-owned pinと実承認が必要 | 証拠不足を認識した本人の限定リスク判断を、許諾とは独立したrecordで受ける案 |
| 必要差分 | なし。sourceNone/全rights strict trueのまま | schema改訂、Sonyに限定したtyped decision、用途/対象revision/4file/期間/各1回/PC限定のsource-bound照合が必要 |
| 根拠・影響 | 現在承認されたfail-closed契約 | **Sony許諾証拠を実行前提とする契約の緩和**。個人目標だけでは採用承認にならない |
| 維持条件 | 透かし・完全pin・private出力・帰還責任 | 同左。API/credential0、非公開/非共有/非配布/非販売、旧scope転用不可 |
| 参照音声 | 出典/同意/用途/保持の根拠が必要 | Sony専用Bで参照のUNKNOWNを緩和しない |

Bを選ぶ場合は、(1)Sony licenseの事実、(2)限定試験を選ぶ本人の判断、(3)実操作の明示承認を分ける。
decisionは現canonical plan/固定source seal/pinned notice custodyへ結合し、実値はlocal privateに置く。
`rights.sony=true`へ偽装したり、`rights_records.sony`へ本人の承認を置いてSony許可として扱ってはならない。
汎用allow_unknown、環境変数解除、新しい認可台帳、別scope/公開用途への一般化は不要である。
Bは第三者の権利取得や法的適法性を意味しない。明示的な契約変更承認・最小実装・Fake回帰・独立コードレビューが
済むまで現在の拒否を維持する。今回この変更は実装しない。

Architecture Reviewは実`gpt-6-astra`/`xhigh`で、Bはこの条件下で設計として成立すると評価した。
代替はAを維持して公式条件を待つこと、許諾が確認できる別releaseを別途審査すること、Fake検証を続けること。
Sony-free/機能省略は今回の選択肢として採用しない。

## 今回追加する最小接続

`app/smoke/tts_first_trial.py`は新しいrunner/Worker/cleanupを作らず、既存factoryの組立てだけを提供する。

- real入口はexact RealTtsLaunch型と現在のadmittedを**Qt import・path観測・資源構築より先**に検査する。
  現sourceNoneでは必ず拒否。T0、pin取得、資産copy、DACL、activationのCLIは追加しない。
- 固定Fake入口は明示された隔離SmokePathsだけを受け、native FakeとFakeMediaに固定する。
  real pathへのfallback、任意client/factory/command注入は追加しない。
- StoreのQt資源は既存owner確保後に準備し、TTS/Player等QObjectはProductCompositionがconstructor前に保持する。
  部分構築失敗は既存abort_factoryに戻し、observer失敗も同じownerで回収する。
- Chatはexact FakeClientのまま。通常Fakeの既定動作は維持し、初回TTS専用modeだけ固定一文にする。
  既存chunkerで1final＝1chunk＝同じtext digestとなることを検証する。
- 初回Fake modeはstream/create共通の一度限りの応答を既存client内で消費し、with_optionsで補充しない。
  before_sendから既存service.close_admissionを呼び、新provider entryを閉じる。成功後もconsumer失敗後も無補充。
  GUIのcanonical受付前gateそのものを追加したわけではなく、既存受付とprovider拒否を区別して記録する。
  実TTSのgeneration/phase上限は既存admissionが担い、observerの事後countをgateに使わない。

`FirstTrialObserver`は既存signalと公開quiescence/Store/Settings/Qt/WAV状態を読むだけである。
countは有界、本文/参照path/例外を出力せず、authority・ack・cleanup・retry・新threadを持たない。
重複/遅い別generation/不明な観測はUNKNOWNとなり、成功判定に昇格しない。

entryの従来no-op observeへ、固定ASCIIのstderr診断だけを接続する。
親はraw本文bufferを新設せず有限prefixで分割markerを照合し、元worker generationへ結合する。
既存private stderr tail/drainと通常logのbyte件数だけの扱いは維持する。
このmarkerが示すのは**そのworkerが非空waveformのencode wrapper正常帰還を報告したこと**だけである。
透かしの検出/耐性、生成成功、実音響、物理帰還の証拠ではない。Fakeのmarker0を実透かし成功と表示しない。

## 既存private参照を使う場合

第一候補はユーザー指定の既存private参照であり、新録音は今回の前提にしない。
具体pathはlocal限定のTask報告に置き、Git文書やtemplateには`<PRIVATE_REFERENCE>`だけを使う。
**今回は存在・metadata・内容・音響・hashを一切調べず、copy/変換/変更もしない。**
以前の使用実績、file名、キャラクター名から、本人自録・話者同意・出典・録音/原文等の権利や現在の互換性を推定しない。

| 承認後に照合するもの | 条件 |
|---|---|
| 権利 | sourceの出典、話者と録音等の権利者、conditioning/生成1件/本人だけの再生1回、copy/保持/撤回/削除の範囲を確認。現在UNKNOWN |
| file同一性 | source絶対path/通常file/reparse・hardlink/size/hashを限定readで確認。originalはread-only、原位置を変更しない |
| 形式/品質 | WAVの実codec/bitdepth/sample rate/channels/長さ/読取可否を承認内で確認。旧環境の成功を現decoder/ABI成功としない |
| voice整合 | 新root内`assets/reference.wav`へ1copy候補、neutral profileとprepared binding/settingsを同じ完全pinへ結合。LoRA/inline voice/no_ref迂回なし |
| 前処理 | 既存TtsServiceのnormalize/ensure_max/max_ref_secondsとvoice snapshotの実値を固定。既存既定は-16dB/true/30秒だが、原音声の適合や変換成功は未確認 |
| custody | root内参照をimmutableにして同owner scopeで保持。copy前後の同一性を照合し、失敗時再copy/repairなし。transformが必要なら原音声への上書きや無断派生生成を行わず停止 |
| 保存 | 参照copy/権利記録/診断の保持期限と削除手順を先に決める。生成WAVは既存Registry cleanup、別音声evidence copyは初回案外 |

## ローカル資産とGitの境界

実参照/録音/生成WAV/weights/LoRA/実試験結果/証拠log/個人設定/秘密はローカル限定。
Git対象はcode、無秘密template/docs、Fake/Mockテストと独立生成dummyだけである。
dummyをprivate音声/モデルからcopy・派生生成しない。実値を埋めたsource activationや完全pinも一時localのみで、
reseal後の無秘密sourceだけをcommit候補にする。
既存`.gitignore`のassets/private、outputs、wav/mp3等を維持し、indexのtracked/stagedも照合する。
既存trackedをignoreだけで安全とみなさず、疑わしい追跡資産はstage/移動/削除せず報告する。
今回のindex監査ではprivate/output/音声/weights候補の追跡はなく、`.env.example`のみ無秘密templateとして区別した。
証拠・検証の詳細はignoredな本Task専用outputsへ保存し、GitにはFake回帰の集約と契約だけを残す。

## 初回実試験の一括承認案（未認可）

| 固定するもの | 最小候補と残件 |
|---|---|
| 契約/commit | A維持か、別途承認/実装/review済みBかを明示。最終review済み完全SHAへ固定。現在の個人用途宣言をBや実操作の承認へ読み替えない |
| モデル | 既存固定Base500M-v3/Codec/Tokenizerの公開revision、Sony a1c4d02…の44.1k/73999の3checkpoint＋hparams、透かし維持。完全file pinはlocalで充填 |
| 参照 | 既存private候補1件。出典/権利/用途/保持条件と限定read/copyの別承認が先。現在UNKNOWN |
| 環境 | 既存Python3.10.20/torch・torchaudio2.10.0+cu128/torchcodec0.10/固定FFmpeg共有DLL候補。更新・installなし。driver/ABI/JIT/モデルsharing未検証 |
| GPU | 歴史的RTX3060 Laptop6GiB/cuda:0/BF16候補。現同一性/対応/空き/peak未確認、収容保証なし。CPU/精度fallbackなし |
| root/evidence | 以前の未使用候補をlocal報告で明示。実直前に不存在/正規化/reparse/競合を再確認。新規private DACL付き作成各1、既存ACL修復なし |
| 操作 | GUI/worker allocation/Runtime/preload/claim/neutral prepare/generate/play各最大1、固定Fake final1。credential/API/download/LLM initialize/issue/外部Authority書込0 |
| pin/適用 | 実copy元/先一覧、全source/依存/DLL/資産/notice/reference/settings/上限/時刻を完全pinへ。充填済みpin＋activation/reseal全文の実Astra最終PASS後だけ限定適用 |
| 開始/期限 | 本人のGUI・音響対応を直前確認、5分経過/離席/無回答なら再確認。待機中T0なし。新T0一度・最大60分、start10秒に全検証を含め既存各phase期限優先 |
| 書込先 | 新root内Store/Settings/characters/voices/worker/home/tmp/diagnostics/wavと専用cache、準備時のimmutable Models/assets/licenses、指定private Evidenceのみ。既存資産/環境に書かない |
| 費用 | 外部API料金USD0、cloud/有料serviceなし。電力費の金額hard capは未算定。回数・期限で限定 |
| 成功証拠 | Session READY、final1→受付1→生成WAV1→再生1、表示/保存/聞こえた本人確認、補助encode報告、Store/Settings/WAV/Media/tree/pipe/thread/Qt帰還を別判定 |

現時点の実行READY阻害は、契約Bの未採用（又はAのSony根拠未解決）、参照の権利/限定アクセス未承認、
実inventory/環境/音響の未充填と実検証、充填済みpinの最終レビューである。
まず必要な契約判断と限定準備の承認を具体化し、実実行は完成SHA/対象/回数に対する新たな明示承認を待つ。
同じchatの成果工程として進め、不要な別認可基盤やTaskを増やさない。

不一致、AのSony根拠未成立又は別途承認済みBの条件不成立、参照権利未確認、通信要求、OOM、
TIMEOUT/UNKNOWN、保存失敗、cleanup/AppClose未完、source異常は新処理停止・保全。
同ownerのcleanupだけを継続し、再起動/再生成/再生枠補充/T0変更/旧trial流用なし。
Stop/cancelはCUDA即時preemptionを保証しない。返答やEOF・kill要求を物理帰還へ読み替えない。
過去FAIL/ERROR/TIMEOUT/Qt異常/強制GC/continuous full suite未確認等は継続する。
