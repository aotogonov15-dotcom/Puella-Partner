# First-05 依存閉包の完全性評価

Status: **実TTSはNO-GOを維持**。Offline補強と証拠作成補助の実装。
本書は試験認可、完成manifest、実環境での完全性証明ではない。
[後続の限定runtime台帳・DLL解決統合](real-tts-runtime-dependencies.md)は基準6685ca0からの補強を記録する。
本書の当時の検証・未実施・UNKNOWNは後続PASSで上書きしない。
[二段階起動](real-tts-prepared-startup.md)と[Coordinator](real-tts-first02-coordinator.md)を適用する。

## 原因と今回の到達点

基準は `096fbdc740c08e446026fbb2106f0de3c5ba49c7`、schema 5／`prepared-lease-v1`。
First-05最終Astraレビューは、具体的な欠落fileを断定したものではない。
宣言集合とpinの一致・23,538 fileの照合は集合の要素の正しさを示すが、
必要な全入力がその集合に属するという独立の根拠が不足していた。
元チャット「Real TTS First-05計画を確定」の保存済みNO-GO最終報告を読取り確認した。
private記録・完成pin・過去Evidenceは変更していない。

今回、未pin DLLの絶対path、bare DLL名、NULL loader、未pin拡張moduleのresolved filename、
宣言外DLL探索directoryをPython補助guardが拒否できるようにした。
固定環境で既知のbare DLL呼出しを含む場合も拒否する。互換性の成功は主張しない。
直接native API、推移DLL、独自loaderまでこのguardで封じたとは扱わない。
安全確認不能な経路を試して成功したことにするfallbackや例外allowlistは追加しない。

## 対象を固定する方法

無制限なPython環境全体ではなく、次の単回経路を対象にする。

| phase | 入口と実行範囲 | 必要な依存根拠 |
| --- | --- | --- |
| bootstrap／保存子 | canonical CPython、`-I -S -B`、CLI、fresh Launch、recipe保存／読取 | 起動前Python DLL／stdlib／拡張、ctypes／sqlite3／privacy、OS ACL API。Qt前までを別に列挙 |
| 親Coordinator | recipe→親custody→parent site→fresh Root／Evidence→T0／pin公開 | repository source、stdlib、Qt／shiboken／Media／plugins、data／metadata。親の環境とplugin探索条件を含む |
| 製品起動 | sourceレビュー→exact activation外部適用→再読込→新launch→factory初回import | 最終commit、source全文とdiff、時刻、scope、全既存owner／barrier |
| Worker import／preload | fixed bootstrap→real entry→guard→子独立custody→scratch→DLL roots→tokenizer／watermark→VoiceEngine／LocalWorker | upstream／package source、metadata／data／stubs、拡張module、推移native DLL、loader探索条件 |
| claim／neutral prepare／初回generate | Runtime／参照WAV decode／FastTokenizer／codec→生成→SilentCipher encode→WAV | phase内の遅延import、FFmpeg、CUDA／driver、JIT、透かしpackage data。生成成功だけで透かしを推定しない |
| 終了 | Stop／TIMEOUT／UNKNOWN→既存AppClose→全物理帰還→source lease返却→reseal→親／外側帰還 | 正常時も異常時も同じgeneration／creator／owner、HANDLE／tree／Pipe／thread／ackを維持 |

各phaseの証拠は、entry commitと各source hash、canonical interpreterとPython／native ABI、
固定引数、cwd、sys.pathとpackage `__path__`、meta_path／loader、既ロードmodule、
exact環境変数、DLL／Qt plugin探索先、初期空scratch、固定text digest／voice settingsへ結合する。
親・保存子・Workerを同じ環境だと仮定しない。親のQt import後PATHをWorkerへ継承しない。
環境の既定値・不在条件も証拠に含める。importの成功履歴を条件の代用にしない。

## 網羅性を評価する証拠

第三者は、phaseごとに次の成果物とその対応を確認する。

1. **探索先台帳**：入口から届くimport、遅延import、plugin、package data／metadata、
   拡張module、DLLロード、生成／透かしの各呼出し元source hash＋位置、条件、解決先。
   呼出し先が別helperならそちらへ辿る。alias、callback、反射、生成codeも未解決のまま消さない。
2. **限定rootの全file inventory**：根拠のあるpackage／stdlib／DLL／plugin rootごとに列挙する。
   RECORDやsuffixによる除外は行わない。`.pyi`、dist-info、隠しfile、dataも候補にする。
   package単位の保守的な包含は可能だが、そのroot群で全探索先を覆う根拠は別に要る。
   実行に無関係として除外するfileには、選択不能な条件／読取不能な根拠を個別に残す。
3. **Python解決台帳**：相対import／package初期化／遅延属性を追い、静的importと
   動的name候補の全集合を台帳へ対応させる。find_specの不在照会と実loadを区別する。
   optional失敗後の別経路も対象。`try/except`内や一度未観測であることを除外根拠にしない。
4. **native台帳**：PE importとdelay-importを再帰して、解決DLL、forwarder／API-set、
   既ロードmodule、KnownDLL、SxS、LoadLibrary flags、DLL探索順を明示する。
   LoadLibrary／GetProcAddress／native plugin／driver側の動的依存はPEだけでは解決しない。
   限定候補の根拠が必要。OS／driver trustを個別hash対象と分け、曖昧な全System32信頼へ拡張しない。
5. **対応検証**：必要入力を親／Worker別のdeclared setとpinへ対応させ、既存hash／identity／
   retained HANDLE検証へ渡す。親が保持したから子の独立open／全pin検証を省略しない。
   namespaceの新規追加を完全に禁止したとは扱わず、追加fileをloaderが選択しない根拠も要求する。
6. **限定probeと独立レビュー**：合成反例と、必要なら明示承認されたhost probeで
   探索条件・ABI・拒否動作を照合する。成功したtraceは観測した経路だけの補助証拠。
   1〜5で未解決な動的条件をprobeのPASSで閉じない。UNKNOWNはsource適用前のblocking。

最終完全性主張は「必要入力がpin集合の部分集合となる根拠」と「pin各要素の現物照合」の
両方が揃う場合だけ成立する。台帳の自己申告bool、digest、件数は実行認可にならない。
本Taskでは新schema、認可DB、lease pool、loader置換は追加しない。

## 今回の公開source調査で具体化した未解決箇所

public sourceだけを読取り、第三者packageをimportせず18 file／3,550箇所のimport・call台帳を
`outputs/tdc-static01/source-ledger.json`へ保存した。これは選択したsourceの構文台帳に限る。
全到達可能sourceの走査、全callの解決済み台帳ではない。runtime現物の再hashや資産再照合もしていない。

| 公開source | 観測した経路 | 完全性に必要な追加根拠 |
| --- | --- | --- |
| `torch/__init__.py` | Windows DLL glob、追加DLL directory、VC runtime bare name、`LoadLibraryExW`／`LoadLibraryW`、PATH変更 | DLL rootの全候補・追加file非選択の根拠、全PE／delay依存とnative解決。Python auditのみでは足りない |
| 同上 | `importlib.metadata.entry_points(group='torch.backends')`、entry pointのload／call、autoload既定ON | 見えるmetadata全体と全entry pointの解決先。環境変数を勝手に追加して無効化しない |
| `torchcodec/_core/ops.py` | FFmpeg major 8→7→6→5→4の試行、torch.ops／pybind loader、`shutil.which('ffmpeg')` | 失敗を含む全候補の扱い、PATHと探索directory、helper／PE／native decoder依存 |
| `torchaudio/_extension/__init__.py` | extension存在照会、`_load_lib`、`_torchaudio` import | helper先の解決、CUDA整合、decode経路とFFmpeg backend |
| `librosa/__init__.py`／`lazy_loader/__init__.py` | attach_stubによる`.pyi` open／AST parse、動的import、metadata version照会 | 到達するstub全体、stubが指定する遅延moduleとmetadata。既知4 stubだけを自動的に全件としない |
| upstream watermark／`silentcipher` | 遅延silentcipher import→get_model、encode | package source／config／dataとSony固定資産との対応。実重みは今回読んでいない |
| upstream Runtime／codec／tokenizer | preload・参照decode・生成、FastTokenizer差替、codec load、透かし | 各phaseの全遅延依存とconfig branch。LoRAなし／remote code拒否等の固定条件を根拠へ結合 |

upstream sourceはread-only。upstream Git HEADの読取はPermission deniedのため出典commitはUNKNOWN。
個々の読取source hashを台帳に記録したが、これをFirst-05のpinとの現物一致と主張しない。

## 補助実装の保証範囲

`tts_dependency_audit.inspect_python`はbytesのhashと、全import／callの構文位置を返す。
関数bodyの遅延を区別し、default／decoratorは定義時側に置く。class、generator、annotationの
実際の実行条件、alias／helper解決はレビュー責任であり、この補助はcall graphではない。
未知APIを安全と分類するallowlistは設けない。

`audit_search_tree`は明示された限定rootだけで全regular file名を列挙する。
permission／missing／reparse／特殊fileは例外となり、部分走査成功へ変換しない。
未pinと宣言済み不存在を返す。`inventory_matches`はそのroot内の名前の対応だけである。
file body、hash、identity、探索root群の網羅性、同時変更排除は証明しない。
runtime hardlinkをsuffixやlink数だけで除外せず、現物保証は従来custodyに任せる。
liveのrecipe／Coordinator／WorkerからはこのOffline補助を呼ばず、認可には使わない。

補助guardの変更はproduct profileだけに適用する。Stage B診断profileは従来どおり。
immutable plan bytes由来のpin名集合を一度だけ作るが、admission・現物照合のcacheではない。
source／期限／保持scope／子検証の責任は従来どおり。
`ctypes.dlopen`にはexact絶対pin名、resolved extension importにもpin名を要求し、
`os.add_dll_directory`は既存role=dllのparentだけに限定する。
OSの推移load、native API直呼出し、custom loaderの安全性は別途未証明である。

## 性能

旧`_validate_plan(verify_files=True)`は各fileごとに完全planをcanonical化していた。
合成21fileで21回を再現した。完全planのbytesを物理scanごとに一度だけ生成し、
各fileへ同じimmutable bytesを渡す。全fileのhash検証、source正規化、inventory照合は省略しない。
変更後も同じscanを再度呼んで改変fileを拒否する回帰を追加した。
実16,675項目での経過時間・10秒／300秒達成は未測定。First-05の待ち時間原因をこれだけに確定しない。
policyのexact pin membershipもimmutable bytes由来の集合を再利用する。
他のJSON decodeやdirectory判定の性能改善は本Taskで拡張しない。

## 検証・独立レビュー

- 基準sourceの合成probe `outputs/tdc-b03`：13 test、7 assertion failure（subtestを含む）、
  0 error／0 guard violation。未pin／bare／NULL DLL、extension filename、DLL探索root、
  完全planの21回serializationという修正前反例を確認。
- 変更後 `outputs/tdc-p06`：同じ13 test PASS、0 error／0 guard violation。
  限定censusのdata／`.pyi`／metadata／native／hidden file欠落、権限・reparse拒否、
  遅延import／動的call記録、exact loader／data拒否、物理scanごとの1回serializationと
  再scanでの改変拒否を確認。Qt／実Worker／実資産／実APIを使わない。
  file metadata／hashの合成検証は含むが、Native process／Pipe／prepared lease統合の代替ではない。
- 初回Native隔離runner `outputs/tts-dependency-closure-red-01`：既存preflightの
  `reject-changed-native-environment`で期待exit 86に対しexit 1。
  Named Pipe client error 5のため期待境界未到達、対象pytestは**未収集**。
  外側VerificationHostは各試験process treeの帰還・job_active=0を報告した。
  この失敗は保全し、preflight再試行、Native／Qt統合・全件pytestは実施していない。
- 初期probeのfixture抽出に伴うNameErrorと長い合成pathのWinError 206は修正した。
  失敗directoryも残し、後続PASSで上書きしない。
- 変更Python 8 fileの構文解析と`git diff --check`がPASS。
  sourceのseal slotは`None`をASTで再確認。schema／300-5-10-600-1200秒／所有権コードは変更していない。
- 実gpt-6-astra／highが実コード・ADR・証拠を独立レビューし、`outputs/tdc-ar01`で13 PASS。
  新pytest fixtureの`find_spec`置換がteardown後も残るP2を指摘した。
  `outputs/tdc-fr01`で15 test中1 failureとして再現し、monkeypatchによる復元を追加。
  実fixtureを直接呼びteardown後の元callable identityを照合する回帰と、Stage B不変／未認可設置拒否の
  回帰を追加した。`outputs/tdc-p07`と独立`outputs/tdc-ar02`は各15 PASS、0 error／0 guard violation。
  この追加回帰はpytestのMonkeyPatchだけを使い、pytest runner／conftest／Qtは起動しない。
  Astraはfocused再レビューでP2修正を受入。**Offline差分は受入可能、実TTSはNO-GO**。
  合成PASSを実閉包や実TTS READYへ読み替えない。

実効review設定は、subagentのsession metadataのagent_path／parent_thread_idと
turn_contextのmodel／effortをMain／Astra双方が確認した。推奨値だけの自己申告ではない。
親／Workerの独立検証、同一generation／creator／owner、prepared lease、source seal、
STOP／UNKNOWNの終了責任を変更した箇所はないとのレビュー結果である。
Native／Qt回帰の未実施、native／metadata／plugin探索の網羅性、bare loader拒否後の
実runtime互換性は引き続きblocking。新しい実行許可や最終実値PASSは発行していない。

変更fileは次の10件。

| 区分 | file |
| --- | --- |
| 実装 | `app/smoke/tts_dependency_audit.py`、`app/smoke/stage_b_child.py`、`app/smoke/tts_entry_policy.py`、`app/smoke/tts_real_entry.py` |
| 回帰／fixture | `tests/test_tts_dependency_closure.py`、`tests/tts_dependency_offline_probe.py`、`tests/tts_candidate_fixture.py`、`tests/test_tts_real_entry.py` |
| 文書 | `docs/real-tts-dependency-completeness.md`、`docs/architecture.md` |

## 次の判断に必要な限定host案（未実行・未承認）

1. 最終local commitを対象に、新規合成Evidence／fixtureだけを使い、既存
   `run_native_isolated_tests.py`を本人の通常・非管理者Windowsで**一度**実行する。
   対象は新規closure回帰と既存entry／custody／prepared startup／Coordinator／Stage B guard回帰。
   Pipe／Job／Qt／Fake Worker、合成file／WAVは使う。実TTS／GPU／API／credential／旧Evidence／
   source適用／T0／asset copyは0。preflight失敗／TIMEOUT／UNKNOWNで再実行しない。
2. それとは別に、許可するpublic runtime code／metadata／DLL directoryを具体的に列挙した
   読取専用census・PE／delay-import解析案を承認対象にする。全環境／全OS／private重みは走査しない。
   現在はツールと実対象manifestが未完成であり、そのまま実行できる完成手順とは扱わない。
   実TTS／GPUをloadせずにnative動的条件を閉じられない箇所はblockingのまま次の判断へ渡す。
3. 完成台帳と最終実値pinを再び実Astraへ渡し、全探索先の根拠が揃うまでNO-GOを維持する。
   その後の実試験には別の明示承認が必要。本Taskは新Trialを作成しない。

1の限定コマンド候補は次のとおり。承認前には実行せず、二つの新規pathを事前に作成しない。
最終報告のlocal commit SHAを別途照合してから使用する。既存rootの再利用・削除・ACL変更はしない。

```powershell
$repo = 'C:\onseiAi\Puella-Partner'
$evidence = Join-Path $repo 'outputs\tdc-host-01'
$fixture = Join-Path $evidence 'fixtures'
$cases = @(
  'tests/test_tts_dependency_closure.py',
  'tests/test_tts_real_entry.py',
  'tests/test_tts_entry_assets.py',
  'tests/test_tts_technical_four.py',
  'tests/test_tts_prepared_startup.py',
  'tests/test_tts_first_trial_coordinator.py',
  'tests/test_stage_b_import_boundary.py'
) | ForEach-Object { Join-Path $repo $_ }
& (Join-Path $repo '.venv\Scripts\python.exe') -I -S -B `
  (Join-Path $repo 'scripts\run_native_isolated_tests.py') $evidence $fixture @cases
```

このコマンドのPASSだけでは2の実依存台帳の不足は解消しない。追加手順2は別の承認判断を要する。

First-05の25資産準備・pin一致・権利記録・activation／reseal一致という既存成果を維持する。
`before_source_resume`からのSTOP、outer帰還／host exit 1は製品の物理帰還証明ではない。
`physical_return:false`も今回未返却製品資源を検出した値と扱わない。
First-04 cleanup等、Sony許諾、旧失敗記録のUNKNOWNは全て維持する。

## 運用記録

実在AGENTS.md、Downloadsの2026-10-17開発運用方針(4)、architecture、ADR-0002／0006、
採用済み二段階起動契約を確認した。Main推奨はgpt-6.1-sol／high、
実行recordの実効値はgpt-6.1-sol／xhigh（開始時からの設定）。本Taskで設定を昇格していない。
独立レビュー実効値はgpt-6-astra／high。共有7-day Usageは開始92%→完了記録時93%。
共有枠・丸めのある使用率であり、差分を本Task単独の消費量とは断定しない。
