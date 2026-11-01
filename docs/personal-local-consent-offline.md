# Personal Local — 本人明示確認・固定namespace / Offline

後続の[Windows OS読取境界](personal-local-windows-offline.md)は実backendの読取構造と合成検証を追加する。
以下の初回実装記録・Evidenceは維持し、本番承認・鍵・provisionを開放しない。

基準cceec2d。合成本人承認から既存永続予約・Fake Launchまでの接続だけを追加する。
本番issuer、本人承認、鍵読取、namespace provisionはCLOSED。実認可未発行、旧source CLOSED、
RealTTS NO-GOを維持する。将来の実行commitは今回の実装・レビュー後に別途固定し、基準SHAを流用しない。

## 責任分担と順序

`personal_local_consent.py`は固定対象、合成OS観測、一時challenge、登録済みconsent receiptを扱う。
`personal_local_source.py`はそのreceiptを既存の永続予約へ接続し、`personal_local_authority.py`は
予約確認後のapproval/envelope発行を担当する。Native、子entry、保存、WAV、AppCloseのownerは追加しない。

1. 合成known-folder観測と合成private directoryで明示的に新namespaceを準備する。
2. 不変`ConsentSubject`へレビュー済みcommit SHA、SID、安定承認ID、config/specのcanonical bytes、
   namespaceのpath/ID/実体identityを捕捉する。config/specはtrial ID、固定runtime/entry/argv、
   資産identity・権利record、本文/settings、単回予算・期限を含む。
3. 同じbytesを表示し、対象digestと一時challengeに結び付いた対話的な確認を合成する。
   前後でcommit/SID/対象/期限を照合する。取消・例外・非対話でもchallengeを再使用しない。
4. exact型・weak registryに登録されたreceiptを同じconfig/specのsourceへ一度だけ結ぶ。
5. 既存`OfflineAuthority.registry`と`RequestBudget._publish`で承認IDの予約を確定する。
   保存結果UNKNOWNや発行失敗でも枠を返さない。新しいDB/schema/予約方式は作らない。
6. 確認済み予約から既存approval・Fake Launchを一度だけ発行する。

source reservationとtrial envelopeの`consent_sha256`は表示対象digestを結ぶ。
親子間では既存の認証済みofferとenvelope SHA、creator lease、子の実体照合をそのまま使う。
Worker JSONLへconsentやchallengeを送らず、protocol v4とhandle-only generateを変更しない。
disk receiptは再発行の根拠にならない。既存のconsentなし合成sourceは別の合成namespaceに残り、
どちらも実sourceの代わりにはならない。`source_key(REAL)`の閉鎖条件は変更しない。

## 本人確認の信頼限界

今回の対話、SID、commit観測、owner/DACLはすべて明示的なfixture providerである。
実コンソール入力、実ログオンSID取得、実鍵、署名、Windows本人在席認証は実装・実行しない。
GUIクリック、入力文字列、JSON、環境変数、コピー済みreceiptを本番の信頼元にはしない。
本番の四つの入口はcallerデータ・OS・鍵へ触れる前に拒否する。

SIDはアカウント識別であり、同一SIDで動く悪意あるコードから意思・在席を証明しない。
合成providerが与えるcommit観測はGit履歴の真正性証明ではない。本番provider、鍵供給、
レビューcommitと稼働codeの結合、本人確認の実OS backendは別の承認・レビュー対象として残る。
自己申告した設定でこれらのCLOSED入口を開く切替は設けない。

## 固定namespace

論理pathは`<OS既知フォルダーAPIで取得したLocalAppData>\PuellaPartnerRealTTSAuthority\v1\`。
`LOCALAPPDATA`環境変数を読まず、fixtureではguard配下の合成known-folder観測だけを使う。
本番のknown-folder API呼出し、実directory作成、ACL設定、実鍵配置は今回行わない。

既存のprivate directory interfaceとregistry/writerを再利用する。namespaceはtrial rootから独立し、
`consumption/`に既存schemaの台帳を置く。owner SID、DACL、祖先reparse、canonical path、
parent/directory/database identityを照合し、損傷・不明を修復しない。owner/DACL異常は合成観測で注入する。
実filesystemのidentity・alias検査と、合成ACL modelの検証結果を区別する。

`namespace-ready.json`は全private作成scopeの正常帰還後だけに既存writerで公開する。
scope帰還UNKNOWNではmarker不在のnamespaceを再開しない。既存namespaceの再開はmarker、
registry identity、exact artifact setの一致を必要とし、consent/Launchを復元しない。
再開は既存registry/schema/quick_checkと`_records`でrow/record/orphan/pendingも検査し、
予約directoryとrecordのowner/DACL/reparseを合成観測する。検査でUNKNOWNを観測した同じnamespaceは復活させない。
予約directoryは同じprivate creation scopeで作成し、公開前後と各currentでsecurityを照合する。
そのscopeの帰還UNKNOWNでも消費記録を返却せず、Launchを発行しない。
初期化、予約、再開で使う固定namespace ID/SID/pathをauthority markerにも結ぶ。
準備・発行に使う同一lockをsource/approval/Launchと共有し、合成観測変更とNative effectを直列化する。
各内部gateでは予約を増やさず、現在のconsent/期限/namespaceと既存row/recordをread-only照合する。
正の判定をgate間でキャッシュしない。UNKNOWN・失効後は復活させない。

同一ユーザーが台帳一式を削除・巻戻しすることへの耐性、敵対的な同時path交換に対するOS sandbox、
電源断・媒体が成功を偽る場合の耐性は保証しない。全台帳削除後のprovisionで承認を補充する運用は禁止する。
合成known-folder観測の差替えは本番保存先選択の権限ではない。

## 維持する既存契約

期限切れ・失効は新規Native操作を拒否するが、開始済みownerのstop/receipt/物理帰還、保存、
WAV解放、AppCloseの責任を閉じない。Job/debug、子孫、pipe、HANDLE、thread、ACKは既存実装が所有する。
旧Real単回、通常Personal Local複数生成、旧Fake、資産lease、透かし必須、private output、local-onlyを維持する。
全第三者runtime pinやDLL探索固定について旧boundedと同等の保証を追加しない。
REQUEST原因UNKNOWN、AV因果UNKNOWN、過去cleanup UNKNOWNとscale TIMEOUTは解決済みにしない。

## 検証とC前条件

検証Evidence・途中FAIL・レビュー結果は`outputs/local-consent-task-p01/report.json`に記録する。
focusedは表示差替え、challenge取消/再利用、commit/SID/対象/期限、copy、namespace異常、
保存UNKNOWN、別PID/root競合と再起動相当を扱う。統合は既存strict Fake Worker/Native/GUI compositionを再利用する。
Hostのexit/Job0と、内側owner complete/ACK/pipe/thread帰還、保存、無再生WAV、Qt破棄を別に確認する。

本番provider・実鍵供給・固定namespaceの実provision/owner/DACL、実行commitの確定・本人の明示承認、
実資産/権利（Sonyを含む）、OS通信遮断、資源/GPU監督、実ABI/DLL/Worker/透かしの確認は残る。
本TaskのOffline GOは承認B/Cや実TTS成功を意味しない。

最終focusedは`local-consent-astra-fixed-p02`の69 PASS、関連回帰は`local-consent-related-p01`の14 PASS。
最終Native連続run `local-consent-final-native-p01`はstrict通信・失効cleanupの2 PASS / GUI準備1 FAIL。
最終GUI単独`local-consent-final-gui-p01`は1 PASSで保存・WAV無再生検証/解放・AppClose・Qt破棄・物理帰還を確認した。
この限定成立をWindows連続実行の安定性や起動失敗原因の解明とは扱わない。
初期Native runも2 PASS/GUI起動timeout 1 FAILで、いずれも旧Evidenceと併せて保持する。
Astraの予約配下security漏れ/再開時構造検証不足は合成反例7 FAILで確認し修正した。
初回修正の引数なしcurrent検査漏れ6 FAILも保持し、最終69 PASSで解消を確認した。
Astra Highは実差分とEvidenceを独立照合し、修正後blocking 0、限定Offline GOと判定した。独立test実行は0。
全repository suite、Windows全module、16673-file scaleは実行していない。
