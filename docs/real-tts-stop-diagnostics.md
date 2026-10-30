# B候補資料化の固定STOP診断

2026-10-30。既存STOP結果と既存private logだけを利用するOffline改修。
新Host/preflight/logger、追加認可、実機取得・再試行は追加しない。
PE受入れ条件、用途分類、hash/size/identity、独立保持、source認可、owner/失効/終了責任は不変。

## 何を記録するか

`tts_runtime_inputs.CandidateFailure` の既存factsに、
`diagnostic.version=runtime-input-stop-diagnostic-v1` を付ける。
public field/key/type/rangeは許可リストで再検査する。未知field、任意例外本文/実path/SID/資産情報は出さない。
通常parserは既定のplain ValueErrorとmessageを維持し、candidate呼出しだけ固定PeRefusalを使用する。

| field | 意味 |
|---|---|
| reason | 固定code。PE_MACHINE、PE_EXPORT_DIRECTORY_LIMIT、PE_EXPORT_FUNCTION_LIMIT、PE_RVA_MAPPING、PE_STRING_TERMINATOR等。任意例外はUNKNOWN |
| pe_start_reads/bytes | 当該PE開始時の累計カウンター |
| pe_stop_reads/bytes | 失敗を捕捉した時点の累計カウンター |
| image_reads/bytes | 上記の差。collectorから借用readerへ予算計上した要求であり、成功I/O数ではない |
| elapsed_ms | collect開始から診断取得時点。取得失敗/非finite/負値等はnull |
| observed/limit_min/limit_max | 拒否条件に関係する許可数値。例：export functions 65537 / 上限65536 |
| limits | 単体/累計PE、総read、1要求、期限の既存上限値 |
| status | RECORDED / PARTIAL / UNKNOWN。診断の状態であり検証成功ではない |

parser内部の単体拒否はcallbackの前に起こり得る。例えば単体100001回目の要求を拒否した場合、
observedは100001、image_readsは100000になり得る。逆にcollectorは予算計上後に期限/short read等を
検出する場合があり、その要求はimage_reads/bytesに含まれる。要求数をWin32 API総数や経過時間へ換算しない。

理由は構造・範囲・文字列/終端・import/delay/forwarderと、単体/累計read・bytes予算を区別する。
下位のexact IsolationErrorの固定argsだけからWIN32_READ/CURSOR/SEEK/IDENTITY/METADATA/PATH等を選ぶ。
任意例外のstr/repr、traceback本文、Win32の任意messageはシリアライズしない。
Win32 error番号は取得しておらず、未知の下位例外や想定外argsはUNKNOWNのまま。

CANCELLEDは取消supplierがtrue、DEADLINEはcollector自身の期限、
PARENT_DEADLINEは既存NativeBindingsの期限supplierがtrueだったことを表す。
PARENT_DEADLINEの起点はhost/source保持より前、elapsed_msの起点はcollect開始なので、
PARENT_DEADLINEとelapsed_msが900000未満でも矛盾しない。新しいtimer/ownerは設けない。
追加の診断clockが失敗しても、元のSTOPを置換せずelapsed_ms=nullとする。
初回start-clock失敗、collector開始前やowner解放中の失敗は、従来の外側STOP/UNKNOWN経路に残る。

## 保存・帰還

runtime_inputsの診断STOPだけを、launchで開いている同じ `parent-runtime.private.log` streamへ記録する。
新しいfile、HANDLE owner、別thread、再openはない。通常TTS/A配置の汎用loggerに拡張しない。
固定JSON record `runtime-input-stop-record-v1` は区切り改行込み8192 bytes以下。
既存streamへ一度write/flush/fsyncし、Console結果にdiagnostic_storage=SAVED/UNKNOWNを付ける。
write/short-write/flush/fsync/serialization失敗は元STOPのまま、保存UNKNOWNとし、retry/削除/修復しない。

保存recordのouter_returnedは常にfalse。recipe/log/Launch/stdioの帰還前の記録だからである。
後からtrueへ書き換えない。従来どおり全scopeの返却後だけ最終Consoleのouter_returned=trueが出せる。
close/stdioのUNKNOWN保持やBaseExceptionを診断helperで捕捉して解消扱いしない。
SAVEDも正常終了・全HANDLE監査・admission・実TTS GOを意味しない。

診断構築/境界filter自体が失敗した場合は固定UNKNOWNへ落とす。任意入力を代替出力しない。
結果を安全にserializeできない外側障害は、従来CLIの固定STOPに残る。
旧Bの空logやEvidenceへ追記せず、過去の具体的な拒否理由を後付けで確定しない。

## fb586a3時点のEATと予算の評価（当時batch未実装）

現EATは4bytes/entry、保存済み合成5000entryでは5007要求/20350 bytes。
各借用readには前後snapshot、cursor退避/seek/復元が伴うため物理I/Oを束ねる改善余地はある。
ただし現在の100000/250000回は解析作業量も間接制限する。定数据置だけで保証不変とは扱わない。
旧論理作業カウントを維持して物理I/Oだけ減らす案なら予算STOP救済とは主張できない。
readを物理要求として再整理する案は、batch後のCPU/取消上界を示す別の限定設計判断が必要。
実施するならraw section境界の分割、全EAT/forwarder検査、同一HANDLE、実read前の課金を維持する。
本改修ではbatch・cache・上限・検査内容を変更しない。
後続の[EAT限定I/O改善](real-tts-eat-io.md)は、旧論理カウンターと検査を残したまま、
別計上のfetchを同じ上限で制限する。取得済みで未解析のbytesもSTOPに記録し、物理要求と論理作業量を混同しない。

旧STOPは223742回/11881516 bytes、残り26258回。保存scope上、torch_cpu.dllの後に72 PEがある。
既存合成200-import-thunkモデル（410回/PE）を当てるだけでも223742+72*410=253262回となる。
これは停止中DLLの残作業を含まない条件計算であり、現物予測・成功率ではない。
旧STOP値は失敗中の要求も含む。新実行のprefixを保証せず、再開やretryを提案する計算でもない。
診断改善は回数消耗を解消しないため、B全体再試行を自動GOにしない。

## Offline受入れ

既存NativeTestGuard/合成suiteで、構造・short read・fake Win32 read・deadline/cancel・各budget、
秘密/未知field/非finite値の除去、単体counter、既存private stream保存と保存失敗、close UNKNOWNを検証する。
実runtime、DLL/GPU/TTS、資産、source activationは使用しない。

2026-10-30の最終自己回帰 `outputs/stop-diag-p02/result.json` は **183 PASS**、
failure/error/NativeTestGuard違反0。独立Astra Highの
`outputs/stop-diag-ar01/result.json` も **183 PASS**、failure/error/guard違反0、
コード/文書レビューGO、blocking findingなし。反復runの件数を合算しない。
通常modeと診断modeで3archのPE facts/read traceが同一であること、2画像目の累計開始・停止差分、
実launchのfake scopeで記録→recipe返却→Launch返却→log closeとなることも確認した。
合成回帰は現物の診断保存、torch_cpu.dllの構造、完走、ABIの証明ではない。

Mainは `gpt-6.1-sol/xhigh`（Very High）、独立レビューは `gpt-6-astra/high`。
旧STOP原因はUNKNOWNのまま、B全体再試行と実TTSはNO-GOを維持する。
次に必要なのは残る論理作業量と物理I/Oを区別した予算対策の限定判断であり、
診断コードが通ったことだけを理由に新たな実機枠を求めない。
