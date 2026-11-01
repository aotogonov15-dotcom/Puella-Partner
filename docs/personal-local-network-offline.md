# Personal Local初回Trial — PC全体切断条件 / Offline

基準ad89a61。実アダプター操作、実OS照会、通信probe、実Workerは行わない。
本番issuer・鍵・provision、旧sourceはCLOSED、実認可未発行、RealTTS NO-GO。

## 責任と接続

`NetworkIsolationObserver`は認可でも遮断装置でもない。登録済みfixture observerだけから
`TrialNetworkCondition.capture_fixture(config,spec,observer)`を作り、既存の
`TrialExecutionApproval.synthetic(...,network=condition)`へ結ぶ。本人確認経路も
`ConsentReceipt.issue_fake(...,network=condition)`を使える。設定JSON/env/disk receiptから
このlive登録を復元しない。native observerをfixture発行へ渡す経路は拒否する。

conditionはexact config bytes（trial/root/runtime/資産/権利/settings/本文を含む）とspec bytes
（期限/予算/対象を含む）、観測digest、発行approvalの実体を固定する。同じobserverの別trial転用、
conditionの再bind、コピーからの利用を拒否する。既存sourceの永続予約が成立してからbindし、
失敗しても予約を返さない。予約/registry算法の変更や新DBはない。
envelopeのnetwork_sha256は照合用データであり、復元できる認可ではない。

既存parent approvalの`current()`から毎回再読取するため、Launchのrequest/queue/allocation、
Native create直前、resume、実pipe write、started受理へ同じ条件が伝わる。
gate/effect/callbackをまたいだ正の判定を再利用しない。既存source/LaunchのRLock・
creator lease・generation/Session照合、単回予算、固定entry/argv、子stdio認証は変えない。
子がnetwork観測を自己申告して親の条件を置換する入口はない。

既存Fake fixtureの互換性のためsynthetic発行でnetworkを省略できる。これは試験用互換であり、
将来の実issuerで省略を許す根拠ではない。本番source_key(REAL)は条件を問う前に拒否し続ける。
実issuerの別途承認・実装では、対象Trialに適合する実隔離条件を必須にする必要がある。

## 観測契約と保証限界

毎回、新しいsequenceを持つ2回の完全列挙を読み、同じ親単調時計で1秒以内の一致を要求する。
1秒は観測取得の鮮度上限で、Worker起動/生成の既存timeoutとは別。既存timeoutは変更しない。
返却後の時間検査であり、OS APIを1秒で強制中断する仕組みではない。実APIの応答時間・停止時の挙動も未検証。
sequence再利用、時計巻戻り、遅い読取、例外、欠落/重複identity、coverage不足を拒否する。
adaptersは最大256、routesは最大4096。上限超過を切捨てて成功にしない。

physical/virtual/hidden/VPN/USB・テザリング/IPv4/IPv6/all-compartmentsのcoverageが全て必要。
loopback以外はadmin DOWNかつoper DOWN/NOT_PRESENTを要求する。切れたケーブル、Wi-Fiオフ、
default route不在、oper-downだけでは足りない。loopback以外の経路も拒否する。
初回の全対象fingerprintを固定し、新しい無効adapterであっても追加/消失/identity/状態/経路の
変更は失効する。状態を戻しても当該observer/condition/approval/Launchを復活させない。

`WindowsNetworkReadAPI`は遅延ロードのSYSTEM32 iphlpapiに限定し、GetIfTable2Ex(Raw)と
GetIpForwardTable2(AF_UNSPEC)を読むだけ。MIB割当は各scopeで一度だけ解放する。
解放UNKNOWNでは既存hold機構へexact frameを残し、二度解放して成功にしない。
APIは論理/物理/NDIS filterを列挙するが、それだけで全compartment・非表示device・
USB hotplug等の完全性を証明したとはしない。**native reportには完全coverageを付けず、
現状は許可不能なUNKNOWNにする。** 実backendは今回一度も実行しない。ABIもfake DLLの検証だけ。
将来C前に、実PCの全対象照合とcoverageを成立させる別承認/実装が必要。

観測はOSによる通信封鎖ではない。最後の読取からcreate/resume/sendまで、読取間の瞬間的な
再接続、新規deviceや管理者操作を原子的に排除できない。source lockもOS変更を止めない。
観測間だけ再接続して戻す動作の検出や、連続した外部通信0は保証しない。
将来は全対象の管理上の無効化を試験中維持し、本人による変更禁止・hotplug禁止、
Worker/子孫に再構成権限を与えない条件と、別承認した限定probeによる効力確認を要する。
DNS/IPv4/IPv6/native DLL/子孫/broker経由も含む外部通信0は現在UNKNOWN。
合成coverage/PASSは実Windowsの通信0の証明ではない。

## 失効と終了

失効は新しいrequest/create/resume/sendを拒否する。既に開始したownerのstop、Job/debug監督、
子孫/pipe/HANDLE/thread/receipt帰還、保存/Recovery、WAV解放/AppCloseは既存経路で継続する。
conditionはcleanup資源を所有せず、追加process操作/解放/再接続を行わない。
outer Hostのexit/Job0、inner ownerのACK/EOF/thread/receipt、保存/WAV責任は別々の証拠とする。
cleanup UNKNOWNを成功へ変更しない。

## 将来Cで本人が事前確認するローカル手順

1. 完成したローカル実行・停止・緊急復旧手順をPC上で参照できることを確認する。
   固定commit/spec/資産権利/出力先/期限/1試行上限、元の全adapter状態とidentity、復旧に必要な
   管理者操作、画面操作による復旧方法を**切断前**に本人が確認する。今回はこれらを実行しない。
2. 全外部経路の対象リストと明示したadapter無効化/再有効化は別途本人承認する。
   wildcardで全adapterを一括再有効化せず、元の状態へ戻す対象を固定する。
   Bluetooth/VPN/仮想/hidden/USB・テザリング/IPv6等の漏れや取得UNKNOWNがあれば試験不可。
3. 切断中はCodex等のオンラインサービスを使えない。認可確認・実行・停止・Evidence・復旧判断は
   事前準備済みのローカル手順だけで完結させる。オンライン承認待ちや通信復旧を成功条件にしない。
4. 途中再接続/新規device/UNKNOWNでは新処理を停止し、既存ownerが終了を継続する。
   自動再試行、枠補充、期限延長、自動再接続はしない。
5. 本人がinner owner/全子孫/Job/pipe/thread/receiptと保存/WAVの終了結果を独立確認し、
   Evidenceを保持したまま復旧する。UNKNOWNならアプリは自動再接続しない。
   ローカルで収束できない場合の本人による緊急停止・OS再起動・通信復旧の対象/条件を
   C前に明示承認する。その操作でUNKNOWNを成功へ書き換えず、証拠を消さない。

## 検証と未解決事項

focused、既存Native guard下の合成統合、Astra Highレビューの結果は今回のoutputs記録を正本とする。
実通信/実adapter/本番鍵・namespace/実runtime・資産/実Worker/GPU/TTSは未実施。
旧REQUEST UNKNOWN凍結、AV因果UNKNOWN、Native準備FAIL、過去cleanup UNKNOWN、scale TIMEOUTは
本変更で解決したと扱わず、再調査しない。旧Real/source seal/通常Local/既存Fakeを緩和しない。

API仕様参照:
[GetIfTable2Ex](https://learn.microsoft.com/en-us/windows/win32/api/netioapi/nf-netioapi-getiftable2ex)、
[MIB_IF_ROW2](https://learn.microsoft.com/en-us/windows/win32/api/netioapi/ns-netioapi-mib_if_row2)、
[MIB_IF_TABLE_LEVEL](https://learn.microsoft.com/en-us/windows/win32/api/netioapi/ne-netioapi-mib_if_table_level)、
[GetIpForwardTable2](https://learn.microsoft.com/en-us/windows/win32/api/netioapi/nf-netioapi-getipforwardtable2)。

## 今回の合成検証記録

| outputs内Evidence | 結果 | 範囲 |
|---|---|---|
| local-network-focus-p01 | 31 PASS | 初期観測/不一致/consent/lease、fake DLL。追加gateとRaw定数修正前の予備結果 |
| local-network-contracts-p01 | 155 PASS / 1 FAIL | source/consentの別PID・別root・競合・crash/UNKNOWN回帰。新設wire unit fixture不備でrun全体はFAIL |
| local-network-final-focus-p01 | 115 PASS | fixture修正後のrequest/resume/wire/started・release UNKNOWN、Raw=1、旧Real/CLOSED・旧Fake admission |
| local-network-native-p01 | 3 PASS | create/resume直前の再接続拒否、strict v4/handle-only単回/WAV解放/inner owner complete |
| local-network-app-p01 | 15 PASS | generate送信時再接続とWAV/owner帰還、無再生GUI保存/AppClose、通常Local複数生成/Session、Qt寿命11 |

contractsのFAILは未作成process状態の合成pipeにcloseがないAttributeError。fixtureを実際の作成済み状態と
poll観測へ合わせ、同じ送信拒否assertionをfinal-focusで確認した。元の失敗Evidenceは保持する。
API仕様の自己照合でMibIfTableRaw=1を確認し、初期実装/fixtureの2を修正した。実APIは実行していない。
製品制御/6秒タイマー/起動timeout/guard/assertionの変更はない。
最終focus/native/appはverification.valid=true、violations=0、Host exit0/physical_return/Job0。
inner owner complete/ACK等の既存assertionはNative/appで別に成立した。
source/consent既存項目のPASSと、contracts run全体のFAILを混同しない。
全repository、Windows Native全module連続、16673-file scaleは未実施。
独立レビューはAstra High指定・コード/差分/Evidenceの読取で、reviewerの追加test実行は0。
