# 本人ローカル限定 runtime 契約（schema 6）

本書はv1を記す。案Bで採用された別IDの[限定runtime契約v2](real-tts-bounded-runtime.md)は別経路であり、
本書の全AST/PE検査と既存v1の意味を上書きしない。

`personal-local-trusted-runtime-v1` は、固定した非悪意の runtime を本人が信頼する限定経路である。
依存閉包の証明や Windows Loader の実測を代替しない。通常 schema 3／4／5 の
`RuntimeLedger.require_closed()` は変更しない。実 source は CLOSED、実GPU／TTSは未認可である。
過去の Native／実音声成功を本実装の実機 PASS として再利用しない。

## 記録と結合

plan は `version=6`、`startup_contract=prepared-lease-v1`、
`runtime_contract={id:personal-local-trusted-runtime-v1, record:絶対path}` を持つ。
この field は旧 schema に追加できない。既存 personal-local/Sony 条件も必要だが、
Sony checkpoint の利用条件と runtime の信頼は別契約である。

信頼記録は canonical JSON の raw dependency pin として親 `parent_files` と Worker `files` の
両方に含める。記録内の inventory から自分自身だけを除外し、既存 runtime ledger は記録の
path／分類を網羅するが記録 hash を内包しない。これで循環 hash を避ける。
信頼記録・ledger・安全実装 source も既存 same-HANDLE pin 検証下に置く。
記録単体や Python object は source 認可、prepared lease、process authority を与えない。

親の `recipe.json`／`launch-created.json` はruntime inventoryへ入れない。既存のlive private readerが
固定するこの2つの envelope だけをruntime集合から分離する。record→recipe→record の循環を避けるためであり、
親の保持集合・raw pin・`parent-inputs.json`・最終source結合には両方を残す。任意pathの除外指定はない。
recipeの保持identityをprivate readerと親scopeで照合し、別pin・別identity・reader帰還後の流用を拒否する。

記録の exact fields:

| field | 内容 |
|---|---|
| `version` | `personal-local-trusted-runtime-v1` |
| `conditions` | `purpose=personal-local-only`, `publication=non-public`, `route=prepared-lease-v1`, `runs=1`, `extra_operations=0` |
| `profiles` | `parent` と `worker` の両方。別 profile の流用を拒否 |

各 profile の exact fields:

| field | 検証 |
|---|---|
| `ledger` | 固定絶対path。親は Launch 内 `parent-runtime.json`、Worker はrootの兄弟 `<root名>.worker-runtime.json` |
| `inventory` | record 自身以外の全 runtime pin と一致（親envelopeは上記の別保持）。各行は `path,role,kind,size,sha256,identity` |
| `searches` | `module,data,metadata,plugin,dll` 全 key。各 path 集合が ledger と完全一致 |
| `native` | `name,path` の全 PE 対象。basename 解決は既存 ledger の一意 binding |
| `os` | `name,path,classification,reason`。OS は SystemRoot/System32 の個別名、driver は nvcuda/nvapi/nvapi64 の個別path。アプリ配布DLLをOSへ付替えない |
| `unknown` | ledger が検出した具体的対象との完全一致。各対象に個別の信頼理由 |
| `execution` | `argv,cwd,environment` の exact snapshot。未知環境変数、別cwd、別commandは拒否 |
| `load_flags` | `0x1100`（DLL_LOAD_DIR / DEFAULT_DIRS）固定 |

raw identity は `[volume_serial,file_id_hex32,size,last_write,link_count]` を現在の保持 HANDLE と比較する。
source seal の identity は `null`。source 適用で変わる生identityを事前値に固定せず、正規化 source pin、
active canonical bytes、現在の保持identityの再照合を既存機構で行う。record 自身の hash は外側 pin が持つ。
実環境用identityを合成値で埋めない。

UNKNOWN は `category,profile,source_path,source_sha256,site,native_path,os_name,reason` の行で記録する。
source site、native path、OS name 等は既存 AST／PE 読取から導出する。欠落・余剰・重複・別profile・
別hash・別siteは拒否する。カテゴリ名だけの承認、`allow_unknown` はない。
構文解析・PE import/delay/forwarder・pin・探索先の不足は hard failure のままである。

## admission 順序と所有権

1. 親は T0 前の保持scopeで親 profile、同じ HANDLE からの ledger／記録、実command／cwd／環境を検証する。
   これは準備資格であり起動認可ではない。
2. 既存Coordinatorが生成する3 notice、T0時刻、決定的source transitionだけを除いた plan binding を保持する。
   source適用後、fresh `RealTtsLaunch`、同じ保持scope、全実行条件を再照合してから Qt を import する。
   新しい認可フレームやJob ownerを追加しない。
3. creator は Worker profile を自己の snapshot／reader で検証し、既存 prepared lease を維持する。
   generation／creator／owner、期限、取消、停止時保全の契約は変えない。
4. Worker は exact process/source 条件後、guard前に固定 System32/kernel32 と既存 custody API だけを準備する。
   アプリDLLやML importは行わない。guard後、別の保持 HANDLE／snapshotで Worker profile を再検証する。
5. 資産・scratch保持後だけ loader adapter を有効化する。依存scope終了時は adapter を失効・復元してから
   HANDLE保持を返す。例外・取消時も同じ順序。UNKNOWNは既存ownerの保全に残す。

親の実行環境は任意のshell環境を継承できない。公開preflightで確定した必要最小のexact環境を用いる。
Workerは既存offline変数に `TORCH_DEVICE_BACKEND_AUTOLOAD=0` を加える。プロセス内のみであり、ユーザー設定を変更しない。
PATH各要素は宣言DLL探索先または個別OS DLLの親へ限定し、Qt plugin pathも個別宣言する。

## 限定 loader と保証の限界

- `CDLL`／`WinDLL` のbare名は宣言した唯一の絶対pathへ解決する。未宣言名・任意handle・変更flagsは拒否。
- kernel32 facade の `LoadLibraryExW` は保持中のアプリDLL、null file HANDLE、`0x1100`だけを許す。
  私有function pointerは属性cacheに公開しない。callerのargtypes/restype変更は私有pointerへ伝播しない。
- `LoadLibraryW` fallback、PATH変更、任意loader symbol／ordinal、未宣言探索は拒否する。
  呼出しごとにlive source／期限／同じ保持再照合を行い、捕捉済みcallableも失効後は拒否する。
- ctypes constructorと各library参照の既存寿命を維持し、新規FreeLibrary ownerを作らない。
- native内部の直接load、OS/driver選択、既ロードimage、ABI、GPU互換性、native syscallは完全には観測・制御しない。
  固定非悪意runtimeを信頼する前提であり、OS sandboxやネットワーク隔離の証明ではない。

`gui-result.json` は schema6 の成功でも `dependency_closure=UNKNOWN`、
`windows_loader_context=UNKNOWN` を残す。`succeeded` は限定機能試験の結果であり完全閉包PASSではない。

## 製品経路と回帰

Session／claim／prepare、LocalWorker、音声pipeline、保存／表示／再生、Stop／AppClose、
WAV責任、Job／Process／Pipe／Thread／HANDLE回収は既存実装を再利用する。
`required_backend`／`checked_encode` は必須のまま。SilentCipher利用許諾UNKNOWNはruntime契約で解消しない。
通常GUI・Fake経路に新しいdefault opt-inを設けない。

合成検証は実fileの代用品とfake kernelを使用し、実DLL試験ロード、Native runner、GPU/TTS、私有資産読取をしない。
対象は `test_tts_runtime_trust.py`、`test_tts_trusted_loader.py`、`test_tts_trusted_integration.py` と
既存 runtime／entry／prepared／Fake pipeline／AppClose 回帰。失敗Evidenceは削除・上書きしない。

## 次の公開 runtime preflight の承認条件

まだ実環境のschema6記録・recipe・T0は作成していない。次は読み取り対象を列挙した手順を別途固定・レビューする。
対象候補は、既存candidateの固定Python本体／python310.dll／stdlib／extension、Partner `.venv` の親Qt依存、
Irodori側固定site-packagesのTorch／CUDA配布DLL／関連Python source・metadata・data、LocalWorker／watermark公開source、
個別System32／driver候補、DLL／module／plugin探索ディレクトリ。モデル・参照音声本文は含めない。
過去pinのhash/identityを現在値と仮定しない。各絶対path・対象種別・読取上限・専用新規Evidence・timeout・最大1回・
失敗時STOPを実手順で固定して本人の明示承認を得る。download、修復、import/preload、DLL load、環境変更は含めない。

その読取から両profileの pin／identity／AST/PE／探索・UNKNOWN具体対象を埋め、runtime信頼理由を本人が承認する。
資産認可、透かし機能と利用許諾、固定GPU、source適用・reseal全文の別承認も必要。
初回実生成は既存 Fake LLM固定文→Session→claim/prepare→実生成1回→保存/表示/再生→Stop/AppCloseを想定するが未認可。
300秒asset preparation／5秒prepared hold／10秒start／600秒preload／1200秒session readyなど既存schema5時計と
単回消費を維持する。実import互換性はその限定試験で初めて確認することも可能であり、standalone再生成やSQLite Host03を
先行必須工程として追加しない。実機失敗時は同じ枠を再使用せず、帰還UNKNOWNを保全する。

## Offline検証記録（2026-10-29）

- `outputs/trusted-runtime-p04`: schema6／loader／親creatorWorker結合と既存runtime回帰、63 PASS、guard違反0。
  `-I -S -B tests/tts_dependency_offline_probe.py <fresh-output> --trusted-runtime` を使用。
- `outputs/trusted-runtime-r04`: 既存audit／census／product guard／runtime回帰、43 PASS、guard違反0。
  同じprobeの通常モード。上記とruntime27件が重複するため、合計を独立ケース数として扱わない。
- `outputs/trusted-runtime-r03`: 既存guard付きpytest bootstrapで173 PASS、1 deselected、guard違反0。
  `test_tts_real_entry.py`（子bootstrap起動1件を除く）、`test_assistant_speech_pipeline.py`、
  prepared hold／clock／source期限／schemaの8 selector、AppClose barrierの3 selector。
  Qt offscreen／合成サービスであり、Native Worker、モデル、実透かし、実再生の検証ではない。
- `p01` は fixture seal／長いpathと旧minimal plan互換の誤り、`p02` はOS拒否fixtureの先行PATH拒否で失敗。
  前者の実装互換は `plan.get` に戻し、fixtureを補正した。失敗Evidenceは保全した。
- `r01`／`r02` はpytest収集前に一時／既定logのroot外書込みをguardが拒否。書込み先をfresh evidence内へ指定した
  `r03`で検証した。guardの緩和やNative再試行ではない。
- 初回Astra/highレビューはrecipe／record循環hashをblockingとしてNO-GO。親envelopeの別保持と
  `private_recipe → parent_scope` の実関数を通る合成回帰を追加した。
- 最終Astra/high再レビューは **Offline実装GO**。`outputs/trusted-runtime-ar02` で独立63 PASS、
  failure/error/guard違反0。循環解消、個別OS分類、UNKNOWN維持、通常schema分離、所有権と透かし必須を確認した。
  実runtime実行GOではない。

全Evidenceは合成検証の結果である。実TTS NO-GO、windows-loader-context UNKNOWN、First-04／05と
Host01／02の旧失敗・帰還UNKNOWNを維持する。停止中SQLite2ファイルは本変更へ含めない。
