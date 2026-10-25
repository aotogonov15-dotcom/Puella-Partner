# First-02の最小coordinator

本変更はオフライン実装であり、実試験の認可ではない。source sealは`None`を維持する。
[実行契約](real-tts-execution-contract.md)、[個人ローカル案B](personal-local-tts-contract-b.md)、
[準備時の出力規則](real-tts-preparation-checklist.md)を再利用する。
新たなAuthority、Session、Worker owner、cleanup serviceは追加しない。

## 一つの親フレームで保持する順序

`scripts/run_real_tts_first_trial.py`は、別途承認されたprivate recipe一つだけを受け取る。
引数なしでは実行しない。`CONFIRM`は本人の操作対応確認であり、source認可を発行しない。
本人が通常・非管理者・非AppContainerのWindows PowerShellから起動する。
Codex隔離環境の解除や昇格をcoordinatorから行わない。

1. 操作者がroot・branch・status・承認commitを既存Git確認手順で照合する。
   private recipe、coordinator、launch、全依存pinの適用前Astra最終レビューを行う。
   この時点では時刻欄とsource差分は未確定であり、充填後にも最終確認が必要となる。
2. 親runtime／source／Qtのraw pinを既存read custodyで保持し、host tokenを最小照合する。
   親site-packagesは保持成立後に設定する。mutable seal sourceは親raw leaseから分離する。
3. fresh EvidenceとRootを既存private-directory primitiveで作成し、25ファイルを各一度だけ
   排他コピー・hash/readback照合する。既存Rootは採用・修復しない。空き容量はpayload＋10 GiB以上。
   準備の最初の作成時刻から30日という保持記録を残す。自動削除権限は付与しない。
4. 本人のGUI・音響操作対応を確認した直後にだけT0を一度生成する。
   `t0.json`排他永続記録→windowに結合したSony facts／個人ローカル判断→完全pin→
   activation／reseal全文の順に公開する。途中失敗は再生成しない。
5. `review_ready`で待機する。充填済み完全pin、親依存記録、coordinator／launch、
   activation／reseal全文を実Astra / Highでレビューする。
   PASS後、別途承認された操作者がexact source差分を適用する。
   coordinator自身はsourceを書き換えず、`review_pass`の自己申告も認可にしない。
6. 待機後に本人対応を再確認する。5分超過・離席・無回答なら再確認まで進まない。
   期限とactual source postimageの完全一致を検査し、source leaseを保持する。
   entry再読込→新しい`RealTtsLaunch`生成→初回factory importの順序を維持する。
   warmed factoryは拒否する。完全pin/source admissionを既存serviceで再検査する。
7. 同じ親フレームでQApplicationを実行する。既存TtsService／Session／WAV／Media／
   Store／AppCloseだけが資源を所有する。LLMは固定Fake応答であり、実APIを利用しない。
   失敗・cancel・OOM・期限到来・保存異常で既存AppCloseを一度要求し、再試行しない。
8. 実再生後、本人が通常AppCloseを行う。Storeの物理閉鎖後、専用DBを短時間read-onlyで
   照合し、SUCCEEDED保存と履歴表示を別々に記録する。Workerのtree／Pipe／Thread帰還、
   WAV削除、全製品barrierの成立を検査する。
9. 物理帰還後だけsource leaseを解放し、`reseal_ready`で待機する。操作者がレビュー済み
   resealを適用する。coordinatorはsealed postimageとの完全一致を確認する。
   親依存・config・fresh-directory custodyの帰還後にだけ最終成功記録を書く。

UNKNOWN中は同じowner／呼出しフレームを維持し、正常終了やreseal成功を記録しない。
後に物理帰還してもUNKNOWN履歴は成功へ変換しない。異常後はcleanupと保全だけを行う。
source適用後にcheckpoint外で停止した場合も、自動再起動しない。実行担当が既存の保全・
reseal契約を継続し、sealed状態を独立確認するまで成功扱いにしない。

## private recipeとpinの分離

recipeは`plan`（既存v4、T0空欄）、`trial_id`、`copies`（source/destination25件）、
`documents`（path/textの非秘密notice）、`parent_files`（raw pin）、`parent_site`を持つ。
実値はGitへ保存しない。既存モデル／参照音声からダミーを派生しない。
parentは実行中のPython、coordinator、script、製品source／stdlib／Qt・Media・DLL閉包を
適用前レビューで固定する。最小必須fileの存在検査だけを完全閉包の証明にしない。
GUI生成configは生成後にraw pinを作り、親custodyで保持する。
その親pin一覧を子の`notice`として結合するが、親Qt DLLを子の`role=dll`へ追加しない。
子は従来どおりcanonical Python、`-I -S -B`、固定stdlib／DLL・upstream・資産custodyと
private環境だけを使用する。親Qt importによるPATH差分は子へ継承しない。

親stdout／stderrはprivate Evidenceへfd単位で退避する。CLIの別fdには固定phaseと
bool/count/既知終了codeだけを出す。path、hash、識別metadata、例外本文は出さない。
Qt／native第三者libraryの全出力経路をこのfd検証だけで証明したとは扱わず、
実環境の最終pinレビューでnative出力先も確認する。

## オフライン検証と実環境の境界

既存Native Isolation／network／credential guardを検査してから、Windows Qt、合成25file、
Mock時計、Fake Worker／Mediaで同じcoordinatorを通す。実SID／ACLは合成bindingへ置換する。
正式T0、real source、実資産、GPU／NVML、推論、APIには触れない。
正常系は固定Fake final→生成→再生→SUCCEEDED保存／表示→通常AppClose→物理帰還→合成reseal。
OOM相当、短縮Fake TIMEOUT、部分起動、UNKNOWN帰還、対応不可、容量不足、期限切れ、
T0部分公開、source未適用／reseal不一致、親custody帰還失敗を別々に検証する。
UNKNOWN unit sentinelによる巻戻しは、実UNKNOWNが解放できる証拠ではない。
Stop／切替／draft／factory部分失敗は既存関連回帰で確認する。
continuous full suite、実Windows DACL、host ABI／GPU、透かし品質、実音響は未検証を維持する。

最終の限定検証はfocused 35件、TTS関連137件、GUI／AppClose関連161件の333 PASS。
各groupでhost正常帰還・guard成立を確認した。最初の関連まとめ実行はJUnit 298 PASSでも
hostが180秒TIMEOUTとなったため、全体PASSへ読み替えず失敗履歴として保持する。
途中の新fixture失敗、UNKNOWN履歴の判定失敗も後続PASSで消さない。

## 次の一括承認に必要な固定対象

local commitの完全SHAに更新し、候補trial `6d99305cab804db2979b075e619e98cc`、
`C:\onseiAi\PuellaPartner-RealTTS-First-02`、
`C:\onseiAi\Puella-Partner\outputs\real-tts-first-run-02`を指定する。
このTaskでは候補は未登録のままで、Root／Evidenceも作らない。
旧First-01、旧コピー、T0、枠を再利用しない。

別途承認する操作は、必要最小限のSID／ACL観測、新規private directory、固定25fileの
各最大1コピー、coordinator／T0／GUI／Worker／Runtime／preload／claim／prepare／生成／
実再生各最大1、レビュー済みsource適用・再閉鎖と既存owner cleanupに限定する。
外部GPU照会0、実API／credential／download／依存変更0。GPUは本人申告の6 GiBを前提とし、
空き／peak VRAMはUNKNOWN。`cuda:0`／BF16固定で、OOMはcleanupのみ、fallback・再推論なし。
T0から最大60分、最初の作成から30日保持、削除は別途明示承認。
API費用0、電力等の実費は未計測。Sony許諾UNKNOWNと個人ローカル限定案B判断を分離する。
参照音声は本人録音・本人の声という申告を再利用する。
明確な禁止、不一致、TIMEOUT、UNKNOWN、保存異常、cleanup未完で停止・保全する。
完全pinと実値差分の適用前最終独立レビューPASSまでは実起動しない。
