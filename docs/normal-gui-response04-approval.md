# 通常GUI初回Real LLM返答 — Response04承認対象

2026-10-24。Phase Aの非実行計画であり、実操作の承認ではない。
開始HEADは`4e20f01c0949bd08be50fc57a4a46f7cb39af4d9`。
本書と固定対象差分を含む最終local commit SHAを最終報告で指定し、そのSHAへの明示承認を待つ。
このTask内で承認後の実証まで継続し、別の準備Taskや認可基盤を追加しない。

## 固定対象

| 項目 | 承認対象 |
|---|---|
| Repository | `C:\onseiAi\Puella-Partner` |
| Branch | `codex/current-v2-bounded-real-llm-prep` |
| Trial | `5c588a2e3d454e999bd206044c934abf` |
| 新root | `C:\onseiAi\PuellaPartner-NormalGui-20261024-Response04` |
| 新private Evidence | `C:\onseiAi\Puella-Partner\outputs\send-recovery-real-run-04` |
| 外部Authority | `C:\onseiAi\PuellaPartner-Trial-Authority` の上記新trialだけ |
| credential | 独立metadataと同じ`Default project`の既存Userキー、source `HKCU\Environment\OPENAI_API_KEY` のREG_SZだけ |
| モデル | exact `gpt-5-mini`、OpenAI Responses API |

Phase AではUUID候補のみ生成し、root/Evidence/Authority trial directory不存在、immutable read-only Registry該当0行を確認した。
新trialのT0/認可/消費はない。実root/private Evidenceは作成していない。
過去のtrial・T0・grant・送信枠・証拠を再利用・延長・修正しない。

## 再利用と残るリスク

前TaskのSecure Fresh Rootを再利用する。実行対象の定数とobserver/launcherのevidence pathを差し替える。
今回のAstraレビューで、helperの既存path-based privacy検査がnative解放失敗を無視する欠陥と、
確認日時の未結合を独立再現した。helperと正式fresh initializeだけにstrict releaseをopt-inし、
既存の同frame UNKNOWN保持をSID文字列/token/ACL descriptorへ再利用する。legacy defaultは変更しない。
strict modeでは既存directory採用を拒否し、Evidenceにもfresh_directoryを使う。
source seal/認可/owner/保存schemaは変更せず、新たな認可基盤を追加しない。
前Taskの350 selected PASS、修正後E2E2 PASS、Astraの初回STOP2件→修正後PASSと実spawn/runtime記録を引き継ぐ。

- 実Windows NtCreateFileのdirectory options、DACL、sharing、ABIは未検証。Mock成功で実成功と扱わない。
  承認後、既存fresh_directoryがdescriptor付き排他作成、使用前handle検査、bootstrap帰還までの保持を行う。
  作成・検査が失敗/UNKNOWNなら後続へ進まず、既存ACLの修復、別APIへのfallback、Root先行作成はしない。
- 前Taskの13 ERRORは`test_scoped_activation_preparation.py`のfixtureが`local._git(...,"init","--quiet")`を
  起動しようとし、NativeTestGuardがunguarded-childとして起動前に拒否したもの。
  製品の固定4 read-only Git検査の反例ではないが、その13件の成功は未確認である。再試験のためguardを緩めない。
- 現行の固定3値環境でeffective Git configを読み取り、active core.fsmonitorなしを確認した。
  四つのread-only検査はcheckout/filter/network/credentialを要求しない。Git内部をaudit guardで完全sandbox化したとは扱わない。
  実helper前に同じ設定・環境の安全性を再確認し、未確認の適用設定があればT0前に停止する。
- continuous full suiteは未実施。過去のFAIL/ERROR/TIMEOUT、Qt native異常、強制GC、旧GUI未受理原因UNKNOWN、
  P3通知対象の曖昧さは維持する。今回の固定対象変更に絞った回帰と既存保存/終了証拠を組み合わせる。

## identityと管理情報

信頼元は保護済みtrusted metadataと、以前成功した3ターン試験の独立provenanceである。
Project/キーselection/SID/credential digestの実値は公開文書・チャット・通常ログへ出さない。
Phase Aでは保護ファイルhashの一致だけを確認し、現在のSID・Userキー・ACLを取得/観測しない。

現在のProject・既存キーの有効性/Responses権限・exact model利用資格は、ユーザー自身による公式Platform確認を使う。
過去の4項目肯定は保持するが、現在の確認日時は未供給として扱い、記録日時で代用しない。
新しい承認に、同Project/既存キーが有効、Responses権限あり、gpt-5-mini利用可、Windows/HKCU/Project変更なし、
の現在確認と確認日時を含める。新Browser構築や失敗したComputer Use URL検査の反復は要求しない。
この本人確認は、承認後の実SID比較・正式leaseによるdigest照合・DACL/readback・期限検査の代替ではない。

credentialは既存正式adapterのregistration lease最大1、send lease最大1だけ。新キー発行・環境fallback・任意getter・
キー本文保存を行わない。現行の同一性・有効性・権限が未確認/不一致なら停止する。

## 承認後の順序と回数

1. 最終commit、保護対象、新trial未登録、全対象path不存在を再確認する。
2. 必要最小限の実SID観測と親path/reparse/sharing/DACL検査を許可する。
   `WindowsPrivacy(strict_release=True)`と既存fresh_directoryで、上記新Evidenceだけを本人/SYSTEM限定として新規作成・検査する。
   既存Root/ACLの変更・修復はしない。試験RootとAuthority新trial directoryは正式initialize内だけで作る。
3. 新承認に基づく4項目と確認日時を、Evidence内の`current-user-management-confirmation.json`へexclusive保存しprivate検査する。
   固定source、当該trial、4つのexact True、秒単位UTCのchecked_at_utcを必須とし、秘密値は含めない。
   helperはT0前に欠落/偽値/不正日時/別trialを拒否する。日時はT0以前24時間以内を要求し、
   範囲外はT0の一度きり確定後に停止する。新しいT0で補わない。入力そのもののhashと同じ値を成果物/manifestへ結合する。
   helper templateのHEAD placeholderだけを承認SHAへ充填したprivate copyを作り、元blob/hash・限定差分を照合する。
   実helper起動最大1。attempt・直接exitcode・子process帰還を記録し、観測不明を再実行で補わない。
4. T0最大1。既存のexclusive marker公開/fsync/readback→UTC clock1回→同一window永続公開/readbackの順を守る。
   期限は`min(T0+2h, 2026-11-19T00:00:00Z)`。レビュー待ち時間も含め、reset/延長しない。
5. 完全pin、initialize/issue/resume各singletonの候補sourceとreseal差分を非実行状態で生成する。
   **充填済み完全pin・元commit/blob/hash・適用/再閉鎖差分をAstra / Highで再度適用前レビュー**する。
   Phase Aの計画レビューを、未生成のidentity/window/pinのPASSに転用しない。
6. Blocking0・資格/期限/容量成立時だけinitialize singletonを限定有効化。正式initialize最大1。
   Fresh Rootと当該Authority directoryの作成時private DACL、使用前identity/ACL検査、Store/main Conversation登録をreadbackする。
   registration lease解放とbootstrap子の物理帰還まで既存ownerを保持する。sourceを再閉鎖する。
7. issue singletonを限定有効化。正式issue最大1、送信枠1、内外Registry/台帳の耐久readback後に再閉鎖する。
8. resume singletonを限定有効化。通常Windows Qt GUI起動最大1。合成Character/main Conversationを選択し、
   通常送信ボタンから実APIへ最大1送信。現在の連携にはnative GUI操作toolがないため、実GUI操作はユーザー本人が行う。
   GUI自動操作を別の非公式手段で代替せず、QTestはオフライン検証に限る。
9. Completed/画面表示/SUCCEEDED Storeの一致、final-only Fake Speech、正常AppClose、Store/Settings/client/
   WAV/worker/Qt/processの物理回収、内外消費1件を照合し、source sealを再閉鎖する。

各phaseの結果と終了コードが不明ならUNKNOWNを維持する。initializer/issuer/helper/GUI/APIは再実行しない。
承認外の追加native probeや、他pathのprivate作成・ACL変更は行わない。

## 完全pinとAPI条件

完全pinは新trial/root、候補authorization ID、合成Character instructions digest、独立metadata由来credentials/
credential digest/Windows identity、conditions/configuration/capacity revision、wire、T0/windowを固定する。
Store/Conversation IDは新正式登録readbackで確定する。Phase Aでは実identity/window/完成pinは未充填・未確定である。
既存source fileは`_APPROVED_SCOPE=None`／空operationsのまま。

- 合成50,000文字Character、合成user入力最大1,024 UTF-8 bytes、text-only streaming。
- `gpt-5-mini`、reasoning minimal、`store=False`、truncation disabled、SDK retry0。
- wire出力最大4,096 tokens、I/O timeout60秒、Fake TTS/Mediaのみ、toolsなし。
- capacity revision `gpt-5-mini-text-responses-20261020-r1`、有効期限2026-11-19T00:00:00Z、
  context400,000、モデル最大出力128,000、reservation32,768/margin8,192を維持する。
- 計画総費用USD1以内。2026-10-24の[公式モデル情報](https://developers.openai.com/api/docs/models/gpt-5-mini)では
  入力USD0.25/出力USD2.00（各1M tokens）。context全量を入力計上する保守的試算はUSD0.108192。
  1枠・retry0・toolsなし・入力容量/出力上限で抑制し、実行直前の料金が計画内と確認できなければ送信しない。
  USD1はprovider請求の絶対hard cap保証ではない。その保証が承認条件なら既存機構では満たせず停止する。
- [公式廃止予定](https://developers.openai.com/api/docs/deprecations)ではexact modelの終了予定は2026-12-11。
  Deprecated表示は維持されており、公開掲載からProject資格を推定しない。実行直前に再確認し、モデルを無断置換しない。

## 停止・保全

認可/identity/pin/root/Store/Registry/送信枠/T0/料金/容量の不一致・UNKNOWN、TIMEOUT、HTTP/SDK結果不明、
保存失敗、cleanup/AppClose未完、source seal異常では後続を停止する。
自動再送、T0再設定、initialize/issue再実行、認可再発行、枠補充、新trial自動切替、強制GC/強制終了による正常扱いをしない。
不明なowner/handle/leaseは同じ責任を保持し、回収未完を成功としない。部分作成物と診断は保持し削除/修復しない。
未受理draft/凍結editorは既存の正式保存/取下げ経路だけを使い、保存不明は責任を残す。

旧trial、実ユーザーデータ、過去証拠、保護manifest/candidate/trusted metadata、DB4、他trial台帳、保留branch、
旧GUI保全、Irodori-TTS/Aratako upstreamを維持する。merge/push/branch削除/force/reset/cleanは禁止。
正常/停止いずれでもsource再閉鎖を確認するが、未帰還ownerを捨ててcleanup完了とはしない。

Phase Aのfocused件数、途中結果、独立レビュー実行証拠、最終commit、Usageは
`outputs/normal-gui-first-response-phase-a-04/` に記録し、未認可の実GUI応答をVERIFIEDとは報告しない。
