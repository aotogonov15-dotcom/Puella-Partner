# First-02の起動境界

オフライン実装の手順書であり、実試験の認可ではない。source sealは`None`を維持する。
[既存実行契約](real-tts-execution-contract.md)、[個人ローカル案B](personal-local-tts-contract-b.md)、
[出力規則](real-tts-preparation-checklist.md)と既存TtsService／Session／WAV／Store／AppCloseを再利用する。
新しいAuthority、Worker owner、cleanup serviceは追加しない。

## 外側の保護とprivate recipe

本人が通常・非管理者・非AppContainerのWindows PowerShellから
`<承認canonical Python> -I -S -B scripts/run_real_tts_first_trial.py <承認済み新規Launch directory>`を一度起動する。
isolated／no-site／no-bytecodeでないentryは拒否する。site／.pth／sitecustomizeをmainより前に動かす
通常Python起動は承認経路に含めない。親もplanと同じcanonical interpreterであることを照合する。
引数は既存recipeファイルから新規Launch directoryへ変更した。引数なし／既存directory／
別namespaceは拒否する。古いコマンドをそのまま再実行しない。sandbox解除・昇格・代替起動は行わない。

LaunchはRoot／Evidenceと独立した新規private directoryとする。次回候補は
`C:\onseiAi\Puella-Partner\outputs\real-tts-first-launch-02`。
次の実行承認には、このpathの新規作成・DACL検査・recipe排他保存も含める必要がある。
既存ACLの修復や旧証拠directoryへの追加保存で代替しない。

1. 既存Git verifierでrepo／branch／承認commit／変更と保護対象を確認する。
   最終commitのbootstrap／親／子の宣言inventoryとlaunch全文を先にレビューする。
2. CLIがstdlibだけをimportし、CRT fdとWin32標準handleを固定NULへ退避する。
   privacy初回import・directory作成失敗も保護する。WindowsPrivacyのStore guardは利用時の
   遅延importとし、privacy作成自体はQtを要求しない。
3. 既存fresh_directoryでLaunchを本人／SYSTEM限定DACL付きで排他作成し、private logを排他作成する。
   同じstdio primitiveで記録先を切り替え、ExitStack.pop_allで同じfresh scopeを移す。
   その返却もprivate captureの内側へ置く。
4. recipe_ready／before_recipeで待つ。承認された操作者が下記の固定保存entryでLaunch内recipe.jsonを
   canonical JSONで排他保存一度だけ行う。本文・path・hashをconsoleへ貼り付けない。上書き・旧recipe採用・
   Root／Evidence先行作成は禁止。CONFIRMは受渡し確認だけであり、source grantではない。
5. recipeを既存_opened(strict_release=True)で読み取り保持する。identity、single-link、16 MiB、
   canonical bytes、handle DACL（本人／SYSTEMの継承ACE）を検査する。Launch／Root／Evidenceの
   包含・重複、充填済みT0、自己を含む循環pinを拒否する。recipeとLaunch作成記録のraw pinは
   読込み後に親inventoryへ追加する。generated parent notice経由で最終source pinへ結合する。
6. 親pinのread custody成立後に親site-packagesを設定する。fresh Evidence／Rootを既存primitiveで
   作成し、固定25fileを各一度コピー・hash/readback照合する。空きはpayload＋10 GiB以上。
   保持期限はLaunchの最初の作成から30日。Root／Evidenceも同じ起点を記録し、自動削除しない。
7. 本人GUI・音響対応確認後だけT0を一度作る。t0.json排他永続記録→権利事実／個人判断→完全pin→
   activation／reseal全文の順に公開する。部分失敗・UNKNOWNでは再生成しない。
8. review_readyで待つ。充填済み完全pin・親notice・recipe・完成coordinator／launch・activation／
   reseal全文を実Astra / Highで最終レビューする。PASS後だけ承認操作者がexact差分を適用する。
   coordinatorはsourceを書かず、自己申告boolも認可にしない。
9. 本人対応を再確認する。5分超過・離席・無回答なら待機する。期限とactual sourceを検査し、
   entry再読込→新RealTtsLaunch→初回factory importの順で起動する。warmed factoryは拒否する。
10. 同じ親frameでQtを実行する。LLMは固定Fake final。失敗・OOM・cancel・期限・保存異常では
    既存AppCloseへ一度だけ進み、再試行・fallbackしない。
11. 本人が通常AppCloseを行う。保存／表示・生成／透かし通知／再生を別々に照合し、tree／Pipe／
    Thread、全製品barrier、WAV削除を確認する。UNKNOWN中は同じframe／leaseを維持する。
12. 製品物理帰還後だけsource leaseを解放し、reseal_readyで待つ。操作者のレビュー済みresealと
    actual sealed bytesを照合する。親／config／fresh製品custody帰還後、product-result.jsonを
    launch_return_pending:true付きで記録する。これをtrial全体成功の証拠にしない。
13. recipe／Launch custodyの返却までprivate captureを維持する。その後のlog／stdio返却も外側NULで
    保護する。本番CLIは元fdの保存dupを閉じ、process所有のfd1/2とWin32標準handleをNULのままにする。
    Pythonのatexit／module teardownを通常実行し、その出力もconsoleへ戻さない。強制exitは使わない。
    別dup consoleは固定phase／結果専用。全scopeが返るまでouter_returned:trueを出さず、最後の
    固定JSONと本人hostのprocess帰還を照合する。埋込み用の通常restoreと本番permanentを区別する。

capture setup／restore／closeやnative releaseがUNKNOWNなら、既存_hold_unknownが同じstream／fd／
handle／frameを保持する。正常exit・final witness・reseal成功を推定しない。source適用後の異常では
cleanupと保全だけを継続する。product物理帰還不明中にsourceを書き換えない。

## Cold保存と依存設定の限定契約

保存子がsite未設定で`WindowsPrivacy.check()`を使うと、path検査からStoreを遅延importし、
Qt依存に到達する。過去の停止は保存前の`ModuleNotFoundError`で、missing moduleのexact nameは
未保存のためUNKNOWNを維持する。合成cold childでの再現結果は過去の実記録を置き換えない。
製品Coordinator自体のcold失敗と、外側で組み立てた保存手順の不整合を区別する。

固定保存entryは同じscriptの次の形式である。これ自体は実操作の承認ではない。

```text
<approved canonical Python> -I -S -B scripts/run_real_tts_first_trial.py --save-recipe <current Launch directory>
```

本人CLIが`before_recipe`で保持・待機している間だけ、既存のprivate binary stdin受渡しで
レビュー対象のcanonical bytesを渡す。任意Python片、consoleへのJSON貼付け、PowerShellの
文字列pipelineによる再encodeを使わない。保存entryはstdinを16 MiB＋1までしか読まず、
超過・非canonical・T0充填・namespace不一致・実行interpreter不一致を拒否する。

`NativeBindings.save_recipe`は既存のread custodyでLaunchと全祖先を保持し、同一directoryの
handle identity・本人/SYSTEM DACLを確認する。creation recordもsingle-link・canonical・30日保持を
照合してread leaseを保持する。その内側で一度だけexclusive write／flush／fsyncし、fileの
DACL・identity・single-link・完全readbackを検査する。既存ACLの修復・directory作成・上書き・
部分fileの採用・削除・retryはない。strict close未確認では同じframeを保持する。

writer自身のleaseはidentityと保持の証拠であり、別processの生存証明や認可ではない。
現在のLaunchであることには、既存CLIのfresh排他作成・保持と本人の`before_recipe`確認を要する。
保存entryは新runを採用せず、Root/Evidence不存在を確認するだけで、copy・T0・source・GUIへ進まない。
`RECIPE_SAVED`＋`outer_returned:true`と保存子の実帰還を照合してから、本人CLIへCONFIRMを案内する。
これは親Coordinatorや製品cleanupの帰還証拠とは別である。保存子の失敗・UNKNOWNでも再実行しない。

保存entryも最外側から既存`protected_stdio`でCRT／Win32出力をNULへ保護し、CLI終了時まで戻さない。
通常consoleには固定status／error type／製品coordinatorの整数source line／outer witnessだけを出す。
raw例外・stdin・path・hashは出さない。
`WindowsPrivacy.check`／従来`directory`はStore/Qt設定後のAPIとして維持し、cold保存には使わない。
`fresh_directory`／handle `_acl`を使う低水準境界と分離する。GetSecurityInfoのhandle ABIも
WindowsPrivacyの初期化時に設定し、fresh作成関数を先に呼ぶことへ依存させない。

| 順序 | 必要な依存・条件 | 次段階へ進める根拠 |
|---|---|---|
| Python／CLI | `-I -S -B`、canonical exe、Python DLL・stdlib・OS loader trust | 承認されたbootstrap inventory。site／.pthは実行しない |
| Launch／保存／recipe読込み | ctypes・hashlib・path・JSON、privacyのsqlite3／schema依存、native kernel/ACL API | fresh lease、handle identity/DACL、single-link・canonical bytes。Qtなし |
| 親custody | raw parent source・stdlib/extension・package/data・DLLの完全pin | 全read lease保持→通常非昇格host照合→parent_site設定の順 |
| Root／Evidence・copy | 上記site内、既存fresh primitive、固定資産と空き容量 | 各copyのhash／readback・config保持。正式T0はまだない |
| T0／pin公開 | 本人GUI・聴取対応、Mockでない一度の時刻 | T0排他記録→rights→完全pin→activation/reseal全文。60分内 |
| source／GUI | 実値最終Astra PASS、exact source、期限 | source lease→entry再読込→新launch→factory初回import→Qt |
| AppClose／reseal | 既存TtsService/Session/WAV/Store ownerと全物理barrier | 製品帰還後にsource leaseを返し、reseal。最後に外側帰還 |

privacyのmodule importは`sqlite3/_sqlite3`とschemaを、dependency helperはkernel32 bindingを必要とする。
これらは標準/native依存としてbootstrap/親pinへ含める。標準依存の存在をQtやGPUの初期化成功にしない。
RECORDやsuffixだけでruntime resourceを除外しない。例えばlibrosaの`attach_stub`が読む4つの
`.pyi`もWorker pin対象であり、model/音声ファイルのreadを追加する理由にはしない。

合成検証では同じcold childで固定保存entry、本物の`private_recipe`、本物の`parent_scope`を
連続実行する。SID/DACL/hostは合成bindingとし、nativeなfile/ancestor read leaseは保持・帰還を
照合する。site前に第三者importがないこと、保持後の合成module import、例外時のsys.path復帰、
親console／native標準handleへの漏洩拒否を確認する。合成UNKNOWNをcontrollerが終えた結果は
実UNKNOWNの解消証拠にしない。実DACL／ABI／全runtime閉包／GPU／音響／10秒成立は別の実ゲートである。

## 最終commitに対する依存pinの充填

recipeはplan（既存v4、T0空）、trial_id、launch_directory、copies25件、documents、parent_files、
parent_site、dependency_sets（parent／worker宣言path集合）を持つ。宣言は新しい認可ではない。
check_dependency_setsは宣言と充填pinの集合一致、重複／欠落、WorkerへのPySide6／shiboken混入を
拒否する。宣言の完全性そのものは独立レビュー対象。必須数fileやroleの存在だけで完全閉包PASSにしない。

承認された限定read-only範囲の既存manifest／静的import・PE依存情報を起点に、以下を親／子別の
宣言inventoryへ列挙する。モデルやGPUをimportして探索しない。

| 対象 | 固定する内容 |
|---|---|
| bootstrap／親 | canonical exe／Python DLL／必要stdlib・extension、CLI／coordinator、privacy・custody・pin helpers、製品source、Qt／shiboken／Media／plugin、package code・data・dist-infoとnative DLL |
| Worker子 | canonical exe／Python DLL／stdlib・extension、-I -S -B entry・guard・product/upstream source、Runtimeのcode／data／metadata、torch／torchaudio／torchcodec／Tokenizer等、FFmpeg／CUDA・driver依存 |
| 資産／権利 | 固定25file・revision refs、本人参照音声、独立reference権利記録、Sony UNKNOWN facts／個人判断。コピー先raw pinが既存asset_inventoryと一致 |
| 生成control | T0、完成plan、親notice、Character／voice config、review postimage全文。自己参照slotは既存正規化契約でsource全体と結合 |

各宣言fileの現物を既存dependency_path／check_item／read custodyでsize／hash／identity照合する。
親GUI DLLを子のrole=dllへコピーしない。子entryは全role=dllのparentを探索先へ加えるため、
共有Python／OS依存とGUI専用依存を区別する。親Qt importのPATH差分を子へ継承しない。
PATH制限だけをloader閉包の証明にせず、未解決dynamic import／LoadLibraryは必要resource・探索rootを
特定して宣言する。OS／driver loaderへの既存trustと個別hash対象を分ける。PE importsやPython audit
だけでnative全呼出しの封じ込めを証明しない。曖昧さを理由に全OS／全cache／全site-packagesを無断走査しない。
範囲外の追加観測、未充填・不一致・UNKNOWNが残れば適用前に停止する。

最終Astraは閉包根拠、宣言とactual pin、正規runtime／ABI、loader／標準handle、三directory、commitと
source全体、rights／window／予算を確認する。Offlineは手順と拒否動作の証明であり、実閉包の充填、
host ABI、GPU、実音響・透かし品質の成功証明ではない。continuous full suiteも未確認のまま。

## オフライン検証と次の承認

既存Native Isolation／network／credential guard成立後、合成recipe・Mock時刻・Windows実Qt・Fake
Worker／Mediaを使用する。WindowsPrivacyのSID／既存DACL検査は合成bindingとする。
ただし新規pipe kernel objectの固定SDDLと、stock pytestが使う新規directoryの`mkdir(0o700)`は
nativeなアクセス制御処理を伴う。既存ACL変更・権限拡張とは区別し、「全ACL処理0」とは主張しない。
親の実stdout／stderr Pipe、os.write、
Win32 WriteFile(GetStdHandle)、継承するguard付き子の固有sentinelを照合する。初回import・準備失敗・
例外・TIMEOUT・custody返却失敗・UNKNOWN、通常会話→生成→再生→保存→AppCloseを検証する。
private bufferを失敗messageへ出さない。UNKNOWN fixtureはcontrollerが終了するまで成功witnessを出さない。
fixture用BaseExceptionによる終了を実UNKNOWNの解消や実handle releaseの証拠にしない。
guardのNUL例外は固定os.devnullだけで、任意device／pathへの書込み許可ではない。
実DACL専用検査は合成privacyではSKIPし、Mockの拒否検証と区別する。既存Recoveryの意図的
os._exit 9ケースはordinary childのfinally証拠と非互換のため今回の選択回帰から除外する。
そのgroupのFAIL／TIMEOUT／proof不成立を後続PASSで消さず、continuous full suite未確認を維持する。

次回は新commit、未登録候補trial `6d99305cab804db2979b075e619e98cc`、
`C:\onseiAi\PuellaPartner-RealTTS-First-02`、
`C:\onseiAi\Puella-Partner\outputs\real-tts-first-run-02`と前記Launchを一括承認対象にする。
新規private三directory・recipe受渡し、固定25copy各1、起動／T0／GUI／Worker／Runtime／preload／claim／
prepare／生成／実再生各1、60分、削除別承認を明記する。外部GPU照会／実API／credential／download／
依存変更0、API費用0、電力実費未計測。cuda:0／BF16、6 GiB前提、OOM時cleanupのみ。
Sony許諾UNKNOWNは案Bの個人判断と分離し、参照は本人録音・本人の声という申告を再利用する。
旧trial／旧コピー／T0／枠を再利用しない。実値完全pinとactivation／resealの適用前最終レビューは、
新たな実操作承認後にも必須である。

## fixture／native回帰の診断と通常Windowsでの確認

本節はFake回帰専用の手順であり、上の旧版trial候補・Launchの再利用や実TTS起動を認可しない。
run固有の結果・実行記録はignored outputsだけへ保存する。

### 変更した範囲

- Pipe.prepareのserver `CreateNamedPipeW`とclient `CreateFileW`の拒否を区別する。
  API失敗直後の数値だけを保持し、cleanup後のlast-errorから原因を推測しない。
  code 0／未観測も成功へ変換せず、SDDL・CreateProcess前の検査・既存cleanup ownerは維持する。
- 既存runnerのfixture-writable preflightは、guard成立後に新規合成directoryを
  pytestと同じ`mode=0o700`で作り、その子directory、排他file、readbackを確認する。
  失敗は固定phaseと整数errno／winerrorだけを保存し、target収集前に停止する。
  既存directoryの修復・再利用・削除、権限調整によるretryは行わない。
- basetempのchild名を`t`へ短縮する。stock pytestのfactory／retention／cleanup、
  file名・全pin対象・正規path検査は変更しない。long-path設定変更、junction、短縮aliasで回避しない。
- `tests/...`の相対node-idはrunnerの隔離working directoryを基準に解釈されるため、
  呼出し側でrepository基準の**絶対node-id**へ組み立てる。CLI parser／guard例外は増やさない。

Windows Pythonの`0o700`は新規directoryへアクセス制御を設定する
（[公式仕様](https://docs.python.org/3.10/library/os.html#os.mkdir)、3.10.15以降）。
ctypes hookだけでC実装内の全native処理を観測したとは扱わない。
新規の合成fixture作成を承認対象に含め、既存の実asset／RootのACL検査・変更や
製品private DACL成立の証明と混同しない。

### 通常Windows用の最小承認案（未実行）

現Codex境界でnative通信やhardlinkが拒否される場合、境界を変えず、本人による
通常・非昇格PowerShellから**同じrunner／guard／SDDL**を一度実行する案とする。
Codex側のsandbox解除・代替実行は行わない。実行には別途明示承認を必要とする。

| 対象 | 固定条件 |
|---|---|
| commit | この修正Taskの終了報告に記載する完全SHA、現在branch一致・tracked/index差分なし |
| Evidence候補 | `C:\onseiAi\Puella-Partner\outputs\tts-regression-host-01`（新規のみ） |
| 合成fixture候補 | `C:\onseiAi\PuellaPartner-OfflineRegression-01`（新規、repository外、短い正規path） |
| Runtime | 既存repository `.venv`の検証用CPython 3.10。依存追加・更新0 |
| 操作 | runner最大1回、既存guard preflight＋下記固定Fakeテストだけ。失敗後の再実行0 |
| 書込み | 新規Evidence／fixtureの合成data・WAV・logのみ。新規pipe／pytest directoryの固定DACLを含む |
| 禁止 | 実GPU／NVML／TTS／model load／実asset copy／API／credential／正式T0／source適用はすべて0 |
| 期限 | 既存host各180秒、製品start 10秒等の既存短い期限を維持。TIMEOUT／UNKNOWNで停止・保全 |
| 保持 | 全証拠をlocal限定で保全。既存証拠の上書き・既存directory採用・自動削除は承認しない |

事前にverify_repo_state.ps1へ承認文の固定untracked allowlistを渡し、root／branch／remote／
HEADを照合する。Evidence／fixtureの不存在と既存祖先の非reparse／正規pathを確認する。
不一致なら作成しない。下の`<承認SHA>`は終了報告の完全SHAで固定してから使う。

```powershell
$repo = 'C:\onseiAi\Puella-Partner'
Set-Location -LiteralPath $repo
if ((git rev-parse HEAD) -cne '<承認SHA>') { throw 'Commit mismatch' }
if ((git branch --show-current) -cne 'codex/current-v2-bounded-real-llm-prep') { throw 'Branch mismatch' }
git diff --exit-code
if ($LASTEXITCODE -ne 0) { throw 'Tracked changes' }
git diff --cached --exit-code
if ($LASTEXITCODE -ne 0) { throw 'Staged changes' }
$evidence = Join-Path $repo 'outputs\tts-regression-host-01'
$fixture = 'C:\onseiAi\PuellaPartner-OfflineRegression-01'
if ((Test-Path -LiteralPath $evidence) -or (Test-Path -LiteralPath $fixture)) { throw 'Fresh paths required' }
$cases = @(
  'tests\test_native_evidence_offsets.py',
  'tests\test_tts_technical_four.py',
  'tests\test_tts_entry_assets.py',
  'tests\test_tts_personal_contract.py::test_personal_custody_returns_on_same_native_fake_owner',
  'tests\test_personal_tts_preparation.py::test_first_trial_composition_reuses_windows_gui_store_native_and_cleanup',
  'tests\test_personal_tts_preparation.py::test_first_trial_partial_constructor_uses_existing_factory_cleanup',
  'tests\test_tts_native_integration.py::test_pipe_server_error_is_retained_before_cleanup_without_retry',
  'tests\test_tts_native_integration.py::test_native_preload_generate_and_exact_return',
  'tests\test_tts_native_integration.py::test_partial_native_start_returns_all_owned_resources',
  'tests\test_tts_native_integration.py::test_native_failure_timeout_and_protocol_close_without_restart',
  'tests\test_tts_native_integration.py::test_unknown_thread_return_blocks_quiescence_until_exact_observation',
  'tests\test_tts_native_integration.py::test_native_session_ready_and_character_retirement',
  'tests\test_tts_native_integration.py::test_native_appclose_reuses_existing_global_barrier',
  'tests\test_tts_native_integration.py::test_native_stop_retires_exact_inflight_request',
  'tests\test_tts_native_integration.py::test_existing_normal_gui_path_with_native_fake_and_fake_media'
) | ForEach-Object { Join-Path $repo $_ }
& (Join-Path $repo '.venv\Scripts\python.exe') -I -S -B `
  (Join-Path $repo 'scripts\run_native_isolated_tests.py') $evidence $fixture --windows-gui @cases
# 終了コードと結果を観測し、非zero／UNKNOWNなら再実行しない。
```

通常GUIの表示・SUCCEEDED保存・Fake生成／再生・AppCloseと、native tree／Pipe／Thread／
handle・snapshot ack／custody帰還を別々に判定する。guard proof／host帰還も必須である。
失敗したpreflightの期待guard違反に未到達なら、targetを通過させたとは記録しない。
後続PASSは旧FAIL／ERROR／UNKNOWNの記録を置換しない。

pinの合成CPU計測は実asset hash・handle取得・CreateProcess・Resumeを含まない。
全物理検証を含む実start 10秒の成立は未測定で、延長・対象削減を自動で行わない。
このFake回帰が成立しても、実TTSには新規対象の明示承認、実値完全pinとactivation／resealの
適用前最終Astraレビュー、本人GUI／音響対応のT0直前確認が引き続き必要である。

## Bulk custodyと準備失敗の表示

bulkの長期CRT保持をWin32 read leaseへ変更し、既存owner／ExitStackが全pinを保持する。
準備phaseとUNKNOWN通知、検査の集約範囲、合成検証と実起動時間の区別は
[共通bulk custodyの契約](bulk-custody.md)を参照する。
既存trialの再実行権限、T0、source activation、実TTS実行権限は追加しない。
