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
4. recipe_ready／before_recipeで待つ。承認された操作者がLaunch内recipe.jsonをcanonical JSONで
   排他保存一度だけ行う。本文・path・hashをconsoleへ貼り付けない。上書き・旧recipe採用・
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
Worker／Mediaを使用する。SID／DACLは合成bindingのみ。親の実stdout／stderr Pipe、os.write、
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
