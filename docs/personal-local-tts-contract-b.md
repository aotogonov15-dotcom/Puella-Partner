# 個人ローカルTTS — 契約Bの限定採用

2026-10-25 JST。基準 `655fec14bd1e739e24c101d8cffecb0337f1e437`。
ユーザーの明示承認により、[前Taskの案B](personal-local-real-tts-preparation.md)を最小オフライン実装として採用する。
**契約実装の採用であり、実参照/モデルへのアクセス、実GPU/TTS/API/credential、source有効化は未認可。**

## 許諾の事実・本人の判断・実行承認

Sony checkpointの適用許諾は**UNKNOWN**のままである。個人用途を許諾済みや法的適法性の証明へ変換しない。
本人専用PC、非公開・非共有・非配布・非販売の限定技術試験を選ぶ判断と、第三者の権利取得は別である。
さらに、その判断を記録することと、特定SHA/root/実値/回数の実操作承認も別である。

| 経路 | scopeとschema | Sony / 参照 | 条件 |
|---|---|---|---|
| 従来A | schema3 / real-tts-first | Sony true / reference true | 従来の全権利確認条件を維持。UNKNOWNへ自動移行しない |
| 個人B | schema4 / personal-local-real-tts-first | Sony文字列UNKNOWN / reference true | 下記の固定conditions、別facts/decision記録、完全pinが必要 |

他のbase/codec/tokenizer/referenceはstrict trueのままで、UNKNOWN/false/数値true等を拒否する。
BはSonyにしか適用しない。Sonyをtrueへ偽装したり、参照の出典・同意・権利UNKNOWNを自動承認しない。
現private参照候補の実fileは一切読まず、存在/形式/長さ/hash/copy/変換/音響は未確認である。

## 最小schema4

schema3の既存fieldに`personal_local`だけを追加し、version/scope/rights.sonyを区別する。
source/dependency/DLL/資産、Voice、expiry、回数、entry/argv/cwd/env、activation/reseal、Store/Session/
WAV/Stop/切替/AppClose/物理帰還の契約は変えない。

`personal_local`の正確なfieldと値は次の固定条件で、余分/不足やboolと数値の混同を拒否する。

| field | 固定値 |
|---|---|
| license_status | UNKNOWN |
| prohibition_status | NOT_CONFIRMED |
| sony_revision | a1c4d021905e0dc5b24be5f68db5fc4dba410ee1 |
| purpose | personal-local-only |
| single_user_pc | true |
| publish / share / distribute / sell | 全てfalse |
| decision | accept-limited-technical-trial-risk |
| record | 新root内licenses/personal-local-decision.jsonだけ |

これは利用目的/本人の確認をsourceに結合する条件であり、新しいPC識別/署名/認可台帳を作るものではない。
実行PC・本人の確認は既存のprivate root/完全pin/適用前レビュー/実操作承認の工程で行う。
scopeを変えるだけの転用、商用/共有への拡大、汎用allow_unknown、環境変数の解除はない。

`prohibition_status=CONFIRMED`、UNKNOWN、空、その他の状態は拒否する。
NOT_CONFIRMEDは「明確な禁止を確認したとの事実がない」という記録であり、禁止が存在しないとの保証ではない。
実前に公式根拠と最新の条件を再確認し、明確な禁止が確認されたらBの判断を停止する。
自然言語のLICENSEやIssueを自動的に法的判定する機能は追加しない。
新たな禁止が判明した場合、保持中のfacts/sourceを上書きして修復せず、既存Stop/AppCloseで新admissionを閉じ、
同ownerのcleanup・帰還後にresealする。禁止を本人のリスク承認で上書きしない。

## 記録の結合とasset custody

`tts_personal_contract.record_documents()`は期待するcanonical JSON **bytesを返すだけ**で、保存・取得・時刻発行はしない。
実記録の内容・本人の判断・外部根拠の正確性をJSONだけで証明したとは扱わず、適用前独立レビューで確認する。

1. `licenses/sony-license-facts.json`はSony repo/revision/固定4fileのname/size/hash、license UNKNOWN、
   prohibition NOT_CONFIRMEDのみを記す。既存`rights_records.sony`はこの事実fileを参照する。
2. `licenses/personal-local-decision.json`は固定conditionsと、scope/commit/root/evidence/window/limits/
   GPU/voice/text、参照pinと参照権利recordのpin、Sony factsのdigestへ結合する。
   `is_license=false`、`is_execution_authorization=false`を明示する。
3. 参照権利recordは上記2fileとは別でなければならない。参照の確認結果は別の根拠で確定し、
   参照file又は権利recordを変えると旧decisionを拒否する。

両fileは既存notice/raw file pinで完全size/hashを照合し、root/licenses以外や役割の偽装を拒否する。
事実をCONFIRMED禁止へ書き換えてfile pinだけ更新しても、固定期待bytesと不一致になる。
record自身のhashをrecord本文へ入れず、plan→両record、decision→factsの一方向とし、自己参照を作らない。
新しいcontract source `repo/app/smoke/tts_personal_contract.py`もraw/source pinの必須対象にする。
既存唯一seal slot正規化以外のsource除外はない。

GUI側の検査はpure metadataだけで、records/資産のfile open/hashを行わない。
親creator/子entryの既存retain_inventoryが、notice/祖先handleと完全pinを保持・検査する。
改変、alias、部分失敗、UNKNOWN、期限切れでは従来どおりfail-closed。
source `_APPROVED_REAL_PIN=None`を維持し、生成できたrecordやcandidateが単独で起動権限になることはない。
新Worker/Session/cleanup owner、返却observer thread、認可台帳、T0や送信枠の補充は追加しない。

## オフライン検証とレビュー

合成identity/記録/notice/asset bytes、Mock clock、隔離Windows実Qt/固定Native Fakeのみを使用する。
schema3維持、schema4の正常・禁止/不明/用途拡大/参照UNKNOWN/record差替/役割/期限拒否、
両recordの保持と改変検出、source/diffの非循環、GUIでfile I/Oなし、既存通常GUI/保存/終了を確認する。
実音声・重み・GPU・資格・実source有効化は0。dummyはprivate素材からのcopy/派生ではない。
独立レビューは実`gpt-6-astra`/highで、実call/子設定/判定と途中失敗をlocal evidenceへ記録する。
過去FAIL/ERROR/TIMEOUT/Qt異常/強制GC/continuous full suite未確認等は後続PASSで解消したと扱わない。

## 初回実試験の残件と一括承認条件

- 完成SHAへ固定し、Sony事実・本人の限定判断・禁止条件再確認の結果をprivateに充填する。
  このTaskの契約採用を、その実trialの判断recordや実操作承認そのものに読み替えない。
- 既存private参照候補の出典/話者同意/録音・原文等の権利、用途・保持期限・削除条件を確定する。
  限定read/size/hash/形式照合と、新rootへの1copyは新たな明示承認が必要。
- 既存Base500M-v3/Codec/TokenizerとSony固定4file、Python/torch/FFmpeg/DLL/全依存、reference/
  notice/decision/settings/device/volumeを完全pinへ充填する。モデル取得や環境更新は初回案外。
- 未使用trial/root/private Evidence、必要最小SID/DACL、新規private作成とasset copyの正確な対象を提示する。
  旧trial/T0/認可/枠の再利用・既存ACL修復はしない。
- GUI/worker/Runtime/preload/claim/prepare/generate/play各最大1、固定Fake final1、
  API/credential/download/LLM initialize/issue/外部Authority書込0。外部API費用USD0、電力費hard capは未算定。
- 本人のGUI/音響対応を直前再確認し、5分経過/離席/無回答では再確認。待機中T0を開始しない。
  新T0一度、最大60分、start10秒（全検証含む）と既存各phase期限を優先する。
- **実値を充填した完全pinとactivation/reseal全文を、適用前に実Astraで最終レビュー**する。
  PASSと新たな実行承認の共通範囲だけを実行する。
- 不一致/禁止確認/参照権利未確認/通信/OOM/TIMEOUT/UNKNOWN/保存失敗/cleanup・AppClose未完では停止・保全。
  同ownerのcleanupだけを継続し、自動再起動/再生成/再生/枠補充/T0変更なし。

実資産/record/実pin/activation実値/実試験結果/証拠log/個人設定/秘密はlocalのみ。
Gitはcode/無秘密template/docs/Fake/Mock/独立生成dummyに限定し、indexのtracked/stagedも監査する。
現時点は参照UNKNOWN・実環境/実pin未充填・実行承認なしのため、**実試験NOT READY / Real Execution Not Authorized**。
