# Personal Local First Trial — 承認A / Offline

基準e496738。別型Launchとentryの合成検証であり、実認可・実TTSはNO-GO。
旧RealTtsLaunch/source seal/schema 3–6と、通常Personal Localの複数生成は変更しない。
後続の[実接続seam改訂](personal-local-connection-offline.md)は別layoutのhf-v1を追加する。
以下のlegacy-v1/Fake契約と旧Evidenceは維持し、実issuer/entryのCLOSEDも継続する。

## 境界と責任

PersonalLocalRealTrialConfigはtrial ID、固定本文/settings、runtime recipe identity、明示asset集合と
noticeへのrights参照、認可とは別のWorker/READY/操作期限を保持するcanonical dataである。
TrialRuntimeTargetは将来Bで充填するpathのデータだけ。entry/argv/cwd/envはcodeから組み立て、
任意commandやambient credentialを受けない。recipe hashは実file bytes/ABIの検証ではない。

PersonalLocalRealTrialLaunchは既存Fake型と別のexact型。登録済みprocess内capabilityだけを使い、
JSON・copy・Fake issuer・real-disabled dataから実認可へ昇格しない。issue_realは引数を読む前に拒否。
issue_syntheticはNativeTestGuardのfixture内と既存固定Fake commandだけを許す。
発行時は既存exclusive_streamで専用envelopeを排他保存/fsyncし、UNKNOWN・途中失敗でも再発行しない。
disk envelopeは合成試験資料であり、実権限の信頼元でも復元用grantでもない。

Sessionはreserve_session内のobject作成前、Workerはgeneration allocation前、各phaseは最初の受付で
単回枠を消費する。同じ内部要求の再検査は許し、同じ公開IDの別要求は拒否する。
preloadとWAV予約後のgenerateだけ、新型では元の内部objectを維持する。旧経路の再構成は維持する。
枠の消費をadmitted=Falseへ読み替えず、同じWorkerの後続phase・cleanupと区別する。
Native startはexact process objectへ結合して一度だけ消費し、別transportによる迂回を拒否する。
Native buffer受付でもphase/frameを一度だけ受け付け、未提出bufferは既存effect_scope内で現在性を検査する。
期限逸脱・失効・現在性UNKNOWN・対象確認失敗は同じ登録済みcapabilityを不可逆に失効させる。
未登録copyの拒否は元capabilityを失効させない。失効後のwrite拒否は既存forced stopへ進み、cleanup権限は失わない。

資産はruntime信頼と別で、base/codec/tokenizer/sony/reference/noticeの合成bytesだけを扱う。
既存retain_itemsの同一HANDLE/ancestor保持をNative creatorのExitStackへ接続する。
lease entry/borrowed recheck/releaseのthreadを固定し、release前にexact live leaseを無効化する。
Native witness、create/resume、started受理、buffer受付/未送信writeと応答受理はlive leaseに結合する。
lease取得は一度だけ消費し、解放後やUNKNOWN時の再取得で現在性を復活させない。
解放UNKNOWNは同じ既存primitive/frameで保持し、再open/再closeや成功へ変換しない。
全第三者inventory・PE解析・BoundedRuntimeView・custom ctypes adapterは導入しない。
将来の実runtimeを個人管理対象として信頼するため、旧bounded経路の全file差替え検出、
全依存inventoryに基づく未宣言import拒否、DLL探索の固定を同等には保証しない。
明示assetの保持/照合と合成policyの拒否試験を、このruntime全体の保証へ拡張しない。

## Entry・protocol・guard

worker_bootstrapの専用mode --personal-local-first-trial は追加するが、実entry mainは常にCLOSED。
薄いassemblyは既存configure_and_run→stream設定→run_worker(engine_factory=...)を合成moduleで検証する。
実upstreamのimport/resolverと実認可の受渡しは未有効化であり、B/Cの承認を必要とする。
Native統合の合成Workerは既存の固定fixtureを使い、新entryのlease/policy scopeへ接続する。
既存run_native_isolated_tests以外のHost/preflight/cleanup coordinatorは作らない。

専用policyは既存stage_b_child.install_guardの別exact型入口を使う。旧ProductReadPolicyのsource認可は
緩和しない。合成childのstdio/source/stdlibと明示asset、private scratch/単一予約WAVだけを許す。
未承認import・Python auditのnetwork/process/registry・資産mutationを拒否する。
外側NativeTestGuardがconstructor監視用に事前読込するSDK等は、合成child内のmodule aliasを除いてから
専用guardを設置する。外側guardは残し、scope帰還後はそのguardが終了Evidence writeを管理する。
このscope切替は実runtimeのsandboxやnative syscall隔離の証明ではない。

v4/必須capabilities/explicit-unclaimed→immutable base claim→neutral prepareを既存Sessionで検査する。
settingsは既存共通normalizerを使い、raw profile/snapshotを変えない。
generateはprepared handleのみ。reference/reference_revisionを送らず、Worker内部fallbackを選ばない。
親の期待handle/revision/runtimeと応答を照合し、不一致では成功・再準備・再送・binding更新をしない。
準備bindingなしのreference-first generationも新型では拒否する。
透かし必須wrapperは既存bind_local_dependenciesを再利用。合成backendだけで欠落/未ready/不完全encodeを拒否する。
合成WAV・合成encode markerは実透かしや実WAV形式/音響品質の証明ではない。

## Compositionと未検証範囲

compose_offline_first_trialは既存persistent factory、固定一文のFake provider、FakeMedia、合成Storeを使う。
生成件数・terminal本文保存・WAV解放・native物理帰還・Qt終了を別々に観測し、部分成功を総合成功にしない。
保存/Session/OwnedWavRegistry/Stop/AppClose、suspended creation/debug/Job/子孫/pipe/HANDLE/owner thread/
snapshot ackの責任を再利用する。通常起動やdefault persistence OFFは変更しない。

追加Job process/RAM制限は今回は適用しない。既存Fakeのvenv redirectorを含むtreeと、将来の直接Pythonを
同一視しない。OS上の制限効力・GPU/VRAM上限・native通信遮断は未検証で、B/C前に別途確定する。
既存debug/Job custodyを外したり、環境変数だけをネットワーク遮断の証明にはしない。
実runtime/venv/model/checkpoint/reference本文・実Worker/GPU/TTS/APIは使用しない。
Sony等の実権利判断、実資産配置とCWD、実認可、ABI、実透かしはUNKNOWN。
承認AのOffline GOをBのread/hash、Cの単回実行へ自動昇格しない。

## 検証記録

途中Evidenceはoutputs/local-first-a-*に保持する。p01/p02は内部要求identityとprepared型照合の接続漏れ、
p03/p04はfixture構文エラー、p05/p06は検証guardのSDK事前読込、p07/p08はWAV予約後の要求再構成、
p09はWAV registryの世代directoryとscope帰還、p10/p11は異常通知/timeout注入条件を修正した。
integration-p01の退役理由とSmoke参照名の試験仮定も修正し、途中FAILを削除・成功扱いにしない。
既知16673-file大量保持scale TIMEOUTと過去除外は未解決。全repository suiteは今回未実施。

最終自己検証（既存隔離runner、合成資産のみ）:

| Evidence（outputs/配下） | 結果 | 対象 |
|---|---|---|
| local-first-a-self-p13 | 27 PASS | 新単回契約、strict protocol、異常系、GUI保存/WAV/AppClose |
| local-first-a-regression-p01 | 75 PASS | 通常Personal Local、起動認可、旧Real CLOSED/単回、Native帰還 |
| local-first-a-regression-p02 | 67 PASS | settings、旧Fake、Native部分起動/子孫/receipt、資産guard（大量scale除外） |
| local-first-a-receipt-p01 | 4 PASS | 排他receipt/保存UNKNOWN、実issuer拒否、固定target data |
| local-first-a-reviewfix-p01 | 60 PASS | 修正後の新契約32件と通常Personal Local28件 |

各完了runはverification.valid=true、violations=0、Host exit=0、physical_return=true、job_active=0。
上の件数には重複があり、合算した独立coverage件数とは扱わない。

Astra High独立レビューは当初Offline STOP（2件）:
clock/targetの確認UNKNOWNからの復活と、creator lease解放後のcached Native witnessを指摘。
local-first-a-astra-p02の2 PASSは不具合の再現assertionであり、合格動作ではない。
同一登録済みcapabilityの不可逆失効とexact live leaseへの接続/一回取得へ修正した。
独立local-first-a-astra-p03は修正後の期待動作2 PASS、同じguard/帰還条件を確認。
lease probeは実retain_itemsとNative公開状態を模したprocess-free検証であり、実Worker故障の再現ではない。
p01はsandbox内の既存preflight pipeアクセス拒否で対象に未到達。そのEvidenceも維持する。
修正後60件を含む実コード再レビューの最終判定はOffline GO、追加blockingなし。
実認可/実entry有効化は未実装・CLOSEDのまま。RealTTS GOへ昇格しない。
