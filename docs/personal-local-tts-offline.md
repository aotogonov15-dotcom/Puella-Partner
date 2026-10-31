# Personal Local TTS v1 — Offline / Fake

2026-10-31。本人が承認した限定簡素化案の実装契約。判定対象はOfflineだけであり、RealTTSはNO-GO。
旧文書の「案B」（bounded v2）とは別契約である。旧RealTtsLaunch、schema 3–6、bounded v5、parser、
source seal、A配置、旧Evidence・消費済み枠は変更しない。

## 信頼範囲と保証差分

将来の個人ローカル経路は、本人が管理するruntimeを信頼する。全第三者file inventory、独自PE解析、
BoundedRuntimeView、custom ctypes adapterを起動条件としない。この変更では、第三者fileの実行中差替え検出、
未宣言import/metadata拒否、DLL探索範囲の固定と全依存edge照合を失う。lockfileが同等保証を与えるとはしない。
敵対的な同一ユーザーのPythonコードや同時filesystem交換を隔離するsandboxでもない。

今回有効なmodeはguarded-fakeのみ。実interpreter・upstream・model・参照音声の設定/取得/実行入口はない。
実Worker対応には、実protocol/asset custody/rights/透かし/ABIの独立確認と新しい本人承認が必要。
Fake成功やこの文書を実行許可にしない。

## 設定と認可

PersonalLocalTtsConfigはcanonical JSON bytesのversion/purpose/mode/root/runtime_id/三種timeout。
runtime_idは既存native_fake_optionsの固定interpreter/bootstrap/Fake entry/argv/cwd/environmentに結合する。
rootは既存NativeTestGuardのsynthetic fixture内に限定し、alias/reparse/hardlinkを拒否する。
任意command、entry、追加引数、環境、real modeは受け付けない。設定だけではadmissionしない。

PersonalLocalTtsLaunch.issue_offlineは、その設定に結合したprocess内Fake capabilityを明示発行する。
これは永続的なreal同意記録、LLM grant、旧source認可ではない。失効は不可逆、期限は単調時計で管理し、
自動更新/再発行はしない。旧`_APPROVED_REAL_PIN`はNoneのまま。
受付、登録、queue選択、allocation、start、prepared継続、Resume、wire-sendで現在の設定と認可を再検査する。
native ownerもwrite時とidle loopで失効を検出し、同じ資源の停止・帰還確認へ進む。
CreateProcess/ResumeThreadとstdinの未提出bufferはOS effect直前にも認可を確認し、認可lock内でrevokeとの提出順序を固定する。
lock順はstart-domain（必要な起動境界）→native resources→local認可で、revokeはnative lockを取得しない。
提出済みoverlapped I/Oは取消要求だけで未提出に戻さず、既存completion/cleanupが所有する。
Resume後のstarted通知受領もlocal認可の現在性を要し、失効を成功通知へ変換しない。
失効はWAV/保存/終了責任を解放せず、既存shutdown/kill/drain/receiptを阻害しない。

## 複数生成と世代

新local capabilityだけで複数requestを許す。旧native/Real初回試験の単回・固定文制限は残る。
Session v4以上、claim/prepare、exact activation/runtime/worker generationは既存manager/serviceが検査する。
新generationは旧workerのauthoritatively_finalized、start handoff帰還、native Snapshot.completeを要する。
poll_error/return_unknownの履歴がある旧transportからの自動restartは拒否する。
同じ_nativeResourcesを再startせず、既存service内で次generationのtransportを作る。
timeout/crash後も、旧責任の帰還確認・有効な新Session/admissionがなければ再起動できない。
Stop/取消したrequestを自動再送しない。stale通知は従来のexact worker判定で拒否する。

認可期限（発行時から最大24h）、Worker lifetime（既定4h、最大24h）、Session READY（既定/最大1200秒）、
各操作timeout（既定10秒、最大600秒）は別値。Worker lifetimeは資源準備開始からの上限で、grant延長ではない。
READY期限は初期化完了後の会話寿命に流用しない。旧nativeの最大1時間契約も変更しない。

## 維持するownerと資産境界

TtsService/CharacterSessionManager/Activation、SpeechPipeline、PlaybackQueue、AudioPlayer、OwnedWavRegistry、
保存/復旧、AppCloseのownerを再利用する。suspended create、debug、Job、exact descendant HANDLE、pipe、
owner thread、snapshot ackの帰還条件は変更しない。QProcessへの置換・事後Job登録は行わない。
UNKNOWN時は従来の責任を保持する。boundedな安全終了はUNKNOWN時に保証しない。

Fake参照音声は明示fixture root内の既存fileだけに限定する。runtimeを信頼したことから、モデルや実参照の
使用権を導出しない。LoRA/no_refはこの初版では拒否する。合成profile/WAVと既存private出力・registryを使う。
将来のreal資産の権利記録と同一HANDLE custodyは未実装・未認可であり、Fake scopeで代用しない。

bind_local_dependenciesは既存の固定tokenizer/local_files_only/透かし必須bindingを再利用する合成検証seam。
実module importや実backendのactivation入口はない。backend不在、未ready、空/不完全encodeは拒否する。
Fake WAVは無音であり、実透かしが付いているとは主張しない。
実行子は既存native_test_bootstrapのguardでimport前から保護し、通信・外部起動・実資産読取を拒否する。
Offline環境変数だけをOSレベルのネットワーク遮断と同一視しない。

## 製品経路と観測

compose_offline_localは明示Synthetic SmokePathsと有効launchを要求し、既存persistent applicationへ注入する。
Fake LLMは通常の複数Turn応答、MediaはFake。通常起動やdefault persistence OFFの設定は変えない。
設定/認可不成立ではStore/GUI/processを構築しない。新Host/preflight/別cleanup coordinatorは作らない。

observe_completionは生成件数、storage settlement、WAV cleanup、全native帰還、Qt disposalを独立して返す。
物理帰還はprocess exitや生成成功で補完しない。primary/cleanup failureも独立して返す。
総合成功flagを生成しない。Store settlementは本文保存成功とは別であり、合成DBのterminal status/本文を別に照合する。

検証には既存scripts/run_native_isolated_tests.pyを使う。新規outputs証拠と専用fixtureを指定し、
test pathは隔離作業directoryからも解決できる絶対pathを使う。guardの事前拒否probeと対象テストの違反を区別する。
途中FAIL/TIMEOUTは証拠として残し、後の成功で上書きしない。

## 検証結果と独立レビュー

最終自己検証`outputs/local-tts-final-p02`は107 PASS（新local全28件と旧Real/worker admission）、
関連回帰`outputs/local-tts-regression-p02`はWindowsで99 PASS、既存大量保持scale 2件を除外。
後者の警告1件は既存record_propertyとJUnit xunit2の形式不整合であり、guard違反ではない。
両runのverificationはvalid/違反0、監督Hostはexit0/物理帰還/Job active 0。
run間の重複を合算したunique件数とは主張しない。全repository suiteは実施していない。

独立Astra Highは実diffとfault injectionを使い、`outputs/local-tts-astra-p05`で7 PASS、
違反0、native帰還2件、Host exit0/物理帰還/Job active 0を確認し、限定Offline GO、blocking 0と判定した。
実行待ちstdinの失効後送信、失効後started受理、config検証中の期限跨ぎを修正した。
修正中のpseudo process HANDLE変数上書きも独立試験で検出し、変数分離後に正常起動・帰還を再確認した。

途中Evidenceも保持する。自己p01の相対test path、p02のreference不要なexplicit preloadとfixture配置、
p03/p04の取消通知・shutdown専用quiescence predicateを使った待機、p05の結果field誤参照、
final-p01のHANDLE変数回帰は、後続成功で消去しない。独立p01のprobe配置はguardが拒否し、
独立p02はfinding再現、p03は修正途中の起動失敗、p04は期限/別thread失効順序を検証した。
旧native回帰p01はoffscreenのWindows必須GUI拒否後、16673fileの合成保持scaleで外側180秒TIMEOUT。
監督Hostの物理帰還/Job0を確認したが、scale完走や製品帰還の証明へ昇格しない。
8290file caseの旧run成功も、除外した2件の最終一括成功とは扱わない。
Windows GUI6件はwindows-p01で別途PASS後、最終関連回帰にも含めた。

Main modelはセッション情報のgpt-6.1-sol、要求effortはVery High（実効effortの独立照会値なし）。
独立レビューはspawn時にgpt-6-astra/highを指定（実効値の独立照会は未確認）。
共有7-day Usageは開始53%、最終検証・レビュー後57%。Task単独消費とは断定しない。
実runtime/source/資産本文、GPU、実Worker、実透かし、実Media device、API、通信は未検証・未実行。
次段階は対象限定の実機読取/互換性確認と本人の別途承認であり、自動では進めない。

## Worker設定の限定互換修正（2395fe9基準）

対象LocalWorker v4の`_SETTINGS_TYPES`はgenerate.settingsの`max_ref_seconds:null`を拒否する。
一方、prepare.reference.preprocessingではnullを受け付けるため、従来の緩いFakeでは
READY後のgenerateだけが失敗する不一致を検出できなかった。

限定したread-only照合では、`prepared_voice_cache.ReferencePreprocessing`がnull/0/負値を
上限なしへcanonicalizeし、`inference_runtime._load_reference_latent`の切詰めも正値の場合だけ行う。
したがってnullから0.0への変換はこのfieldに限り同義である。実sourceのimport/実行はしていない。

Personal Localのprepare/generate送信直前に、`irodori_worker_settings.normalize_payload`を共通適用する。
prepareのreference.preprocessingとgenerateのreference.preprocessing/settingsを揃えてnullを0.0にする。
prepareへ未対応のsettings fieldは追加しない。VoiceProfile、immutable reference snapshot、Session spec、
binding比較は元の設定を保持する。Workerが返すrevisionとopaque handleも書換えない。
Workerのcanonical revisionにはnullと0.0が同じpreprocessingとして含まれる。

受付時とwire直前に未知field、型違反、非有限値、既知mode違反、非正duration_scale/num_candidatesを拒否する。
boolを数値として扱わず、負のmax_ref_seconds、nullのref_normalize_db、負seed、合法なguidance値は保持する。
schedulerのモデル依存可否、joint CFGとspeakerの組合せなどは推測で制限しない。
それらの完全な実行時妥当性をこの静的field検査が保証するとはしない。
旧Realの固定・単回契約、local以外のNative単回制限、旧Fakeの送信形式、source seal、認可、所有権機構は変更しない。

合成Workerのstrict modeは専用fixture markerでだけ選択し、既存の固定Fake entry/argv/guardを使う。
本番normalizerをimportせず、観測したWorker field型とcanonical revisionを独立に模す。
generate null拒否、cache再利用、合成eviction時の同一revision/新handleと新Sessionでの再準備を検証する。
handle差替えは既存のsource世代を更新するため、受理済み旧sourceの後続Speechは拒否する。
この既存保護を維持し、cache evictionを同一Sessionで透過的に継続できるとは主張しない。
これは実モデル/参照音声/透かし/ABI/GPUの検証ではない。実TTS NO-GOを維持する。

最終自己検証`outputs/local-settings-focus-p06`は31 PASS、
関連回帰`outputs/local-settings-regression-p04`は75 PASS、旧Fake回帰`outputs/local-settings-legacy-p07`は7 PASS。
各verificationはvalid/違反0、Hostはexit0/物理帰還/Job active 0。
null/0.0/正値の設定は通常VoiceProfile・Sessionサービスで検証し、GUIの複数Turn・保存・終了は
Smokeの空設定制約を維持してstrict peerへ接続した。cache強制evict後の新Session再準備も含む。
起動基盤/ownerを改訂していないため、全repository suiteと大量保持scaleは実施していない。
上記の過去16673-file TIMEOUT/scale除外を成功扱いにしない。

今回の途中Evidenceも残す。focus-p01のSmoke設定注入は既存契約が拒否、self-p02は一括runの180秒TIMEOUT、
cache-probe-p03はhandle差替え後の透過継続を期待した試験がFAIL、focus-p05はFakeの固定runtime IDを
別値と期待した試験がFAILだった。後者はworker/runtimeの組で照合する正しい試験へ修正した。
TIMEOUT時もHostの物理帰還/Job0を確認したが、完走の証明とは扱わない。

独立Astra High（gpt-6-astra/high指定）は実diff/限定upstream sourceを照合し、blocking 0、Offline GOと判定。
`outputs/local-settings-astra-p01`の独立fault injectionは11 PASS、verification valid/違反0、
native帰還6件、Host exit0/物理帰還/Job0。受付後のbool/NaN/未知mode/数値overflow/前処理矛盾、
nullと0.0の両方向、prepare不正値とWAV責任を確認した。追加修正要求なし。

実Worker往復、実entry/import/ABI、GPU、実WAV/透かし、実資産認可は未検証である。
実経路の接続自体も別承認を要する。次の実機試験には対象runtime・固定entry・モデル/参照1組・権利記録・
透かしbackendを明示し、最初は1 Worker/1 Session、preload/claim/prepare各1回、generate最大1回、WAV最大1個、
通信0の承認範囲と操作期限を先に固定する必要がある。timeout後も既存UNKNOWN/cleanup責任を保持する。
