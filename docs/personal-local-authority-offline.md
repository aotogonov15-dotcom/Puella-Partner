# Personal Local Connection — 発行・Native・子entry接続 / Offline

基準6a34feb。実認可未発行、実issuer CLOSED、RealTTS NO-GO、旧source CLOSEDを維持する。
後続963b84f基準の[承認source永続消費](personal-local-source-consumption.md)が、合成sourceに限り
root外の永続単回予約を追加する。以下の当時の検証・残件記録は履歴として保持する。
2026-10-17版の独立した方針原文はrepository内で未確認。実在AGENTS、architecture、本人のTaskを適用する。

## 変更箇所と責任

| file | 関数・責任 |
|---|---|
| app/services/personal_local_authority.py | TrialExecutionApprovalの発行/登録/consume/current/revoke/matches、source_key、effective_recipe、child_acceptの固定信頼元・認証 |
| app/services/personal_local_trial.py | from_approval、connection_recipe、bind_native/native_current、handoff_offer/receive/ready。既存予算/leaseを再利用 |
| app/services/personal_local_connection.py | require_real_authorization/validate_real_issuanceから登録approvalへ接続。実sourceはCLOSED |
| app/services/tts_native_transport.py | startでexact process/resourcesを結合 |
| app/services/tts_native_resources.py | _local_current/verification_current、resume/_receive、write/startedのhandoff/currentness照合。cleanup ownerは維持 |
| app/smoke/personal_local_trial_entry.py | mainから認証/child lease/固定assemblyへ接続、synthetic_scopeへchild approvalを渡す |
| app/smoke/personal_local_connection_entry.py | run_connection/ReviewedBindings/policyをexact child config/spec/leaseへ結合 |
| tests/fixtures/fake_tts_worker.py | 既存固定Fakeに合成認証・単回Session/phase照合を追加。旧protocol分岐は維持 |
| tests/test_personal_local_authority.py / test_personal_local_authority_integration.py | 発行・改ざん・再利用・UNKNOWN・clock・lock競合、Native異常系と単回protocol |
| tests/test_personal_local_connection.py / test_personal_local_connection_integration.py | fixtureのtrial ID/timeout選択と、登録済み経路のGUI保存/WAV/AppClose |
| docs/architecture.md / personal-local-connection-offline.md / 本書 | 現在契約の入口、旧記録との接続、保証差分と検証記録 |

## 発行と登録

`TrialExecutionApproval`はconfig/specを結合する登録済みexact型で、Launchと同じweak registryを使う。
configはtrial ID/root/runtime/全資産・権利record/本文/settings/Worker・READY・操作期限、
specはcanonical config digest、固定resolver、認可開始・終了（最大30分）、単回limitsを結ぶ。
設定JSON、argv、環境変数、disk envelopeは信頼元や復元用grantではない。

合成issuerはNativeTestGuardのfixtureと固定Fake commandだけに限定する。
`source_key(personal-reviewed-v1)`は引数・stdio・実入力を観測する前に拒否する。
実source key/provider、実capability、実行承認値は作成・保存・発行していない。
合成ドメインの公開テスト鍵は実認可の秘密ではなく、realドメインの検証には使えない。
本番issuerを開く操作・信頼元の導入・実試験には別途承認とレビューが必要である。

発行時に公開trial IDをprocess内の非返却集合へ予約し、既存exclusive_streamで専用envelopeを排他作成/fsyncする。
UNKNOWN、GC、別root、取消でも同じprocessのIDを返却しない。同じrootは永続したreceiptでも再発行を拒否する。
processを越えた公開IDの中央台帳を追加したわけではない。将来の実issuerの信頼元での非再発行契約はC前の残件である。
親approvalはexact Launchへの一度だけの消費で、以後の現在性照合とは分ける。
親approvalとLaunchは公開前から同じRLockを共有し、source revokeと既存Native effect_scopeを直列化する。
失効の完了後に、先にyieldしたTrueを使ってcreate/resume/pipe issueを進めない。
未登録copy、別Launch、clock/target UNKNOWN、失効、canonical bytes不一致を拒否し、失効を不可逆にする。
既存のSession/Worker/phase/WAV予算は同じLaunch stateを使う。別要求・同じ公開request ID・再起動で枠を戻さない。

## 既存Nativeへの接続

`connection_recipe`がTtsService、Native matches、子bindingで同じ固定resolverを使う。
合成は既存native_fake_optionsのexact commandのみ。reviewed分岐は固定Python/entry/argv/CWD/envを使う構造だが、実issuerはCLOSED。
request/queue/allocation/start/resume/wire-send/startedの既存gateを再利用し、新型の登録approvalと
同じNative process/resources object、native generation、Session、live creator leaseに結ぶ。
generation照合不一致も不可逆失効とする。recipeの照合成功だけでプロセスを起動しない。

既存creatorのretain_itemsとExitStackで入力28file、権利record、HF refs、Python2fileと祖先を保持・照合する。
lease解放前にwitnessを無効化し、解放UNKNOWNは元scope/frameを残す。新thread/pipe/Host/cleanup coordinatorは作らない。
suspended creation、debug/Job、子孫、pipe、HANDLE、owner thread、snapshot receiptは既存ownerの責任のまま。
失効後もstop/Job終了/解放/物理帰還の権限を遮断しない。

## 既存private stdioでの子entry認証

1. Resume後、親がsource MAC付きofferを既存stdinへ一度送る。config/spec、nonce、Session、native generation、親/root PID、envelope identityを含む。
2. 子は固定callerが選ぶドメインでsource MAC、target/config/spec、期限を照合する。real callerはCLOSED。
   reviewed分岐には固定argv、`-I -S -B`、Python/CWD/env/3.10.20の照合を置く。
3. 子は実PID/creation FILETIMEと新challengeを返す。親は同じJobのlive identity-known recordと照合し、offer digestと結んだcommitを一度だけ署名する。
4. 子はcommitのPID/creation/challenge/offer digestと期限を照合し、専用の排他receiptをfsyncしてからACKする。
   改ざん・再利用・期限切れ・identity不一致・保存UNKNOWNではACKしない。
5. 親がACKと現在性を照合した後だけ、既存startedを配送する。認証途中はアプリrequestを送れない。

認証control frameを通常Worker protocolへ渡さず、REQUEST診断にもechoしない。既存起動10秒期限を延長しない。
追加の継承HANDLEはなく、既存private stdin/stdoutと同じJob/debug監督を使う。
親の失効は子への追加送信を拒否し同じJobを停止する。子は自身の期限/保持scopeを照合するが、
親子に共有revocationメモリや、進行済みnative処理の瞬時取消を保証する仕組みは追加していない。

子approvalはchild-roleかつ同じPIDだけが使え、同じcreator lease下で固定module組立て・透かしbinding・guardへ進む。
親approvalからReviewedBindingsを直接取得できない。実run_workerのimport/起動は行っていない。
strict合成Workerではv4/immutable claim/prepareとhandle-only generateを通す。
期待revision/handle/runtime/Sessionを親で照合し、stale時の再準備・再送・binding更新はしない。

## 維持した保証と未検証事項

初期/terminal保存・Recovery、Session/activation/generation、WAV reservation/同一HANDLEでの限定無再生検査/
参照解放/identity確認後の削除、AppClose終了barrierは既存実装を使う。
生成、保存、WAV責任、物理帰還は別事実であり、部分成功やcleanup UNKNOWNを全体成功にしない。
private output/scratch、資産認可とruntime信頼の分離、透かし必須、Python guardの通信/外部起動拒否を維持する。

旧RealTtsLaunch、旧単回契約、`--reviewed-real`、`_APPROVED_REAL_PIN=None`、source seal/Evidenceは変更しない。
通常Personal Localの複数chunk/Turn/世代更新、旧Fake、legacy-v1の契約も維持する。
全第三者pin/PE/BoundedRuntimeViewは再導入しない。本人管理runtime family内の差替え検出・完全な未宣言import拒否・
implicit DLL探索固定は旧boundedと同等ではない。audit hookはnative全syscallのsandboxやOS通信0の証明ではない。

C前の残件: 実source authorityの信頼元・非再発行契約と別途本人承認、実Python/ABI/DLL/envの動作、
実モデル/参照・Sony等の権利判断/配置、OS通信遮断、追加Job process/RAM制限、GPU/VRAM監視、
実WAVと透かしencode。encode帰還と検出/耐性は別である。本Taskはこれらの実対象を読取・起動していない。
Windows Qt/Native全moduleの連続試験でaccess violationが発生し、原因はUNKNOWN。
本番対象のWindows構成で必要な起動/終了の安定性とowner帰還を別途確認するまで実認可/実TTSへ進めない。
分割した単独GUIの成功は、この連続実行の原因解明や全Windows suiteの通過を意味しない。

## 検証記録

既存の隔離runner/NativeTestGuardと、合成runtime/入力/strict Fake Workerだけを使用する。

| outputs配下のEvidence | 結果 | 範囲 |
|---|---|---|
| local-authority-final-p03 | 33 PASS | 修正後の発行/登録/clock/UNKNOWN/親子認証/Native境界、stale/revision/runtime/timeout、queue/wire/close、GUI保存/WAV/AppClose |
| local-authority-contracts-p01 | 65 PASS | 登録済みchild config/spec、既存Connection/First Trialの単回・lease・guard契約 |
| local-authority-related-p01 | 107 PASS | 通常Personal Localの複数chunk/Turn/Session・期限、旧Fake admission、旧Real CLOSED/単回 |
| local-authority-native-regression-p03 | 27 PASS、1 deselected | offscreenの既存Native部分起動/子孫/pipe/HANDLE/thread/receipt/AppClose。Windows必須GUIは別run |
| local-authority-trial-gui-windows-p01 | 1 PASS | 新登録Trialの単独Windows GUI、合成Store/無再生WAV/解放/AppClose、同一Native owner帰還 |
| local-authority-native-gui-p02 | 1 PASS | 既存GUIを単独Windows processで検証、旧Native Fake/FakeMedia/保存/owner帰還 |
| local-authority-astra-p03 | 独立1 PASS | live creator lease/effect_scopeと別threadのsource revokeの直列化 |

完了した各runはverification.valid=true、violations=0、Host exit=0、physical_return=true、Job active=0。
件数に重複があり、合算したunique coverageではない。合成childは既存固定Fakeを実行し、fixtureのdummy Pythonや実Workerは実行しない。

Astra HighはP1を1件指摘し、修正後の実コードと独立probeを再レビューしてOffline GO / 未解決blocking 0。
source revokeが別lockのためeffect_scope内で先に完了する競合を、astra-p02の独立1 PASSで再現した。
これは不具合再現のPASSであり正しい動作の合格ではない。同じRLockを公開前に共有する修正後、
astra-p03でscope中は失効完了せず、scope帰還後に失効し次のeffectを拒否することを確認した。
reviewerはgpt-6-astra/high指定で起動。MainはSol Very High指定、双方の実効モデルの自己確認手段は未取得。
後述のWindows連続AV発生後も実差分・baseline・Evidenceを限定再評価し、分割した27件と旧/新単独GUIの
validな帰還を独立に照合した。追加の実装blockingは特定せず、C前のWindows安定性条件を追加する限定Offline GOとした。

途中Evidenceは保持する。

- focus-p01は9 PASS、native-p02は8 PASS、self-p02は32 PASS。最終回帰と重複する。
- native-p01は1 FAIL。新recipeのPath/str形式が既存TtsServiceの照合と不一致で起動前に拒否。既存形式に揃えて修正した。
- full-p01は38 PASS/1 FAIL。12秒の合成遅延に対して試験操作期限が180秒だったためtimeout条件でなかった。
  試験を10秒へ訂正してself-p02/final-p03で確認。製品の期限・拒否契約は緩和していない。
- astra-p01は既存preflightのNamedPipe Access Deniedにより対象未到達。同じrunner/guardを変更せず許可済み実行境界でp02/p03を実施した。
- native-regression-p01は27 PASS/1 FAIL。既存GUI probeのWindows必須assertに対してoffscreenで実行した。
- native-regression-p02は全moduleをWindows backendにして再実行。GUI probeはPASSしたが、後続のUTF-8試験中に
  pytestがaccess violation（3221225477）で異常終了し、未完走。main threadはwait_untilのqapp.processEvents内、
  別Native threadはpipe prepare/ctypes/audit内にいたが、これだけで原因・既存性・変更との因果を断定しない。
  外側Hostはphysical_return=true/Job0だが、verification.jsonはなく、末尾ownerの正常cleanup/ACKはUNKNOWN。
  p03のoffscreen分割と単独Windows GUIの成功で、このp02をPASSや解決済みにしない。
- native-gui-p01は既存preflight caught-import-in-pytestが期待86ではなく1で、対象未到達。原因UNKNOWN、Hostは帰還/Job0。

全repository/既知16673-file scaleは未実施。過去の大量保持TIMEOUT・reparse除外を成功済みにしない。
実runtime/実モデル/参照本文のread/hash/copy、実Worker/GPU/TTS/API、実source発行/activation/reseal、
OS Firewall/ACL/依存環境の変更、upstream変更は行っていない。判定はOffline GOのみで、承認Cへ進めない。
