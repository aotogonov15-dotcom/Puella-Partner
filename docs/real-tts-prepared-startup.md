# 準備済みleaseによる二段階起動

Status: ユーザー採用済み契約の実装・合成Windowsホスト統合をオフライン検証済み。実TTSは未認可。

既存cold起動と別の契約である。cold 10秒を達成したとは扱わない。
TtsService、generation、NativeTtsProcess、単一creator、_NativeResources、ExitStackを再利用する。
新しいowner、中央lease pool、認可DB、監督thread、runnerは設けない。

## pinと認可

schema 3/4は従来のcold契約を維持する。個人ローカルschema 5は
`startup_contract=prepared-lease-v1`と固定timeout集合を完全pinへ含める。
Sony UNKNOWNと案B、独立した参照音声の権利、全role/size/hash、source transitionは維持する。
新schema自体は実行許可ではない。default source sealは引き続きNoneである。
既存Coordinatorは供給されたplanを保存・充填・再検証する。旧recipe、T0、認可を昇格・再利用しない。

## 時計

| 上限 | 起点 | 終点 |
|---|---|---|
| 資産準備300秒 | creator開始前の既存generation資源登録 | 全pin/plan/祖先/launch directory/inventory/scratchの保持・検証完了 |
| PREPARED 5秒 | creatorが完了を確定 | 同じgenerationの自動起動継続をTtsServiceが受理 |
| 準備済み起動10秒 | GUI側の継続受理、start timer開始 | creator再照合、suspended作成/Job所属、Resume、started受領 |
| preload 600秒 | 既存transport送信・request timer境界 | correlated preload完了 |
| 総READY 1,200秒 | Session初期化の正式受付、callback通知より前 | claim/neutral prepare/exact bindingを経たACTIVE確定 |

claim/neutral prepareの個別600秒は維持し、総READY期限の残りが短ければそちらを優先する。
monotonic時計を使用し、全期限を固定sourceの有効期限で短縮する。現在sourceとUTC窓も再照合する。
通知受信や次phase開始で総時計を延長しない。各境界は`now >= deadline`で拒否する。
PREPARED中のユーザー待ち、永続cache、別generationへの貸出、時計リセットはない。
期限内に成立したACTIVEを初期化期限だけで後から失効させない。
300/5/10/600/1200は初期上限であり、性能実証値ではない。

準備・保持・起動のnative計測は同じ資源slot内の時刻から導出する。
Sessionは各stageの最初の観測時刻と総経過を保持する。包括時間と内訳を重ねて加算しない。
完了未観測の区間はNone/UNKNOWNであり0ではない。親Coordinatorのcopy/review等は別工程として残る。

## 所有権と継続

Native transportのStartingは、OS child未作成の準備も含む。resource slotと_thread_start_invokedを
Thread.start前に記録する。return lossでは同じslotを保持し、再startしない。
正の未submit証拠がある場合だけ、子/thread/HANDLEなしとして既存FailedToStartへ接続できる。
準備開始後の未起動、FailedToStart、NotRunningだけでphysical settledを立てない。

creatorは一つのExitStackを開いたままPREPAREDを通知し、同じframeで自動継続を待つ。
GUIは同じgeneration/request/launch/source/期限を照合し、開始時計を一度だけ渡す。
creatorは保持済みHANDLEのmetadata、inventory、空scratchを再照合してから既存native起動へ進む。
GUIはhash、directory走査、同期joinを行わない。

prepared通知、JSON、digest、保存済みreceiptは認可にならない。通知の重複は時計を再設定しない。
現行sourceとexact authorityを準備、起動commit、CreateProcess直前、Resumeのcallback後、wire直前で確認する。
開始後の解放前にはlive witnessを無効化する。子entryの独立した全pin/inventory/scratch検証は残す。
継承HANDLEを全assetへ拡張しない。startedは子検証完了やSession READYの証拠ではない。

## namespaceの保証範囲

pinned leafのshare-read保持、全祖先の継続保持、canonical/identity/link/hash検証を維持する。
同じscopeの再照合はleafをclose/reopenしない。子の独立openは省略しない。
trial資産の複数hardlinkは拒否する。read-only runtime依存は既存契約どおり複数linkを許容するが、
別名の削除をOSが必ず事前拒否するとは扱わない。保持中にlink数等が変われば、同じHANDLEの
live再照合とscope退出検査で拒否する。別名からの書込み拒否と、namespace不変の保証は区別する。
directory identityを配下inventory不変の証明とは扱わない。起動前と子側で未pin追加やscratch汚染を再検査する。
再走査後のnamespace追加を全て禁止する保証はない。Python guardをnative全syscallのOS sandboxとは扱わない。
検索経路・依存閉包・読取契約から未pin入力をloadしない根拠が成立しない経路はNO-GO。
pin縮小や隠れたSony-free経路で通過させない。

## 停止と表示

Stop/切替/AppClose/失効は一方向に起動資格を閉じる。遅いprepared/started/成功で復活させない。
初期化取消は既存のexact preload retirementへ渡す。generation専用`cancel_pending`を
Session preload取消APIへ読み替えず、通常の会話Stopを無関係なSessionの取消へ拡張しない。
準備中のcreator、取得済みHANDLE、thread witness、最終snapshot/ackも既存終了barrierに残る。
tree/Pipe/I/O/HANDLE/creator/ackの必要な帰還が揃うまでNotRunning/finished/正常quitを公開しない。
TIMEOUTという主結果とphysical UNKNOWN/cleanup pendingを分ける。
有限時計はnative callの中断や安全解放を保証しない。UNKNOWNでは同じowner/frameを保持する。
shutdown/kill/cleanup/drainの既存上限は変えない。

GUIは「安全確認の開始待ち」「安全確認中」「起動中」「モデル読み込み中」「声の準備中」「使用できます」
と総経過/残り上限を表示する。停止中は回収確認を表示し、AppClose表示を上書きしない。
10秒や件数100%を総READY時間・完了保証として表示しない。

## 検証と残件

Mock clock/合成pinで境界、失効、再入、通知重複、旧schema拒否、準備前登録、READY総期限を検証する。
Windowsホストの既存Native runnerでは全経路、Stop/切替/AppClose/UNKNOWN、
8,290/16,673件と重複scope、取得=単回close/未返却空/CRT移管0、実Hardlink/Job/Pipe/thread帰還を確認する。
合成成功を実モデル/GPU/Mediaの成功や実TTS READYへ読み替えない。

現隔離環境の既存Native preflightはNamed Pipe client error 5で停止した。根因UNKNOWN、再実行していない。
承認済みの本人ホスト検証で、上記の合成Native/Qt/Fake統合・大規模保持と物理帰還を確認した。
この確認は合成入力とFake Worker/Mediaに限る。実資産の依存閉包、実モデル/GPU/Media、
実環境での性能は未検証であり、次の実操作にも別途明示承認が必要である。
旧122/17/178/45/8/2 PASSと旧失敗ログは保持する。
First-04は限定異常終了のみ確認済み。Python cleanup/custody正常返却/outer_returnedは未確認のままである。
