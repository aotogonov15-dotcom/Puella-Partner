# 実TTSのadmission・entry・物理帰還契約案

2026-10-24 JST。調査基準は `6b0de7ae3a433fe44ccb3d485d99ef7292fcef22`。
**Status: 三差分は後続Taskでオフライン実装範囲に限定して採用 / 実TTS実行は未認可。**
現在の実装・検証範囲は[Native接続の報告](real-tts-native-integration.md)を参照する。
以下の「候補」「未実装・未承認」は本書作成時の設計記録で、後続の限定採用状況は同報告を正本とする。
現行の[Fake-only admission](product-tts-admission.md)、[ADR-0001](decisions/0001-activation-authority.md)、
[ADR-0002](decisions/0002-physical-ownership.md)の権限・owner・帰還条件は緩めない。
モデル・依存・許諾の既存調査は[前Task](real-tts-offline-preparation.md)を再利用する。

## 最小構成の選択

製品のownerは引き続き **TtsService一つ**とする。CharacterSessionManager、activation authority、
AssistantSpeechPipeline、PlaybackQueue、AudioPlayer、OwnedWavRegistry、AppCloseCoordinatorをそのまま使う。
LocalWorker v4の通信、VoiceEngine、InferenceRuntimeを別実装しない。LLM Trial AuthorityをTTS認可台帳へ拡張しない。

技術的な変更候補は次の三つに絞る。いずれも**別途設計承認後の実装対象**である。

1. TtsServiceに固定real recipeの検査を追加する。既存Fakeと同じ全admission境界を通し、実試験compositionだけから注入する。
2. 既存bootstrapのreal-disabled部分に、固定環境・完全offline資産を検査して既存LocalWorkerへ入るentryを接続する。
3. real generationだけ、TtsService内部のprocess/pipe部分を既存native primitiveへ置換する。
   同じgenerationでQProcessとnative launcherを並走させない。Session/WAV/終了判定のownerをもう一つ作らない。

前Taskの「直接base interpreterならQProcessのみで足りる」案は、現時点では採用できない。
venv redirectorを除去しても、torch・Codec・Tokenizer等のnative依存からdescendantが生じない証明にはならない。
現行 `_on_process_finished()` は直接process終了でWRITER_FINISHEDを立てるため、未知のdescendantを許したrealへの拡張は危険である。
Python audit hook、事後PID列挙、後付けJob所属、pipe EOFだけでその欠落を補わない。

推奨は、保留branch `codex/stage-c-native-worker-feasibility` の
`1278bf7f7a8dd61453b483dec698794e6b3e1a09` を**読み取り専用の設計参照**とし、
既存TtsServiceの内部資源としてsuspended creation・Job custody・exact return primitiveを再利用する経路である。
固定Fake用native owner/pipe/bridgeは製品向けdrop-inではない。branchのmerge・checkoutやソース移植はしていない。
これは単なるenable flag追加ではなく、製品transport接続の契約変更であり、未承認のまま実装しない。

代替は、全依存を含むsingle-process性が検証可能になるまでFake-onlyを維持すること。
独立Stage C CLIの成功は製品Session/Media統合の代替にはならない。
native接続が過大な変更になる場合も、帰還条件を弱めず実試験を保留する。

## 満たす範囲と残る差分

| 境界 | 既存実装で使うもの | 最小変更・未検証事項 |
|---|---|---|
| admission | preload/generate/claim/prepare/queue/start/最終commit/wire-sendの再検査、既存typed failureとreceipt | 固定real recipeの追加は未承認。default/未知/失効は従来どおり拒否 |
| 起動 | generation allocation前のexact authority、start return loss中の所有権、同期再入barrier | real用native transportの接続と部分起動receipt。QProcess直接帰還の意味をrealへ流用しない |
| Runtime | upstream LocalWorker v4、VoiceEngine、immutable runtime generation | pinned offline解決、registry-free Tokenizer接続、SilentCipher ready検査が未接続 |
| Session | explicit preload→base claim→neutral prepare→exact binding、継続的READY検査 | realのv4能力・Runtime動作は実環境未検証 |
| 結果 | canonical final-only、exact accepted request、WAV reservation/writer/media receipt | real WAV形式・音響・GPU依存は未検証 |
| 終了 | 旧generationのcallback隔離、退役receipt、Registry retry、AppClose全owner barrier | tree/pipe/native owner thread帰還を既存物理barrierへ合成する接続が必要 |
| 権利 | 保存済みnoticeと固定revisionを保持 | Sony重み・neutral referenceの権利は未確定。起動不可 |

## Admissionの実行契約案

`ADMIT = 対象一致 ∧ 許諾確認 ∧ 環境/資産pin一致 ∧ private出力先検証 ∧ 有効期間内 ∧
操作枠内 ∧ exact authority有効 ∧ 全所有権の引受け可能`。どれかがUNKNOWNなら拒否する。
これは新たな認可基盤の仕様ではなく、後続実装が既存検査に加えて確認すべき述語である。

| 確認項目 | 検査位置・拒否時の責任 |
|---|---|
| source/recipe | 承認commit、bootstrap/upstream/依存file、interpreter/DLL、完全pinの一致。任意entry/引数/env/manifestだけでは許可しない |
| 権利 | Base/Codec/Tokenizer/透かし重みと参照話者・利用範囲が確認済み。code MITからcheckpointへ許可を推定しない |
| path | fresh private root、親を含むreparse/junction/置換/衝突拒否、固定CWD、出力/一時/cache/settings先。既存ACL修復なし |
| 操作境界 | preload/claim/prepare/generateの受付、queue、allocation、callback後、native作成直前、Resume直前、wire-send直前で再照合 |
| 有効期間 | 本人操作可能確認後の承認済み開始時刻から最大60分候補。期限到来は新規処理を閉じ、同じownerのcleanupのみ継続 |
| 一度限り | 新worker allocation1回と合成final1件からのgenerate1回。開始/受付handoff前に当該枠を消費し、UNKNOWN/失敗時も戻さない |
| cleanup | 失効後もshutdown/stop/drain/receipt settlementを許す。新しいgeneration・再生成・再生への権限にはしない |

枠は既存compositionとTtsServiceのexact generation/requestに結び付ける。別台帳・grant発行機構は作らない。
新allocationを拒否する条件と、割当済みexact generationの正常wire/cleanupを許す条件を分ける。
一般admissionで「generation数が1だから全部拒否」とし、最初のpreloadまで遮断してはいけない。
現行serviceは障害後の新requestで再起動できるため、**初回試験の自動restart禁止は現在保証済みではない**。
real recipe追加時に上記の単回制限と、prepare/generateの自動fallback/再送も拒否する差分が必要である。

拒否は既存の固定理由 `worker_not_admitted` 等で返し、本文・path・raw例外をUI/logへ出さない。
割当前はcanonical unallocated receipt、割当後はそのgenerationのphysical pendingを保持する。
fake finishedやSession READYを作らない。遅い成功通知で新activationを復活させない。

完全pinの必須項目は、schema版、承認scope/期限、repo/commit、root/evidence、interpreter/entry/argv/cwd/env、
upstreamと依存file/DLL、全model/ref/notice、GPU対応、Session voice/settings、各phase timeout/回数、出力先、適用/reseal差分である。
欠落・余分な項目・未知のschemaを拒否し、code側の承認対象と照合する。manifest自身を権限の信頼元にしない。
実値は後続承認範囲でprivateに充填し、通常文書にSID・digest・private referenceや本文を載せない。

## Entry・引数・環境・入力

以下は**未実装の固定entry形**であり、そのまま実行するコマンドではない。

| 項目 | 固定案 |
|---|---|
| interpreter | `C:\Users\aotog\AppData\Roaming\uv\python\cpython-3.10-windows-x86_64-none\python.exe` 候補。venv redirectorを直接workerにしない。実bytes/ABI pinは未充填 |
| argv | `-I -S -B`、本repoの `app/smoke/worker_bootstrap.py`、提案mode `--reviewed-real`、承認root絶対path、private完全pin絶対pathだけ。任意module/追加引数を拒否 |
| CWD | 新rootの `worker`。root/source/manifestの一致をstdlibだけで検査し、検査完了までupstream/torch/Codecをimportしない |
| sys.path | 標準libraryに加え固定repo/upstreamと `C:\onseiAi\Irodori-TTS-cuda-demo\Lib\site-packages` の必要箇所だけ。site.addsitedir/.pth/sitecustomize、ambient PYTHONPATHを使わない |
| env | SystemRoot/WINDIR等の必要OS値と専用HOME/TMP/TEMP/cacheだけのallowlist。OPENAI/HF token、proxy、ambientcredential、user siteを継承しない |
| offline | HF_HUB_OFFLINE/TRANSFORMERS_OFFLINEとtelemetry無効、専用HF_HOME/TORCH_HOME/NUMBA_CACHE_DIR等。通信拒否をGPU import前に成立させる。env flag単独を通信遮断証明にしない |
| DLL | 保存済みFFmpeg8.1 LGPL sharedの固定7 DLLとCUDA/torch依存を照合。process内の限定DLL directory、固定PATH候補だけ。global PATH/driver/venv変更なし |
| models | 前Task記載のBase500M-v3/Codec/Tokenizer revision。root内の排他的snapshotとrefs/mainを固定し、旧global cacheへfallbackしない |
| Sony | 許諾確定したcheckpoint/configの全fileを固定。CWD基準 `../Models/44_1_khz/73999_iteration` を専用root内だけで解決。欠落・不一致・watermarker unavailableは起動/READY拒否 |
| reference | 使用権確認済みneutral WAV1件、正確なpath/size/hash/形式/長さ/話者範囲をprivate pinへ。新root `assets/reference.wav`候補。LoRAなし、no_refでSession条件を迂回しない |
| generation | 短い固定の合成final1件（chunk1件に収まる長さ）、samplingの完全snapshot、output reservationは既存Registryだけ。本文をargv/env/通常診断へ載せない |

entryは既存LocalWorkerの `_configure_standard_streams(sys.stdin, sys.stdout, sys.stderr)` を再利用してから
`run_worker`へ入る。stdin/stdoutはUTF-8・errors=strict、stderrはUTF-8・errors=backslashreplaceに固定する。
これはupstream mainが行う処理を省略しないためで、Windows locale/PYTHONIOENCODINGに依存しない。
parent側も既存のUTF-8 JSONL framing/不正encoding拒否を維持する。

現在のVoiceEngineはBaseをrevisionなしで要求し、RuntimeはTokenizerにlocal_files_only=Falseを渡す。
初回はupstreamを変更せず、承認済みsnapshot/refsの固定と通信拒否で別revision探索を拒否する。
ただしoffline指定だけではAutoTokenizerのoptional import→Windows Registry経路を除けない。
既存Stage BのLocalFastTokenizerを同じPretrainedTextTokenizer wrapperへ接続する限定bindingを候補とする。
この**製品entryへのbinding接続は未実装・未承認**で、vocab/BOS/pad/right-paddingの非退行確認が必要。
新VoiceEngine/Runtime/JSONL protocolを複製せず、entry内の固定依存解決に限定する。

SilentCipherのinstalled metadataは1.0.5、source literalは1.0.4。許諾・完全file pinと実import/ABIは別に確認する。
元実装の「例外を捕捉して透かしなしで続行」は許可しない。ネット拒否や重み欠落を透かし無効化の手段にしない。
entryの限定binding案は、既存 `SilentCipherWatermarker._load_backend` の戻り値がNoneならloadを失敗させ、
既存 `ready` と非空波形のencode経路正常帰還を本文なしで観測するものとする。
既存 `run_worker(..., engine_factory=VoiceEngine)` を使い、新しいengineを複製しない。
このbindingも未実装・未承認。透かし処理の正常帰還を検証できなければ成功・再生へ進めない。
これはdecodeによるpayload回復率や透かし耐性の実証ではなく、その品質は別の未検証事項として残す。

## Sessionから実Mediaまで

1. TtsServiceがpreloadを受付し、allocation/start receiptをSessionへ相関付ける。
2. preload成功にprotocol v4、character_sessions/prepared_voice_handles/no_ref、explicit unclaimedの検査を行う。
   load-only READYは製品Session READYではない。
3. exact Session/runtime generationでbase claim、neutral referenceのprepare、handle/revision/settings一致後だけACTIVEにする。
   各同期callback後もactivation・admission・bindingを再検査する。
4. 最初の試験ではFake Chatのcanonical completed finalから既存final-only pipelineへ1回配送する。
   実LLM/API/credentialは0。ユーザーはSession READY確認後に一度だけ操作する。
5. 既存TtsServiceがrequest/accepted identity・WAV reservation・出力path・Runtime/bindingを照合する。
   result受信、WAV検証、queue受渡し、Media play開始/終了を別々に記録する。
6. AudioPlayerの実QMediaPlayer/QAudioOutputを使う。実device/volumeは承認後に固定する。
   EndOfMediaやplayback terminalをsource/native解放とみなさず、既存release receiptまで待つ。

成功は「final1→accepted generation1→成功WAV1→再生1→source解放→writer/Registry回収→AppClose全barrier」である。
Fake試験の無音WAVやFake Mediaは、実際に聞こえること・watermark・実device解放を証明しない。

## process帰還と既存ownerへの合成

現行QProcess用の `_WorkerGenerationRecord` と transition/terminal batchが、Sessionへの帰還・WAV writer完了の唯一の公開元である。
real接続では下位のnative資源をそのrecordが所有し、**直接process exitを物理完了callbackへ渡さない**。
内部transportの具体的な型/呼出し変更は承認後に最小実装し、汎用backend frameworkは作らない。

| 境界 | real接続で要求する観測 |
|---|---|
| 作成前 | generation/partial resource slotを先に保持。exact executable、argv/env/cwdを最終再検査 |
| 起動 | suspended作成、実行前Job所属、exact process handle/creation identity取得後だけResume。return lossで再作成しない |
| 実行中 | debug/Job/pipeを既存native primitiveの専用owner threadで駆動。GUI threadへ同期診断runを移植しない |
| direct exit | exit code/statusは原事実として保持するが、tree-return・writer完了・Session retirementを発行しない |
| 全帰還 | 全exact process handle signaled、creation照合、debug EXIT/Continue処理済み、Job active0と全記録/accountingの一致 |
| I/O | 作成済み各pipeのEOF、overlapped read/write/cancel完了、buffer/handleの所有権解消。EOFとprocess帰還は別判定 |
| 公開 | 最終snapshotのreceiver保持・ack/receiptを確認し、native handle解放失敗はpendingへ。raw例外/bytesの通常公開禁止 |
| 完了 | native owner OS threadのexact帰還も既存AppClose barrierに含める。Qt bridge deleteLaterや論理thread終了通知で代用しない |

既存native branchは、固定Fakeでこれらのprimitiveを実証しただけである。
製品request/generationとtransport、start return loss、失敗cohort、WAV writer/Session retirementへの接続テストは今後必要。
native ledgerはTtsServiceが保有する一つの資源で、別サービスにSession/WAV cleanupを委譲しない。
QProcess用Fakeは維持し、realの物理完了を正規化する一点で既存transitionへ合成する。
既存のNotRunning分岐、FailedToStart、`shutdown_and_wait()`、`_shutdown_prerequisites_met()`、Qt disposalも接続対象である。
native部分作成後のFailedToStartを「processが一つも存在しない」に変換しない。
direct exit/NotRunning観測だけではreal recordのauthoritatively_finalizedを立てず、tree/I/O/threadのpendingをbarrierへ加える。
最終snapshotはGUI側の既存ownerが保持・ackしてからnative threadを終了させ、その独立handleのsignaled観測後に
物理完了を公開する。thread帰還待ちとsnapshot ackが互いを待つ循環を作らない。
GUI threadで同期join/debug pumpを行わず、既存のquiescence再評価で未完責任を観測する。

製品接続では**追加return observer threadを作らない**方式を選ぶ。
参照branchのFakeNativeOwnerを丸ごと移植せず、Job/debug/pipe/receipt primitiveと一つのcreating threadを再利用する。
同branchの `FakeNativeReturn` は別のnon-daemon observerで、`thread_returned=True`はownerの帰還を表すだけである。
その値をobserver自身の帰還や製品safe quitへ読み替えない。
TtsServiceの既存quiescence再評価から、保持したownerのexact OS thread handleをzero-time waitし、
signaledとhandle close receiptを確認するまでnative transport slotを保持する。新しい監視thread/cleanup ownerは設けない。
creating threadは子process作成前に自分の独立handleのhandoffを完了する。Thread.startの前からstart slotを登録し、
部分起動/return loss時はthread object・取得済みhandle・未取得handoff責任を保持する。
handle未取得やstart結果UNKNOWNを「threadなし」に変換しない。再startせず、同じslotの引受け/帰還確認を待つ。
receiver破棄やack遅延時もfinal snapshotとthread責任を保持し、AppCloseをBLOCKEDのままにする。

### Stop・切替・AppClose

| 操作 | 現在の責任と維持する意味 |
|---|---|
| Stop/cancel | exact interactionのqueued生成/再生を取消、active生成の遅い結果はdiscardしWAV回収。cancel_pendingはactive CUDA処理をpreemptしない。Stop成功をGPU停止と表示しない |
| 同じCharacterのConversation切替 | 旧Chat/Speech/play authorityを閉じる。exact Session/Runtimeを再利用できても旧結果は新会話へ配送しない。旧writer/source責任は残る |
| Character切替・Session close | 旧SessionをCLOSINGにしcorrelated retire_runtimeへhandoff。Runtime破棄をlogical closeで先取りせず、旧generation帰還までreceiptを保持 |
| AppClose | 新規admission閉鎖→pipeline/Chat/queue/player/TTS停止→Store/Settings/Session/WAV/native資源を含む全barrier再確認。正常quitはすべて解消後だけ |

既存のstart10秒、preload/prepare/claim/generateは通常のgeneration上限600秒（個別設定がある場合はその短い方）、
shutdown grace2秒、forced terminate後kill timer1秒を試験のために延長しない。
native資源回収は参照primitiveの10秒上限/帰還後drain2秒を別の回収期限として明示する。
これは既存Fakeのtimeout変更ではなく、提案real transportの追加物理barrierである。
回収期限超過は完了にせずBLOCKED/pendingを保持し、通常quitを拒否する。

TIMEOUT/異常終了/不正protocol/OOM/pin失効/結果UNKNOWNでは新規生成・再生・worker再起動を閉じる。
元のprimary outcomeとstop失敗、観測失敗、現在のpendingを分けて保全する。
Stop要求の成功やreturn loss後のアクセス拒否を帰還証拠へ読み替えない。
同じownerのshutdown/stop/drain/cleanup retryは許すが、startや生成の再試行はしない。
未取得receipt/子process/pipe/WAV/source/native threadを捨てるforce quitを正常終了にしない。

## 許諾・権利と実機だけの確認

| 区分 | 次の実行前に必要なこと |
|---|---|
| 許諾 | Sony checkpointの対象revision/全fileと内部試験・生成物利用の適用条件を公式根拠で確認。現時点UNKNOWN |
| 参照権利 | 指定neutral音声の話者同意、複製/voice conditioning/生成物の利用範囲、保持先/期間。現在未指定 |
| notice | Base/Codec/Tokenizer/FFmpeg等のnoticeを固定。Meta保存cardの旧SAM表記とApache metadataの矛盾を履歴ごと保持 |
| 静的技術 | interpreter/source/venv/DLL/全資産pin、registry-free binding、native transport製品接続とFake回帰、本文なし診断 |
| 実環境 | 現在device対応/VRAM余裕、DLL/ABI、full Runtime load、neutral prepare、実watermark/波形/再生、CUDA中停止遅延と物理帰還 |

2026-10-24の公開一次資料再確認では、[Sony Issue #9](https://github.com/sony/silentcipher/issues/9)はopenで回答を確認できない。
これは許諾の不存在を断定する証拠ではなく、本試験の許諾確認が未成立という判断である。
[Meta公式回答](https://huggingface.co/facebook/dacvae-watermarked/discussions/1)は重みのApache-2.0を明示するが、
保存済みcardの原矛盾を消さない。独自の再許諾・透かし省略の判断はしない。
過去GPU試験はcomponent開始前の依存失敗で、full RuntimeのVRAM適合/実TTSは未検証。

## 検証対応と後続承認

本Taskは既存Native Isolation runnerでWindows実Qt＋固定stdlib Fakeを使い、admission、exact READY、
timeout後の旧process帰還、crash、active writer退役、shutdown ack後のdeadline、同一Character切替、
古いsourceとlate workerのAppClose責任、Media解放を重点確認する。新しい試験基盤は追加しない。
これは上記**現行契約の観測**であり、未実装のreal recipe/entry/native接続のテストではない。
既存42＋173 PASSやResponse06成功は再利用し、実Windows DACL・GPU・実Media成功へ読み替えない。
新runの件数・途中失敗・実Main model/effort・Astra実spawn/turn_context/finalは
ignored `outputs/real-tts-execution-contract-01` の報告へ保存する。

| 今回の要求対応 | 既存Fake検証の代表node（`tests/`内） |
|---|---|
| admissionと同期再入 | `test_tts_worker_admission.py` 全件 |
| preload/claim/neutralの順序 | `test_character_session.py::test_manager_activates_only_after_correlated_claim_and_neutral_prepare` |
| 継続READYとexact退役 | 同fileの `test_session_readiness_is_exact_pure_and_continuously_revalidated` / `test_active_session_close_waits_for_correlated_runtime_retirement` |
| timeout/crashとwriter | `test_tts_service.py` の delayed_timeout_process_exit / process_crash / shutdown_ack / active_generation_retirement / timeout_transitionの5 node |
| 論理取消と物理帰還 | `test_conversation_speech_lifecycle.py` のsame_character_switch / old_physical_ttsの2 node |
| Mediaの旧通知/解放 | `test_audio_player.py` のphysical_source_release_barrier / late_events_from_stopped_backendの2 node |
| AppClose | `test_app_close_coordinator.py` のreal_qprocess_active_tts / late_materialized_character_worker / stalled_physical_ownerの3 node |

上表の省略名の完全node IDはrunnerのpreflight.json/JUnitを正本とする。
新native接続のstart loss/partial Job/descendant exit/ack/owner thread barrierと、entryの資産/依存解決は
承認後の実装時に既存Fake fixtureへ接続して検証すべき項目であり、今回の57 PASSには含めない。
とくに非UTF-8標準streamからの日本語JSONL往復・UTF-8境界分割・不正UTF-8拒否、
native thread handle取得遅延/部分起動/start return loss、snapshot ack遅延/receiver破棄、
owner帰還前後のzero-time観測/handle close失敗でquitを拒否する回帰を必須とする。
別observerを使わない設計を変更する場合は、そのobserver自身の独立帰還barrierを含む再設計・再承認が必要。
過去FAIL/ERROR/TIMEOUT、Qt native異常、強制GC、13 Git fixture ERROR、continuous full suite未実施、
Response05原因UNKNOWN、P3、2026-10-17原方針の独立原文所在UNKNOWNを引き継ぐ。

後続の**オフライン設計変更・実装承認**では、上記三差分とADR-0002のphysical barrierを保ったnative接続を対象にする。
全tree/pipe/threadの帰還条件を削らない。実装後にFake故障回帰と実Astra/highレビューを行い、その最終SHAを実試験対象にする。

**実環境の一括承認案（現在は未充填・実行不可）**:

| 対象 | 操作上限・固定先 |
|---|---|
| ID/root/evidence | `real-tts-first-01` / `C:\onseiAi\PuellaPartner-RealTTS-First-01` / `C:\onseiAi\Puella-Partner\outputs\real-tts-first-run-01`。未作成・未予約、開始前に再確認 |
| commit | real接続を承認・実装・レビューした最終完全SHAへ固定。本Task文書commitだけでは実行不可 |
| assets | 前TaskのBase/Codec/Tokenizer固定revisionと、許諾解決済みSony全file、neutral1件。copyするsource/dest/size/hashをprivate pinへ明記。現時点Sony/neutral未充填 |
| runtime/device | 上記base Python/CUDA venv/固定FFmpeg、cuda:0/BF16候補。現在device/ABI照合1、worker/native owner thread/Runtime起動各最大1 |
| 操作 | 最小SID/DACL観測、新規private root/evidence作成、承認fileのみ新規copy、preload/claim/neutral prepare各1、generate1、実Media再生1、通常AppClose1 |
| 書込先 | 新rootのworker/assets/Models/cache/tmp/wav/diagnosticsと専用Store/Settings、指定Evidenceのみ。既存upstream/モデル/cache/ACLは変更しない |
| 時間/費用 | 本人GUI/音響対応確認後最大60分候補。既存短いphase期限優先。実API/credential0、外部API費用USD0、cloud GPUなし、ローカル電力費未算定 |
| 最終gate | 許諾/権利・技術差分の採用承認、対象pin充填、適用/reseal差分の実Astra/high最終PASS、直前本人操作可否確認 |
| 停止 | 不一致/UNKNOWN/通信・credential要求/OOM/TIMEOUT/保存失敗/子process残存/Media未解放では追加実行せず保全。同じownerのcleanupだけ継続 |

実Stop/Character切替のGPU故障試験や二度目の生成はこの初回上限に含めない。
GPU/ABI照合は同じ一回のworker内でRuntime load前に行う案とし、別GPU load試験やpreflight workerを追加しない。
未確定の権利・pin・transport接続を「本人確認済み」で代替しない。
本書はこの承認を発行せず、既存旧trial/grant/T0を再利用しない。
