# Real TTS Native Integration — オフライン実装

基準HEAD `092ef3dfb0a464804729f87202566fd4a17a549d`。
**Status: 限定 Offline VERIFIED / Real Execution Not Authorized。**
ユーザーが採用した[Execution Contract](real-tts-execution-contract.md)の三差分を、
実行権限を付与しないオフライン範囲で実装する。実TTS・GPU・モデルロード・API・credentialは未認可。
検証・独立レビューの最終集計はignored `outputs/real-tts-native-integration-01/task-report.md`に記録する。

## 採用範囲

| 差分 | 接続と維持する境界 |
|---|---|
| real admission | `RealTtsLaunch`の固定対象、file inventory、reference/settings、final digest、phase timeoutを検査。source側`_APPROVED_REAL_PIN=None`が最外gateで、candidate自身は権限にならない |
| entry | stdlib pin検査→隔離成立→限定依存scope→既存Tokenizer/watermarker→streams→LocalWorker/VoiceEngineを一つのassemblyに接続。合成moduleで同じ順序を検証。production effect adapter自身にも閉鎖gateを置く |
| native transport | TtsServiceの既存generationが一つの内部資源slotを持つ。固定Fakeだけ実行可能。QProcessと並走せず、別Session/WAV/cleanup ownerやreturn observer threadを追加しない |

正規のreal bootstrap・service・production dependency adapterは閉鎖する。
本番adapterが再利用するStage B guardはproduct/Sony importを引き続き拒否する。
したがって、**pinを充填するだけで実TTSを開始できる完成entryではない**。
今回の合成assembly成功を、実依存のimport・通信隔離・ABI・権利確認の成功と扱わない。
その拒否条件の変更は今回実装せず、実行対象を固定した別途の明示承認と独立レビューが必要である。

## 所有権と停止

製品ownerはTtsServiceのままとし、CharacterSessionManager、activation authority、SpeechPipeline、
PlaybackQueue、AudioPlayer、OwnedWavRegistry、AppCloseCoordinatorを使う。
保留branchのreview済みJob/debug/Release/overlapped pipe primitiveだけを読み取り参照して再利用した。
branchのmerge・切替・変更、upstreamへの書込みは行わない。

native slotをThread.start前に保持し、suspended作成→Job所属→exact process/creation identity取得→
GUI ownerが同じProduct lock内で現在のexact authorityを再確認→Resumeとする。
debug pump/I/O/cleanupは一つのcreating threadが担当する。GUIはdebug waitやjoinをしない。
ResumeThreadはthread handleを受けるAPIで、debug eventの継続処理とは分ける。
[MicrosoftのResumeThread仕様](https://learn.microsoft.com/en-us/windows/win32/api/processthreadsapi/nf-processthreadsapi-resumethread)と
[debug loop仕様](https://learn.microsoft.com/en-us/windows/win32/debug/writing-the-debugger-s-main-loop)を照合した。

直接processの終了、EOF、shutdown ack、Qt通知だけではfinishedを発行しない。
全exact tree帰還・Job active 0・debug evidence・pipe EOF/cancel完了・native handle release・
最終snapshot受領/ack・owner OS threadのsignaled確認とclose receiptが揃って初めて既存finishedへ合成する。
closeのBOOL失敗、return loss、witness未取得/UNKNOWN、receiver喪失時はslotを保持する。
witness取得失敗では同じcreating threadを残して同じslotの照合を続け、新しいthread/processを作らない。
失効後も既存ownerのcleanupを進めるが、新generation・新生成・枠の返金は認めない。

real phase枠はTtsService内のphase→acceptance_orderというscalar receiptだけで保持する。
preload/claim/prepare/generate各1を正式受付直前に消費し、同じrequestの境界再検査と新requestを区別する。
source・Session・voice・会話の再検査は既存受付/queue/start/Resume/wire境界で維持する。
native worker allocationとgenerationも各1で、失敗後に再起動しない。
送信済みJSONLはwrite完了ごとに破棄し、本文をreceiptや通常診断へ残さない。

## オフライン検証と証拠の読み方

既存Native Isolationをcollection/app import前に成立させ、Windows実Qtと固定stdlib Fakeを使用する。
guardのnative例外は固定command/cwd/environment/STARTUPINFO/三handleの継承だけに限定する。
privileged lookupの生DLLは公開せず、symbol cacheを消去する。guard開始時の環境を信頼元とし、
PySideが変更するambient PATHや後から変更されたTEMP等を信頼しない。
新規pipe kernel objectの固定SDDLだけを扱い、実SIDや既存filesystem ACLは操作しない。
restricted tool tokenではpipe clientがACCESS_DENIEDになったため、以後は同じguard/SDDLを保って
承認済み開発テストを通常Windows tokenで実行した。環境・依存・既存ACLの変更はない。

実Fake子が停止でbootstrap finallyまで到達できない場合、guard finishedを捏造しない。
親native slotのexact process/creation/exit、全帰還receiptを別事実として照合する。
普通のPopen子の既存ready/finished規則は維持し、未回収・identity不明・曖昧なPID再利用は拒否する。

成功・部分起動・crash・実要求後TIMEOUT・不正UTF8・multibyte分割・Stop・Character切替・
AppClose・Thread.start return loss・witness遅延/失敗・close BOOL/return loss・ack遅延・receiver喪失・
直接終了後のdescendant残存・cancel後の実I/O正常完了を対象とする。
通常GUI/Store/final-only/Fake Media/AppCloseは既存probeを再利用し、native Fake transportだけを差し替える。
合成finalは一生成に収まる短文とする。Fakeの無音WAVやMedia成功は実音声の証明ではない。

途中FAIL/ERROR/TIMEOUTは後続PASSで消去しない。旧Qt native異常、強制GC、13 Git fixture ERROR、
continuous full suite未実施、Response05原因UNKNOWN、P3、2026-10-17原方針原文の所在UNKNOWNを継続する。
今回の関連回帰をcontinuous full suiteと呼ばない。

最終確認はnative重点110 PASS、予約後拒否/entry/admission重点87 PASS、既存lifecycle 387 PASS、
QProcess互換56 PASS、WAV/cleanup関連130 PASS、最終native GUI/AppClose 2 PASS。
run間に重複があり、unique件数の合計ではない。各成功runはguard違反0、全host物理帰還/Job active 0。
最後の予約後拒否は、未受付をaccepted identityへ変換せず、既存terminal batchで通知中の終了を保留し、
cleanup失敗も同じreservationへ相関して回復させる。

独立レビューは実`spawn_agent`で`gpt-6-astra`/`high`を指定し、子の実`turn_context`でも確認した。
指摘修正と重点再レビュー後の判定は限定Offline VERIFIED/PASS、blocking 0。
Mainは原記録上`gpt-6.1-sol`/`xhigh`。原呼出し・各turn・判定は同証拠先の
`astra-spawn-evidence.json`、`review-final-evidence.json`に記録する。
途中のguard不整合、受付枠の二重消費、試験の非同期待機漏れ、WAV予約後拒否、
5秒fixtureでの生成timeout、negative probeの早すぎる取消、外側180秒TIMEOUTを保存している。
最後の2件の試験設定修正はFakeの既存10秒operation契約との整合と拒否観測待ちであり、
製品の許可条件・実TTSの期限・外側180秒の制限は緩めていない。

## 実TTS初回試験へ残る条件

技術上は、実環境のprivate root/資産custody、完全source/dependency/DLL pin、
product/Sonyに対応する許可済みentryの隔離境界、GPU/ABI/VRAM、実Runtime v4/透かし、
実QMediaPlayer/device解放をまだ実証していない。既存Stage B guardを黙って緩めない。
実pin充填とactivation/reseal差分の最終Astraレビュー、本人GUI/音響対応確認、
明示された単回のworker/Runtime/preload/claim/prepare/generate/play/AppClose上限が必要となる。
実API・credentialは0、外部API費用USD0の方針を維持する。

権利上はSony SilentCipher checkpointの許諾と、neutral参照音声の話者・用途・配布範囲が未確定である。
codeのMIT、ユーザーの本人確認、合成Fake成功を代替根拠にしない。
実モデルの複製・ロード、GPU初期化、実音声生成/再生、環境変更は新たな明示承認まで行わない。
