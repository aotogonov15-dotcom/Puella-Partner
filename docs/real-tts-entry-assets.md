# 実TTS entryの許可境界・完全pin・資産custody

2026-10-24 JST。基準 `776419133503db5f2bfa54938bb0e1c1f25ded76`。
本書は限定オフライン実装の契約であり、実TTS実行の承認ではない。
TtsService、native transport、Session、WAV、Stop/切替/AppCloseのownerと帰還条件は
[既存報告](real-tts-native-integration.md)／[実行契約](real-tts-execution-contract.md)を維持する。

## 実装範囲

| 区分 | 状態 |
|---|---|
| 製品側 | TtsServiceのreal candidate照合・単回phase receipt、native tree/pipe/thread帰還、Session/Registry/Media/AppClose接続は実装済み。既存Fake検証を再利用 |
| 今回の最小追加 | source sealの一致が必要なproduct読取profile、schema 2の固定asset閉包・権利証拠file参照、streaming hash、既存Windows primitiveによるfile/祖先handle保持 |
| 実行許可 | `_APPROVED_REAL_PIN=None`。candidate JSON、rights=true、環境変数、Fake fixtureは権限にならない。実production adapterは副作用前に拒否 |
| 未検証 | 実依存の完全file inventory、GPU/ABI、実Runtime/neutral prepare/透かし/音響/Media、実出力先DACL。Fake成功で代替しない |
| 未確定の権利 | Sony重みの適用許諾、neutral参照話者の同意・利用範囲。未解決なら実行不可 |

### product / Sony profile

Stage Bのload-only診断の既定guardは変更しない。Sonyとproduct moduleを従来どおり拒否する。
新profileはsource-owned完全pinが一致し、有効な場合だけ既存guardへ渡せる。
product/Sony importの一律拒否をこのprofileだけで外すが、**読取対象はpinのexact fileだけ**である。
未pin code/checkpoint/config、OpenAI import、network、Registry、外部processを拒否する。
既存のread roots・device拒否・HF hub/notice変更拒否も残る。
root内のModel、HF hub、参照、notice、全pinned fileとその祖先へのmutationを拒否する。
torch/numbaの専用cacheとWAV/tmp/diagnosticsは既存root内の書込契約を維持する。

Python auditはnative全syscallのsandboxではない。native library内部のfile/DLL探索・通信等は
このprofile単独で保証したと扱わない。実試験承認には信頼するexact依存閉包の独立レビューと
既存native Job/custody条件が必要である。DLL/ABIやnativeの実際の要求がUNKNOWNなら停止する。

### 完全pin schema 2

schema 1 candidateは拒否する。単なるrole名の存在から、次を追加で検査する。

- Base/Codec/Tokenizerは既存PUBLIC_ASSETSの固定revision・file名・size/hash。
  専用`cache/hf/hub`のsnapshotと`refs/main`の内容まで一致させる。global cache fallbackなし。
- Sonyは専用`Models/44_1_khz/73999_iteration`の`enc_c.ckpt`、`dec_c.ckpt`、
  `dec_m_0.ckpt`、`hparams.yaml`だけ。余分/不足や別置場を拒否する。
- neutralは`assets/reference.wav`一件。noticeはroot内`licenses`。
  上記immutable subtreeに未pin fileがあれば拒否する。
- `rights_records`はbase/codec/tokenizer/sony/reference各条件の根拠を、同じpinにあるnotice fileへ結び付ける。
  fileの内容が法的に十分という自動判断ではない。根拠・対象revision・用途・承認の実確認は最終レビューで必要。
- source/dependency/DLL/interpreter/entry、voice/settings、本文digest、回数、期限、適用/reseal差分は
  既存code-owned canonical pinと照合する。任意candidateの自己申告を実許可にしない。
- HOME/TEMP/HF/TORCH/NUMBAの専用配置を固定。曖昧なpath、traversal、reparse、asset hardlinkを拒否する。

実pinは未充填。Sony全fileのrevision/size/hashと許諾根拠、参照形式/長さ/権利、runtime source/
stdlib/extension/DLL/noticeの全inventoryは、後続の限定取得・読取承認範囲で具体化する必要がある。
pinに記載しただけの不足inventoryは実import時にも拒否される。依存を広く許可して解消しない。

**実pin充填方式も未完である。** canonical plan全bytesをsourceの`_APPROVED_REAL_PIN`へ埋め込む現在形で、
その有効化後source自身をraw hash inventoryへ含めると自己参照になり、単純な充填では成立しない。
`activation_diff`/`reseal_diff`も現在は非空検査のみで、全文/参照/digestの形式と実差分への結合は未定義である。
既存LLM preparationの定数以外のAST不変照合と外側manifestの完成source/diff hash記録は参考になるが、
TTSへ接続済みではない。実activation前に循環しない表現と独立したexact値拘束を設計・レビューする必要がある。
sourceをinventoryから落とす、hashを省く、任意slotを無条件で無視する実装は行わない。
この残件はsourceNoneで閉鎖されている今回のOffline PASSを実実行READYへ昇格できない理由でもある。

実activation前の技術gateとして、全file hashとnative path照合が現在は各admissionで同期実行される点が残る。
大きな実pinではGUIのStop/AppClose応答やstart期限を阻害し得る。streaming化は一括メモリ確保を避けるが、
この遅延を解消した証拠ではない。単純な成功cacheでfresh検査を省略せず、実許可前に既存ownerの
custodyと両立する照合方法・応答性を確定する必要がある。
また新規cache/tmp/WAVの書込は許すが、未pin fileの純readやO_RDWRは拒否する。
実依存のcache再読・JIT等の要求は未検証であり、要求があれば無断で広く許可しない。

### 資産custody

資産の取得・copy・修復機構は追加しない。既存`stage_b_dependencies`のread handle、
file identity/hash照合と`fresh_private_directory`の祖先identity・UNKNOWN保持primitiveを再利用する。
entryの既存dependency scopeが祖先のdelete共有を拒否し、fileをFILE_SHARE_READだけで開いたまま
streaming hash/identityを検査する。trial assetsのhardlinkは拒否し、read-only runtime依存のhardlink方針は従来どおり。
LocalWorker loop終了→DLL scope終了→保持file/祖先確認と解放の順序をとる。
部分失敗は取得したscopeだけを解放し、既存資産を修復・削除しない。
handle作成/descriptor移譲/closeがUNKNOWNなら同じframeを保持し、再作成・二重close・正常帰還に変換しない。
そのworkerの停止・exact process帰還は既存native ownerが負い、新しいcleanup ownerやobserverは作らない。
実モデルを保持するWindows sharing/ロードの適合性は未検証である。

## Sonyを使わない選択肢

固定upstreamのRuntimeは構築時にSilentCipherWatermarkerを必ず作る。
backend unavailable時は生成後に透かしを省略できるコードがあるため、波形計算だけなら技術的な分岐は存在する。
ただし現在の製品契約はbackend ready・非空waveformのencode正常帰還を要求し、限定bindingも欠落を失敗にする。
`no_ref`はこのRuntime構築を省略しない。したがって**現行契約を保つSony-freeの実生成経路は確認できない**。
透かしなしを選ぶ案は契約変更、別watermarkerは新しい技術/許諾/品質審査が必要である。
今回はいずれも実装・有効化せず、既存機能を取り外さない。

2026-10-24 UTCの[公式Sony Issue #9](https://github.com/sony/silentcipher/issues/9)再確認ではopenで、
checkpoint許諾を解決する回答を確認できなかった。許諾の不存在を断定せずUNKNOWNを維持する。
Hugging FaceのREADME取得はweb toolで失敗したため、その内容を新たに確認済みとしない。
既存notice/原矛盾/公開codeのMITをSony重みの許可へ読み替えない。

## 次の一括承認に必要な条件

1. 自己参照しないpin/diff結合、同期照合の応答性、実依存のcache読取契約を先に解決・レビューする。
   その最終commitと未使用のID/root/evidenceを確定する。旧trial/T0/枠を使わない。
2. Sony重みの対象revisionと内部試験・生成物への条件を公式根拠で解決する。
   neutral一件の話者同意、conditioning/複製/保持/生成物の用途を確認する。
3. private pinへcopy元/新規先/全file/size/hash、runtime/stdlib/DLL/GPUを固定し、
   未作成private root/evidenceの作成、必要最小SID/DACL観測、承認assetだけの新規copyを明示承認する。
   upstream/既存cache/ACL/環境は変更しない。実API/credentialは0。
4. 充填済みpinとactivation/reseal差分を**適用前**に実Astra/highで最終レビューする。
   GPU/ABI照合を同じ一回のworker内で行う。外部API費用USD0、ローカル電力費は未算定。
5. 本人がGUI/音響操作可能と確認してから最大60分。worker/Runtime/preload/claim/prepare/generate/
   実Media再生は各最大1。既存の短いphase timeoutを優先する。
6. Fake Chat final一件から生成・再生・WAV/Media解放・保存・正常AppCloseを別々に判定する。
   許諾/identity/pin不一致、通信要求、OOM/TIMEOUT/UNKNOWN、保存/cleanup未完では新処理を停止・保全し、
   同じownerのcleanupだけを継続する。再生成・再起動・source再発行は自動実施しない。

今回の検証・途中失敗・実model/effort・Astra呼出し証拠・保護比較は
ignored `outputs/real-tts-entry-assets-01`に保存する。
continuous full suite未確認、過去FAIL/ERROR/TIMEOUT/Qt native異常/強制GC、13 Git fixture ERROR、
Response05原因UNKNOWN、P3、2026-10-17原方針の独立原文所在UNKNOWNは解消したと扱わない。

## 今回の検証・独立レビュー

| Run | PASS / FAIL / ERROR / SKIP | 観測範囲 |
|---|---:|---|
| focused-06 | 66 / 0 / 0 / 0 | 合成pin、二profileのcaptured hook、実Windows fixture handle共有拒否と解放、部分失敗/UNKNOWN、sealed entry。guard valid/違反0 |
| related-07 | 35 / 0 / 0 / 0 | 既存diagnostic拒否・本文なしschema、通常GUI/native Fake/Fake Media/正常AppClose、exact return。guard valid/違反0/native return group 2 |

両runの28 preflight＋targetの全hostで物理帰還/job active0を確認した。focusedはmock catalogue・mock source admissionを
合成test内だけで使い、実product/Sonyをimportしない。captured-hook検証は実依存のcold import成功を証明しない。
関連runのcold import 5件はdeselectedであり、成功件数へ含めない。
途中のfocused-02は57 PASS/2 FAIL、focused-03は59 PASS/1 FAIL、focused-04は62 PASS/4 FAIL。
いずれも追加test setupを訂正した。元記録を残す。
related-05は30 PASS/7 FAILで、旧cold fixtureのNUL write/子process形式を外側guardが拒否した。
7件は今回未再実行・未確認として残し、後続PASSで解消と扱わない。TIMEOUTとpytest ERROR/SKIPは今回0。

実サブエージェント `/root/astra_tts_entry_assets` を `gpt-6-astra` / `high`で明示spawnし、
子turn_contextでも同設定を確認した。spawn call `call_27996b8a8c7a4d8696e5b81c8d5bc2db`。
初回のdescriptor UNKNOWN、runtime hardlink、asset role混入、O_RDWRの4指摘を修正し、
実コード・回帰・runner証拠の重点再読で**限定Offline PASS、blocking 0**。
独立probe実行・編集・commitは行わず、無変更のowner全体を再審査しない限定レビューである。
実GPU/モデル/Media、Sony許諾・参照権利、完全実pinの最終レビューは未完了である。
同じ実サブエージェントへの追加followupでpin自己参照とdiff形式の未定義も独立確認した。
Offline PASSは維持するが、実activation前の必須技術残件として扱う。権限・hash契約を緩める変更は実装していない。
