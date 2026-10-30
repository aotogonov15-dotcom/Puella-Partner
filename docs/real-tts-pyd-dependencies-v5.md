# 明示PYD依存の限定契約 v5

2026-10-30、基準 `0522c220f073e72f1cea65a789835e486e54bed9`。
本人承認の限定Offline改訂。実runtime再読・試行・新Host・上限緩和を含まない。

| 対象 | 新しい識別子 |
|---|---|
| schema 6 contract / record | personal-local-bounded-runtime-v5 |
| ledger | puella-bounded-runtime-ledger-v5 |
| candidate stage / 出力 | runtime-inputs-candidate-v4 / puella-runtime-inputs-candidate-v4 |
| parserの名前規則 | explicit-pyd-v1 |

v4のraw-mapped-v1、用途導出と全保持PE解析を継承する。旧schema 3/4/5、trusted-v1、
bounded-v2/v3/v4、旧candidateとparser既定dll-only-v1は変更しない。旧`_name`はそのまま残す。
版の組合せが不一致なら拒否し、recipeから任意のparser policyを指定する入口は作らない。

## 名前の構文と認可

`dependency_name`は構文だけを検査する。英数字、underscore、plus、dot、hyphenと
`.dll`または`.pyd`の明示拡張子だけを受け付け、小文字化する。`..`、path、drive、ADS、
許可外文字、未知拡張子、import/delayでの拡張子省略は拒否する。
importとRVA形式delay importでは文字列をそのまま検査する。forwarderは既存の最後のdotで
module/symbolを分け、拡張子なしの単純stemだけに`.dll`を補う。
`peer.Func`/`peer.#27`はpeer.dll、`peer.dll.Func`はpeer.dll、
`peer.pyd.Func`はpeer.pydとなる。未知拡張子を付け替えたりpeer.pyd.dllを作ったりしない。
構文を解釈できない名前は拒否する。全EAT走査、文字列境界と既存symbol検査は維持する。
表記対応はnative Loader内部の選択やABIを証明しない。

製品ledgerの既存`dll_bindings`に、新versionだけ`.pyd`の`name/path/reason`を明示できる。
保持native pin内のexact path、basename一致、宣言の一意性、固定DLL探索directoryを確認する。
同じ有効探索範囲内に同名の別PYDがあれば拒否し、hash一致や登録順では選ばない。
全PE import/delay/forwarder edgeは明示bindingまたは従来のOS宣言へ解決する必要がある。
OS名は旧`_name`の`.dll`限定であり、PYDをOS扱いして通さない。

module mapはPython importの許可であり、bare名依存bindingではない。
module mapだけでPE edgeを許可しない。明示bindingは従来どおりload用途を与え、
execute/loadはAMD64/PE32+だけ。保持専用I386/ARM64をロード可能にする例外はない。
親/creator/Workerは独立したpinと同一HANDLEの保持identityを使って再検証する。
trusted resolver、bounded ctypes入口、loader evidenceのbare名照合も同じversion規則を使う。
解決はexact pathを返すだけで、PATH fallback、実load、探索範囲の追加はない。

## 未審査の候補stage v4

固定runtime plan SHA
`306f4b75a440aea2a32e1ebf9cfa6123e9ad5f936943f67878f6e9dc3b810cd6`
は観測対象として維持する。plan内の旧v2 IDをadmissionへ転用しない。
新recipeは既存fieldに`pyd_bindings`だけを追加する。選択profileと完全一致するdictionaryに、
profileごとの明示`name/path/reason`リストを記す。空リストは認可なしを意味する。
module mapや検出edgeからリストを自動作成・補充しない。

binding先は固定planのnative、既存宣言からload用途を確認できるPYD、かつ今回の選択targetに
含まれることを要求する。既存DLL宣言と合せて製品と共通のbinding検査を行う。
source PEが複数profileに属す場合、その各profileで明示bindingが必要。
未宣言edgeは固定reason PYD_DEPENDENCY_BINDINGでSTOPする。

成功candidateには、選択全file（binding先を含む）の全体hash、size、同一HANDLEのidentity、
終了時recheck、直接censusの完了が必要。binding先の本文を省略しない。
正規化したprofile別PYD bindingも新candidateに保存する。
これは観測値であり、期待pinや独立保持を済ませた正式recordではない。
既存と同様UNREVIEWED/admission=false/source_activation=false/complete_profiles=false/NO_GO。
製品admissionには別途レビュー・固定したexpected pin/recordと独立保持の照合が必須である。

## 保証差分と残件

新versionで外す制約は「依存名が`.dll`以外なら一律拒否する」ことだけ。
かわりに明示bindingとpin/用途/探索/一意性/全edge解決を要求する。
全entry、単体100000回/64MiB、累計250000論理要求/128MiB、独立fetch予算、
文字列4096bytes、総読取16GiB、900秒cooperative期限は維持する。
source認可、資産保護、prepared lease、Session/generation/owner、取消・失効、
Process/Job/Pipe/HANDLEの終了責任、権利・透かし、STOP/UNKNOWNは変更しない。

73 PE測定の7件目_torchaudio.pydでPE_DLL_BASENAMEが記録されたが、拒否文字列と
import/delay/forwarderの区別は未保存。libtorchaudio.pydが原因だとは断定しない。
旧STOP解消、73 PE完走、Bの予算内完走、実TTS成功を証明したとは扱わない。
Windows Loader文脈、既ロードmodule、native内部の動的load、ABI等のUNKNOWNも残す。
旧Evidence/消費済み枠/A配置は凍結し、旧manifest/command/pinを書換え・再利用しない。
source選択コードの変更でraw source hashが変わるため、将来の計画は新pinと別途本人承認が必要。

## Offline検証

既存NativeTestGuard/runner、合成PE、fake readerを使う。正常/拒否の名前形式、明示bindingなし、
保持/用途/探索/一意性、旧版拒否、版取り違え、親/Worker独立検証、pin/identity差、
全entry/予算/取消/cleanupを確認する。実runtime本文と実DLLは使用しない。

形式は[Microsoft PE仕様](https://learn.microsoft.com/en-us/windows/win32/debug/pe-format#export-address-table)、
PYDの位置付けは[Python公式FAQ](https://docs.python.org/3.10/faq/windows.html#is-a-pyd-file-the-same-as-a-dll)を参照。
仕様上の形式と製品での認可を区別する。

自己最終full `outputs/pyd-names-full-p03/result.json` は239 PASS、focused-p02は16 PASS。
Astra High独立レビューはOffline GO、blocking findingなし。独立focused-ar04は16 PASS、
extra-ar03は4 PASS（v5親/Worker実View・取消帰還、親bare PYD、Worker adapter、loader correlation）。
全てfailure/error/guard違反0。重複する検証件数を合算しない。
初回full-p01、focused-p01、独立full-ar01/extra-ar02の失敗Evidenceも保全した。
candidate fixtureのdirs/native引数、bindingのraw target表記一致検査、親View fixtureのcensus、
独立probeの引数を補正して再検証した。旧runtimeの拒否原因を新たに実測したものではない。

開始/終了確認でbranch codex/current-v2-bounded-real-llm-prepとremoteを維持し、
SQLite2ファイル145行差分、既知untracked5件、旧Evidence144件、保護pin7件を保全した。
A56ファイル/13directory/52060120bytesはサイズ/mtime/配置を照合し、本文を再読していない。
Main実効gpt-6.1-sol/xhigh、独立gpt-6-astra/high。共有7-day Usageは51%から52%で、
Task単独消費とは断定しない。実runtime読取、実試行、GPU/TTS、source activationは未実施。
