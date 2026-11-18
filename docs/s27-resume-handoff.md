# S27再開メモ — HERNEWWINGS / 2026-11-17

S27完了時点の判定と証拠は[完了引継ぎ](s27-completion-handoff.md)を参照する。

最新の実測と次回承認条件は[CPU/CUDA準備完了・最終試験計画](s27-runtime-ready.md)を参照する。

続報：[実TTS環境準備](s27-runtime-preparation.md)に、後続の実GPU情報照会、ProgramFiles互換修正、wire v2と導入承認案を記録した。本メモの実測は最初の非GPU準備時点である。

基準は `599adb3d9e8de2ba62f82fd95a99501a55325e69`。新PCのmainを保持し、
`codex/s27-native-prep` の専用worktreeで非GPU準備を行う。
実測・過去の記録・コードからの判断・未確認を以下で区別する。

## 引き継いだ判断

| 現在の判断と理由 | 根拠・古い案との違い |
| --- | --- |
| 新経路は責任境界と残す保証を先に定め、機能単位で段階置換する。独立した下位部品は再利用する | [2026-11-02方針 §§1–4](development-policy-2026-11-02.md)。旧10/17の作り直し回避・過去保証維持を、採用済み再設計の禁止・永久固定と解釈しない |
| 確定済み会話、同一DBの単一所有、完成と取消の受理順、保存結果不明の照合を守る。未確定本文の異常終了後救出保証は縮小された | 仕様補遺「保存・復旧」、S0。旧Recovery/退避Owner全体やjournal存在時の一律拒否を新経路に移植しない。未移行の旧契約・旧保存物は保持する |
| 音声失敗で保存済み本文を失わせない。DB受付確定で旧検査済み音声をDRAIN、新しい検査済み音声で取消。明示Stop/切替は直接取消 | S0、[S8](s8-fake-audio.md)、[S9](s9-tts-offline.md)。下位部品再利用と旧実行グラフ全体の移植を区別する |
| 通常GUIの実APIは起動中だけの明示有効化。限定試験の回数台帳を日常会話へ移さない | [ADR-0010](decisions/0010-normal-gui-session-access.md)。旧operator必須案を通常GUIについて置換。今回の実API承認ではない |
| S16の初回MAINは明示作成。S24はその完了を同じDB所有者で待ってからS11の音声準備・送信へ進む | [S16](s16-main-sub.md)、[S24](s24-s11-main-compatibility.md)、現mainの `app/s11/operator.py`。古いS11単体PASSを現mainの証明へ流用しない |
| 新PCでS11/S24を再利用し、まず非GPU Native、次に短文1件の実生成、その後通常GUIで実再生を確認する | 旧チャットの直前設計評価と最後のS27依頼（下記）。常用先で証拠を得るため。S26のPASSはS11の入力条件ではなく、旧PC診断修復を前提にしない |

仕様補遺の「初期候補」「将来要件」「未検証」を一律に採用済み・実装済みへ昇格しない。
S16 MAIN/SUB、S17会話整理、S18起動先等は後続の各文書・現コードを適用する。
S21テキスト条件付きGO、S22実API MAIN/SUB・記憶参照の成功は**過去記録**で、今回の再実行ではない。
S11 SafeSinkは実再生せずWAVを検査・解放するため、S11成功も「声を聴けた」の証拠にはならない。

### 原文・保全資料

- 最新の作業規則：[AGENTS.md](../AGENTS.md)、[開発方針](development-policy-2026-11-02.md)、[architecture冒頭の優先関係](architecture.md)。
- 移行引継ぎ：`M:\W\S27-Handoff-20261117\S27-RESUME-HANDOFF.txt`。
- 仕様補遺：`M:\P\S27-Handoff-20261116\01-context\Puella_Partner_product_spec_handoff_addendum_2026-11-02.md`。
- S0：`M:\P\S27-Handoff-20261116\06-history\Codex\attachments\beed35ca-3ba3-447d-997e-7ec58952f81e\貼り付けたテキスト.txt`。
- 旧PCチャット **Implement S1 fake chat**：thread `01a19c8a-d884-7592-88a2-f1053678efc1`。
  リモート読取りで設計評価turn `01a1acc7-65d4-7860-b645-81361952a279` と
  S27 turn `01a1acd9-2e0c-7602-abb5-85d57996639e` を確認した。
  旧PCのパス・承認を新PCの配置・今回の実行許可には流用しない。
  保全代替は `M:\W\S27-Handoff-20261117\s27-original-rollout.jsonl`。今回は履歴全体の再読・移動・マージをしていない。

## 不具合・未公開成果の扱い

- **修正済み（過去記録＋現コード）**：S11の無音/未変更watermark skip、encode結果の相関、one-shot/期限境界は[S11記録](s11-tts-trial-preparation.md)の修正を適用済み。
  S24のMAIN未作成による `s11_send_failed` は基準commitで解消。S24の152 PASS・独立レビューPASSは過去結果として保持する。
- **未解決**：旧NativeのACTIVE前失敗/Named Pipe error 5/READY保留、Qtクラッシュ原因未特定範囲、実DLL/ABI、GPU identity/CUDA/BF16/VRAM、実取消・物理GPU帰還・音質。
  新経路のFake成功で旧失敗を解消済みにしない。
- **旧S26**：保全 `03-evidence\s26` の実行記録は `conhost.exe` の画像pin拒否でUNKNOWN、GPU情報なし、cleanup完了、枠消費済み。
  `0c3f084679cc49e262bdd583b4258fca04a55e0d` はその診断準備であり、S27へ一括適用しない。
- **他の固有commit**：`00140db2a292ea39b453d781bce45a7780df50cb` → `3e93e0d56b51a458f488fad9f47b32957a45fed1` → `1278bf7f7a8dd61453b483dec698794e6b3e1a09` は10/18の旧Fake Native/cleanup系列。
  最終資料は自己検証の解消と独立レビュー・製品採用・統合未承認を区別している。現新経路へまとめて戻す根拠はない。
  読取り照合先は `M:\V\S27-R3-Verification-20261117\common.git`、原本は保全 `02-git`。
- **未コミット成果**：保全 `02-git\dirty-main` のSQLite observer修正・対応テストとLoRA補助、`dirty-047f` の旧テスト等を保持。
  startup fixtureは現mainと改行正規化後同一、provider visibilityは現mainより古い。今回の再開に上書き適用は不要と判断した。
- **モデル・資料**：保全 `05-models\hf\hub` のbase/codec/tokenizer計6件と `05-models\SilentCipher\44_1_khz\73999_iteration` の4件、`licenses\stage-b-v1` が存在。
  `_copy-audit-r3\model-and-context-verification.json` の受信時SHA256/サイズ一致は**過去照合記録**。今回はロード・再複製・全件再hashなし。
  S11改訂計画は `03-evidence\s11\s11-additional-20261104\revised-plan.json` にあるが、旧SHA/パス/日付のまま実行しない。

選定55対象の保全と過去209テスト復元成功を今回の実測へ数えない。
選定外、62アクセス拒否領域、全worktree稼働配置・旧venvの未復元は残るが、今回の固定Fake検証の前提ではない。
旧PC原本、M:保全データ、設定DB/履歴、upstream、private資産は変更しない。M:を恒久開発先に固定しない。

## 新PCの今回の確認

- **実測**：HERNEWWINGS、Windows `10.0.26300.0`、x64。開始main/ローカル追跡ref `origin/main` は基準SHAと一致、clean、remoteはPuellaのみ。
  remoteサーバーへのfetch/照会はしていない。
- **実測**：稼働repoの既存venvはPython 3.11.9、PySide6 6.11.1、pytest 9.1.1、openai 2.52.0。
  distribution metadata上、このvenvにtorch/torchaudio/transformers/silentcipher/irodori-ttsはない。runtime import・CUDA照会はしていない。
- **未確認**：別のTTS専用環境の成立、GPU仕様の実機照合、実依存・モデル閉包の互換性。このvenvを実TTS準備済みとは扱わない。

### 今回の非GPU検証

- **実測**：固定stdlib Fake Workerを使う実Windows Nativeの5件がPASS。
  preload/claim/generate/WAV検査/shutdown、generate timeout、取消、shutdown ACK後exit 9の失敗履歴保持、
  S11/S24の親operator＋RestrictedPeer＋実Native/Fake子によるMAIN作成・1会話/1生成/1保存・SafeSink・SQLite整合性を確認。
  同じcreator、exact tree/Job active 0、全process HANDLE wait 0、両EOF、I/O完了、pipe/event/descriptor/Job/process releaseを検査した。
- **実測**：新規試験の起動ではvenv Python、本体Python、System32のconhostの3 processを観測した。
  1 workerはOS process数1を意味しない。画像はCREATE debug eventのexact HANDLEで観測し、許可画像とexact recordsを照合する。
  これは試験の観測allowlistで、旧S26の画像pin契約を変更しない。
- **実測**：既存S10 Native/S11 gate/operatorの対象回帰は109 PASS。通常実行時の新規5件はopt-inなしでSKIP。
  新規実Native5件と合わせ重複なし114 PASS。過去209件を再実行・合算していない。
- **変更**：`tests/test_s27_native_windows.py` と `tests/fixtures/s27_fake_native_entry.py`、本メモのみ。
  bootstrapを固定試験用入口が消費し、既存 `fake_tts_worker.serve` を再利用する。
  `PUELLA_S27_NATIVE_FAKE=1` とWindowsを明示しない通常pytestではNativeを起動しない。
  親子のモデル・通信・資格情報・実再生を拒否し、子は `-I -S -B -u` と最小環境を使う。
  製品コード、通常入口、S11 live gateは変更していない。
- **検証限界**：S11のlive factory/start admission、実entry/child proof、資産pins、実CUDA/水印処理は今回のNative probeでは通していない。
  これらの模擬回帰と実Native/Fake成功を、実runtime/実GPU成功や旧Nativeの解消へ読み替えない。
- **途中失敗**：初期Native試験のprocess数1の仮定、終了後のimage取得、conhostを欠いた観測allowlistを修正した。
  3件の失敗証跡を保持し、製品timeout拡大やUNKNOWNの上書きで通したものではない。
  主担当の初回回帰harnessはWinDLL全面拒否がpytestのcoloramaを遮断し収集前に失敗。
  製品Native loader/モデル/通信の拒否に絞り、通常DB mutexを許容して109件を検証した。
- 別コンテキストAstra / Highの重点独立レビューで、S11のcreatorとGUI threadの混同を指摘・修正。
  最終差分にblocking findingsなし。レビュー側の実Native再実行はしておらず、コード・既存実行証拠の照合である。

実行証跡は専用worktreeのGit除外 `outputs/s27-native-*`、対象回帰は `outputs/s27-regression-r2/result.xml`。
失敗runも保持する。参照元保全データやmainへの適用・merge/pushは行っていない。

## 次の実TTS試験へ必要な条件

1. 利用する新PCのPython/runtime・upstream読取り先・モデル/codec/tokenizer/SilentCipher・DLLの恒久配置を確定する。
   不足依存の導入/更新、資産複製、OS/runtime変更は対象と影響を列挙して別承認。旧venvや秘密設定を自動復元しない。
2. 新PC GPUのname/UUID/PCI位置・driver/VRAM等を取得する方法・回数を別承認する。
   同一承認済み子worker内のCUDA ordinal/UUID/BF16確認と、必要VRAM・ABI評価を残す。S26 PASSの取得を条件にしない。
3. SilentCipher checkpoint許諾UNKNOWNを解消する根拠、またはS11限定の本人による権利上の判断を明確にする。
   個別リスク受容を許諾取得や通常利用・配布許可と同一視しない。no_refでも透かしをskipしない。
4. 最終実行SHA・clean Git、plan/operator/資産hash、新規の絶対保存先、当日承認と独立レビューを固定する。
   base/no_ref・既存固定合成短文・1 worker/1生成、実API/参照/LoRA/実再生なし、再試行/fallbackなしを初回候補とする。
   全体600秒は追加admissionを閉じ停止要求する期限であり、物理終了保証ではない。ACK待ち/帰還待ちは別budget。
5. 異常・保存不明・終了UNKNOWNでは追加生成せず、同じcreator/peer/Controller・DB所有を保持する。
   後のclosure成功で最初のUNKNOWNをPASSへ書換えない。旧試行枠・旧rootを再使用しない。

現時点ではGPU/runtime/恒久配置が未確定なので、実行可能な実TTS plan hashは未確定。
今回のテスト用synthetic planを実計画へ流用しない。RealTTS NO-GO、通常launch/entry・旧source/issuer CLOSEDを維持する。
S11成功後の通常GUI入口・実再生・実LLM結合は、それぞれ必要な差分・試験の別承認を経る。
