# Real TTS First Trial — Authorization Readiness Assessment

2026-10-25 JST。調査基準 `3231395cd25e23b8fbe6fb0a023940943f6387e3`。
**評価文書は完成対象、実試験はNOT READY / NOT AUTHORIZED。**
本書は承認申請の条件を固定する文書であり、実資格・資産へのアクセス権限を付与しない。

## 判定を分ける

| 判定対象 | 現状 | 判定の意味 |
|---|---|---|
| 製品技術のオフライン実装 | Offline VERIFIEDを再利用 | [四技術差分](real-tts-technical-closure.md)のpin/diff/hash応答性/cacheを再実装・再試験しない。151＋追加1＋関連12 PASSと実Astra/high PASSは過去Taskの証拠 |
| 実行用の充填・検証 | 未完 | 実inventory、参照、private root、GPU/ABI、実Media、固定composition/観測手順の最終充填と適用前レビューが必要 |
| Sony重みの利用許諾 | UNKNOWN・実行不可 | code MITを重みの許可に拡張しない。内部ローカル試験という用途も自動免除と扱わない |
| 参照音声の権利 | UNKNOWN・実行不可 | file未指定、話者同意・録音等の権利・保持条件未確認。音声の取得・再生・内容確認は今回0 |
| 実GPU/TTS/Media動作 | 未検証 | Fake成功・歴史的GPU観測を現環境の成功へ読み替えない |
| 一括承認 | 条件付き案のみ | 下記の未充填項目と権利を解消してから、終了報告の対象SHAを明示して新たに承認を求める |

## Sony SilentCipherの公式根拠

対象は **Sony/SilentCipher `a1c4d021905e0dc5b24be5f68db5fc4dba410ee1`**、
`44_1_khz/73999_iteration/{enc_c.ckpt,dec_c.ckpt,dec_m_0.ckpt,hparams.yaml}`。
今回読んだのは公開HTML・README・LICENSE・Issueだけで、checkpoint/configの取得・hash・ロードは行わない。
revisionは公開source識別子であり、private資産のdigestやidentityを本書に載せない。

| 一次資料・観測日 2026-10-25 JST | 確認できたこと | 確認できないこと |
|---|---|---|
| [Sony公式README](https://github.com/sony/silentcipher)、[LICENSE](https://github.com/sony/silentcipher/blob/master/LICENSE) | READMEはcodeにMITを明記。LICENSEはSony Research Inc.のMIT文面、copyright/permission notice保持条件 | 指定HF checkpointに同じ許諾が及ぶことの明示的な回答 |
| [HF公式card](https://huggingface.co/Sony/SilentCipher)、[raw README](https://huggingface.co/Sony/SilentCipher/raw/main/README.md) | codeのMIT説明とGitHubへのリンク。cardのYAML metadata warningを表示 | weights向け許諾の明示。表示されたLICENSEリンクはHF tree/main/LICENSEで404 |
| [HF公式root tree](https://huggingface.co/Sony/SilentCipher/tree/main)、[commit](https://huggingface.co/Sony/SilentCipher/commit/a1c4d021905e0dc5b24be5f68db5fc4dba410ee1) | 閲覧時main先端は対象revision。root表示は16_khz/44_1_khz/README/config/.gitattributesでLICENSE/NOTICEの別fileを確認できず | 固定revision tree/READMEの直接取得はtoolのinaccessible/cache miss。main表示を固定snapshot全fileの完全検査に代用しない |
| [HF checkpoint directory](https://huggingface.co/Sony/SilentCipher/tree/main/44_1_khz/73999_iteration) | 上記4fileのほかopt.ckptを表示。製品閉包は4fileのみでoptimizerは対象外 | file一覧やSafe表示は許諾・内容の安全性・正確なlocal bytesの証拠ではない |
| [Sony公式Issue #9](https://github.com/sony/silentcipher/issues/9) | 対象revision/3checkpointを明記して、内部試験・商用・処理音声・重み再配布の条件を質問。閲覧時open、取得できた活動欄にmaintainer回答なし | 質問者の記述はSonyの許可ではない。非公開/未取得回答が存在しないという断定もしない |
| [公式release](https://github.com/sony/silentcipher/releases/tag/release)、[Models README](https://github.com/sony/silentcipher/blob/master/Models/README.md) | モデル公開releaseと配置説明はある | archive assets欄はloading error。archive内LICENSE/NOTICE・HF版との同一性を未検査のまま許可根拠にしない。archiveは取得しない |
| [Irodori公式Issue #32](https://github.com/Aratako/Irodori-TTS/issues/32) | ownerは同projectのlicense/ethical restrictions遵守を条件に商用利用可と回答。透かし除去は推奨しない旨も回答 | Aratakoの回答はSony checkpoint許諾の代行ではない。本製品のwatermark必須契約を変更しない |

これは「重みの使用が禁止されている」との法的断定ではなく、**現行契約で必要な許諾証拠を満たせない**という判断。
READMEのcode記載、公開download可能性、利用例、Issueの未回答、利用者の包括的承認だけではrights=trueにしない。
公式根拠が得られた場合も対象revision/4file、ローカル複製と推論、生成/処理音声、notice、用途の範囲を対応付ける。
再配布許可が不要な初回内部試験と、将来のアプリ同梱・公開・商用利用は分ける。
今回はSony/Aratakoへの問い合わせ・Issue投稿等の外部送信は行っていない。

選択肢は、(a)対象revisionを明示するSony側の正式条件/書面回答を待つ、(b)その明示条件を含む別releaseを
別途審査・承認する、(c)Sony-free/別watermarkerを別の契約変更として検討する、のいずれか。
**現行契約を維持したSony-free経路は未確認**で、機能省略・unavailable fallback・no_refへの逃避は採用しない。

## 他のモデルと参照音声

既存の固定notice bundleを原状保持する。以下のrevision/宣言は保存済み一次資料から再利用し、実重みには触れない。

| 対象 | 固定revision / 宣言 | 初回に必要な扱い |
|---|---|---|
| Irodori code | `aba0a1d28077c199ac3ab1c8af2c4592f1d0f5de` / MIT | upstreamはread-only。source全inventoryとnoticeを完全pinに含める |
| Base Irodori-TTS-500M-v3 | `236c1e56591279fc24e3c1bf6609fc06e48dde28` / 保存card MIT＋ethical restrictions | [現公式card](https://huggingface.co/Aratako/Irodori-TTS-500M-v3)も本人の明示同意なき声の模倣と誤認誘導を禁止。固定card再取得はtool error、保存bundleを維持 |
| Semantic-DACVAE-Japanese-32dim | `47376ee24834d7a05a48ebabfe3cde29b3c5e214` / 保存card MIT | 派生元noticeも保持。Sonyとは別の依存 |
| Tokenizer | `b112feef602fff752e4dac4c30af6a2c2fa41c7a` / Apache-2.0 | 固定4fileのみ、150M言語モデル重みは不要 |
| Meta DACVAE派生元 | 保存cardのSAM本文/Apache metadata矛盾を保全 | [公式maintainer回答](https://huggingface.co/facebook/dacvae-watermarked/discussions/1)は重みもApache-2.0と明示。Sonyへの拡張不可、保存原文を修正しない |

参照音声の確認書は法的権利を新設するものではない。最低限、次を**対象fileと初回用途に結合**して確認する。

| 確認事項 | 初回ローカル試験で要求する具体的な範囲 |
|---|---|
| 話者の明示同意 | 対象話者の声をconditioningして新しい短文1件を生成し、本人立会いのローカル機器で1回再生することへの同意。音源の所有だけでは代替不可。初回は本人の自録・単一話者・音楽なしを候補とする |
| 録音/原文/第三者の権利 | 録音製作者・実演・台本等に必要な権利の保有/許可と、混在する第三者音声・音楽・契約上の制限がないこと。公開サンプル/市販音声/自分で録った他人の声を無条件に使わない |
| 用途 | 内部技術検証のみ。学習/LoRA/公開/配布/商用成果/他人の模倣/クラウド送信を含めない。後の用途へ同意を繰越さない |
| file結合 | 信頼する権利記録、話者/権利者、同意日/対象/範囲/撤回窓口、source絶対path、承認後のsize/hash、WAV形式/長さをprivateに固定。声・本文・本人の識別情報はGit/通常logに置かない |
| 保持 | originalはread-only。専用rootへのcopy1件、prepare時のメモリ利用、生成WAVの一時利用、権利記録/診断の保全先と保持期限を権利者と明示合意する。現在は期限も未指定。copyやevidenceを無期限保全する同意を推定しない |
| 終了後 | 生成WAVは既存Registryのtemporary cleanupに従い、音声evidenceの別copyは初回案に含めない。immutableな参照copy/notice/証拠の削除はこのTaskやAppCloseで勝手に行わず、合意した期限に従う別の明示操作へ結び付ける |

権利確認の回答ひな形（秘密値・音声をchatへ送らない）：
「対象話者/録音等の権利者の許可があり、指定音源を新rootへ1回copyし、ローカルconditioning・短文1件の生成・
再生1回に使用できます。学習・公開・配布・remote送信は含みません。参照copy/権利記録/診断の保全先・保持期限・
削除方法は［具体値］です。相違/未確認は［項目］です。」
これに対象の非公開recordを結合し、権利根拠をAstra最終レビューで確認する。今回音声fileへはアクセスしない。

## 実環境と完全pinの条件

| 項目 | 再利用する技術・固定候補 | 残る検証と停止条件 |
|---|---|---|
| GPU/VRAM | 歴史的RTX3060 Laptop 6GiB / cuda:0 / BF16候補 | 現device同一性・ordinal対応・BF16・空き/peak VRAMは未確認。6GiBで収容可能とは判断しない。OOMは停止、CPU/低精度へのfallbackなし |
| interpreter | 既存base CPython3.10.20、`C:\Users\aotog\AppData\Roaming\uv\python\cpython-3.10-windows-x86_64-none\python.exe`候補、`-I -S -B` | bytes/stdlib/extension/VC runtime/bitnessを充填。venv redirectorやambient siteを使わない |
| 依存 | 既存`C:\onseiAi\Irodori-TTS-cuda-demo\Lib\site-packages`、保存metadataのtorch/torchaudio2.10.0+cu128、torchcodec0.10.0、transformers4.57.6、他は既存報告 | metadata一致はimport/ABI成功ではない。SilentCipher metadata1.0.5/source literal1.0.4を区別。環境変更・pip install・更新なし |
| native/DLL | 既存固定FFmpeg8.1 LGPL shared 7DLLとCUDA/torch依存、限定DLL scope | 完全file/依存閉包と信頼境界を最終レビュー。実model read sharing/ABI/JIT/registry-free importは未検証。未知要求を広く許可しない |
| entry | `app/smoke/worker_bootstrap.py --reviewed-real`＋既存RealTtsLaunch/LocalWorker v4 | sourceNoneのまま。既存TtsService owner、creator/job/pipe/thread、SessionとWAV/AppCloseを再利用 |
| 環境/通信 | schema3のexact allowlist、専用HOME/TEMP/HF/TORCH/NUMBA、offline/telemetry無効、product guard | ambient credential/proxyを継承しない。Python auditはnative全syscallのsandboxではない。信頼する完全依存閉包と既存native境界のreviewが必要。通信要求で停止 |
| 完全pin | schema3、正規化source＋exact slot、実diff再導出、pin JSON保持、root/evidence/argv/cwd/env/files/rights/voice/settings/GPU/上限/時刻 | 実model/参照/DLLのsize/hash/identityは未充填。rights=trueは根拠の十分性を自動証明しない。充填後・適用前の実Astra/highレビューを必須とする |
| 検証時間 | 全資産検証は既存creatorのstart10秒内、GUIはfresh predicateのみ | 実inventoryで10秒内に終わるかUNKNOWN。遅ければ起動せず同ownerで回収。検証省略・成功cache・期限延長で通さない |
| Session/生成 | preload→base claim→neutral prepare→exact Session READY、canonical Fake Chat final1件、LoRAなし | load-only READYを送信可としない。voice/settings/handle/activation一致必須。short finalを1chunkに固定しretry/fallbackなし |
| 実Media | 既存AudioPlayerのQMediaPlayer/QAudioOutputを使用 | device/volumeを本人と承認後に固定。再生開始/終了、聞こえた本人確認、source/backend解放を別記録。音が聞こえない場合も再生枠を補充しない |
| 実行用composition/観測 | `compose_persistent_application`、`RealTtsLaunch.tts_options()`、offline Fake Chat、既存本文なし診断を再利用 | 既存probeはFake専用guard下でのみ使用可。実試験driverへそのまま転用しない。具体的な初回用組立て・終了監視手順はまだ充填/レビュー未了。新しいWorker/認可基盤/汎用runnerは作らない |

この表はdriver/実環境が完成済みとの主張ではない。権利解決後、既存関数を使う最小の組立てと
証拠取得手順を具体化・オフライン確認してから実承認へ進む。古いmanual_tts_smokeやLLM用initialize/issueを代用しない。

ABIの公開根拠も固定版で区別する。[PyTorchの公式履歴](https://pytorch.org/get-started/previous-versions/)は
torch/torchaudio2.10.0のcu128配布を記載し、[TorchCodec0.10 release](https://github.com/meta-pytorch/torchcodec/releases/tag/v0.10.0)はtorch2.10互換を明記する。
[同tag README](https://raw.githubusercontent.com/meta-pytorch/torchcodec/v0.10.0/README.md)はFFmpeg major4–8とshared libraryを要求するが、
compatibility表には0.10行がない。release声明とこの欠落を区別し、local DLL/ABI成功とは扱わない。
[NVIDIA CUDA12.8公式release notes](https://docs.nvidia.com/cuda/archive/12.8.0/cuda-toolkit-release-notes/index.html)の
Windows CUDA12.x minor compatibility基準528.33と、12.8GA toolkit対応driver570.65は別の表である。
どちらか一つの数値だけでこのPyTorch/JIT構成を保証せず、実driverと必要機能の適合を後続の許可内で照合する。driver更新は案に含めない。

## 一括承認案（未充填・送付前条件あり）

以下は将来の一つの実証工程の案であり、現在ユーザーへ実行承認を要求するものではない。
**許諾UNKNOWNや参照未指定のまま包括承認で埋めない。**

| 固定対象 | 候補・上限 |
|---|---|
| commit | 本書を含むlocal commitの完全SHA（終了報告に記録）。実組立ての追加変更が必要なら、そのreview済みSHAへ差し替えて提示し直す |
| 試験識別候補 | `real-tts-first-01` / `0d115eb7f566461ea469a70b44722eab`。候補生成だけ、登録なし。LLM Trial Authorityのtrial/grant/T0/枠を流用しない。schema3に余分なID fieldも足さない |
| Fresh root | `C:\onseiAi\PuellaPartner-RealTTS-First-01`。今回不存在のみ確認、作成・SID/ACL照会なし。実直前に正規化/reparse/競合を再検査 |
| 実試験Evidence | `C:\onseiAi\Puella-Partner\outputs\real-tts-first-run-01`。今回不存在。今回の調査証拠先とは別。新規private DACL成立後だけ実値を保存 |
| 資産 | 上記固定Base/Codec/Tokenizer、許諾を確定したSony4file、許可済みneutral1件、全notice。copy元のexact pathとsize/hash・copy先一覧は未充填。既存cache/assets/upstreamを変更しない |
| 作成/複製 | 指定新root/evidenceのatomic private作成各最大1、必要な新規subdirのみ。既存ACL修復/既存root採用/上書きなし。承認したimmutable assetを各1copy、照合失敗時再copy・修復なし |
| 実SID/DACL | 本人/SYSTEM限定の新規directory作成・確認に必要な観測だけ。既存ACL変更なし。UNKNOWNなら使用前停止 |
| 資格/通信/LLM認可 | credential取得0、実API0、モデルdownload0、外部Trial Authorityへの書込0、LLM initialize/issue0。Fake Chatのみ |
| 時刻/枠 | 本人のGUI/音響対応を開始直前に再確認。5分以上・離席・無回答なら再確認し、待機中にT0を開始しない。新開始時刻確定1回、最大60分、既存短いphase期限を優先 |
| 起動/準備/生成 | GUI起動1、native worker allocation1、Runtime load1、preload/claim/neutral prepare各1、合成final1、generate1、実Media play1、正常AppClose1。GPU/ABI観測はこの同じworker/Runtimeで行い、別load probe/再起動なし |
| 期限 | start10秒（検証含む）、preload/claim/prepare/generate各600秒、shutdown2秒、kill1秒、cleanup10秒、drain2秒。期限到来を物理帰還としない。未完は保持し新操作停止 |
| 費用 | 外部API料金USD0、cloud/download/有料serviceなし。ローカル電力費・金銭的hard capは未算定で保証しない。GPU処理時間/回数と各timeoutで範囲を限定 |
| 保持・音響 | 参照copy/権利record/診断の保全期限・削除方法、device・volume、生成text/settingsのprivate exact値を未充填。WAV別保全copy/画面録音/音声uploadは含めない |

書込先は新root内のStore/Settings/characters/voices/worker/home/tmp/diagnostics/wavと専用cache、
immutableな`Models`/`assets`/`licenses`、指定Evidenceだけ。rootの実layoutと全fileを最終計画に列挙する。
HF hub/モデル/参照/notice/pin/source/依存は起動後read-only、scratchはtorch/numbaの空directoryのみ。
既存ownerのWAV writer/source release/Registry cleanupとStore/Settings終了に従い、別cleanupを追加しない。
driver/OSが追加書込を要求する場合は未承認のまま許可せず停止する。

実行順は、権利と対象を確定→最小組立てのオフライン確認→一括明示承認→本人対応再確認→
新private領域と許可済みcopy/完全pin/時刻の一度限りの準備→**充填済みpinとactivation/reseal全文の実Astra最終レビュー**→
PASS時だけ限定activation→GUI1回起動→Session READY確認→本人の送信1回→Fake final/生成/実play各1→
表示/保存/音響/全cleanup/正常AppCloseを別判定→reseal・最終照合。
どのphaseでもblocking/UNKNOWNなら後続を開始しない。T0確定後の待機時間も有効期間に含め、延長しない。

Stop/切替は古いexact authorityと配送を閉じ、遅いWAV/通知の責任は同generationに残す。
cancelはCUDAの即時preemptionを保証しない。初回成功経路で余分な切替/停止試験をして枠を増やさない。
OOM、通信要求、許諾/identity/pin/権限不一致、TIMEOUT、部分起動/結果UNKNOWN、保存失敗、Media未解放、
tree/pipe/handle/thread未帰還、AppClose未完、source seal異常は停止・保全。再起動/再生成/再生/再発行/
T0変更/旧trial採用を行わず、期限後も既存ownerのcleanupだけを継続する。

## 検証・独立レビュー

今回は文書のみ変更。既存コード/検証を再利用し、実Qt/Fake/実モデルの再実行は行わない。
文書リンク・固定revision/上限とschema3の静的整合、Git差分、保護対象比較を確認する。
実Astra/highサブエージェントの重点レビューは許可境界・custody・実行条件と根拠の扱いを対象とし、
既存4修正の無変更codeを再審査するものではない。実行証拠・判定は本Taskの終了報告と
ignored `outputs/real-tts-authorization-readiness-01`へ保存する。
過去FAIL/ERROR/TIMEOUT/Qt native異常/強制GC、continuous full suite未確認、旧cold fixture/Git fixture未確認、
Response05原因UNKNOWN、P3、2026-10-17方針の独立原文所在UNKNOWNは継続する。
