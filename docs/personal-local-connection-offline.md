# Personal Local First Trial — 実接続seam / Offline

基準693b88b。承認Bの5領域を限定改訂する。実TTSはNO-GO、旧source CLOSED、実認可未発行を維持する。
後続の[発行・Native・子entry接続](personal-local-authority-offline.md)が下記未接続seamをOfflineで改訂する。
以下は6a34feb時点の契約・Evidenceを残す。実source authorityのCLOSEDは後続でも維持する。
2026-10-17原方針の独立原文はrepository内で未確認。実在AGENTS/architecture/First Trial契約と本人のTaskを適用する。

## 認可・固定解決

TrialApprovalSpecはcanonical config digest、runtime、期限（最大30分）、固定単回limitsを結合するdata。
configはtrial ID/root/runtime identity/本文/settings/全資産・権利record digest/Worker・READY・操作期限を結合する。
specの検証成功やruntime witnessは実行権限ではない。issue_realはrequire_real_authorizationで、引数の観測より先に拒否する。
このgateにはbool slot、env解除、JSON grant、capability factory、restore APIがない。Fake issuerは実capabilityを発行しない。
実capabilityの発行・子entryへの信頼できる受渡し・本人の実行承認はC前の残件である。旧RealTtsLaunch/source sealは変更しない。
現Launch.admitted/matches/tts_optionsとNativeの有効なrecipeはsynthetic専用のまま。
reviewed recipeへ結合する実Launchのmint/登録・現在性照合・Native送受信の有効化も、別途実装・再レビューが必要。
承認spec/本人の承認値を注入すれば現在の実装で直ちに実行できる、という成果ではない。

ConnectionRuntimeは承認Bのcanonical CPython3.10.20、cp310-cp310-win_amd64、固定upstream/site/SystemRoot/DLL rootsを解決する。
合成runtimeはNativeTestGuardのfixture内の固定相対layoutだけ。任意Python/module/argv/ambient envを受けない。
runtime witnessのentry/argv/cwd/site/DLL/ABI不一致は拒否する。実ABI/DLL load成功の証明ではない。
interpreter/python310.dllの2file pinとdirectory保持には既存retain_itemsを使い、全第三者pin/PE解析へ戻さない。
親のNative creatorと子の既存scopeがそれぞれ原HANDLE/祖先を保持する。新thread/Host/cleanup coordinatorは追加しない。

run_connectionは固定4moduleを組み立て、既存local tokenizer/透かし必須binding→configure_and_run→run_workerへ接続する。
合成moduleで同じ組立て順序を検証する。entry試行は外部callback前に一度消費し、UNKNOWN/例外では失効し再入不可。
登録時canonical bytesの解析結果だけを再利用する。登録bytesの変更は不可逆失効し、clock/target/revocation/live leaseは毎回検査する。
成功したadmissionや物理file照合をcacheしたり、保持中資産を再openして検証を省略する変更ではない。
ReviewedBindingsは実認可なしで取得・使用できず、bootstrapの実mainもCLOSEDのまま。
-I -S -B下のpathはrepo/upstream/site/stdlib/Lib/DLLsだけを明示し、.pth/sitecustomize/ambient PYTHONPATHを使わない。
固定DLL scopeは同じExitStackに置く。OS側のloader適合や解放効力は実証していない。

## 新trialの固定28入力

旧copy planは実行しない。新しいrole/path対応だけを定義し、取得・copy・修復機能は追加しない。

| root内path | role/用途 |
|---|---|
| cache/hf/hubの固定Base/Codec/Tokenizer snapshot6file＋refs/main3file | base/codec/tokenizer。readonly input |
| Models/44_1_khz/73999_iterationの3checkpoint＋hparams | sony。worker CWDから../Modelsへ固定 |
| assets/reference.wav | reference、exact1件 |
| licenses/stage-b-v1の既存11file | notice |
| licenses/reference-rights.json / sony-license-facts.json / personal-local-decision.json | notice、trial subjectに結合する別record |

layout=hf-v1だけが固定HF inputを認める。legacy-v1のcache拒否とcanonical bytesは維持する。
tmp/cache/torch/cache/numbaがscratch、wavが出力。input roleはscratch/output/他rootへ置けない。
全28fileをexact集合で検査し、祖先・通常file・hardlink/reparse・size/hashは既存retain_itemsが検査する。
保持中HANDLEでHF refsの40byteとrecordの期待bytesを照合する。入力censusは最大128entry/depth10で、runtime探索ではない。
不足・差替え・未知file/directory・role不一致・部分配置は停止する。子側も独立した同一検査を行う。

recordはnotice自身を除いたsubjectを参照し、自己参照hashを作らない。Sony licenseはUNKNOWNのまま。
NOT_CONFIRMEDは現在の禁止不存在の保証ではない。本人の限定判断はlicenseでも実行認可でもない。
参照申告・非公開用途・保持7日などの固定record条件は合成テスト用期待値でもあり、実recordを作成・承認したわけではない。
実対象の最終identity、最新権利判断と保持条件の本人承認がC前に必要。

## 専用policyと保証差分

PersonalLocalConnectionPolicyは合成専用policy/旧ProductReadPolicyと別exact型。共有audit hookへ別入口で接続する。
reviewed側factoryはCLOSED。合成policyはfixture runtimeだけを扱い、実targetへ切り替えられない。
固定module familyとそのpackage data/metadata、固定DLL roots、stdlib/source、明示assetだけを読む。
scratchと単一出力以外のmutation、未宣言import、対象外checkpoint、Pythonの通信/外部起動/registry操作を拒否する。
既存のctypes loader-symbol拒否も維持する。正当な実依存のnative loader要求が拒否される可能性はC前/実機のUNKNOWNとして残す。
新型だけ既知のprocess/network symbolも拒否する。これをnative全syscallの遮断証明にしない。
合成childだけは外側guardが許可する試験interpreterのstdlibも読む。dummy python.exeを実行したとは扱わない。

本人管理runtimeのfamily内を信頼するため、全file差替え検出、未宣言file/importの完全拒否、DLL探索固定・依存edge照合を失う。
Python auditで見えないnative通信/外部起動/implicit DLL loadや同一ユーザーの敵対的コードを隔離するsandboxではない。
offline環境変数やcaptured hookの拒否試験は、OS側通信0の証明ではない。

## 無再生WAVと既存責任

hf-v1だけ、TtsServiceのcorrelated生成応答後、Registryのwriter-finished/identity保存境界で検証する。
既存Registryのexact exclusive HANDLEへ読取権限を加え、同じHANDLEから最大64KiBのヘッダだけを借用する。
WAV最大64MiB/128chunk、RIFF総サイズ、PCM/float fmt、sample rate/channel/block align、非空data/frame整合を検査する。
sample本文のdecode/解析・コピー・音声device出力はしない。借用は同期creator thread内のみ、帰還後は無効。
検証失敗は成功通知にしない。WAVは既存Registryのcleanupへ戻す。writerが開いたまま、別path、identity不一致は拒否する。
inspection HANDLEの解放UNKNOWNは同Registryに保持し、削除/close成功へ昇格させない。自動re-close/修復APIはない。
認可が検証中に失効した場合も成功にしない。保存/Session/WAV/Native/AppCloseの責任は既存ownerに残る。

既存First Trial compositionのFakeMediaを使い、実音声再生0で生成→保存→参照解放/削除→AppCloseを検証する。
透かしbackend ready/非空encode wrapperの帰還は補助事実。実WAVからの検出/耐性/音響品質とは区別する。

## C前の残件

OS通信遮断のtoken/子孫への適用・実効、Job追加process/メモリ制限とGPU監視は未実装/未確認。
実runtime/ABI/GPU、実モデル・参照の最終配置とidentity、Sony等の権利record、実WAV/透かし処理は未確認。
実認可発行/信頼できる子entry handoff/本人の実行承認を別途完成しない限り実実行できない。
本Taskは実runtime・モデル・参照本文のread/hash/copy、GPU/TTS/API、OS/ACL/環境変更を行わない。
旧16673file scale TIMEOUTと未実施全suiteは解決済みにしない。

## Offline検証・独立レビュー

既存run_native_isolated_tests/NativeTestGuardのみ。実資産から派生させない合成runtime/28入力/PCM WAVを使用した。

| outputs配下のEvidence | 結果 | 範囲 |
|---|---|---|
| local-connection-final-p02 | 43 PASS | spec/resolver/guard/入力/lease/無再生WAV、stale/取消/失効/部分起動、GUI保存・解放・AppClose |
| local-connection-legacy-p03 | 32 PASS | 既存First Trialの単回/clock/creator/帰還責任・GUI |
| local-connection-registry-p03 | 148 PASS、2 deselected | 既存Registry関連回帰。下記reparse試験は未確認 |
| local-connection-related-p01 | 75 PASS | 通常Personal Local複数生成、旧Fake/起動認可、旧Real CLOSED/単回、Native帰還 |
| local-connection-astra-p03 | 独立2 PASS | 単独module/対応ABI/pycache、近似名・別ABI拒否、OS directory分類 |

各完了runでverification.valid=true、violations=0、Host exit=0、physical_return=true、Job active=0。
件数の重複をunique coverageとして合算しない。FakeMediaの操作は実音声device出力0であり、実再生成功ではない。

Astra Highの2指摘（許可family内の単独module拒否、C:\Windowsのdirectory深さ分類漏れ）を修正した。
前者は固定単独名/ABI/pycacheに限定、後者は既存os_dirsへ全3scopeで接続した。
未登録copyから元capabilityのlease枠を消費できる自己確認も、共有state更新前のadmitted gateで修正・回帰した。
修正後の実コード・独立probe・最終回帰を再レビューし、Offline GO / blocking 0。
実cap mint/Native reviewed recipe結合/child handoffの未実装を含めた限定判定であり、RealTTS READYではない。

途中Evidenceは削除/置換しない。

- focus-p01は19 PASS。focus-p02は30件中1 FAIL（captured guard試験のwarm SDK setup）、p03は30 PASS。
- wav-p01は16件中7 FAIL（policy引数型、合成runtime directory接続、待ち条件）、native-p02は2 FAIL。
  修正後native-p03は正常1 PASS、p04は不正WAV3 PASS、p05はstale/revision/GUI3 PASS。
- final-p01は41件中1 FAIL。resume取消でCLOSING中間状態をFAILED必須とした試験仮定を修正し、
  未resumeと最終Native帰還を別assertにした。製品の終了意味や期限は緩和していない。
- legacy-p01のRegistry+FirstTrial複合runは180秒TIMEOUT。Host帰還/Job0を確認したが完走ではない。
  上限を延長せず、後続runを分割した。元TIMEOUTをPASSへ書き換えない。
- registry-p02は150件中2 FAIL、Host86。preexisting_session_reparse_redirect_is_rejected と
  old_session_reparse_redirect_is_never_recovered の既存mklink子を外側guardがunguarded-childとして拒否した。
  guardを緩和せず、p03で2件を明示除外。2件の実動作は今回未確認。
- Astra probe p01はsandboxの既存preflight pipe拒否、p02はprobeのEvidence配置によるprotected-read拒否で未完了。
  p03は正しい専用root内のprobeで、同じguardのまま2 PASS。修正前不具合の動的再現PASSとは扱わない。

全repository suiteと既知16673file scaleは今回実施していない。実runtime/モデル/参照の追加read/hash/copy、
実Worker/GPU/TTS/API、OS/ACL/Firewall/依存変更、実認可/source activation/resealは行っていない。
