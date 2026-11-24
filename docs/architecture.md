# Puella-Partner アーキテクチャ

> 2026-11-02運用更新：本書は現行コード・従来経路の契約を確認する入口です。
> 新経路には明示採用された製品仕様補遺と PUELLA-S0-20261102 を適用します。所在・優先関係は [開発運用方針](development-policy-2026-11-02.md) を参照してください。
> 旧実装の維持を承認済み段階置換の条件にはしません。未移行経路の契約、RealTTS NO-GO、本番issuer・旧source CLOSEDは自動では変更されません。

新経路の最初の実装は[隔離したS1 Fakeテキスト会話](s1-fake-text.md)。`app.s1` は旧Owner群を構築せず、v2 schemaと共通DB排他を利用する。通常AppDataと実データへの切替は含まない。

[S2 LLM接続基盤](s2-llm-offline.md)は同じ会話・保存担当へResponses要求/stream処理を接続し、合成応答とSDK MockTransportで検証する。実client factoryと既存sourceはCLOSEDを維持する。

[S3 HTTP接続処理](s3-http-offline.md)は固定endpoint・明示credential source・HTTPX/httpcore・下位close witnessを接続する。メモリ内backendで同じHTTP経路を検証し、実通信factoryはCLOSEDを維持する。

[S4 限定試験準備](s4-api-trial-prep.md)は固定計画/本文hashと最大2試行の非返却枠をS1/S3経路へ接続する。新sandboxだけで合成HTTPを検証し、実通信gate・旧sourceはCLOSEDを維持する。

[S6 通常のキャラクター会話](s6-normal-character-conversation.md)は `app.normal` を入口に、S1の会話・保存owner、S2/S3の要求/HTTP処理を再利用する。キャラクター編集・複数ターン・全体設定・usageと参考料金を接続し、S5の限定2枠や旧Owner/issuerを通常会話へ持ち込まない。専用の明示保存先のみを扱い、Runtimeの標準guardはCLOSED。後日の別承認で同SHAの限定4 POST試験は成功3・取消1、正常終了となった。旧経路のCLOSED/RealTTS NO-GO/Native READY保留も維持する。

[S7 通常GUI](s7-normal-gui.md)は[ADR-0010](decisions/0010-normal-gui-session-access.md)に従い、通常入口だけへ起動中のSessionRuntimeを接続する。起動/接続先選択はCLOSED、GUI明示同意で有効化し、失効epochを要求へ固定する。会話/保存ownerを増やさず、既存Runtime/旧gateも変更しない。S7自体の実APIは別承認で未試験。

[S8 Fake音声](s8-fake-audio.md)は通常会話の保存確定・delta・終端を観測し、単一Fake workerとGUI上の下位playerへ分離する。新発話commitで検査済み旧clipだけをDRAINへ残し、新clip確定で取消・参照帰還後に引き継ぐ。音声故障でテキストを失わせず、終了時は音声の実帰還後にDBを閉じる。既定は無効で、実TTS/GPU/APIの許可は増やさない。

[S9 Worker接続基盤](s9-tts-offline.md)はS8の単一音声workerへJSONL v4 adapterを接続する。固定stdlib Fake processで明示preload/claim/generate/shutdownと物理帰還を検証し、準備ticketの世代と設定revision、取消後のwriter帰還を照合する。旧Native/Owner/認可を移植せず、実launch factoryは常時CLOSED。実Irodori/GPUの稼働と旧Native READY保留の解消は含まない。

[S10 Irodori接続](s10-irodori-offline.md)はimmutable launch/voice spec、遅延bootstrap、単一creatorのNativePeer/Win32BackendをS8/S9へ接続する。下位Job/process/pipe/releaseを選択再利用し、実launch/entryはCLOSEDのまま、同assemblyを依存注入と模擬Nativeで検証する。8MiBの有限WAV容量と既存clip枠を使用し、実モデル/GPU/Native帰還の検証・旧READY保留の解除は含まない。

[S27 終了判定と再生計画](s27-closure-verdict-and-playback-plan.md)は、新規S11試験の正常close中の時間通知を非最終WAITINGへ分離する。保存・資源・証拠の実故障や期限はUNKNOWNとし、過去のUNKNOWNを変更しない。Nativeの待機budgetと全ownerのphysical closure条件は維持する。この段階で限定GUI実再生を計画した。

[S27 限定GUI接続](s27-gui-playback-preparation.md)は、通常画面と単一の会話・保存・音声担当を再利用し、固定MAIN・短文1件を無音Fakeで検証する。GUI再生用の明示計画を従来S11の再生なし計画と分け、出力device・音量・最大1再生を固定する。実行承認と実モデル・実再生の検証は別であり、通常入口と旧source/issuerのCLOSEDは維持する。

[S27 AW920H BT計画補遺](s27-aw920h-playback-plan.md)は、今回の実再生先をMi MonitorからAW920H BTへ変更する。出力IDと計画の結合を更新し、その他の回数・音量・保存・終了条件を維持する。旧計画と証拠を保持し、更新後の本人確認まで実行を保留する。

[S27 AW920H BT実再生結果](s27-aw920h-playback-result.md)では、限定GUIからの実生成1件・実再生1回・保存・source解放を確認した。shutdown ACK後の帰還期限超過で正式UNKNOWNとなり、既存Job停止後の全担当の物理回収を確認した。正常終了PASSや通常RealTTSの開放とは扱わない。

[S27 shutdown帰還遅延調査](s27-shutdown-return-investigation.md)は、ACK後のworker帰還・scope復元とNative回収の観測不足を補う。固定marker、単調時刻、既存debug eventとprocess記録のsnapshotは診断専用で、exact physical returnを代替しない。実runtimeの10秒超過原因は未確定で、timeout・停止・所有権・保存・UNKNOWNの契約は維持する。

[S27 再生なしshutdown診断結果](s27-shutdown-diagnostic-result.md)では、承認された単回生成後もACK後10秒でUNKNOWNとなり、既存Job停止後の全物理回収を確認した。遅延を全context復元後の区間へ絞ったが、具体的な最終化処理の原因は未確定。実行後の観測補強はオフライン検証と区別し、過去の判定・期限・終了保証を維持する。

[S27 追加観測の単回診断結果](s27-shutdown-diagnostic2-result.md)では、assembly正常帰還を通過し、ACK後の最後の成功pumpから期限超過まで5.125秒の区間を確認した。今回も正式UNKNOWN、既存Job停止後の物理回収は完了。具体的原因とこの区間のpoll状況は未確定で、timeoutや安全契約は変更していない。

[S27 assembly帰還後のオフライン調査](s27-shutdown-offline-analysis.md)は、固定依存の終了hook・thread/process所有権とNative回収を対応付けた。実遅延原因は未確定。別途Fakeで再現したshutdown帰還pollとbootstrap送信後の期限判定漏れを修正し、遅れた完了を成功扱いしない。main帰還後のthread/atexit待ちもstdlib Fakeで検証し、過去UNKNOWNとexact帰還責任を維持する。

[S27 Python終了phase診断計画](s27-finalization-plan.md)は、threading終了開始・通常atexit開始・早期登録atexit到達の3点を追加し、終了待ちの区間を絞る。観測後にもPython/native最終化や親側回収が残り得るため、exact物理帰還を代替しない。観測故障は正常帰還後もUNKNOWNとし、過去の判定・所有権・期限を維持する。実行は固定計画への別承認を必要とする。

[S27 完了引継ぎ](s27-completion-handoff.md)に最終判断と証拠の所在を記録した。承認済みの固定GUI受入では固定短文1件を透かし付きで生成し、AW920H BTで1回再生して、保存と期限内の自然終了・全担当の物理帰還を確認した。先行8件の正式UNKNOWNを維持する。再生なしの単回診断は音声末尾の数値を残した。発話末尾の自然さとデバイスへの末尾の出音は未確定。

S27の終了証拠は、同じcreatorによるJob・プロセスハンドル・パイプの物理帰還を照合し、終了記録のハッシュを正式判定に結び付ける。Windowsの診断用ヒープ設定は承認されたS27試験の子起動ツリーに限定する。終了マーカー、ETW制御、音声末尾計測は限定試験・診断から明示的に利用する。通常RealTTSはNO-GO、SilentCipherの正式許諾はUNKNOWN。限定試験も新しい固定計画と別承認を要する。

[S28 完了引継ぎ](s28-completion-handoff.md)に、同一MAIN・同一workerでの限定実機再受入PASSと、初回の正式UNKNOWNを記録した。予約停止はS28専用GUIで2件目の送信時に明示し、保存確定と再生開始の遅い方から1秒後以降に既存の音声停止を呼ぶ。該当clipの取消と参照解放が揃ってから3件目を受け付け、終了後は別プロセスで同じMAINと履歴を照合する。限定経路は固定計画・当日承認・専用保存先を要する。通常RealTTSのNO-GOを維持し、発話末尾の聴感は[品質課題](audio-tail-quality-followup.md)として追跡する。

[S29 完了引継ぎ](s29-completion-handoff.md)に、生成PASS、初回再生UNKNOWN、r2の技術PASSとGUI側の聴感上の語尾欠け、r3の技術PASSと聴感改善を記録した。WindowsのAudioPlayerは対応する48 kHzモノラルPCM16 WAVをQAudioSinkで扱い、全フレーム消費と0.5秒のIdle観測後に完了・解放する。取消と解放未確認時のowner保持は従来の契約に従う。限定診断の再生証拠は同一透かし済みWAV・AW920H BTの1組に限る。各限定実行は対応する固定計画と段階ごとの承認を要する。

[S30 通常GUI側の完了引継ぎ](s30-completion-handoff.md)に、通常GUIのオフライン受入PASSと、保全WAVをAW920H BTで1回再生した限定技術PASSを記録した。PCM自動選択・フォールバック、保存後の音声のみの停止、次の再生、同一MAIN再開はFakeで確認した。有線側の再生は未実施で2出力比較は未完了。選択を観測する比較用入口は通常起動と分離し、後日の有線試験は新しい固定計画と別承認を要する。

[S31 全文保存とセリフ音声連携](s31-dialogue-speech.md)の平文モードは、全文表示・保存と閉じた `「…」` の逐次音声を分離する。HTTP接続で選択できる構造化モードは、確定した発話・描写・引用の区間列を全体検証し、レンダリング全文をGUI・SQLite・次回履歴の正本にする。検証後に本人発話のみを従来のchunkerへ渡す。不正・未完の応答は失敗記録を保存し、本文を履歴や音声に渡さない。既存の保存責任、MAIN／SUB切替のgeneration照合、WAV参照帰還待ちを使う。改訂済み固定計画で構造化モードのMAIN → SUB → MAINを実LLM・Fake音声で限定受入した。結果と適用範囲は[S31 完了引継ぎ](s31-completion-handoff.md)を参照。

登録参照WAVは通常GUIの保存担当が保存先・キャラクターに対応付ける。音声接続が明示的に供給された場合、既存の音声担当が現在の参照WAVを読み取り保護し、準備済みハンドルを検証して使う。通常起動の既定では実音声の接続を渡さない。[S45の限定実機受入](s45-managed-voice-sequence.md#限定実機受入の完了)で固定返答の再生中の切替・停止・終了を、[S46の限定総合受入](s46-llm-registered-voice.md#限定総合受入の完了)で実LLMのMAIN → SUB → MAIN、本人発話の生成・解放、全文保存を確認した。各実行は固定計画と当日承認を使う。

S48では、通常GUIの既定Qtプレイヤーが、起動時OFFの音声を有効にした時点で既定出力を確定する。Qtの出力変更通知、出力の照合失敗、再生失敗があれば音声だけを無効にし、会話の送受信と保存は継続する。出力変更通知が再接続後に届く場合もあるため、出力一覧の変更通知を受けた時点で現在の有効化を失効させる。旧WAVの再生参照、プレイヤー、生成ワーカーの帰還を確認してから再有効化を受け付け、次の返答から音声を再開する。専用試用で出力を注入する場合は既存の出力照合を使う。

[S48の完了引継ぎ](s48-output-recovery.md)に、隔離したWindows GUIと模擬HTTPで、AW920Hの実切断中の保存、旧音声の帰還、再接続後の手動復帰を通した正式PASSと、先行3回の正式UNKNOWNを記録した。専用実機経路は同じ出力が既定になり音声OFFで3秒安定するまで待つ。通知が重なる場合は音声OFFのまま計測をやり直す。手動で有効化した後は新しい返答だけが再生される。

S49 r2の隔離試用は、同じMAINで自由入力を3件送り、構造化返答の全文と使用量を照合してから本人の確認を受ける。音声の許可は保存済みの返答と本人発話クリップに結び付け、親・子プロセスが生成・再生順と前のWAV参照の解放を照合する。上限は1返答3クリップ、各240 UTF-8バイト、合成・再生各9回。実機では2・2・3クリップを確認した。試用には専用の固定計画・隔離保存先・当日承認が必要で、通常起動での実音声の接続はCLOSED。 [S49の正式判定と原証拠](s49-free-input-voice-pilot.md#r2実機の正式記録)

S51では、起動履歴から通常GUIを開いたとき、その起動に明示的に供給された登録音声接続を、選択した保存先の正規化したパス表記と保存先IDの両方が一致する場合だけ渡す。別の保存先、同じIDを持つ別パスの復元コピー、パスの大文字・小文字だけが違う候補、保存先IDの指定がない音声接続は、起動履歴から再開しても適用しない。テキスト会話は継続可能。起動履歴には会話と保存先の選択を記録し、音声接続の許可はプロセス内の供給元が扱う。従来の `--data-dir` による明示保存先への試験接続、保存・音声・終了の所有者は維持する。実起動の権限を持つ通常の接続供給元はCLOSEDで、別途承認済みの限定実行が必要。 [操作ガイド](text-first-guide.md#キャラクターの参照音源を登録する)

S51の模擬回帰では、設定済みの起動履歴から同じMAINと使用量を再開し、接続CLOSED・音声OFFから音声だけを手動有効化した。音声停止、切断中の全文保存、旧WAVとワーカーの帰還後の手動復帰と終了を確認した。音声接続なし、保存先IDなし、ID不一致、別パス、大小文字の表記違いでは音声を適用せず、同じテキスト会話を開いた。関連回帰205件PASS、Astra / xhighの独立レビューは修正後GO。実装・主検証はGPT-6.2 Sol / xhigh。 [通常起動の模擬回帰](../tests/test_normal_entry.py)

[Long Character Prompt v2](long-character-prompt-v2.md)／[ADR-0009](decisions/0009-long-character-prompt-v2.md)
が新規 Turn の現在契約である。recent-pairs-v1／schema 1 の本文は凍結契約として保持し、
新規送信は独立 v2、fresh DB は schema 2 を使う。R5 は隔離 fixture の限定1→2として実装し、
phase別再開条件と正式保管`VERIFIED_RETAINED`／条件付きREADYはv2文書を適用する。未 upgrade v1 の ADR-0007 Recovery は維持する。

本書は現行コードと従来経路の設計・契約の入口である。Phase C/D の所有権基盤、独立審査で凍結された Phase E-A1C + A1C2 + A1C3 の統合契約、C1A0 の first initialization 判定を C1A0A2 で限定改訂した契約、C1C0 の Turn write 契約、および [ADR-0003](decisions/0003-persistence-orchestration.md) の persistence orchestration 契約を記す。承認済み設計と実装状況は分けて読む。

## 正本と矛盾の扱い

1. 本書が対象とする現行・従来経路の設計は本書から確認する。新経路の明示採用済み改訂との関係は冒頭の案内に従う。[ADRs](decisions/) は重要な判断の理由を記録する。
2. テストは観測可能な振る舞いの証拠、実装は現在の実際の動作の証拠。[README](../README.md#開発) は操作・開発の入口である。
3. 過去の Phase 報告、prompt、会話 transcript は履歴資料であり、現在の設計を自動的に上書きしない。
4. 文書・テスト・実装に食い違いがあれば黙って一方を選ばない。矛盾と承認済み判断・変更履歴を記録し、意図した動作を確定してから設計、テスト、実装を必要に応じて一緒に更新する。

検証は exact Chat authority、保存待ち、context、tombstone、storage settlement、startup recovery、AppClose barrier などの契約単位で行う。Phase C/D テストは既存所有権の証拠であり、例えば [activation/Chat authority](../tests/test_chat_activation_ownership.py)、[Session](../tests/test_character_session.py)、[終了 barrier](../tests/test_app_close_coordinator.py) がある。以下の Phase E primitive のテストは persistence orchestration や製品統合まで証明するものではなく、後続実装には対応する fake/fault-injection 検証が必要である。

## 実装状況と依存境界

[Personal Local TTS v1](personal-local-tts-offline.md)は、本人管理runtimeを信頼する別契約を
Offline/Fake範囲に限定して追加する。新経路だけで複数生成・帰還後の世代更新・独立した期限を扱い、
既存Session/保存/WAV/debug・Job・AppClose ownerを維持する。旧Real/source seal/bounded-v5は変更しない。
全第三者pin/PE/限定import探索を省く保証差分を明示し、実runtime/実資産/実TTSはNO-GOを維持する。

[Personal Local初回試験・承認A](personal-local-first-trial-offline.md)は別exact型の単回予算、
合成資産lease、handle-only生成、既存ownerの終了責任をOfflineで接続する。実issuer/entryは閉鎖する。
[実接続seamのOffline改訂](personal-local-connection-offline.md)は固定resolver/承認spec、HF/Sony/権利record layout、
別型policyと無再生WAV検証を追加する。実認可未発行、OS通信/Job資源制限/実ABIはC前の残件とする。
[発行・Native・子entry接続](personal-local-authority-offline.md)は同じ登録・単回予算・creator ownerを使い、
合成認可とprivate stdio認証を既存Nativeへ接続する。実source authorityはCLOSEDで、実認可の発行や実起動は行わない。
[承認sourceの永続単回消費](personal-local-source-consumption.md)は同じregistryと排他writerを合成sourceの
root外予約へ再利用し、別process/rootからの二重発行を拒否する。実source providerは引き続きCLOSED。
[本人明示確認・固定namespace](personal-local-consent-offline.md)は同じ永続予約へ合成commit/SID・
不変表示対象・一時challengeを結ぶ。合成known-folder/private directoryだけを使い、本番の本人承認・鍵・
namespace provisionはCLOSED。実OSの本人在席、owner/DACL、実Worker成功の証明にはしない。
[Windows OS読取境界](personal-local-windows-offline.md)はtoken SID/Known Folderとhandle-based owner/ACL/identityを
観測する実backendを追加し、合成backendでconsentへ接続する。実backendの結果から合成発行へ入る経路は閉じ、
本番issuer/鍵/provisionもCLOSED。実OSの効力確認、実TTS成功、連続GUIの安定性は未実証。
[初回TrialのPC全体切断条件](personal-local-network-offline.md)は合成の完全列挙・鮮度・不可逆失効を
同じapproval/Native gateへ結ぶ。実観測のcoverageはUNKNOWNで許可不能、実adapter操作/通信probeは行わない。

[通常Chat LLM統合](normal-chat-llm-integration.md)は既存GUI／永続Startup／Chat／Speech／
AppCloseを再利用する。固定Fakeを通常起動で明示選択でき、sealed transportのexact製品observerを
同じfactoryの終了責任成立後・送信開始前に結合する。旧OpenAI serviceの環境変数からのSDK生成を
閉鎖し、通常実APIは未認可として入力保持で拒否する。実source発行・登録・seal解除・通信は含まない。
default persistence OFF、既存認可・保存・Recovery・物理cleanup ownerを維持する。

[通常GUI draft処理](normal-gui-draft-settlement.md)は、未送信editor本文への明示file保存と取下げを
既存ownerへ接続する。通常DB保存・受理済みTurnの解決とは区別し、AppClose後もexactな未送信本文だけを
処理できる。既存の全終了barrierとdefault persistence OFFを維持する。

[通常GUI初回実LLMの準備](normal-gui-first-real-llm.md)は、新trial専用の1送信上限を
既存scope/binding/登録/grant/内外台帳へ固定する。旧3送信trialは変更しない。
専用resumeのWindows GUI選択は既存source seal/guard後だけに限定する。
実identity/認可/source有効化/通信は未承認で、保存・終了ownerを追加しない。

[通常GUI初回返答の復旧検証](normal-gui-response-recovery.md)は、隔離したWindows Qtの入力イベントから
canonical受付・保存・正常AppCloseまでを直接照合する。旧未受理原因はUNKNOWNを維持し、
失効済みtrialを再利用しない新しい1送信候補を非実行templateとして準備する。実source sealは閉鎖のまま。

[新trialの一括承認案](normal-gui-new-trial-approval.md)は、UNKNOWNの旧T0を不使用として保持し、
別trial/root/evidenceの未承認候補と一度だけのT0公開順序を定める。実identity取得は新たな実行承認後だけ、
登録・発行・source有効化・通信はさらに完全pinの適用前独立レビュー成立後だけに限定する。

[Candidate Reader停止の修正](candidate-reader-failure-correction.md)は、Qt初回importで変更される親PATHを
Git子へ継承した不整合を修正する。固定Git guardを維持し、消費済みhelper枠を復活させず、次回候補を未承認で準備する。

[Secure Fresh Root](secure-fresh-root.md)は、正式initialize内でRootと当該Authority directoryを
protected private DACL付きで排他作成し、identity/ACL検査後だけ使用する。祖先と新規handleを
bootstrapの物理帰還まで保持し、既存rootの採用/修復を行わない。オフライン全経路と実native/APIの検証を区別する。

[起動先設定とタイトル画面](startup-destination-title.md)は既存の永続Startup/UserSettingsを拡張する。
既定はタイトルON・ホーム。通常起動も同じUI設定を使うが、ConversationStoreは構築しない。
通常モードのUserSettings write capabilityは二つのUI設定に限り、会話ID記録には既存Store権限を要する。
[Character作成・編集](character-creation-editing.md)は[ADR-0008](decisions/0008-character-profile-storage.md)の
限定承認に基づき、会話DBと独立した明示Character JSON保存を通常/永続起動に追加する。
同梱設定は読取専用、有効なuser overrideを同IDで優先し、不正namespaceではfallbackしない。
既存Conversation schema/identity、default persistence OFF、accepted requestのimmutable instructionsを維持する。
前回会話は検証済み履歴のchat表示が同期callbackから正常に戻った後に記録し、READY前の送信を閉じる。
通常モードのCharacter切替はUI通知より前に送信を閉じ、選択呼出しが返したexact activationと
current・Chat binding・work admissionの一致を正規の送信経路でも要求する。
選択panelのcallbackは生成時のpanel・画面世代・対象profileを捕捉し、失効した通知を無効にする。
panel描画も既存世代/Navigation effectを検証し、同期再入後の旧描画は自分の部品のcleanupだけを完了する。
新規送信gateの閉鎖中も、既存registryで有効な受理済みexact requestへのStopは終了状態とidentityを照合して受け付ける。
既存Navigation/Storage/Stop/AppClose契約とdefault persistence OFFは維持する。

[製品TTS admission](product-tts-admission.md)は未承認real workerを出力作成・process起動前に拒否する。
固定sourceの明示Fakeだけを許可し、Sessionの既存failure／receiptと現在activationのUI通知へ接続する。
実workerの有効化、Runtimeの置換、default persistenceの変更は含まない。

[実TTS統合のオフライン準備](real-tts-offline-preparation.md)は、Response06のFake Speech成功と
実Runtimeの許諾・admission・依存・Media・帰還契約の残件を分ける。worker stderrの通常ログ転記を
本文なし件数へ限定するが、既存private診断・非同期owner・Fake-only admissionは維持する。
実TTS実行READYやreal workerの許可を与えるものではない。

[実TTS実行契約案](real-tts-execution-contract.md)は、既存TtsService/Session/WAV/終了ownerを維持した
real admission・固定entry・exact process tree帰還の変更案と承認境界を具体化する。
三差分は[Native接続](real-tts-native-integration.md)としてオフライン範囲だけで採用した。
既存ownerへ固定Fakeのnative transportを接続し、real source pinは未充填のまま全実行入口を閉鎖する。
実product/Sony依存の許可境界・実環境・権利は未解決で、実workerの実行承認ではない。

[実TTS entryと資産custody](real-tts-entry-assets.md)は、閉鎖source sealを維持したまま、
専用product読取profile、固定asset閉包と権利根拠参照、既存handle primitiveの保持scopeを追加する。
Stage B既定のproduct/Sony拒否は維持する。実pin・許諾・参照権利・GPU/ABIは未確認で実行不可。

[実TTSの四技術差分](real-tts-technical-closure.md)は、固定seal slot値とsource全体の結合、
決定的activation/reseal recipe、既存native creator内の資産保持とlive witness、generation専用scratchを接続する。
GUIでの同期file検証を除き、現在source/期限照合と全物理帰還を維持する。実sourceは閉鎖のままである。

[準備済みleaseの二段階起動](real-tts-prepared-startup.md)は採用済みの別契約であり、
同じcreatorの資産準備300秒、短い自動継続5秒、準備済み起動10秒、総Session READY1,200秒を定義する。
既存cold 10秒達成とは扱わず、全pin・子独立検証・物理帰還・source認可を維持する。
合成WindowsホストのNative/Qt/Fake統合は確認済み。実資産・GPU・TTS・実Mediaは未検証・未認可である。

[実TTS初回の承認準備評価](real-tts-first-trial-readiness.md)は、Sony重みと参照音声の権利、
実環境・完全pin・操作上限・一括承認案を分けて扱う。技術のOffline VERIFIEDを権利上の許可へ変換せず、
権利/実環境の未確認が残る現在は実試験NOT READYとする。

[個人ローカル初回TTS準備](personal-local-real-tts-preparation.md)は、非公開MVP向けの最小compositionと
本文なし受動診断を接続する。[契約Bの限定採用](personal-local-tts-contract-b.md)はschema4でSony UNKNOWNと
個人ローカルの限定判断を分離する。参照等の確認条件、既存所有権/source seal、従来schema3は維持する。実試験は未認可。
実private資産・実pin・実証拠はGitに含めない。

[First-02 coordinator](real-tts-first02-coordinator.md)は既存ownerのまま、親依存custody、
fresh準備、本人確認後のT0、外部sourceレビューcheckpoint、Qt/AppClose帰還、再閉鎖確認を接続する。
終了時のUNKNOWN・非zero exit・cleanup異常を成功判定から除外する。実sourceは閉鎖、実試験は未認可。
起動境界の補強では、別fresh private Launchでrecipeを保持し、第三者import前からprocess終了まで
CRT／Win32標準出力を保護する。親／子の宣言依存集合と充填pinを照合し、実閉包の完全性は適用前レビューを要する。

[First-05依存閉包評価](real-tts-dependency-completeness.md)は、限定実行経路の探索先台帳と
全file censusをpin照合から区別する。Python guardの未pin native load拒否を補強したが、
native動的依存・metadata／plugin探索の完全性は未証明であり、実TTSはNO-GOを維持する。

[限定runtime台帳とDLL解決契約](real-tts-runtime-dependencies.md)は、全構文siteとPE import／delay／
forwarderの対応を既存親／creator／Workerの保持pinへ接続する。台帳欠落・宣言外・未解決を拒否し、
Windows loader contextはnativeを含む限りUNKNOWNとして起動を閉じる。実runtime互換性は未実証である。

[本人ローカル限定runtime契約](real-tts-trusted-runtime.md)はschema 6だけに明示的な信頼記録を追加する。
親／creator／Workerが既存保持scopeで独立照合し、具体的UNKNOWNを残して限定loaderを接続する。
通常schema 3／4／5の完全閉包拒否は維持する。source CLOSED、実GPU／TTS未認可である。

[限定runtime契約v2](real-tts-bounded-runtime.md)は案Bの明示採用に基づく別IDのschema 6経路である。
第三者全AST site照合を外し、exact module/metadata viewとDLL探索文脈を保持pinへ対応させる。
従来schema 6 v1と各owner/資産/lease契約を維持する。実scope/pin/互換性は未確認、実実行NO-GOである。

[初回runtime最終scope](real-tts-final-runtime-scope.md)は、取得sourceと将来の親分離targetを別集合として固定する。
module map/metadata/plugin/DLL bindingと公開取得の固定censusをOfflineで検査する。
配置変更は未承認・未実行、fresh pin/実ABIは未確認。新しい単回公開取得手順だけを準備する。

[Restricted対応の公開取得02](restricted-runtime-preflight02.md)は、消費済み01を凍結し、
既存collector/VerificationHostへ固定Python entryの前後検査を接続する。ExecutionPolicyを変更せず、
本人SID固定は追加保証として未設定拒否を実装する。実SID取得・実認可・実機起動は未承認でNO_GO。

[preflight依存の限定整理](real-tts-preflight-independence.md)では、製品validatorが必要とする既知pin/
record/独立保持と、独立取得作業の成功receiptを区別する。01/02は消費済み、02の原因UNKNOWNを保全し、
その成功や原因解明を新たな製品gateにしない。
[製品準備のruntime候補資料化](real-tts-runtime-input-preparation.md)は、別途承認された限定段階を
既存coordinatorへ接続する。固定planのfinal target subsetを未審査資料として保存して終了し、
通常admissionへ自動採用しない。実取得・配置copy・source activation・実TTSは引き続き未承認。
[最終runtime準備計画](real-tts-final-runtime-preparation.md)は、親の56ファイルだけをfresh配置する
別stageを既存coordinatorへ追加し、既存候補v1で最終10,346 targetを資料化する操作案を固定する。
Offline補助だけを実装し、実操作・観測値の信頼固定・実TTSは別承認を維持する。
その後の本人承認でA配置は完了、B候補化はPE解析中にSTOPし、全4枠は消費済み。
[PE読取効率の改善](real-tts-runtime-dependencies.md)は合成PEだけで検証し、
128MiB/250,000回、拒否条件、保持/owner契約を維持する。現物の完走や実TTS GOは未証明。

[保持専用PE v3](real-tts-retained-pe-v3.md)は別契約IDで保持専用I386/ARM64も構造解析する。
実行/load対象は既存のexact権限から導出してAMD64制約を維持し、全保持PEの依存edge解決を残す。
旧契約/candidate v1は変更せず、新candidate v2も未審査・admission不可。新たな実機承認は発行しない。

[Export Directory v4](real-tts-export-span-v4.md)は別IDで宣言1MiB制限をRVA/raw連続coverageへ置き換える。
旧版の拒否を維持し、v3の用途分類と全entry/予算/ownerを継承する。candidate v3と製品validatorで同じ版を選び、
宣言全体の本文読取や新Hostは追加しない。実runtimeの通過・B完走・実TTS GOは未証明。

[固定STOP診断](real-tts-stop-diagnostics.md)は既存candidate結果/private logへ許可reasonと数値だけを記録する。
受入れ条件・owner・予算は維持し、保存recordと最終帰還witnessを区別する。
[EATの限定I/O改善](real-tts-eat-io.md)はcollector内だけで物理取得をまとめ、旧論理要求・検査と物理取得の両方へ上限を適用する。
回数予算のSTOP救済や現物完走の証明ではなく、通常product validatorの経路は維持する。
[成功時の固定集計](real-tts-success-metrics.md)は既存private logに論理/fetchカウンターとcollector elapsedを保存する。
候補JSON・上限・全entry検査・ownerは維持し、保存/計測UNKNOWNはSTOP。過去の成功Evidenceを埋め戻さない。
[明示PYD依存v5](real-tts-pyd-dependencies-v5.md)は別IDで明示bindingした`.pyd`依存だけを扱う。
旧名検査・旧契約を維持し、module mapだけの自動認可はしない。観測候補と正式pin/独立保持を区別する。

[隔離Smoke基盤](isolated-smoke.md)は専用rootとfake transport/runtimeを明示persistent
compositionへ注入する。送信枠は本文を持たない独立Smoke制御であり、既存保存ownerや
Startup/AppClose authorityを変更しない。通常起動/default persistenceは変更しない。

[Current v2限定LLM試験の準備基盤](bounded-real-llm-trial-preparation.md)は同じSmoke paths/
RequestBudgetと製品compositionを使い、明示初期化・固定plan・耐久3送信・exact Turn重複拒否を
追加する。現版はoffline Fakeだけで、実API解除経路はない。生成予約を維持した範囲内で
試験wire出力上限を固定し、資格情報・費用・モデル提供確認は後続の明示承認を必要とする。
F1/F2修正では承認された固定root外のoffline認可・消費台帳を正本とし、rootだけの巻戻しを
世代照合で拒否する。新規Storeを既存ownerで作成して初期登録し、消費0件でもidentityを照合する。
このFake認可は実API権限へ昇格せず、製品の保存・Recovery・Stop・AppClose責任を代替しない。

[Bounded Responses Transport準備](bounded-real-llm-transport-preparation.md)は不変wire planと
登録identity/snapshotからのSDK request組立てを提供する。実client境界は常に拒否し、
実認可issuer・資格情報取得・解除設定はない。Fake Launcherだけが既存外部台帳を使用し、
実SDK serializationはテスト内HTTP Mockとdummy資格情報だけで検証する。

[Live Admission準備](bounded-real-llm-live-admission-preparation.md)はimmutableな承認候補条件と
実権限を持たない別型のoffline疑似認可、登録/容量/期限/予算/既存owner観測/資格情報選択の
検査順序を追加する。既存Fake耐久消費後のdummy lease受渡しをMockで検証し、実issuer・
実資格情報取得・実clientは引き続き未実装/無条件拒否。保存/Recovery/終了ownerは変更しない。

[Live Execution Enablement準備](bounded-real-llm-live-execution-preparation.md)は一度限りの発行処理、
固定外部台帳のexact identity結合、正規adapter/core/Storeの同一snapshot観測、耐久消費後の
短期credential leaseとSDK構築の接続をオフライン実装する。実domainの新規登録/実発行/実entryは
source sealで拒否し、実キー取得adapterと通常起動への有効化接続は追加しない。
新規offline疑似認可だけを別型・別kindで発行し、既存登録/予算/排他/schema/保存/終了ownerを再利用する。
recognized発行artifactにも厳密な構造/identity照合を要求し、partial/未知記録では停止する。
実API試験は独立レビューと条件・資格情報取得元・有効化・実行への別途明示承認まで未認可である。

[Final Activation準備](bounded-real-llm-final-activation-preparation.md)は既存offline接続を再利用し、
当該Taskのoffline scopeと、将来の限定bootstrap・承認済み資格情報取得元・二つのsource sealの
有効化差分、承認条件・実行時手順を区分する。実認可・実entry拒否は維持する。

[Scoped Activation Wiring](bounded-real-llm-scoped-activation-wiring.md)は、後続Astra監査が挙げた
限定real bootstrap/composition、明示条件のsource pin照合、選択credentialのdigest照合を既存trialへ
接続するオフライン実装である。2つのsource sealと未設定の実identity pinを維持し、
実APIは引き続き未承認。既存台帳・保存・cleanup・AppClose ownerは再利用する。

[Approved Configuration Wiring](bounded-real-llm-approved-configuration-wiring.md)で合意済み4,096 tokens/
60秒などの不変候補とWindows User環境変数adapterを追加した。実identity pinは未設定、二つのsealは
閉鎖を維持する。実キー未アクセスのMockだけで検証し、実認可/実通信の許可は発行しない。

[Final Activation Wiring](bounded-real-llm-final-activation-wiring.md)は上記の既存接続を再利用し、
関数ごとの根拠、実identity登録方法の未承認部分、費用前提、承認後の2＋1実行手順を確定する。
製品コードの重複実装・実pin設定・seal解除は行わず、実API限定試験は別途承認と独立レビューを要する。

[Local Identity Preparation](bounded-real-llm-local-identity-preparation.md)は、ユーザー自身による非表示の
Project ID入力とignored outputsへの未承認候補保存だけを追加する。既存issuer/台帳/transportは
候補を読み込まず、完全pin未設定・二つのseal閉鎖を維持する。実入力操作はMock検証から分離する。

[Offline Identity Pinning](bounded-real-llm-offline-identity-pinning.md)は、明示許可された既存候補の
安全なreaderから非秘密条件をメモリ上に固定し、将来の完全契約とのProject/設定/最大24時間の
一致を純粋に照合する。候補ファイルは不変、永続先は追加せず、issuer/bootstrapへの自動loadもない。
正式な完全pinは未設定で、二つのseal・実キー未取得・実API未認可を維持する。

[Credential Enrollment Final Offline Wiring](bounded-real-llm-credential-enrollment-final-offline.md)は、
既存の所有済みleaseから未認可scopeを準備し、別PIDで独立に供給する完全Mock pinと登録条件・
期限を既存loadへ照合する接続を追加する。実Windowsユーザー観測・実取得/登録・本物の完全pin供給は
後続承認のまま。既存台帳・保存・cleanup owner、二つの無条件source sealを維持する。

[Caller Binding & Trusted Pin](bounded-real-llm-caller-binding-trusted-pin.md)は、既存pending attemptと
lease作成元token・exact request・gate/ownerの前後照合を追加する。完全Mock pinは既存registryの
同じtrial rowからloadし、そこへ一度だけ結合した発行recordで元時刻・grant・消費世代を照合する。
保存先・schema・cleanup ownerを追加せず、実登録・real domainへの正式供給と実APIは未承認のまま。

[Credential Release Ownership修正](bounded-real-llm-credential-release-ownership-correction.md)では、
登録準備と外側cleanupのrelease開始・正常帰還・UNKNOWNを既存exact attemptで共有する。
未確認releaseを再実行せず、同じleaseとAppClose責任を保持する。既存の所有者と終了条件は維持する。

[Real Registration & Pin Integration](bounded-real-llm-real-registration-pin-integration.md)は、
同じtransport ownerにgrantを持たない登録専用呼出しを接続し、既存fresh Store bootstrapへ渡す。
real pinも既存registryの同じrowから完全条件を復元し、本来のloadとsource pin照合を行う。
登録呼出しは送信できず、既存台帳・release UNKNOWN・cleanup/AppClose ownerを維持する。
検証は合成identity/Mockだけで、二つのsource sealと空の実source pinは閉鎖を維持する。

[Final Scoped Registration & Activation](bounded-real-llm-final-scoped-registration.md)は、必須Windows
ユーザーidentityを同じimmutable scope/registry pinへ結合し、既存User adapterのキー取得前後に
封鎖されたnative観測照合を接続する。専用launcherは同じ登録callerを保持してbootstrapへ渡し、
UNKNOWN cleanupの間も保持する。この接続による実SID/HKCU/キー/digest/登録・発行・SDK・通信は未実行/未承認。
新しい保存先/authority/cleanup ownerは追加せず、空の実pin・二つのseal・offline guardを維持する。
2026-10-22の既存editor回帰では別のEmergencyFiles経路で実SID取得が発生し、当時のTaskをBLOCKEDとした。
再開Taskではcomposition前のroot限定合成privacyと、収集/import前・子PIDのnative拒否guardを追加する。
Recovery scan/inventory/排他/証明書照合と既存終了ownerは維持する。過去runの取得回数・ACL永続記録はUNKNOWN。
現在の検証結果・オフライン判定・独立レビュー待ちと再実行手順は同文書の再開記録を参照する。

[Scoped Activation Prepared](bounded-real-llm-scoped-activation-prepared.md)では、完全source scopeの
型検査後だけ既存安全readerとoffline pin比較を接続し、Project/条件revision/最大24時間を
既存scope/contract/paths検査にも適用する。候補からsource scopeを補完せず、Noneなら読取り0。
実identity登録と二つのseal解除は後続承認のまま。既存台帳・cleanup・終了ownerは変更しない。

[Live Trial Scoped Activation Wiring](bounded-real-llm-live-scoped-activation.md)は、Registry起点の
完全pin復元を親/Store bootstrap子/再開PIDで共有し、二つのsource sealを操作別のsource許可と
独立完全pin/windowの条件付き判定へ変更する。launcher guardはphaseと既存exact caller/attempt/
lease/耐久消費/製品ownerを照合する。既存認可/台帳/保存/cleanup ownerを再利用し、
`_APPROVED_SCOPE=None`と空のsource操作集合は維持する。実SID/ACL/credential/正式登録/認可/
SDK/通信は本変更でも未承認であり、正式なsource有効化差分は独立レビューと個別承認を要する。

[F1 Final Pin Race修正](bounded-real-llm-final-pin-race-correction.md)は、最後のsource読取り後の
最新owner/期限/attempt検査とI/O entry確定を既存lockで同期する。新owner/schemaは追加せず、
確定済みentryの回収責任と空のsource許可を維持する。独立再レビュー待ち、実API未認可。

[Credential Enrollment Preparation](bounded-real-llm-credential-enrollment-preparation.md)は、取得済み値と
完全条件から既存scopeをメモリ内だけで組み立てる純粋な準備処理を追加する。実getter・CLI・保存・
source pin設定へ接続せず、正式登録/再起動pin供給/二つのseal変更は別途レビュー・承認を要する。
認可・耐久3枠・Transport・cleanup/AppClose ownerと保存先は変更しない。

[Stage B接続](stage-b-model-load.md)は製品graph外の既定Fake診断と固定公開cacheを提供する。
SilentCipher checkpointを除外し、製品TTS/Runtime/Startup/AppClose ownerを追加・変更しない。
明示real backendと計測を接続したが検証はFakeのみ。GPUモデルロードの実行は独立レビューとユーザーの別承認を要する。

[Stage C隔離worker基盤](stage-c-worker.md)はStage Bのexact process帰還ownerと
専用root/guard、既存Fake protocolを再利用し、同期JSONL診断とpipe EOFを追加する。
製品Session READYを公開せず、実workerはfail closed。通常製品経路と保存契約は変更しない。

Emergency Recovery & Safe Shutdownの追加保護は[実装契約](emergency-recovery.md)を参照する。
通常DBと独立したprivate fileへの自動退避・再起動後の非変更照合・原文書出しを実装した。
これはB1 abandonment markerやlive ticketの解決ではなく、既存B1/R3/R5、UNKNOWN write禁止、
mandatory settlement、AppClose/Navigation authorityを緩和しない。未復旧copyの送信gateを維持し、
[ADR-0007](decisions/0007-recovery-write-authority.md)で承認された限定 Recovery Write Authority、
永続disposition、明示断念、再scan、C1AX、30日整理を[Recovery Completion](recovery-completion.md)に追加した。
旧ticket/provider authority、inspection-only、schema、default persistence sendingは維持する。

storage primitive の照合基準は `d170cbadd2fb3bbc612848f5a6f9d6baebb0d86a`（C1C-T）、orchestration 契約の baseline は `872a661dd40e878da25193c8f601bc2ed165bc92`。その上に volatile owner core を実装した。製品統合とは区別する。

| Slice | 状況と証拠 |
|---|---|
| C1A | 実装済み。bootstrap、startup validation、単一 storage owner、history read、physical close。[storage](../app/services/conversation_store.py)、[schema](../app/services/conversation_schema.py)、[tests](../tests/test_conversation_storage.py)。導入 `a58c1d8` と後続修正。 |
| C1B | 実装済み。typed Conversation create、replay、UNKNOWN 照合、結果所有権。[command/receipt](../app/models/conversation_create.py)、[tests](../tests/test_conversation_create.py)。導入 `ba4a782` と後続修正。 |
| C1C-I | 実装済み。initial PENDING、original history、独立した receipt/history handoff、inspection-only。[model](../app/models/conversation_initial.py)、[tests](../tests/test_conversation_initial.py)。導入 `2445c51` と provenance／retention／delivery／retirement 修正。 |
| C1C-T | 実装済み。terminal write、replay/conflict、UNKNOWN 非変更照合。[model](../app/models/conversation_terminal.py)、[tests](../tests/test_conversation_terminal.py)。導入 `d170cba`。 |
| pure context builder | 実装済み。`build_recent_pairs_context` と immutable snapshot。[builder](../app/models/chat_context.py)、[tests](../tests/test_chat_context.py)。導入 `cdd3183`。storage からの製品 handoff は含まない。 |
| persistence orchestration / ticket core | 実装済み。[typed model](../app/models/persistence.py)、[continuous owner](../app/services/turn_persistence.py)、[regressions](../tests/test_turn_persistence.py)。論理責任、semantic winner、original history/snapshot、条件付き non-materialization、typed retry、非変更照合、終了 observation を提供する。UI/provider/AppClose への接続は含まない。 |
| 独立 Chat execution adapter | 実装済み。[adapter](../app/services/persistence_chat_execution.py)、[呼出し契約](persistence-chat-execution.md)、[fake / 一時 SQLite tests](../tests/test_persistence_chat_execution.py)。accepted exact request、解決済み predecessor、READY / LIVE binding を前提に original snapshot、composed provider-entry、typed semantic event と terminal 保存を接続する。default application では使用しない。 |
| 製品 Conversation binding | 実装済み。[契約/API](conversation-binding.md)、[owner](../app/services/conversation_binding.py)、[tests](../tests/test_conversation_binding.py)。明示 metadata open、READY/LIVE と exact store/session/Character 検証、受理時 selection token と immutable request/fence binding、切替・stale load・shutdown を提供する。通常送信への保存は有効化しない。 |
| 製品 Input admission / held-draft | 独立実装済み。[契約/API](input-admission.md)、[owner/editor buffer](../app/services/input_admission.py)、[tests](../tests/test_input_admission.py)。exact input受理receipt、初回/terminal保存待ち、最大一件のheldと最新draft、predecessor依存、停止済み未保存本文handoffを提供する。独立UI/Speech bridgeとoptional AppCloseへの明示注入が可能。[最終barrier回帰](../tests/test_input_app_close.py)。default通常送信は未統合。 |
| 独立 UI / Speech bridge | 実装済み。[契約/API](ui-speech-bridge.md)、[bridge](../app/services/persistence_chat_bridge.py)、[tests](../tests/test_persistence_chat_bridge.py)。canonical final本文の保持/ack、exact selection/requestの暫定stream表示、final-only Product Speech、停止/再入/通知・return loss回収。default通常送信には接続しない。 |
| R1 / 製品 provider・UI integration | 実MainWindow/ChatPanelの明示opt-in composition/editor wiringを実装済み。[製品接続契約](product-composition.md)、[統合回帰](../tests/test_product_composition.py)。専用store、明示Conversation open、canonical Input receipt/revision、既存Bridge/Speech/AppClose、Qt owner-thread lifetimeを接続する。default persistence sendingはdisabled。自動create/resume、discard/recovery/終了policyは未導入。 |
| storage-integrated AppClose | optional participant 実装済み。[終了契約/API](persistence-shutdown.md)、[participant](../app/services/persistence_shutdown.py)、[tests](../tests/test_persistence_shutdown.py)。注入した composition で ticket、adapter、storage close と既存 runtime barrier を合成する。default application の通常送信はlegacy pathを維持し、明示opt-in製品compositionではeditor/Qt lifetimeを含む最終barrierへ接続済み。 |
| R2 / R3 | delete と依存 ticket 不要化／不可逆discard consent は未実装。R3のclose開始前の継続・警告、開始後の本文確認と安全な待機は[未保存本文保護](unsaved-data-protection.md)で部分実装。schema の tombstone 制約やテスト用 SQL 操作は R2 実装ではない。 |
| 永続起動 / メインConversation / 起動先設定 | 明示`--persistent`経路で実装済み。[製品起動契約](persistent-startup.md)。既存Storage start、Binding/Activation/Input/Bridge/AppCloseを再利用し、UserSettings、home/selection、明示main create/reopen、保存履歴ページ表示、4起動先を追加。schema/migration/default persistence sendingは変更しない。 |
| B1 / R5 | B1の本文保護とADR-0007の限定Recoveryを実装済み。R5は[Long Character Prompt v2](long-character-prompt-v2.md)の隔離fixture限定1→2、耐久phase、全値比較、新規test backup cleanup、既存AppClose接続を実装。独立審査待ち。実ユーザーDBのupgradeは未承認。inspection-onlyは無変更。 |
| C1AX | `StartResult.failure / startup_stage`で一時障害、権限、容量、DB欠落、schema/version、整合不良、復旧待ち、未知を分類。detailをparseせず、旧Store/Settingsの物理帰還後に固定DBを再検証する。[Recovery Completion](recovery-completion.md)。 |
| Recovery Completion | ADR-0007の限定歴史的復旧、元Turn/seq/凍結command、v2順序証拠、disposition/readback/exact handoff、次回起動限定断念処理、共通file排他、30日retentionを実装。[focused/E2E/process回帰](../tests/test_recovery_completion.py)。独立審査待ち。 |
| executor post-return receipt | [ADR-0006](decisions/0006-executor-owned-physical-return.md) の A＋D を実装済み。[実装契約](executor-post-return.md)、[backend](../app/workers/chat_delivery_executor.py)、[独立検証](../tests/test_executor_post_return_receipt.py)。専有 Qt pool、exact receipt、上限8、runner/adapter/AppClose 接続、F1/F2/F3 修正。feature branch は独立審査待ち。default persistence sending は disabled。 |

storage の物理所有権の証拠には [admission](../tests/test_conversation_admission_ownership.py)、[dequeue](../tests/test_conversation_dequeue_ownership.py)、[retirement](../tests/test_conversation_retirement.py) の fault-injection テストも含む。C1C receipt には [typed failure facts と physical observation](../app/models/storage_progress.py) を追加した。`SQLITE_PROVEN_NONCOMMIT` という reason だけでは BUSY/LOCKED を証明せず、取得できた numeric SQLite code を別に用いる。C1B の failure surface は維持し、C1AX はADR-0007の後続実装でtyped分類を追加した。

ticket core は C1B/C1C と pure builder の上で論理所有権を実装する範囲に限る。R1 と provider/UI wiring は明示opt-in製品compositionで接続し、optional storage-integrated AppClose はその契約を利用する独立 participant とする。R2 delete、R3 discard consent、B1 marker/abandonment/recovery mutation、R5 migration を core に混入させない。後述の R2/R3/B1 outcome は将来の明示的な解決経路であり、core 単独で成功扱い・同意・回復 write を生成する許可ではない。

## Phase C/D の実行基盤

ChatWorkerRunner の original / continuation delivery の supported execution boundary は [ADR-0005](decisions/0005-pool-delivery-execution-boundary.md) の B案に従う。delivery は runner-private physical execution object であり、runner-configured executor だけが実行する。同期 executor を引き続き support し、非同期 executor は [ADR-0006](decisions/0006-executor-owned-physical-return.md) の exact post-return receipt 契約への適合を必須とする。bare `start(job)` のみでは帰還証明にならない。callback/observer/adapter/将来の MainWindow は canonical handle / receipt / observation を使い、private runnable や bound `run` を取得・保持・再公開して直接実行しない。private introspection/capture による direct-run counterexample は out-of-contract とし、その多重実行・physical-return semantics は保証しない。Python object の security isolation ではない。

ADR-0006 の採用方式は A＋D。accepted exact delivery の帰還は、その run frame 外にいる configured executor の観測 owner が証明し、executor-owned receipt を保持・照会・再取得可能にする。初期 Qt backend は single-delivery 専有 QThreadPool に exact runnable だけを投入し、membership を固定して追加投入・accepted delivery の外部削除・再投入を禁止する。GUI 外で pool drain と actual entry/exact identity を確認する。初期上限8の固定 slot に reservation、未帰還/不明、handoff、cleanup を数え、original は上限時に未受理拒否、continuation は同じ未呼出し義務を保持して待機する。observer/pool/runnable cleanup を独立追跡し、50ms→最大1sの Qt progress が通知喪失・publication loss・cleanup を回収する。証拠取得・保持・通知と observer 自身の cleanup を分け、observer の帰還を待つ循環を receipt publication に作らない。API と測定根拠は [実装契約](executor-post-return.md) を参照する。

original/continuation の内部 finally は entry/body の補助事実だけを公開する。正式 QThreadPool の supported-path F1 は ADR-0005 の private direct-run misuse と区別して修正した。内部 finally、completion callback、Future 完了、map 削除、terminal COMMIT は外側 post-return receipt を代替しない。runner は receipt の検証・受領と既存 registration/submission/publication/map 責任を解消し、map handoff 後も executor が resource cleanup を連続して所有する。runner/adapter aggregate と AppClose 最終 barrier はその未帰還/cleanup/evidence 責任を含める。F2 は開始済み registry release の未完だけを自動 progress へ接続し、F3 は window 例外後の provisional claim を取り消して全 barrier/generation を再確認する。

`on_terminal` は mutable な execution record と frozen decision を受け取る。callback の帰還や通知、cancel/shutdown/advance は queued/active delivery の実帰還を証明せず、registration/submission frame、帰還 publication、exact map release、invocation/cleanup と generation の物理条件を維持する。詳細は [adapter の boundary](persistence-chat-execution.md#pool-delivery-execution-boundaryb案) を参照する。ADR-0001〜0004 の authority/storage/retry/semantic 契約と default app 非統合は変更しない。

- `ActivationId` が実行権限の基礎であり、受理済み `CharacterActivationPlan` の入力は不変。Chat は exact `ActivationOwnedChatRequest` と registry、worker、provider-entry gate によって認可される。provider-entry と stop/fence は順序付けられ、古い callback は新 request を操作できない。
- request の論理 terminal と worker の物理帰還は別。`finished` signal だけでは runner の帰還や exact record の回収を証明しない。
- `CharacterSession` と TTS `Runtime` の寿命は異なる。Product Speech は受理済み request/voice の provenance を要する。Runtime は zero-or-one の Character LoRA を不変に保持し、別 adapter へその場で切り替えない。
- Playback/source の物理解放、WAV の所有権、失敗時 cleanup と進捗による re-drive を維持する。`AppCloseCoordinator` が全 owner の最終終了 barrier を quit 直前に再確認する。
- 永続 storage ID を、これら runtime 権限に変換しない。

## Phase E の identity と authority

`ConversationId` は `ActivationId` ではなく、`TurnId` は request authority ではない。会話と Turn は永続し、activation/request は実行時に限られる。DB ack、revision、digest、marker、operation ID は相関・保存用の不活性値である。

| 判定 | 条件と効果 |
|---|---|
| Execution authority | exact activation/request/worker、admission、stop/shutdown、捕捉した会話・selection・delete fence を再確認して provider、live result、Speech/TTS/playback を許す。 |
| Presentation currentness | store session、operation ID、対象 ID、operation epoch、selection/load/view generation、repository revision によって現在の UI へ投影する。UNBOUND でも成立し得る。 |
| Historical/storage completion | 捕捉した永続対象と ticket/attempt を照合して command の完了・receipt を回収する。現在の表示や実行権限は不要。 |

CharacterId は store 内の character namespace で完全一致比較する。ConversationId は create 受理時、TurnId は durable preparation 開始時の `uuid4().hex`（32 桁小文字 hex）。retry は同じ ID を使う。会話内 `turn_seq` は transaction で割り当てる正の一意な順序である。CharacterId を別人物へ手動再利用した意図は検出できないため、再利用しない運用が前提となる。孤立履歴は残し、明示操作で閲覧・rename・delete できる。

同一の検証済み store 内で、logical Conversation-create identity は `(CREATE_CONVERSATION, ConversationId)`、store をまたぐ相関は `(store_id, CREATE_CONVERSATION, ConversationId)` とする。command 種別は logical operation namespace の一部で、ConversationId が当該 store の create に対する durable idempotency key である。独立した `create_op_id` は要らない。別の ConversationId は別の create であり、同じ ID を別の create intent に再利用しない。initial Turn の identity は `(INITIAL_TURN, TurnId)`、terminal Turn の identity は `(TERMINAL_TURN, terminal_op_id)` とし、cross-store ではそれぞれ先頭に `store_id` を加える。これらの store／operation／persistent／physical attempt identity は、Activation、request、Session/Runtime、Speech/playback の authority を与えない。

CharacterId は会話永続化の character/profile 所有 namespace を一意に識別する。ファイル名・表示名の変更は同じ owner、CharacterId の変更は別 namespace であり、履歴を自動移管しない。同一 ID の複数 profile は「先勝ち」にせず、その ID の**全 profile**を曖昧として通常実行・受理から無効化する。schema 不正でも ID を確実に抽出できる JSON は衝突検査に含める。JSON 自体が壊れていれば profile error とし、ファイル名から ID を推測しない。曖昧な owner の履歴や現在有効な profile に安全に結び付かない孤立履歴は、ID を明示した閲覧・rename・delete はできるが、provider/TTS 実行・context authority を与えない。衝突解消後は明示 reload/restart で再検査し、過去の実行 authority を復活させない。同一 ID の一意な正当 profile が戻れば再接続できる。旧 ID を別人物に手動再利用することは禁止する運用上の前提であり、その意図は技術的に検出できない。別 ID へ保存履歴を黙って移管しない。既存 startup default profile の不正時停止を維持する。（E-A1C §§3/17）

## Conversation と Turn

Conversation の永続状態は `LIVE` と `DELETED`。`LOADING`、`DELETE_PENDING` 等は操作・表示状態である。Turn の永続状態は次の六つだけ。

| Turn | 成立条件 | 将来 context |
|---|---|---|
| `PENDING` | 初回 user 保存が commit。assistant は NULL。 | 不可 |
| `SUCCEEDED` | 完全で非空の final を exact live owner が受理し terminal を commit。 | commit 確認後のみ |
| `CANCELLED` | user cancel、supersession、会話/character 切替、authority 失効、delete 停止。 | 不可 |
| `INTERRUPTED` | shutdown または起動時の残存 PENDING 回復。 | 不可 |
| `FAILED` | provider-entry 後、有効な最終結果なしで終了。 | 不可 |
| `REJECTED` | 準備、allocation、dispatch、provider-entry 前の失敗。 | 不可 |

最初の semantic terminal claim が勝つ。worker の SUCCESS だけでは `SUCCEEDED` にならず、完全応答の証拠、非空 final、exact live 受理が必要。provider-entry commit が前後の失敗分類境界となる。Speech/TTS/playback の結果は Turn の意味を変更しない。同じ terminal payload の retry は冪等とし、別 terminal への書換えは禁止する。

**terminal 未 claim 時の順序:** 既決 terminal があれば常にそれを維持する。なければ generic な「結果なし worker 終了」を分類する前に、その時点ですでに観測可能な shutdown latch と exact authority の失効・停止・supersession を確認する。先行 shutdown は entry 前後とも `INTERRUPTED`、activation 失効、明示 cancel、新 message、会話/character 切替、delete 停止は `CANCELLED` とする。これらがなく有効 authority が続く場合に限り、結果なし終了は provider-entry 前 `REJECTED`（`worker_finished_before_entry`）、entry 後 `FAILED`（`worker_finished_without_result`）を claim する。原因不明の generic worker cancelled 通知も、既知の停止原因がなければ同じ entry 前後規則で分類する。既に generic claim が先に成立した後の失効通知は結果を置換しない。`finished` signal は物理 runner 帰還の証明ではない。（E-A1C §7）

**既存 E-A1C §§7/11 から抽出した完全な v1 `reason_code` 契約:** Turn 状態ごとの許可値は次の表に尽きる。原因は発生境界で typed code に分類する。

| Turn 状態 | 許可される `reason_code` |
|---|---|
| `PENDING` | `NULL` のみ |
| `SUCCEEDED` | `NULL` のみ |
| `CANCELLED` | `activation_failed`、`activation_revoked`、`user_cancelled`、`superseded`、`conversation_switched`、`character_switched`、`conversation_deleted` |
| `REJECTED` | `provider_entry_rejected`、`worker_allocation_failed`、`worker_dispatch_failed`、`preparation_failed`、`initial_save_failed`、`worker_finished_before_entry` |
| `FAILED` | `provider_error`、`provider_incomplete`、`provider_result_invalid`、`provider_empty_result`、`worker_finished_without_result` |
| `INTERRUPTED` | `app_shutdown`、`unclean_exit` |

照合は状態と code の完全一致で行い、trim、別名への読み替え、case folding をしない。非成功 terminal には、その状態に対応する非 `NULL` の code が必須で、`PENDING` / `SUCCEEDED` は `NULL` のみ。raw exception 文字列、UI 文言、provider message 本文は `reason_code` ではない。v1 の値を増やすには承認済み architecture / schema 変更を要する。最初に成立した semantic terminal とその reason が権威を持ち、後着イベントで置換しない。上記の terminal 未 claim 時の R6 優先順位は維持する。

次の五つを分ける。(1) Turn semantic result、(2) durable write の `COMMITTED` / `NOT_COMMITTED` / `UNKNOWN`、(3) logical persistence-ticket result、(4) attempt/receipt の物理完了、(5) store recovery 責任。`NOT_MATERIALIZED`、`OBSOLETED_BY_DELETION`、`RESOLVED_BY_DISCARD`、`ABANDONED_TO_RECOVERY` は Turn 状態ではない。

## 保存待ちと R1 admission

正常な送信は、入力・accepted persona・exact activation・ConversationId を捕捉し、durable preparation で TurnId/ticket を作り、LIVE 確認・seq 割当・PENDING INSERT と履歴候補 read を transaction で行う。**初回 commit の確認前に worker、provider、Speech を開始しない。** snapshot 作成後と provider-entry 時に exact authority を再確認し、受理した final は semantic result と不変な保存 payload を先に claim してから callback/描画する。terminal commit 前に「保存済み」と表示しない。

- A の初回 save 未確認中に B を送信操作したら、B は未受理の最新 draft。B に request、TurnId、ticket、DB command を作らない。A は新 intent により未終端なら `CANCELLED`、既存の初回 attempt と必要な terminal 責任は残る。続く C は draft B を置換する。ack から自動送信しない。無効・空・oversize 入力は A を supersede しない。
- provider 実行中の A を割り込む B は、既存 registry の exact request として最大一件だけ受理して `WAIT_PREDECESSOR_STORAGE` に保持できる。この B はまだ TurnId、context、worker、Speech、initial DB command を持たない。A の terminal 保存または解決を待ち、現在性を再認可してから durable preparation へ進む。A の有効な成功 terminal が未解決なら、B の context はそれを飛ばせない。
- held B 中の C は B を live `CANCELLED` / 準備 `NOT_MATERIALIZED` とし、C を未受理 draft にする。既に A が terminal 保存待ちなら新規入力は draft。held request は全体で最大一件、draft は最新一件。切替や shutdown は held を materialize せず終了し、draft を新会話へ転用しない。
- 依存待ちは storage command queue の外で保持する。先行 retry/照合を後続の待機 command が塞がない。retry backoff も transaction や worker を占有しない。隠れた無制限 queue、phantom Turn、自動再送は禁止。degraded storage では新 durable preparation を閉じる。

ここで TurnId のない held request の `NOT_MATERIALIZED` は準備結果であり、まだ存在しない Turn ticket を完了させる操作ではない。held request owner が未保存入力の保持・引渡しを担う。durable preparation 開始後の ticket の `NOT_MATERIALIZED` には、後述する全 attempt の commit possibility 解消と明示的な non-materialized-data owner への handoff が必要である。最新 draft への上書きや callback の完了を handoff の証明にしない。

このadmission契約の独立実装と正式受理receipt/editor clear、preparation handoff、局所終了observationは [Input admission / held-draft](input-admission.md) を参照する。クラス/APIは実装選択であり、既存ADRのauthority、first-winner、retry/reconciliation、物理終了条件を変更しない。defaultアプリの保存付き送信やUI/Speech bridgeは有効化しない。

## Immutable ChatContextSnapshot と recent-pairs-v1

一つの exact request に、deeply immutable な snapshot を一度だけ結び付ける。捕捉するのは `conversation_id`、`character_id`、今回の `turn_id`/`turn_seq`、`current_user_text` 全文、accepted plan の `instructions` 全文、古い順の historical pair（TurnId、seq、user、assistant 全文）、`conversation_revision`、`history_upper_seq = current seq - 1`、`policy_version`、budget metadata、`persona_sha256`、`context_sha256`。snapshot は capability ではなく、全文を別保存しない。

digest の canonical 値は次の固定順 JSON 配列である。

```text
["recent-pairs-v1", character_id, conversation_id, turn_id, turn_seq,
 conversation_revision, instructions,
 [[historical_turn_id, seq, user_text, assistant_text], ...], current_user_text]
```

UTF-8、BOM/不要空白なし、非 ASCII はそのまま、必要な JSON escape のみ、Unicode 正規化なし、整数は十進整数。この serialization を変える場合は policy version も変える。persona digest は instructions の UTF-8 SHA-256。

| 上限・cost | 固定値 |
|---|---|
| historical pair | 最大 12 件 |
| 全体 budget | 65,536 units |
| persona | 最大 16,384 UTF-8 bytes |
| current user | 最大 16,384 UTF-8 bytes |
| 各 message/persona cost | UTF-8 bytes + 64 |
| pair cost | user cost + assistant cost |

persona と current user は全文を先に確保。候補は同一会話、current seq より前、保存済み `SUCCEEDED` の完全な pair のみ。最新から最大 12 件を調べ、pair 全体が収まるものを採用し、**最初に収まらない pair で停止**する。選んだ履歴は古い順に戻し current user を最後に置く。partial、失敗・中止・拒否・中断の user 側、UI error は除外。persona/current user を黙って切り詰めず、oversize は送信前に拒否し全文を editor に残す。これは token/window 保証ではない。

## C1C — Initial／Terminal Turn write 契約

C1C-I は initial durable PENDING write、TurnId による replay、seq 割当、親 revision／timestamp、元履歴入力の原子的取得、初回 result／receipt と UNKNOWN 照合、および照合に必要な inspection-only 経路を実装済み。C1C-T も別の terminal write、operation replay、payload／digest 保存、親 revision／timestamp、終端 result／receipt と UNKNOWN 照合を実装済み。initial と terminal を一 transaction に結合しない。両 primitive が実装済みでも製品の provider／UI 送信との保存統合は未実装である。

### Initial identity、command、replay

検証済み store 内の logical key は `(INITIAL_TURN, TurnId)`、store をまたぐ相関は `(store_id, INITIAL_TURN, TurnId)`。TurnId は durable initial idempotency key であり、durable preparation 開始時に一度生成して retry で再利用し、別 intent に使わない。`initial_op_id` や汎用 operation ledger は設けない。ID／receipt は実行権限ではない。

初回の immutable command は `kind=INITIAL_TURN`、`expected_store_id`、`conversation_id`、`character_id`、`turn_id`、`accepted_at_us`、`user_text`、`user_utf8_bytes`、`context_policy_version=recent-pairs-v1`、`persona_sha256` の全項目を持つ。`turn_seq`、revision、`context_sha256`、assistant／terminal metadata、Activation／request authority は含めない。上位 owner が受理した全文・persona・時刻を捕捉し、storage は trim、case folding、Unicode 正規化、時刻の代入・補正を行わない。

command の各 ID は既存の canonical domain に従い、CharacterId は非空で完全一致比較する。`accepted_at_us` は bool を除く整数で `0 <= accepted_at_us <= 2^63 - 1`。`user_text` は受理済みの非空全文で既存 text domain に適合し、`user_utf8_bytes` は UTF-8 byte 長と正確に一致して current-user 上限 16,384 bytes 以下。`persona_sha256` は小文字 hex 64 桁、policy は `recent-pairs-v1` に完全一致する。不正 command と破損した durable row は異なり、後者を通常の payload conflict として受理しない。

store 全体で TurnId を lookup し、既存 Turn／親の domain と所有関係を独立に検証してから、`TurnId`、`ConversationId`、`CharacterId`、`accepted_at_us`、`user_text`、`user_utf8_bytes`、`context_policy_version`、`persona_sha256` を完全一致比較する。`turn_seq` は割当結果であって command 入力ではない。現在の `status`、assistant／terminal metadata、`context_sha256`、親 revision／`updated_at_us` は initial replay payload ではない。

有効な既存 Turn の初回 payload が一致すれば、現在が PENDING または `SUCCEEDED`／`CANCELLED`／`INTERRUPTED`／`FAILED`／`REJECTED` のどれでも `NOT_COMMITTED + CONFIRMED + EXACT_PRIOR_COMMIT` として元初回 COMMIT を確認し、現在状態は別に観測する。INSERT／UPDATE は行わず、PENDING 復元、terminal payload 消去、seq 再割当、親 revision 変更、provider 再実行をしない。異なる immutable payload は `IDENTITY_CONFLICT + CONFLICT` であり、破損行とは区別する。

親が有効な DELETED tombstone で Turn 行が削除済みなら、今回の attempt は `NOT_COMMITTED`、初回証拠は `UNDETERMINED`、解釈は `REJECTED`、理由は `PARENT_DELETED`、観測は親 `DELETED`／Turn `ABSENT` とする。新規 Turn を作らず親を復活させない。この拒否は歴史的な初回 COMMIT 不在の証明ではなく、以前に保持した信頼できる `COMMITTED` receipt を無効にしない。

### Initial allocator、revision、transaction

`M = 2^63 - 1` とする。新規初回 mutation は同一 transaction で `s = Conversation.next_turn_seq`、`Turn.turn_seq = s`、`Conversation.next_turn_seq = s + 1` とする。新規割当は `1 <= s < M` を要し、`s == M` は枯渇として新規 INSERT を拒否する。型、overflow、counter と既存 seq の不整合は fail closed。rollback、replay、conflict は seq を消費しない。gaps は合法だが COMMIT 済み seq は再利用しない。`MAX(turn_seq)+1` は allocator ではなく整合検査にだけ使用できる。既存 Turn の replay／conflict を枯渇判定より先に分類し、枯渇後も prior commit を確認可能にする。

新規初回 mutation は `Conversation.revision` を正確に `+1` し、`next_turn_seq` の `+1` と PENDING INSERT を同時に commit する。`title_revision` は不変。storage owner は同 transaction 内の DML 前に `mutation_now_utc_us` を一度捕捉し、`updated_at_us = max(previous_updated_at_us, mutation_now_utc_us)` とする。mutation clock の型・範囲と revision overflow を検証し、無効なら変更しない。`accepted_at_us` は親 mutation timestamp ではなく、mutation clock も厳密な COMMIT 時刻ではない。clock rollback があり得るので、accepted time と親 updated time に新しい大小条件を課さない。rollback／replay／conflict は durable revision／timestamp を進めない。

一つの `BEGIN IMMEDIATE` に、(1) store binding／実行前提、(2) 親 lookup／domain と CharacterId ownership、(3) store-wide TurnId lookup と既存 Turn／所属親 domain、(4) replay／conflict 分類、(5) NEW に限り親 LIVE、seq／revision 範囲の確認、(6) PENDING INSERT と counter／revision／timestamp 更新、(7) 同じ transaction snapshot による prior-history 取得・検証と immutable result の確保、(8) COMMIT と durable 判定を含める。親不在は `PARENT_ABSENT`、所有不一致は `OWNER_MISMATCH` として拒否する。履歴取得・検証・result 確保に COMMIT 前に失敗したら全変更を rollback し、COMMIT 後の別 read で履歴入力を代用しない。

### 元履歴入力と snapshot revision

初回 transaction の prior-history 入力は同一 Conversation、`turn_seq < s`、durable `SUCCEEDED`、非空で完全な user／assistant pair の最新最大12候補である。metadata 選択と各本文・byte 数・状態・terminal／domain 検証を同一 transaction snapshot 内で完了し、古い順の immutable result として返す。独立して `BEGIN` する履歴 API をこの transaction 内から呼ばず、必要なら内部 query を分離する。`history_upper_seq` は常に `s - 1`、最初の Turn は `0`。seq の gap があっても変わらず、upper bound だけで履歴適格性は決まらない。

初回前の親 revision が `r` なら、初回 transaction 後の `r+1` が必須の `snapshot_revision`／snapshot の `conversation_revision` であり、元の preparation／history-input view を特定する。元初回 result に保持し、Turn row へは保存しない。後続 mutation 後の現在 revision から再構成・置換しない。

storage は original の immutable history input を返す。pure `ChatContextBuilder` が SQLite transaction **外**で、捕捉済み accepted instructions／persona、current user command、割当 seq、`history_upper_seq`、固定した post-initial revision、元履歴入力、`recent-pairs-v1` から immutable `ChatContextSnapshot` を構築する。builder は DB を再読込せず、storage は provider token policy を実装しない。後日の履歴 read は元 provider snapshot の代替にならない。

`persona_sha256` は accepted instructions の UTF-8 SHA-256 を上位 owner が初回 submission 前に捕捉した値で、初回 command／replay／PENDING row に含めて以後変更しない。storage は digest 形式を検証するが、持たない instructions を再生成したり由来を再計算したと主張しない。`context_policy_version` も初回 command で `recent-pairs-v1` を明示し、完全一致のみ受理し、replay 比較後は不変とする。terminal 化時に policy を黙って移行しない。

### Context digest と terminal payload

新規 PENDING INSERT の `context_sha256` は `NULL`。初回 COMMIT 後に pure builder が exact immutable snapshot を作って digest をメモリで確定し、独立した provenance-binding DB write は行わない。terminal command は snapshot が存在すればその digest を捕捉し、terminal transaction が durable column へ保存する。一度 durable に非 NULL になった digest は変更・消去しない。既存の有効な PENDING が非 NULL digest を持つ場合、terminal command は完全一致で保存しなければならない。

新規 `SUCCEEDED` と `FAILED` には digest が必須。新規 `CANCELLED`／`INTERRUPTED`／`REJECTED` は snapshot が既にあれば digest 必須、なければ `NULL` を許す。semantic terminal claim 後に snapshot が完成しても、凍結した terminal payload は変更しない。既存 v1 schema が許す NULL digest の歴史的 terminal row を、新 writer 規則だけで破損と再分類しない。既存行の domain validity、exact replay と新規 mutation の要件を分ける。

terminal の logical key は検証済み store 内で `(TERMINAL_TURN, terminal_op_id)`、cross-store では `(store_id, TERMINAL_TURN, terminal_op_id)`。canonical ID domain の op ID を semantic terminal claim 時に一度生成し retry で維持して、ConversationId／CharacterId／TurnId に不変に結び付ける。同じ op ID が別 target にあれば operation identity conflict、同じ target の既存 terminal が別 op ID なら terminal decision conflict、同じ op ID／target で payload が違えば terminal payload conflict。第二の terminal operation ID を追加せず、ID は runtime authority を与えない。

immutable terminal command の全項目は `kind=TERMINAL_TURN`、`expected_store_id`、`conversation_id`、`character_id`、`turn_id`、`terminal_op_id`、`terminal_state`、`terminal_at_us`、`reason_code`、`assistant_text`、`assistant_utf8_bytes`、`context_sha256`。expected revision、任意の source-state 指定、persona／policy 更新、runtime authority は含めない。新規 mutation の source state は常に PENDING である。

replay は exact target IDs、terminal_op_id、terminal_state、terminal_at_us、reason_code、assistant_text、assistant_utf8_bytes、context_sha256 の全項目を完全一致比較する。`NULL == NULL` だけが NULL の一致で、本文正規化、時刻許容差、reason alias はない。現在の親 revision／updated_at_us／next_turn_seq は比較しない。正しい既存 terminal 行と完全一致すれば prior terminal COMMIT を確認して UPDATE しない。有効な異なる terminal は既決定の conflict とし、置換しない。

新規 terminal は有効な LIVE 親、完全一致する CharacterId ownership、有効な PENDING Turn だけに許す。Turn 不在は `TARGET_ABSENT` であり INSERT しない。親 DELETED は拒否し、親／Turn の domain 破損は通常 conflict ではなく recovery 対象である。storage は上位 owner が凍結した semantic payload を検証するが、runtime の terminal winner／R6 優先順位を決めない。

| 新規 terminal 状態 | assistant text／bytes | reason | digest |
|---|---|---|---|
| `SUCCEEDED` | 完全・非空の全文と正確な正の UTF-8 byte 数 | `NULL` | 必須 |
| `FAILED` | 両方 `NULL` | 上表の FAILED domain | 必須 |
| `CANCELLED` | 両方 `NULL` | 上表の CANCELLED domain | snapshot があれば必須、なければ `NULL` 可 |
| `INTERRUPTED` | 両方 `NULL` | 上表の INTERRUPTED domain | 同上 |
| `REJECTED` | 両方 `NULL` | 上表の REJECTED domain | 同上 |

全 terminal で `terminal_at_us` と `terminal_op_id` は非 NULL。非 NULL の `context_sha256` は小文字 hex 64 桁であり、assistant byte 数は非空全文の UTF-8 長と厳密に一致する。partial assistant output は保存しない。`initial_save_failed` は存在しない Turn の terminal INSERT を許可しない。上位 semantic owner は claim 時に `terminal_at_us = max(accepted_at_us, current UTC microseconds)` を一度捕捉し、retry 中固定する。storage は bool を除く整数 `0..2^63 - 1` かつ `terminal_at_us >= accepted_at_us` を検証し、再生成・補正しない。これは semantic claim 時刻であり DB COMMIT 時刻ではない。

### Terminal revision、transaction、削除後の証拠

新規 terminal mutation は `Conversation.revision` を正確に `+1`、`updated_at_us = max(previous_updated_at_us, mutation_now_utc_us)` とする。storage owner は transaction 内の DML 前に mutation clock を一度捕捉し、その型・範囲を検証する。`terminal_at_us` を親 updated time に代入しない。`next_turn_seq` と `title_revision` は変えない。revision overflow を拒否し、replay／conflict／rollback では親 revision／timestamp を進めない。

一つの `BEGIN IMMEDIATE` に、(1) store binding／実行前提、(2) 親 lookup／domain／ownership、(3) Turn lookup／domain、(4) store-wide terminal_op_id binding、(5) 既存 terminal の replay／conflict、(6) NEW のみ親 LIVE／Turn PENDING／時刻・payload・digest／revision 範囲、(7) `status=PENDING` と exact IDs を条件とする Turn UPDATE と変更件数確認、(8) 親 revision／timestamp 更新、(9) COMMIT と durable 判定を含める。provider、Activation、現在 UI selection の判定は storage transaction の外で行う。

有効な DELETED 親の下で Turn が削除済みなら、terminal retry は `attempt_durability=NOT_COMMITTED`、terminal evidence `UNDETERMINED`、interpretation `REJECTED`、reason `PARENT_DELETED` とし、変更しない。特定の terminal operation が歴史上 COMMIT しなかったとは推定せず、以前に保持した信頼できる terminal `COMMITTED` receipt は維持する。Turn の再作成、delete の取消しは禁止する。

### Durable result、履歴 input の所有権

`InitialResult` は immutable な `receipt`、観測時点の親／Turn 状態 `observation`、original `history_input`（明示的な unavailable を許す）を分ける。初回専用 `initial_evidence` は `CONFIRMED`／`ABSENT_AT_OBSERVATION`／`IDENTITY_CONFLICT`／`UNDETERMINED`。新規 PENDING commit は `COMMITTED + CONFIRMED + NEW_COMMIT`、exact replay は `NOT_COMMITTED + CONFIRMED + EXACT_PRIOR_COMMIT`、immutable conflict は `NOT_COMMITTED + IDENTITY_CONFLICT + CONFLICT`、delete で証拠消失は `NOT_COMMITTED + UNDETERMINED + REJECTED`、信頼できる観測時点の不在は `NOT_COMMITTED + ABSENT_AT_OBSERVATION + ABSENCE_CONFIRMED`、commit 判定不能は `UNKNOWN + UNDETERMINED + UNRESOLVED`。create 固有の evidence enum を Turn に流用しない。

最小 initial receipt は kind／logical identity、expected store ID／観測した場合の actual store ID、owner session／attempt ID、ConversationId／CharacterId／TurnId、accepted_at_us、user_utf8_bytes、context_policy_version、persona_sha256、確認済みなら turn_seq／history_upper_seq、attempt durability、initial evidence、interpretation、typed reason、最大 write stage を持つ。未確認の仮 seq は confirmed と報告しない。assistant 本文、terminal operation／時刻／reason、context digest、ticket state、runtime authority は含めない。全文比較に必要な元 immutable command は owner-held completion data として保持する。

`history_input` は receipt payload ではなく physical attempt が所有する別の immutable result data。store／target／attempt 相関、確認済み seq、history_upper_seq、snapshot revision、persona／policy binding、最大12件の検証済み prior pair だけを持ち、元 command の current user と accepted plan の instructions は複製しない。marker、log、新 DB table、receipt ledger へ保存しない。storage は次の owner への確実な引渡しまで result 全体を保持し、receipt だけ配送されても history_input が未引渡しなら initial attempt を retire しない。snapshot／terminal／破棄／削除など、元の history_input を必要とする該当責任が後続の orchestration 契約に従って解消した後は、不要な履歴本文への参照を解放し、receipt を存続させるためだけに履歴本文を保持しない。

有効な matching Turn が残れば、失われた initial receipt の元 COMMIT、seq、`history_upper_seq = seq - 1` は確認できる。一方 durable state だけから元履歴入力、元 snapshot revision、完全な provider snapshot は一般に再構成できない。context digest も terminal が後で保存した場合だけ観測できる。通常の同一 process での result 配送失敗は元 owner-held result の引渡しで扱う。元履歴入力を本当に失った場合は、初回 COMMIT を確認できても provider entry を禁止し、現在の DB 履歴を元入力と偽って再構築しない。

`UNKNOWN` physical attempt の後の exact Turn 照合は logical initial COMMIT の証拠であり、その physical attempt が COMMIT した証拠ではない。schema は attempt provenance を保存しないため、元 attempt 自身の COMMIT を信頼できる証拠で別途証明できない `UNKNOWN` では、捕捉済み history input／snapshot revision を confirmed original data として公開しない。public result の `history_input=None` と private retention 責任の完了は別である。捕捉済み本文は exact attempt に相関する private owned data として、必須 rollback／physical settlement、connection close／owner release、result／history の引渡しなど元本文に関わる責任が解消するまで保持する。`UNKNOWN` 分類、Future cancellation、receipt 配送、worker job の帰還、logical COMMIT 照合だけでは解放しない。必要責任の解消後は、receipt や照合用 command が残っていても不要な本文を解放する。後続の同一 logical command／seq を別 attempt が COMMIT しても元 `UNKNOWN` 本文を公開せず、現在の DB／revision から元履歴を再構成したり、存在しない physical provenance を推測したりしない。

terminal result は receipt と observation を分け、terminal evidence に `CONFIRMED`／`PENDING_AT_OBSERVATION`／`ABSENT_AT_OBSERVATION`／`OPERATION_CONFLICT`／`UNDETERMINED` を持つ。最小 terminal receipt は kind／logical identity、expected／観測済み actual store ID、owner session／attempt ID、ConversationId／CharacterId／TurnId、terminal_op_id、terminal_state、terminal_at_us、reason_code、assistant_utf8_bytes、context_sha256、attempt durability、terminal evidence、interpretation、typed reason、最大 write stage を持つ。detached receipt に assistant 全文や歴史的 terminal revision と称する現在の親 revision を入れず、全文は owner-held command に保持する。exact replay は `NOT_COMMITTED + CONFIRMED + EXACT_PRIOR_COMMIT`。有効な terminal 行が残れば元 command との一致を確認できるが、削除後は証拠が失われ得る。

### UNKNOWN の非変更照合と inspection-only 起動

初回／終端の `UNKNOWN` は元 attempt の必須 physical settlement と result の回収後、同じ store と元 immutable command に対して新しい非変更の照合結果を返す。元 UNKNOWN receipt を遡及変更しない。初回は exact row なら元初回 COMMIT、異なる immutable row なら conflict、LIVE 親の信頼できる Turn 不在なら観測時点の `ABSENT_AT_OBSERVATION`、DELETED 親／Turn 不在なら歴史的証拠 `UNDETERMINED` とする。現在の履歴 read から元 `history_input` や snapshot revision を再構成しない。

terminal は exact row なら元 terminal COMMIT を確認して UPDATE せず、異なる terminal row／op binding は conflict として置換しない。PENDING row は `PENDING_AT_OBSERVATION` とし照合中に terminal 化しない。LIVE 親／Turn 不在は `ABSENT_AT_OBSERVATION` で INSERT せず、DELETED 親／Turn 不在は歴史的 terminal evidence `UNDETERMINED` で「未 commit」と断定しない。unsafe／inspection 不可の store は `UNDETERMINED` と recovery 責任を維持する。有効な PENDING 観測は通常 lineage で要求 terminal が未反映であることを示すが、元 physical attempt の記録を書き換えない。

C1C-I は、有効な残存 PENDING が通常 READY を妨げる場合だけの inspection-only startup 経路を備える。先行 owner の物理 settlement／close 後、新しい排他的 ownership、canonical target／store binding、startup evidence 探索、schema／完全 integrity／FK／domain を検証し、同じ owner QThread の read-only connection で typed 照合する。通常 READY、write、Chat admission は閉じたまま。PENDING terminalization、repair、migration、B1／R5 mutation、journal／recovery に変更を及ぼす SQLite access を行わない。他の recovery／maintenance／安全問題があれば inspection 自体を blocked とする。この経路は B1 recovery engine、通常 admission 緩和、provider 再開、runtime authority 復元ではない。C1AX の追跡事項は別に維持し、具体的な B1／R5 分岐前に `StartResult` の安定した typed failure classification と到達 startup／inspection stage を提供する。`StartResult.detail` は parse しない。

### 物理所有権、close、失敗分類

C1C は C1B の owner_session_id／attempt_id、admission と close の順序、FIFO、transaction settlement、durable 判定、completion holder、result delivery／handoff／retirement、UNKNOWN ownership、physical close 失敗時の owner 保持を共有する。物理所有権の共通化でも、create 固有の command／evidence／receipt の意味を Turn に流用しない。同じ logical initial または terminal operation の先行 attempt が未解決／未回収なら、新しい成功目的の physical attempt を始めず `DUPLICATE_UNRESOLVED` とする。異なる terminal op ID が同じ Turn を狙う場合は queue で直列化し、後続 transaction が durable state を見て conflict にする。先行 incident が後続開始前に起きたら、後続は新規 mutation をせず typed unexecuted completion で回収する。

通常 close は受理済み initial／terminal FIFO work を drain し、active transaction は必要な settlement を行う。確認済み `COMMITTED` は delivery failure 後も維持し、`UNKNOWN` は physical close 後も未知として保持する。Future cancellation は受理済み責任を消さない。初回 history_input 未引渡しのまま receipt 配送だけで attempt を retire しない。connection の物理 close が owner release の前提であり、close failure で責任を手放さない。これらは ticket、R3、AppClose の方針を実装しない。

Turn command の ConversationId／CharacterId／TurnId は切替後も exact target に固定し、UI の現在会話・現在 character へ retarget しない。storage は親 DELETED と永続 CharacterId ownership を検証するが、ActivationId／current UI selection は見ない。実行の現在性は外部の exact runtime gate に残る。

Turn write の typed reason／classification は少なくとも command の `INVALID_COMMAND` と byte／digest／state／reason／time domain、admission／binding の `ADMISSION_CLOSED`／`STORE_ID_MISMATCH`／`DUPLICATE_UNRESOLVED`、initial の `INITIAL_PAYLOAD_CONFLICT`／`PARENT_ABSENT`／`OWNER_MISMATCH`、terminal の `TERMINAL_OP_TARGET_CONFLICT`／`TERMINAL_PAYLOAD_CONFLICT`／`TERMINAL_DECISION_CONFLICT`／`TARGET_ABSENT`、state／counter の `PARENT_DELETED`／`SEQ_EXHAUSTED`／`REVISION_EXHAUSTED`／`MUTATION_CLOCK_INVALID` を区別する。durable 判定は `NEW_COMMIT`／`EXACT_REPLAY`／`SQLITE_PROVEN_NONCOMMIT`／`COMMIT_UNKNOWN`、inspection は `ABSENCE_CONFIRMED`／`PENDING_OBSERVED`／`RECOVERY_REQUIRED`／`RECOVERY_BLOCKED`、physical は `RESULT_HOLDING_FAILED`／`RESULT_DELIVERY_FAILED`／`PHYSICAL_SETTLEMENT_FAILED` を区別する。具体的な code 名は実装選択だが意味を潰さず、raw exception 文字列を correctness 契約にしない。

C1B の最大 write stage `ADMISSION`／`PRECHECK`／`TRANSACTION_ACTIVE`／`MUTATION_APPLIED`／`COMMIT_ATTEMPTED`／`COMMIT_CONFIRMED` を Turn にも使う。stage は transaction の最大進捗であり、`MUTATION_APPLIED` は最初の DML 後で親更新完了を証明しない。exact replay は新規 mutation の `COMMIT_CONFIRMED` ではない。history input の保持、delivery、retirement は別の physical lifecycle であり、追加の context-provenance write stage はない。

後続の provider entry には、初回 durable COMMIT 確認、original initial result／history_input、そこから作った immutable snapshot、persona／policy／target／seq／snapshot revision の一致、現在の exact Activation／request authority、request 非終端、shutdown／stop／switch／delete／storage gate の通過が少なくとも必要である。TurnId、receipt、digest は単独で provider 実行を許可しない。C1C は provider entry を実装しない。初回 PENDING COMMIT 後に process death した場合、揮発性の元履歴／snapshot は失われ、PENDING は残る。現行の通常 admission は recovery rules で閉じ、provider を再開せず、将来の B1 が `INTERRUPTED / unclean_exit` に terminal 化する。元 context の再構築や runtime authority 復元は行わない。

## Persistence orchestration — Turn lifecycle ticket

この節は owner core の canonical contract である。判断理由と承認済み三選択は [ADR-0003](decisions/0003-persistence-orchestration.md) に記す。限定歴史的復旧だけは[ADR-0007](decisions/0007-recovery-write-authority.md)を追加適用する。ticket、receipt、Future、SQL transaction を同一視せず、initial operation と terminal operation の間も同じ lifecycle owner が責任を持つ。

### Identity、creation、owner

一つの durable preparation に一つの Turn lifecycle ticket を作る。ticket identity は orchestration session 内で一意な不活性値であり、概念上 `(orchestration_session_id, ticket_id)` で識別する。正確な型・採番方法は実装選択だが、同一 session で再利用せず、exact owner record と対応させる。ticket は `(expected_store_id, ConversationId, CharacterId, TurnId)` に不変に結び付き、同じ logical Turn の競合する lifecycle owner を作らない。

durable preparation で TurnId を生成し、最初の storage submission **前**に ticket と original user body／accepted persona／initial command の所有責任を登録する。登録が完了しなければ storage に submit せず、入力は直前の request/preparation owner が保持する。未受理 draft と `WAIT_PREDECESSOR_STORAGE` の held request にはまだ TurnId/ticket を作らない。

相関する operation は既存の `(INITIAL_TURN, TurnId)` と、semantic claim 後の `(TERMINAL_TURN, terminal_op_id)`。store をまたぐ場合は store ID を含める。各 physical attempt は storage の `(owner_session_id, attempt_id)` と command kind/logical identity/target を照合して ticket に結び付ける。照合用の新 owner session も同じ logical ticket に接続できるが、古い session/attempt の receipt はそのまま保持する。現在 UI selection から対象を引き直さない。

exact Turn lifecycle owner は initial 保存、snapshot handoff、semantic claim、terminal 保存・照合までの論理責任を連続して持つ。initial COMMIT や initial attempt retirement で ticket を捨てて terminal 用 owner を後から作らない。storage owner は各 attempt と SQLite／result の物理責任を持ち、registry の request owner は runtime authority を提供する。これらの役割を同じ class に置くかは固定しないが、所有者間の確実な handoff と責任の空白がないことは必須である。

ticket は volatile な process/session 内の管理情報であり、DB、marker、receipt ledger に永続化しない。receipt も ticket state を含まない。restart で ticket、runtime authority、元 history/snapshot を復元せず、残存 durable PENDING は startup recovery の責任になる。store ID、TurnId、ticket ID、Future を capability として扱わない。

### 独立する状態と完了

以下は概念上の状態軸であり、単一 enum の直線的な遷移へ潰さない。名称の実装上の綴りは固定しない。`BLOCKED` は未解消責任を保持して進行を止める状態であり、論理 outcome でも物理終了でもない。

| 軸 | 状態・責任 |
|---|---|
| Materialization evidence | initial COMMIT 未確認／logical initial COMMIT 確認済み／initial COMMIT 不在を十分に証明済みを区別する。attempt の `UNKNOWN` は独立に残る。単なる観測時点の不在は十分な不在証明とは限らない。 |
| Semantic state | terminal 未 claim、または一度だけ claim した terminal state/reason と凍結 payload。live `REJECTED` でも initial durability は `UNKNOWN` のままになり得る。 |
| Persistence progress | initial 待ち、history/snapshot handoff 待ち、実行結果待ち、terminal 保存待ち、retry 待ち、非変更照合待ち、`BLOCKED`、論理解消を区別する。initial/terminal の command・budget・証拠を別に追跡し、semantic claim は initial 完了前にも起こり得る。 |
| Physical responsibilities | admission rollback、未開始/実行中 job、SQL settlement、result holding/publication/callback 帰還、receipt/history handoff、private retention、attempt/index retirement、connection/owner/thread close を各 exact owner で追跡する。 |
| Logical outcome | 未解決、凍結した terminal operation の COMMIT 確認による保存義務完了、条件付き `NOT_MATERIALIZED`、将来の R2/R3/B1 による解決を区別する。initial COMMIT だけでは lifecycle 完了にならない。 |

通常の論理完了は凍結した terminal payload と一致する durable COMMIT の確認による。Turn が非成功 terminal でも、その terminal の保存義務は完了し得る。逆に live `SUCCEEDED` claim は保存済みを意味しない。exact replay は新 mutation の `NOT_COMMITTED` と prior logical COMMIT 確認を両立するため、attempt durability だけで logical outcome を決めない。

ticket の retirement は論理 outcome の確定に加えて、その ticket に属する全 attempt の物理回収、未完 handoff/private retention、retry timer・照合・callback の義務を解消または明示的な次 owner に確実に移管した後に限る。移管先の未完義務は全体 barrier に残す。attempt は logical ticket が未解決でも retire でき、logical ticket が解消しても attempt が未回収なら physical unsettled である。単一 connection の共有寿命は store owner が追跡し、個別 ticket の retirement だけで storage physical close を主張しない。

同じ結果の再配送は同じ attempt、write retry は同じ immutable command に新 attempt ID を与える。重複 callback/replay で ticket、terminal_op_id、retry budget、表示の成功通知を二重生成しない。同じ operation の先行 attempt が未解決・未回収なら `DUPLICATE_UNRESOLVED` を尊重する。既知 COMMIT は後着の失敗・不在・delete 観測で消さない。矛盾する証拠は `BLOCKED` として責任を保持し、行を上書きして解消しない。

late evidence を受け取れる exact owner record は、その evidence が新たな義務を生み得る間保持する。late initial COMMIT は同じ ticket の terminal 保存義務へ接続し、必要なら終了 observation の generation を進める。retirement 済みとみなして旧 callback を新 ticket に retarget しない。将来の R2/R3/B1 outcome 適用時にも各契約の late COMMIT・consent 範囲を再確認し、単なる「解決済み」フラグで証拠を捨てない。

### 承認選択1 — Initial noncommit と NOT_MATERIALIZED

initial 保存を継続しない ticket を `NOT_MATERIALIZED` にできるのは、次の全条件を満たす場合だけである。

1. 関連する全 initial attempt を照合し、未解決の commit possibility がない。未開始 job、進行中 commit、未回収の結果に残る可能性も見落とさない。
2. 同じ logical initial COMMIT の不在を十分に証明できる。全 submission/attempt の証拠、未開始 work の解消、既知 prior COMMIT の有無、必要な非変更照合と信頼できる lineage を併せて判断する。exact replay の `NOT_COMMITTED + CONFIRMED`、delete 後の証拠消失、`ABSENT_AT_OBSERVATION` 単独を不在証明にしない。
3. 保存継続を終了してよいと orchestration policy が判断しており、継続すべき retry／照合責任を黙って消さない。
4. original user body／unsaved data の責任を、exact target と入力を保持する明示的な **non-materialized-data owner** が確実に受領済みである。

non-materialized-data owner は単なる変数名や receipt ではなく、入力を保持し、後続のユーザー操作や必要な終了判断まで責任を持つ owner である。具体的な UI/service 配置は後続で決める。最新 draft で古い unsaved body を上書きすること、handoff の通知だけを出すこと、Future を完了させることは確実な移管ではない。移管失敗なら元 ticket/owner が保持する。`NOT_MATERIALIZED` は破棄同意・本文解放・safe exit を自動的に許可せず、移管先の義務を終了 barrier に含める。

単なる write failure、retry budget 枯渇、一つの `NOT_COMMITTED` receipt ではこの outcome にしない。条件が一つでも欠ければ ticket/responsibility を保持する。initial 未 materialize のため terminal INSERT を行わず、semantic result と logical outcome を別に扱う。

### Semantic terminal winner と承認選択2 — Initial UNKNOWN

exact Turn lifecycle owner が terminal winner を一度だけ claim する。provider result、cancel、supersession、character/conversation switch、shutdown は claim の候補・原因であり、storage writer や callback の配送順だけで winner を決めない。claim 時に terminal state、reason、terminal_op_id、時刻、assistant 全文/bytes、snapshot が既にあれば context digest を一体として凍結し、callback/描画へ進む前に所有する。確保・引渡し失敗を別 winner の生成で回避しない。

未 claim 時の reason domain、provider-entry 前後分類、generic worker 終了より先に既知 shutdown/停止を見る R6 規則は [Conversation と Turn](#conversation-と-turn) のまま維持する。valid な完全・非空の provider result の exact live 受理だけが `SUCCEEDED` 候補になる。claim 後は late provider result、cancel、supersession、switch、shutdown、late initial COMMIT、terminal `UNKNOWN`、delivery failure、後から完成した snapshot のどれも winner/payload を置換しない。storage は凍結 command の検証・保存・照合のみを行う。

**通常保存を継続できない initial `UNKNOWN` の live request** は provider entry を閉じ、未 claim なら `REJECTED / initial_save_failed` を一度だけ claim する。既に claim 済みの terminal があればそれを維持する。これは live semantic decision であり、storage durability は `UNKNOWN`、元 receipt も `UNKNOWN` のままである。semantic `NOT_COMMITTED` へ読み替えたり `NOT_MATERIALIZED` を自動確定したりしない。

後から logical initial COMMIT を確認したら、既に凍結した `REJECTED`（または先行 winner）の terminal 保存義務へ接続する。initial COMMIT が確認されるまでは terminal write を送らない。確認後も write admission/recovery gate を満たせなければ義務を保持して `BLOCKED` とする。late initial COMMIT から provider/Chat/Speech を再開せず、original history が unavailable なら現在 DB から snapshot を再構築しない。terminal `UNKNOWN` も winner を保って非変更照合し、照合先に PENDING があるだけでは新しい terminal 決定や write 許可にならない。

### Original history、snapshot、command の handoff と retention

handoff は **storage attempt owner → exact orchestration owner → immutable snapshot を所有する exact request** の順に行う。receipt の確実な回収と history の確実な受領を別々に記録する。現行 C1C-I の `Future.result()`／`collect_initial_result()` による receipt 回収だけで history handoff 完了とはしない。original history は `collect_initial_history_input()` による明示 handoff の対象であり、値が見えたこと、result publication、callback 帰還、attempt retirement は互いの代用ではない。

通常 initial／terminal write（同じ command の許可された retry を含む）は、canonical storage result の取得と同時に、既存の worker-owned job の事前確保した slot へ exact object を保持する。**canonical result 取得 → evidence responsibility 確立 → retention／publication／callback による delivery → 検証済み ingestion → receipt／history acknowledgement → authoritative retirement** の順序を守る。NEW_COMMIT の事前準備 result だけでなく、EXACT_REPLAY、proven noncommit、typed BUSY／LOCKED も同じ取得後 ownership を持つ。helper 入口、generation 更新、publication、callback の機械的失敗や Future cancellation は、この証拠を UNKNOWN 等へ置換する根拠にならない。finalizer／close redrive は取得済み exact object を再利用し、result 未取得の場合だけ、既存の write stage／COMMIT 確認／rollback 証拠に従う予約 fallback を使う。配送の終了と証拠の確実な受領は別であり、physical close が進んでも未解消の logical responsibility は残る。retry の分類・budget・admission gate は変更しない。

orchestration owner は immutable initial command、receipt、original history を照合し、verified store、ConversationId/CharacterId/TurnId、original physical attempt の provenance、confirmed seq、`history_upper_seq = seq - 1`、元 post-initial `snapshot_revision`、accepted persona digest、policy が一致することを確認する。instructions/current user は元の accepted input を使う。pure builder は transaction 外で一度だけ snapshot を作り、snapshot の target/seq/persona/policy/revision を再照合して exact request に結び付ける。現在 revision が進んだからと元 snapshot revision を更新しない。

元 attempt の COMMIT provenance が証明できない `UNKNOWN` では public history は unavailable のままである。後日の exact row の一致は logical COMMIT を確認するが、元 attempt の captured history を provider 用に昇格させない。現在 DB の履歴・revision、別 attempt の履歴、digest から original input を捏造しない。同一 process 内の単なる配送失敗なら保持済み original result の確実な handoff を行い、二度目の write/history read で代用しない。

| Owned data | 解放条件・独立して残る責任 |
|---|---|
| 公開可能な original raw history | storage から確実に handoff 済みで、snapshot の構築・検証・所有が完了し、元 raw input を要する残りの責任がない時に重複参照を解放する。terminal が先に claim され snapshot が不要になった場合も、必要な handoff/使用責任の解消を確認する。terminal COMMIT まで機械的に全候補本文を保持しない。 |
| UNKNOWN の private captured history | storage の exact attempt が保持し、必須 settlement、必要な connection close/owner release、result/history 責任と delivery の解消を満たしてから解放する。`history_input=None`、receipt 回収、logical COMMIT 照合だけでは解放しない。provider 入力として利用しない。 |
| immutable snapshot | exact request の実行・result 受理等、snapshot を要する責任が終わるまで保持する。raw history の参照解放は snapshot の履歴 pair を消す意味ではない。全文 snapshot を別途永続化しない。 |
| initial/terminal command | replay 比較、retry、UNKNOWN 照合、未完 attempt/handoff に必要な間、元の全文を含む immutable payload を保持する。terminal 保存には凍結 command/digest を用い、raw history や snapshot 全文を再取得しない。不要になれば receipt 存続のためだけには保持しない。 |
| non-materialized unsaved data | 明示 owner への移管後もその owner の責任として残り、`NOT_MATERIALIZED` や raw history 解放から破棄を推定しない。 |

### Typed failure facts と自動 write retry

storage が公開する **事実** と orchestration が選ぶ **policy** を分離する。typed failure evidence は exact operation/session/attempt に相関し、本文・SQL parameter・raw exception message を含めず、少なくとも次の情報を失わない契約とする。具体的な dataclass/enum 名や配置は実装選択である。

| Evidence | 意味 |
|---|---|
| failure category | `BUSY`、`LOCKED`、`OTHER_SQLITE`、`NON_SQLITE`、`UNCLASSIFIED` を区別できる分類。BUSY/LOCKED は SQLite の numeric code に基づく。SQLite 由来と確認できる他エラーは OTHER_SQLITE、非 SQLite と確認できるものは NON_SQLITE、由来/分類を証明できなければ UNCLASSIFIED。 |
| numeric SQLite code / extended code | 取得できた primary code と extended code を欠落と区別して保持する。取得不能なら absent とし、detail/message/error-name の文字列から補完しない。extended code の primary family と full code を混同しない。 |
| durability / logical evidence / write stage | 当該 attempt の COMMITTED/NOT_COMMITTED/UNKNOWN、operation 固有の既存 COMMIT 証拠、最大到達 stage。error category 単独で noncommit を証明しない。 |
| settlement / retirement observation | 同じ attempt の transaction settlement、delivery 帰還、receipt/history handoff、private retention、retirement の typed な観測。receipt の immutable durability と進行する物理状態を分ける。欠落・観測失敗は完了としない。 |

baseline の C1B/C1C は reason と stage を持つが、BUSY/LOCKED category と numeric SQLite code を receipt に公開していなかった。owner core 実装では C1C のみを補完した。`SQLITE_PROVEN_NONCOMMIT` という既存 reason は BUSY/LOCKED の証明にならず、その名前から SQLite error category を逆算しない。numeric code を取得できない環境（Python 3.10 を含む）の SQLite exception は OTHER_SQLITE とし、この条件による自動 write retry を開けない。delivery/handoff/retirement の再駆動は結果回収であり、新しい business write retry とは分ける。

自動 write retry は次の**全条件**を満たす場合に限る。

1. 先行 write attempt の noncommit が積極的に証明されている。
2. typed failure category が `BUSY` または `LOCKED`。
3. 同じ logical operation の COMMIT が未確認であり、他の関連 attempt に未解決の commit possibility を残さない。
4. 先行 attempt の settlement、必要な result/history handoff と retirement が完了し、重複 admission の所有権が解消している。
5. exact target と元の immutable command を保持している。
6. 当該 logical operation の使用済み追加 retry 回数が **2 未満**。
7. 再実行時点で admission/recovery gate が許可している。shutdown 中なら新 user work ではなく既存 obligation の継続として許可され、storage close 開始後の gate を越えない。

backoff は追加一回目 **100ms**、二回目 **500ms**。initial と terminal は別 operation なので budget も別、再配送・同じ obligation の再観測で budget を reset しない。待機は transaction/storage worker/依存 command queue の外で保持し、timer 発火時に条件を再確認する。UNKNOWN は自動 write retry せず、settlement 後の非変更 reconciliation とする。照合 result の `NOT_COMMITTED` はその非変更 attempt の値であり、元 write の UNKNOWN を retry 可能な noncommit に変えない。照合で logical COMMIT が確認できれば retry せず、その義務を完了へ進める。retry 不可・予算枯渇は discard、NOT_MATERIALIZED、別 terminal への変更を許可せず、必要なら `BLOCKED` のまま責任を持つ。raw exception message、SQLite message、`StartResult.detail` の parsing による分岐は禁止する。

### R1 と provider-entry の依存契約

R1 の durable preparation は ticket core を使い、initial COMMIT 確認前には **ChatWorker、provider、Speech interaction のいずれも開始しない**。initial primitive の完了だけで product dispatch へ進めない。snapshot 構築後と provider-entry の最終境界で少なくとも次を確認する。

- exact logical initial COMMIT が確認済みである。
- 正しい original-history provenance から構築した immutable snapshot が exact request に結び付いている。
- store/target、confirmed seq、history upper bound、accepted persona、policy、元 snapshot revision が一致する。
- exact Activation/request/registry/worker の runtime authority が有効で、semantic terminal は未 claim である。
- shutdown、stop、switch、selection/load、delete fence、storage admission/recovery gate が許可している。

これらの検査と provider-entry commit は既存の stop/fence ordering を守る。receipt/snapshot/digest による runtime authority の復元はない。R1 の held request 最大一件・最新 draft 一件、ack からの自動送信禁止、先行成功 terminal 保存を context が飛ばさない規則は [保存待ちと R1 admission](#保存待ちと-r1-admission) に従う。R1 と product wiring の実装はこの core 契約の後続である。

### 承認選択3 — Inspection-only PENDING は BLOCKED

inspection-only で residual PENDING を確認しても、最初の owner core は orchestration の state を `BLOCKED` とし、read-only を維持する。現行 storage の `StoragePhase.INSPECTION`／`ready=False` と、orchestration の `BLOCKED` は別の層の状態である。通常 READY、write admission、provider authority を開かず、PENDING terminalization を inspection の続きとして submit しない。

late initial COMMIT で terminal 保存義務が判明してもこの境界を越えない。terminal UNKNOWN の照合で PENDING が残っていても同じである。physical close や結果回収は進められるが、未解決 logical obligation は残る。same-session terminalization／limited write recovery を将来導入するには **別 ADR** で write authority、startup/recovery gate、証拠・所有権境界を承認する。core への暗黙の recovery mutation は採用しない。

### Owner core の実装 API

`TurnPersistenceOwner.prepare()` は accepted input と exact request owner を捕捉し、fresh TurnId、ticket、immutable initial command を submission 前に登録する。既存 TurnId の引継ぎ・restart 復元は提供しない。`cancel()`、`shutdown()`、`complete_final()`、typed failure/finish event が同じ owner の winner を一回だけ claim する。`record_provider_entry()` は外部 runtime owner の entry 証拠だけを記録する。独立 adapter は `commit_provider_entry()` を使い、既存 `ChatWorkerControl.begin_provider_entry()` の pure commit leaf と evidence を合成する。いずれも provider を起動・認可する authority ではない。詳細な lock／callback 順序は [execution adapter](persistence-chat-execution.md) に記す。

optional `TurnPreparationRegistration` は ticket 登録の受理証拠と caller receipt、call の完了を別々に保持する。core は登録 side effect の直前に受理不明を記録し、登録直後に exact ticket の受理を確立してから receipt を公開する。`completed`、receipt 不在、一時 lookup failure は未受理証明ではない。authoritative boundary が登録前失敗を証明する場合だけ、同じ accepted input から再駆動できる。登録済みまたは受理不明の責任は二重 prepare しない。registration は retirement/return loss を越えて受理の事実を保持するもので、runtime/write authority、write retry policy、semantic reason domain は変更しない。

独立 adapter は runtime entry leaf と同じ保護 scope で exact worker への invocation obligation を確立する。entry coordination、paired commit、invocation assignment、invocation 開始／帰還は別の事実であり、commit 後の callback／observation／return loss は未呼出しの obligation を消さない。runner が帰還しても obligation が未解決なら execution を retirement せず、pending として保持する。

runtime ACCEPTED 後の entered evidence publication failure は、同じ exact ticket/request/execution の evidence-only handoff として再駆動する。core は runtime side effect 前に結び付けた pure acceptance probe を保持し、記録未完を pending handoff と retirement barrier に残す。accepted entry を機械的 evidence failure だけで preparation failure に降格しない。typed stop／shutdown の先行 winner は維持し、記録の収束は新しい runtime/write authority や recovery write を与えない。

runner continuation の登録、submit frame の予約、実際の pool call 開始／受理／帰還と publication を区別する。予約 flag の成立／clear failure でも canonical frame owner と事前確保した call slot から責任を回収する。pool call 未実行を証明できる場合だけ同じ job を再 submit し、accepted／uncertain submission は物理帰還まで保持する。adapter は exact 外部 action を coordination lock 内で予約し、この thread の outermost RLock scope が完全解放された後に factory、runner start/resume、continuation submission、worker cleanup、terminal callback を drain する。outer scope 内の再入 advance／semantic notification は延期する。action wrapper entry と runner の実呼出しは別であり、runner 未呼出しなら同じ action/worker/handle を再駆動する。外部 target の物理帰還は固定長 primitive slot に先に記録し、fallible な field publication が失敗しても正常帰還した target を再実行せず publication だけを回収する。worker 未呼出しの runnable 帰還は未開始 allocation cleanup へ接続するが、runner map owner の解放も retirement の必須条件とする。同期 dispatcher と callback 再入でも provider へ authority lock を持ち越さず、first-winner、既存 authority／retry／recovery semantics を維持する。詳細な exact owner・lifecycle・lock graph は [execution adapter](persistence-chat-execution.md#continuation-submission-と外部実行) に記す。

allocation は事前確保した `ChatWorkerAllocation` slot に exact worker を登録してから factory callback／return を公開する。未 dispatch allocation も物理責任であり、未開始 worker の明示 cleanup 帰還が必要である。factory が未割当を証明した場合だけ安全に再駆動し、未観測 allocation の可能性が残れば duplicate factory と retirement を禁止する。`commit_execution_admission()` は最終 snapshot 取得後に canonical ticket／materialization／未 claim／storage READY と既存 runtime leaf を同じ guard 内で確認する。factory 後と runner registration 時も再確認し、失効後は cleanup だけを進める。default composition の保存付き送信は後続範囲である。optional な storage-integrated AppClose は独立 participant を注入して利用する。

`advance()` は待機せず、保持済み結果の回収、明示 history handoff、pure snapshot 構築、許可された write と retirement を進める。`next_retry_at()` の monotonic deadline は呼出し側の event loop が扱う。backoff 用 thread、transaction、storage queue job は作らない。snapshot は accepted exact request owner に結び付き、`snapshot_for()` は不活性なデータを返す。semantic claim 後は frozen command の digest を保持し、core 内の snapshot 本文を解放する。

ticket 管理下の write は、submission 前に core が保持する opaque な `result_owner` を storage の exact attempt に登録する。`read_turn_result()`、Future の `result()`、`collect_initial_result()`／`collect_terminal_result()`、`collect_initial_history_input()` は同じ token の受領者だけへ handoff する。token がない、または異なる collector は `ResultCollectionDenied` で拒否し、handoff flag／retirement を進めない。persistent ID、ticket、Future は token を代替しない。これは result の回収権限だけであり runtime authority ではない。同じ owner の retirement redrive は冪等な回収として許す。storage 単独の C1B/C1C 呼出しは従来どおり token なしで利用できる。

evidence contradiction は受理前に確保した exact attempt／tracking の slot に不可逆に記録する。補助 set の登録や observation generation の allocation failure で mechanical failure へ降格させず、tracking が一時的に失われても attempt が検出済みの事実を保持する。正常な source へ戻しても ticket の `EVIDENCE_MISMATCH` は解除しない。物理 settlement、connection close、QThread の帰還は引き続き独立して進める。

取り込みでは各 source、source 間の一致、必須 history／provenance を検証し、exact holder／tracking／result／publication の validation token を捕捉する。semantic state と `ingested` の更新直前に storage lock と関係する Future の publication lock 内で source／latch／token を再確認し、そのまま外部 callback・clock・generation 更新を挟まず取り込む。inspection は canonical Future の publication lock 内で最終照合する。snapshot 構築後の binding も最終確認を行う。observation generation だけの変更、未完 Future の正当な publication、同一 evidence の重複通知は contradiction にしない。token の本文参照は対応する物理・handoff 責任の完了時に解放する。

取り込み境界の [turn_evidence](../app/models/turn_evidence.py) が receipt の exact identity／immutable command、durability／evidence／interpretation／reason／stage、親／Turn observation、history の有無と original provenance を一体として検証する。NEW initial は LIVE/PENDING、initial replay は LIVE の現存 Turn、terminal の NEW/replay は LIVE と凍結 terminal state を要する。noncommit、UNKNOWN、非変更照合、DELETED 親の unavailable evidence はそれぞれ既存の C1C 分類に従う。history がある original result の明示 handoff は同じ exact object を検証してから `history_received` を立て、`None` を unavailable へ読み替えない。storage の registry／logical index の矛盾も `StorageEvidenceMismatch` で伝え、core の `EVIDENCE_MISMATCH` は後続成功や mapping 修復で解除しない。一時的な allocation／collection／retirement failure は別に保持して同じ attempt を再駆動する。exception message/detail の parsing は使わない。

storage の Future acknowledgement、明示 result/history collection、retirement は、同じ取り込み validator を handoff の効果より前に通す。Future の publication value と storage-held result が両方存在すれば、各 bundle の妥当性に加え、receipt 全項目（typed failure facts を含む）、親／Turn observation、同じ original history object とその provenance／snapshot revision の一致を確認する。Future 未完了・cancelled・exception により publication value が取得できない場合は、保持済み canonical result の回収を維持する。矛盾は storage attempt と lifecycle ticket に保持し、後から片側を修復しても解除せず、retry／semantic ingestion／provider-entry／論理解消へ進めない。必須 SQLite settlement と QThread の帰還は進められるが、結果責任が残る close を完了扱いにしない。

core の取得には `read_turn_result()` と result/history collection の `handoff=False` を使い、acknowledgement と retirement を遅延する。exact attempt の canonical holder、storage Future、submission の adapter Future、明示 collection 返却値、既存 cache を取得・単体検証・相互照合し、required history の明示受領と provenance を検証してから semantic evidence を取り込む。その後 `acknowledge_turn_result()` が検証済み result/history を再確認して storage の handoff と retirement を進める。allocation／retirement failure の再駆動でも cache を現在の source と取り込み前に再照合し、inspection の cache も現在の Future publication と比較する。storage の typed identity／target／payload／ownership contradiction は body-free な attempt ID latch にも残し、tracking registration の欠落・修復で消えない。mechanical exception はこの latch と分離する。矛盾 ticket は `BLOCKED` であり、終了 observation の unresolved 件数にも残る。これらは volatile owner 内の記録であり、DB に新しい ledger を作らない。

history の必須性は値の有無ではなく operation／durability／interpretation から決める。`COMMITTED + NEW_COMMIT` の initial result は original history が必須で、missing slot、`None`、型／provenance 不正は `EVIDENCE_MISMATCH`。core は明示 handoff の検証後に initial evidence を取り込み、欠落を `preparation_failed` へ変換しない。initial UNKNOWN、canonical replay、非変更照合等では original history が canonically unavailable、terminal では対象外である。現行 C1C に optional history の経路はない。正当な unavailable から history を新規 read／write や現在 DB で補わず、provider-entry を閉じたまま既存の semantic／保存義務を処理する。

initial/terminal UNKNOWN は `request_reconciliation()` から既存 storage の非変更 API に渡す。original owner の physical close、receipt handoff、attempt retirement、private captured history の解消が前提。照合先の session/attempt と結果を別に保持し、original UNKNOWN receipt を変更しない。照合完了後も inspection-only の terminal 保存義務は BLOCKED のまま残る。ticket 管理下の `release_unknown_turn_command()` も同じ `result_owner` を要求し、別 collector が照合用 payload を先に解放することを防ぐ。

reconciliation の論理 obligation は submission、Future/result 回収、evidence 取り込み、物理回収、completion と分けて保持する。core は登録時に `TurnReconciliationSubmission` を確保し、元 physical attempt ID と exact `result_owner` を固定する。ticket が既に所有する exact attempt の既知性も `known_attempt=True` として登録時に保持し、storage の authoritative validation まで渡す。この正の provenance は obligation の不変な事実であり、preflight 後に tracking／retained command／retained receipt がすべて欠落しても unknown に降格しない。storage 単独の呼出しも authoritative owner lookup 成功直後、次の fallible validation／allocation より前に同じ slot へ既知性を保持する。裸の未知 ID では slot を立てず、従来の lookup 分類を維持する。storage の `submission_owner` 引数はその slot を受け取り、UNKNOWN receipt／retained command／target の矛盾を例外生成前に不可逆に latch する。元 attempt の retirement 後や tracking の欠落時も reconciliation slot が事実を保持し、通常経路の admission-aware owner lookup／latch と接続する。source 修復や mechanical failure の回復で ticket の `EVIDENCE_MISMATCH` を解除しない。

preflight と reconciliation validation の tracking 欠落分類は storage の `_require_turn_tracking_locked()` を共有する。exact attempt／retained UNKNOWN evidence、または ticket が既に所有する submission／physical observation／receipt によって attempt が既知なら、必要な tracking の欠落は contradiction とする。既知の exact lifecycle recipient が事前確保済み slot で検証する token と tracking の recipient の不一致も provenance contradiction とし、一般 collector の token 不一致は従来どおり `ResultCollectionDenied` とする。`check_turn_evidence()` はその ticket の事前確保済み slot を受け取り、storage slot が失われて補助 set の allocation も失敗する場合にも、typed exception 生成前に latch する。未知 ID だけでは contradiction を確定せず `LookupError` を維持し、一時的な lookup failure を mismatch へ読み替えない。

submission 前の検証／allocation または queue append 前に失敗し、job 未受理を証明できる場合は、`advance()` または同じ inspection owner への `request_reconciliation()` が同じ obligation を再駆動する。`failed` は診断であり completion ではない。Future は queue 受理前に slot へ保持し、queue append 直後、fallible な accounting／notify より前に `accepted` を記録する。API return や通知を失っても新 job を作らず、`recover_reconciliation_submission()` で再通知し既存 Future を回収する。adapter が未受理を証明できない場合は `acceptance_uncertain` を保持し、Future を失っていても duplicate submission を許さない。proven pre-submission の obligation は logical pending として観測し、物理 work 件数へ加えない。reconciliation redrive は initial／terminal write retry budget を消費・reset せず、cancel／shutdown／close も未完責任を消さない。非変更照合、inspection-only gate、original history unavailable の契約はそのまま維持する。

inspection worker は非変更 result の return を直接、既存の submission slot の `pending_result` へ保存する。取得後の completion helper 入口も fallible boundary なので、その呼出しより前に active job から exact result へ到達できる状態にする。Future publication 前の failure では active-job finalizer が同じ Future へその exact result を再配送し、未実行用 fallback で置き換えない。fallback は取得前の failure／未実行に限る。helper／publication の複数回の failure でも同じ slot と result を保持する。slot は exact object の canonical Future への移管、または core の検証済み取り込みと物理配送帰還まで evidence を所有する。cancelled Future は配送 channel の終了だけを表し、未移管の取得済み evidence を解放しない。core は slot、利用可能な Future publication、cache を照合し、publication Condition 内で exact source と token を最終確認して取り込む。取得済み result が残る間は新しい照合を submit せず、semantic ingestion を一度だけ行う。取得前の cancellation は物理帰還と evidence 不在を再確認してから新しい非変更照合を許す。storage の physical close／QThread 帰還は evidence ownership と別に確認する。

core の pre-admission check は actual storage acceptance を証明しない。storage が actual write を受理せず `NOT_COMMITTED / ADMISSION_CLOSED` 等の typed receipt を返した場合も、専用の unaccepted completion holder が publication、検証済み ingestion、acknowledgement まで exact result を保持する。この holder は queue job や logical reservation を持たず、その retirement は同じ operation の先行 accepted attempt の予約を変更しない。正常な rejection を holder 不在による premature retirement と分類しない。accepted attempt の holder／予約の矛盾や ingestion 前 retirement は従来どおり fail closed とする。storage 単独の typed `STORE_ID_MISMATCH` rejection は異なる actual store ID を拒否証拠として引き渡せるが、core の store binding mismatch と commit／target observation の検証は従来どおり fail closed とする。initial rejection の受領だけでは `NOT_MATERIALIZED` に進まず、保存継続終了、全 commit possibility 解消、明示的な未保存データ owner への確実な handoff を引き続き要求する。

`stop_saving()` は initial 保存継続の終了という明示 policy を記録する。fresh ID の lineage、全 submission の proven noncommit、物理責任解消、prior logical COMMIT 不在を確認できた場合のみ、`resolve_not_materialized()` が `NonMaterializedDataOwner` への確実な受領を要求する。未確認 admission、UNKNOWN、conflict、delete 後の証拠消失、照合時の不在だけでは成功しない。この recipient は未保存本文を保持し続け、終了 observation の private retention に含まれる。破棄 API は提供しない。

`inspect()` は最後に取り込んだ ticket/receipt/physical/reconciliation 状態を返す。`observe()` は storage と移管先の現在の読み取り専用観測を合成する。単調 generation の double collect で共通の安定区間を確認できなければ `PersistenceObservationUnavailable` を送出し、未知をゼロにしない。observation は結果回収、retry、authority 付与、close を実行しない。adapter の submission return を失った場合など、証拠不足の責任は BLOCKED として保持する。

独立 adapter の最終 allocation／registration／runtime leaf は、同じ保護 scope 内で core の exact ticket／snapshot／materialization と storage owner の READY／provenance／latch を再確認する。Control の事前確保した exact commit attempt は inner guard の return loss より先に受理の事実を保持し、core と adapter は同じ責任へ entered evidence／invocation を回収する。runtime bit 単独から責任解消を推定しない。ALLOCATED と未 dispatch の runner reservation は terminal state ではなく、一時 mechanical failure 後に同じ worker／handle から次の未完 stage または cleanup へ再駆動する。acceptance 不明から重複 side effect は開始しない。詳細は [adapter の final leaf／continuation](persistence-chat-execution.md#final-leaf-の受理証拠と-continuation) に記す。これは既存 ownership 契約の clarification であり、新 authority、reason、write retry／recovery policy は追加しない。

明示 rejection も canonical evidence として exact runner owner に先に保持する。rejection/completion の publication settlement より前に map owner を解放せず、失敗時は同じ fact の公開だけを再駆動する。未受理 job の settlement に未発生の runnable return を要求しない。公開済み fact の return loss は再公開を要求せず、canonical Event/map observation で owner release を進める。

action reservation は ownership であり、将来の execution authority ではない。`CALL_NOT_STARTED` の延期 allocation は factory call-start 直前に既存 canonical admission を再確認し、失効なら未呼出し reservation を settlement して既存 semantic/cleanup path へ接続する。確認や settlement の一時 failure は exact action に保持し、factory を重複実行しない。既に call-start 済みの allocation、accepted invocation、cleanup、claim 済み terminal callback は各既存責任に従い、current request の失効を理由に責任を消さない。

[ADR-0004](decisions/0004-allocation-call-start.md) により、allocation の authoritative linearization point は既存 authority owners の fresh validation と同じ保護境界で exact action に記録する `CALL_START_COMMITTED` とする。commit 前の revoke/cancel は factory=0、commit 後は exact action の準備済み factory invocation duty を exactly once で継続し、失効後の registration/dispatch/provider を禁止して exact worker cleanup/physical settlement へ進める。commit と実呼出し開始/帰還/publication は独立した機械的事実であり、allocation 成功や runtime/provider-entry authority ではない。factory と外部 API は全 authority locks の外で実行する。

runner の external rejection fact は、helper/lock/publication/error 構築より先に、拒否を確定した catch 境界で exact handle の事前確保 slot に保持する。rejection/completion publication の settlement 後に runner map owner を解放する。adapter は未 dispatch rejection も独立 action として lock 内で予約し、`reject_unstarted()` と同期 completion callback は outermost adapter unlock 後に実行する。

runner registration の map side effect と handle handoff は分離する。execution の事前確保した `ChatWorkerRegistration` は exact runner/worker/candidate を insertion 前に保持し、登録済みまたは受理不明の fact を caller return/publication loss 後も回収する。帰還済み registration frame に対する authoritative map 不在確認だけが safe registration redrive を許し、登録済みは同じ handle の resume/cleanup、受理不明は duplicate 禁止と observation responsibility 保持へ接続する。

registration/submission frame の物理帰還は、exact frame の固定長 primitive slot に runner lock/publication より先に記録する。生存中 owner と、帰還済みだが owner-clear 未完の stale token を区別し、後者だけを後続 resume/cleanup で回収する。新しく予約された frame を古い finally が解放せず、同期 runnable 帰還でも frame 帰還と completion/rejection settlement より前に map owner を消さない。受理済み invocation は一時 continuation rejection で消滅せず、同じ worker の未開始 duty を安全に再配送して provider 最大一回を維持する。詳細は [runner registration と frame return](persistence-chat-execution.md#runner-registration-と-frame-return) に記す。ADR-0004、既存 authority/retry/recovery semantics は変更しない。

frame owner の activation は guaranteed return accounting の成立後に行う。現行 adapter action／accepted invocation、runner runnable／continuation は owner publication と guard exit を同じ `try/finally` で保護し、実 lock release 後の例外でも内部 slot を owner cleanup/publication より先に記録する。ただし runnable の内部 slot は run frame 外の帰還証明ではなく、ADR-0006 の executor receipt が別途必要である。生存中 owner を回収せず、未開始と証明できる同じ action／accepted invocation duty だけを安全に再駆動する。accepted delivery の回収・次世代への接続は exact post-return receipt を待つ。call 開始済みなら重複呼出しを禁止する。状態区分と guard-exit recovery は [frame lifecycle](persistence-chat-execution.md#frame-owner-の-activation-と-guard-exit) に記す。新 authority／semantic reason／recovery policy は追加しない。

accepted runnable delivery の寿命は frame owner acquisition より前に始まる。現行 exact job/generation の事前確保 slot は control getter と owner lock/guard exit より先に entry を追跡し、owner 未取得でも内部 finally の fact を記録する。ADR-0006 では executor session、request/worker/handle、execution generation、ORIGINAL/CONTINUATION、delivery generation、exact ticket を固定し、owner 未取得 failure も外側 executor の post-return receipt で証明する。実行中 ownerless delivery を早期回収せず、receipt 受領と独立責任の解消後に exact map owner を解放する。accepted/uncertain delivery は再 submit しない。accepted invocation が残れば同じ worker/snapshot を次の canonical delivery へ保持し、古い世代の receipt を新 delivery や再利用 request ID に流用しない。registration の受理証拠と executor 帰還証拠は独立である。

callback / observation frame は accepted pool delivery frame と別の identity / generation を持つ。original の observation job と pool 専用 runnable instance を分離し、callback は delivery entry/return slot を借用・返却しない。actual entry の内部 fact と、外側 executor が証明する post-return receipt を分ける。callback getter/lock failure、cancel/shutdown、completion callback の帰還だけでは queued runnable を returned とせず、map owner と retirement barrier を維持する。duplicate receipt は exact ticket へ冪等に合流し、stale は旧 ticket に限定し、conflicting evidence は保持して fail closed とする。receipt publication/acknowledgement return loss は同じ ticket で回収し、通知不在や timeout を帰還・discard consent にしない。continuation、registration/submission frame、adapter cleanup/callback action の責任を混同しない。generation は機械的な相関だけであり、runtime/provider/storage/semantic authority は与えない。

### Owner core の矛盾 latch と publication boundary

positive な ownership／provenance／bundle／history／snapshot 矛盾は、判定 branch 内で exact な既存 attempt または ticket の `evidence_mismatch` slot を先に `True` にする。その後に typed exception を生成する。tracking 欠落時も attempt、部分 admission 時も admission が保持する exact attempt を使い、tracking と ticket は責任の継続中に同じ矛盾を保持する。新しい set／dict entry、diagnostic、exception、generation increment の成功を latch の前提にしない。`turn_evidence_mismatch()` はこの正の事実を例外生成なしで読み、core は機械的例外の後にも矛盾を認識する。通常の allocation／取得失敗だけでは slot を立てず、世代更新失敗も独立した fail-closed／redrive とする。

final ingestion の順序は authoritative source 取得 → 単体検証 → source 間照合 → required history 検証 → persistent latch 確認 → exact source token 取得 → 最終 freshness／latch 再確認 → semantic ingestion → acknowledgement／retirement である。token は holder、tracking、result、各 Future と既に公開された result の exact identity を保持する。初めて利用可能になった publication は再検証して合流できる。source の置換または既決 contradiction は修復後も拒否し、単なる observation generation の変化を矛盾にしない。

| 境界 | lock と callback の順序 |
|---|---|
| core の drive／claim／observation | owner の `RLock` → storage の `Lock`。storage の lock 内から core callback は呼ばない。 |
| source validation／token capture | storage lock →標準 Future の publication Condition。subclass の `done()`／`cancelled()`／`exception()`／`result()`／`__get_result()` を呼ばない。 |
| final write ingestion／snapshot binding | owner lock → storage lock → holder／adapter Future Condition。最新 source と latch を再検証し、全 lock を保持したまま事前計算済み owner field を代入する。clock／adapter／observer／generation 更新はこの取り込み scope の外に置く。 |
| final inspection ingestion | owner lock → inspection Future Condition。標準 publication slot と token を再確認してから semantic field を代入する。inspection は storage-held write result を持たない。 |
| result publication／Future callback | storage lock の外で `set_result()`／`set_exception()`。標準 Future は Condition を解放してから done callback を呼ぶ。callback が observation／core へ再入しても publication lock を持ち越さない。delivery callback 帰還まで exact attempt は残る。 |
| queue／SQLite／close | queue の取得 lock を解放してから storage 状態を更新する。SQLite transaction と connection close は storage owner QThread が行う。core は QThread を待たず、physical close は core drive の外から行う。 |

Future adapter の境界は標準 `concurrent.futures.Future` の publication protocol（元の Condition と Future が管理する state／result／exception slot）である。query method の override は取り込み evidence として実行しない。内部 Condition の置換、標準 protocol 外の slot mutation、callback を final ingestion の field 代入 scope に挿入する実装は、この adapter API の対象外である。実装は base query と protected result slot の読み取りでこの境界を固定し、Python の通常運用だけに再入回避を依存させない。最終 check 内で storage observation へ再入する custom accessor は旧実装で deadlock を再現し、現在は subprocess の時間制限付き回帰で accessor 非実行と正常進行を確認する。取り込み前の callback による contradiction／source replacement は最終再検証で閉じる。ADR-0001〜0003 の authority、first-winner、history provenance、物理終了条件を変更しない。

## 会話操作と切替

明示永続製品経路の[サブConversation新規作成](new-sub-conversation.md)は、READYの現在Characterと
既存navigation checkpointを確認し、C1B create・metadata open・history/render・Settings rememberを再利用する。
明示作成時に空のLIVE行を保存し、main対応表・schema・実行authority・保存ownerを追加変更しない。
Characterの通常選択はmainを維持し、サブ作成・切替を拒否した意図は自動予約しない。

明示永続製品経路の[Conversation一覧・選択](conversation-list-selection.md)は、既存Storage product readと
Startup job、Binding／Navigation／AppCloseを再利用する。exact CharacterのLIVE summaryを読み取り、
mainを識別して選択できる。表示rowからauthorityを作らず、既存metadata/history/view確認でREADYを判定する。

[製品 Conversation binding](conversation-binding.md) は既存の明示 open／切替契約を実装する optional primitive である。保存先は検証済み metadata read と受理時の exact selection token から固定し、Conversation 変更・stale load・遅延 callback で置換しない。default `MainWindow` の通常送信はlegacy pathを維持する。明示opt-inのeditor/保存送信は[製品composition](product-composition.md)に従う。

[Conversation Rename](conversation-rename.md)は一覧内の明示編集を、既存Storage queueとStartup jobへ接続する。
expected title revision・operation identity・exact Character/Conversationを検証し、確認済み結果だけを表示する。
新しい保存owner／schema／migrationは導入せず、UNKNOWNの再送禁止と既存Navigation/READY/Stop/AppCloseを維持する。

create は有効で一意な CharacterId に対する明示操作で初期 title `新しい会話`、commit 確認前に作成済みとしない。list/open は LIVE の読み取り、rename は expected title revision で競合検出、delete は後述の tombstone。title は trim 後 1～80 Unicode code points、改行・制御文字禁止、重複可。list は `updated_at_us DESC, created_at_us DESC, conversation_id ASC (binary)`。create では作成時刻を設定し、rename、Turn 追加・terminal commit では `updated_at_us = max(previous_updated_at_us, now_utc_us)` とする。open/delta/音声では変えない。時計逆行・同時刻でも Turn 順は seq、一覧は上記 tie-break を使う。履歴 load は provider/TTS/Speech/playback を開始しない。

新規 create は全列を次の初期値で明示する。空の Conversation は有効であり、create は最初の Turn を作らない。これらは caller が選ぶ default ではない。

| 列 | 新規 create の値 |
|---|---|
| `conversation_id` / `character_id` | 上位操作 owner が捕捉した ConversationId / CharacterId |
| `title` / `state` | `新しい会話` / `LIVE` |
| `revision` / `title_revision` / `next_turn_seq` | それぞれ `1` |
| `created_at_us` / `updated_at_us` | 捕捉済みの同一 `created_at_us` |
| `deleted_at_us` / `delete_op_id` / `last_rename_op_id` | それぞれ `NULL` |

上位の create 操作 owner は、最初の storage submission より前に UTC Unix epoch のマイクロ秒時刻 `created_at_us` を一度だけ捕捉し、immutable command に保持する。retry はその同じ値を使う。storage は bool を除く整数 `0 <= created_at_us <= 2^63 - 1` を検証し、再生成、現在時刻への置換、丸めをしない。失われた元の時刻を現在の wall clock や既存行の値から再構成して exact retry と呼ばない。process restart 後も元の ID、CharacterId、時刻を正確に利用できる場合だけ同じ create を照合でき、C1B は旧操作の自動再構成・再送を導入しない。

| 操作・retry | 承認済み結果（E-A1C §§9/11） |
|---|---|
| create | 同一の検証済み store で `(CREATE_CONVERSATION, ConversationId)` を logical identity とし、既存行の ConversationId、CharacterId、`created_at_us` を完全一致で照合する。一致する LIVE 行または DELETED tombstone は元 create の commit 確認であり、現在状態を別に返す。replay は一切変更せず、不一致は durable identity conflict とする。DELETED を復活させない。 |
| rename | exact owner と LIVE、expected `title_revision` を確認して更新する。同じ `last_rename_op_id` と payload は冪等成功。後続 rename 済みの古い retry は新 title を上書きせず、古い revision は `CONFLICT` / `SUPERSEDED` として終了する。別 target/payload への同一 ID 再利用は不可。 |
| delete | 同じ `delete_op_id` の確定済み tombstone は冪等成功。失敗・`UNKNOWN` は削除済みと表示しない。別 operation による DELETED への遅延変更、create retry による復活を拒否する。 |
| initial/terminal write | 上記 C1C 契約の別々の immutable identity／payload で照合する。初回 COMMIT 後にだけ別 transaction で PENDING を terminal 化する。exact replay は元 COMMIT の確認であり、異なる payload／terminal 決定、DELETED 配下への新規 write は拒否する。`UNKNOWN` は物理 settlement 後に非変更で調べる。確定した遅延 `COMMITTED` receipt は権威を保ち、delete COMMIT 後の依存 ticket は R2 で不要化する。 |

operation ID、target、payload は不変であり、同一 operation ID と異なる target/payload の組合せは整合性エラーとする（E-A1C §6）。冪等成功は対応する既存 commit の証拠がある場合に限り、古い操作の `CONFLICT` / `SUPERSEDED` を成功へ読み替えない。

create の immutable replay payload は、同一の検証済み store における `conversation_id`、`character_id`、`created_at_us` の三項目だけとする。ID／CharacterId は binary の完全一致、時刻は整数値の完全一致で照合し、trim、case folding、Unicode 正規化、時刻の許容誤差を設けない。`title`、`state`、`revision`、`title_revision`、`next_turn_seq`、`updated_at_us`、`deleted_at_us`、`delete_op_id`、`last_rename_op_id` は後続操作で変わる現在状態であり、create 比較 payload には含めない。既存行の domain validity と payload 一致は別条件で、不正・破損行を三項目の見かけ上一致だけで受理せず、recovery-required／blocked として扱う。

valid な既存 LIVE 行で三項目が一致すれば `EXACT_PRIOR_COMMIT` とし、元 create の durable commit を確認する。INSERT／UPDATE／UPSERT は行わず、初期 title、revision、title_revision、next_turn_seq、timestamp を復元・reset しない。rename、Turn append／terminalization、revision／next_turn_seq／`updated_at_us` の進行後も同じ判定で、後続の title、Turn、counter、時刻を変えない。現在 revision を過去 create commit 時の revision として報告しない。C1B の最小 receipt に title、revision、counter を含めない。現在の表示情報が必要なら別の現在状態 read で取得する。照合時点の現在状態 `LIVE` は返せるが、runtime 実行や現在 selection の authority にはならない。

valid な DELETED tombstone で三項目が一致した場合も、`EXACT_PRIOR_COMMIT` により元 create の commit を確認し、現在の観測状態 `DELETED` を同時に保持する。元 create を未 commit と判定したり、現在 DELETED を隠す成功に畳み込んだりしない。変更、再 INSERT、title 復元、復活はなく、この receipt だけで R2 ticket を処理しない。不一致は削除状態によらず durable identity conflict である。

同じ character 内の会話切替は旧 presentation を fence し、旧 exact Chat/Speech を停止・回収して新 selection revision の load だけを投影する。load 完了前は送信不可。`CharacterSession`、Runtime、LoRA を会話変更だけで交換しない。stop/fence が provider-entry に先行すれば entry 拒否、entry commit が先なら開始済み実行を協調停止・物理回収する。異なる character への切替は既存 activation architecture に従う。

startup の UNBOUND や孤立履歴でも、presentation currentness と storage admission により明示的な load、rename、delete ができる。ただし履歴操作から runtime authority は生まれない。古い非同期結果の receipt は回収し、現在の selection/generation に合わなければ投影しない。

## 削除と R2

delete 受理時に operation epoch/selection を進め、新 submit、context、dispatch、rename を fence し、対象 exact Chat/Speech を停止する。受理済み command/receipt の所有権は残す。delete transaction は全 Turn 削除、title NULL、削除時刻・operation ID・revision 更新を一体で commit し、非本文の tombstone を保持する。親 upsert、`DELETED → LIVE`、tombstone 配下の Turn write は禁止。delete 失敗や UNKNOWN では削除済みとしない。

通常 delete は Conversation 行そのものを物理削除せず、不変の ConversationId、CharacterId、`created_at_us` と DELETED 状態・tombstone metadata を保持する。title と Turn の除去は create の immutable 証拠を消さない。exact create replay による過去 commit の確認は現在 LIVE を意味せず、delete の取消しや復活も許さない。この証拠を壊す将来の purge／restore には別の明示契約を要する。任意の外部 DB 改変に耐える tamper-proof な履歴証明は主張しない。

**信頼できる delete COMMIT の確認だけ**が、その ConversationId の依存保存 ticket を `OBSOLETED_BY_DELETION` にできる。これは Turn 状態を変えず、retry を止め、不要な body/snapshot/draft 参照を解放するが、実行中 attempt と receipt は物理回収まで残す。遅延 callback は deleted data/presentation を復活させない。delete 成功前の save commit は delete により消え、delete 後の save は拒否される。

## 通常の破棄と R3

「選択した未保存データを破棄して終了」は、列挙した exact ticket/operation と payload revision/digest、許容する durable 結果の有限集合に対する明示同意である。対象の本文 preview/全文確認、保存済み部分、未保存部分、各代替結果を UI で示し、本文を同意記録やログへ複製しない。timeout や閉じる操作は同意ではない。

適用は既知の `NOT_COMMITTED`、または物理終了後に原子的な結果候補を安全に限定できる `UNKNOWN` に限る。UNKNOWN を成功/失敗に読み替えず、候補すべてへの同意が必要。initial 非保存なら Turn なし、terminal 非保存なら既存 PENDING は次回 `INTERRUPTED`、rename 非保存なら旧 title、delete 非保存なら LIVE、create の logical commit 不在が確定した場合だけ会話なし。create の `NOT_COMMITTED` は当該 attempt の新規 mutation 不在であり、`CONFIRMED` な過去 commit の破棄根拠にはならない。遅延した信頼できる COMMIT は権威を保つ。R3 consent は B1 consent へ自動転用しない。

`RESOLVED_BY_DISCARD` は論理的な retry 責任だけを終える。active transaction、command/receipt、connection/thread、既存 Chat/Speech/Playback/Session/Runtime/WAV の物理 barrier は免除しない。破損や不一致で結果集合を限定できなければ R3 では解消しない。

## Storage architecture

通常運用は専用 storage `QThread` 上の単一 SQLite connection。read/write を直列化し、GUI/Chat/TTS worker へ connection を渡さない。同一 store の多重 process 利用は lock で拒否する。SQLite backup API の一時 destination connection だけは同じ maintenance owner が管理する限定例外。DB は固定アプリ名 `PuellaPartner` の Qt `AppLocalDataLocation` 配下 `conversations/conversations.sqlite3` に置き、checkout や Irodori へ fallback しない。

既存 store の通常 writable admission は、(1) canonical target の解決、(2) 排他的 ownership 取得、(3) 通常 admission を閉じたまま完全な startup evidence 探索、(4) read-only access による既存 store の identity／format／schema／integrity／FK／domain／migration metadata と残る startup gate の完全検証、(5) reopen が必要なら検証用 connection の安全な close、(6) ownership と target binding を途切れず保持したまま**同じ既存 DB**を作成禁止の writable access で開く、(7) store identity と必要な有効設定を再検証、(8) 通常 admission 開放、の順序に限る。完全検証前に writable access を開かない。検証用接続から通常接続への reopen は許すが、二つの通常 SQLite connection を同時に保持せず、全 connection の作成・利用・close は storage owner QThread 上で行う。reopen を fresh-store 判定のやり直しにしない。ownership 喪失、対象差替え、予期しない証拠、identity 不一致、検証用 connection の close 失敗、残存 PENDING、未解決 recovery／maintenance は通常 write admission を閉じたままにする。再検査だけを原子的な対象保護とはみなさず、連続した ownership と binding を証明できなければ fail closed とする。fresh bootstrap は以下の専用契約に従う。

C1B の最小 immutable create command は `CREATE_CONVERSATION` 種別、`expected_store_id`、ConversationId、CharacterId、`created_at_us` を持つ。`expected_store_id` は wrong-store delivery を拒否する不活性な binding で、三項目の replay payload の外側で検証する。任意 title、expected revision／title_revision、Turn 情報、runtime authority は含めない。owner session／physical attempt 相関は submission 側に置き、durable command payload と分ける。不正な command／domain は mutation 前に typed に拒否し、型構築前の不正入力に架空の有効 identity を与えない。有効で一意な profile の選択は上位操作 owner の責任であり、storage は現在の UI selection や ActivationId で歴史的 create 証拠を判定しない。

### Genuine First Initialization — C1A0A2 による C1A0 の限定改訂

E-A1 で未定義だった正の bootstrap 判定を C1A0 で補正し、その fresh 境界だけを C1A0A2 で改訂する。`A` は Qt が固定アプリ名 `PuellaPartner` に対して解決した `AppLocalDataLocation` のアプリ root、`C = A/conversations`、`P = C/conversations.sqlite3` とする。`E` は canonical 会話 store に対応する、耐久的で本文を含まない bootstrap intent/control 証拠、`H = parent(A)` はその発見に使う既存の安定した control anchor とする。解決済みの `A` に `PuellaPartner` を重ねて付加せず、repository 内の代替保存先も設けない。「ここで会話保存の初期化または試行が既に始まったか」は `C` に対応する会話 store と関連 control/recovery 証拠について判定し、`A` 自体の存在を過去の会話使用とはみなさない。

自動 v1 bootstrap を `GENUINE_FIRST_INITIALIZATION / NEW_STORE_ALLOWED` として許すのは、次の**六条件すべて**が成立するときだけである。

1. canonical な `A/C/P` と `E` の control slot を filesystem を変更せず解決でき、同一性・アクセスが明確である。
2. canonical 会話 store の排他的 ownership を最初の証拠探索前に取得し、bootstrap、完全検証、必要な物理 settlement まで途切れず保持する。ownership 取得のために判定前の `A/C` を作らない。
3. 変更前の完全な探索で `C/P/E`、partial `E`、公開用一時 artifact、recovery/migration/backup/copy/過去使用の関連証拠が存在しない。既存 `A` の内容は、既知の用途・配置契約に基づき、会話保存と無関係な正当なアプリデータとしてすべて確実に分類できる。名前や拡張子だけでは分類しない。
4. 今回の exact な `E` を排他的に耐久公開し、内容・対象との対応・存在の耐久性を検証した後で初めて `A/C/P` を作成・変更する。
5. 継続して所有する同じ操作が `C` を排他的に新規作成する。`A` は既存でよく、不在なら `E` 公開後に作成する。既存 `C` の受入れ、作成競合、不確定結果は成功としない。
6. SQLite bootstrap 直前に ownership と対象の同一性、exact な今回の `E`、同じ途切れない操作が作成した `C`、`P` の不在、予期しない証拠の不在、既存 `A` 内容の無関係性を再確認する。

条件1～3は `E` 公開へ進むための候補判定であり、条件4～6の成立前に SQLite bootstrap は許されない。`P`/`C` の不在、空の `A`、marker 不在、最近のインストール、初回起動らしさは単独では許可にならない。既存 `A` が空、または既知の無関係な settings/cache/config のみを含み、`C` が不在なら、全六条件の下で fresh に進める。用途不明・分類不能な `A` の artifact は `RECOVERY_BLOCKED` とする。

#### Bootstrap intent と control slot

`E` が示すのは「この canonical 対象の会話 store bootstrap を耐久的に開始した」という事実だけである。保存・recovery の成功、ユーザー同意、実行・runtime 権限、再起動後の継続権限ではない。最低限、記録種別/format version、`bootstrap_attempt_id`、canonical target との相関、将来の `store_meta.store_id` と照合する事前割当て `store_id`、固定の作成 phase `INTENT` を含む。任意の timestamp は診断専用で、順序や権限を決めない。会話本文、title、preview、user/assistant message、本文入り SQL 値、credential、replay payload、Runtime/Activation capability を含めない。

`E` は同じ store owner が管理し、`A/C/P` が未存在でも canonical target から決定的に導出・発見できる単一 control slot に置く。最小の概念配置は既存の `H = parent(A)` にある、`C/P` 専用の `A` 外 slot であり、`E` 自身を読まなければ位置が分からない方式、最寄りの既存 ancestor によって位置が変わる方式を使わない。`H` は既存かつ使用可能でなければならず、`E` のために新しい ancestor を作らない。`H` が未存在・不明・使用不能なら `RECOVERY_BLOCKED`。公開用一時 artifact も同じ発見範囲に置き、成功後も `E` を `A` 内へ移動しない。literal なファイル名や OS API はここでは固定しない。

`E` は既存記録を上書きせず排他的に作成し、`A/C/P` の変更前に内容と存在の耐久公開を検証する。partial、zero-byte、不正形式、未知 version、対象・`store_id` の不一致は「不在」ではなく証拠である。公開失敗または耐久性不明なら `RECOVERY_BLOCKED` とし、`A/C/P` を変更せず残存 artifact を保全する。失敗した `E` を削除して fresh を再試行しない。成功後も `E` は不変の開始履歴として保持し、completion/disposition 状態へ書き換えない。対応する検証済み `P` と `E` の共存だけで未解決 incident とはしない。将来 `E` を除去するなら、代替の耐久履歴を先に確立する別途承認済み契約を要する。

#### 探索、同一操作の継続、起動時分類

探索対象は `C/P`、rollback journal、WAL/SHM、`E` と partial/一時公開 artifact、recovery directory/marker/partial marker、migration directory/manifest/backup、recovery copy/既知 backup、store metadata、既知の過去使用/control 証拠とその参照先を含む。`C/P` が不在でも `E` と関連場所を調べる。列挙・アクセス・参照先確認・相関が失敗すれば `RECOVERY_BLOCKED` とし、unknown を absent に正規化しない。探索範囲は canonical 管理領域と既知の関連場所であり、全ディスクの未知コピーの発見までは保証しない。

探索開始時に既存の `C` は空でも fresh ではなく、再起動後も同じである。例外 `CURRENT_BOOTSTRAP_CONTINUES` は、今回の操作が `C` 不在を観測し、exact な `E` を耐久公開し、自ら `C` を排他的に作成し、ownership を一度も失わず、同一性と証拠の再検査に成功した場合だけに使う。process restart、操作終了、ownership 喪失・再取得、同じ `bootstrap_attempt_id` の再読込では継続しない。

順序は **canonical location/control slot 解決 → exclusive ownership 取得 → 通常 admission 閉鎖維持 → 全証拠探索 → exact `E` の排他的耐久公開・検証 → 必要なら `A` 作成 → `C` の排他的新規作成 → ownership/identity/evidence/`P` 不在の直前再検査 → SQLite v1 bootstrap → 完全な v1 検証 → 残りの startup/admission 条件** とする。再検査だけを原子的保護とみなさない。作成競合、対象差替え、予期しない artifact、ownership 喪失、不明な race 結果は fail closed とする。

起動時分類は上記の `NEW_STORE_ALLOWED`、同一操作内だけの `CURRENT_BOOTSTRAP_CONTINUES`、`P` がある場合の `EXISTING_STORE`、欠落・partial・曖昧な証拠の調査を要する `RECOVERY_REQUIRED`、調査不能または C1A の recovery support 外の `RECOVERY_BLOCKED` に限る。`EXISTING_STORE` は利用許可ではなく無条件の起動時検査へ進む。既存 `C`、`E`、journal、recovery/migration 証拠は fresh にしない。partial/zero-byte/不正な `P` は既存 store の recovery 対象であり、自動上書きしない。

#### Crash 境界と履歴の限界

| crash 境界 | 次回起動時の扱い |
|---|---|
| `E` の耐久公開前、store/control 残存物なし | 新しい操作が全条件を独立に再評価できる。partial `E`/公開 artifact が残れば `RECOVERY_REQUIRED`、調査不能なら `RECOVERY_BLOCKED`。 |
| `E` 公開後、`C` 作成前（`A` 作成直後を含む） | `RECOVERY_REQUIRED`。`A` の有無によらず fresh 不可。 |
| `C` 作成後、`P` 作成前 | `RECOVERY_REQUIRED`。旧操作の継続権限は失効。 |
| partial `P` 作成後、schema commit 前 | `EXISTING_STORE` の recovery 経路。新規上書き不可。 |
| schema commit 後、完全検証前 | `EXISTING_STORE`。現在の store を完全検証する。 |
| v1 完全検証後 | `EXISTING_STORE`。`E` を保持し、次回も全 startup gate を通す。 |

部分的な bootstrap を成功と報告しない。`E` や partial primary/directory を自動削除・再作成せず、前 process の検証結果・所有権を復元しない。成功には schema、metadata、設定、integrity、FK、domain と残りの gate の検証が必要で、`E` や schema commit だけでは足りない。`P` が消えれば `C/E`、`C/P` が消えても `E` が prior-use 証拠となる。会話固有の artifact、control 記録、recovery/migration/copy が**すべて外部で消去**されれば、ローカル観測では過去使用と初利用を区別できず、全正条件が再成立した場合に fresh が可能となり得る。tamper-proof な履歴検知は主張せず、この限界を証拠探索の省略理由にしない。

注入した一時 root にも同じ規則を適用する。例えば既存の `H` の下に `A` を置き、`A` 不在、空の `A`、既知の無関係なデータを持つ `A`、未知の `C`、exact な同一操作の `E/C` 継続、partial/invalid `E`、公開・ownership・作成競合の失敗、各 crash 境界、`P` のみまたは `C/P` の削除、会話証拠の完全消去を検証する。テスト専用の fresh bypass は設けない。

設定は `journal_mode=DELETE`、`synchronous=EXTRA`、`foreign_keys=ON`、`busy_timeout=1000`、`secure_delete=ON`。通常 admission 前に検証する。write は明示 `BEGIN IMMEDIATE`、commit/rollback。create、initial append + seq + 履歴候補 read、terminal、rename、delete、startup recovery、migration を各 transaction とする。未知の commit は operation 種別ごとの immutable identity と比較 payload を信頼できる durable evidence に照合する。create は ConversationId、CharacterId、`created_at_us`、initial／terminal は上記 C1C の比較 payload を使用し、現在の親 revision は replay 比較しない。UNKNOWN は先行 attempt の必須物理 settlement 後に非変更で照合し、盲目的に retry しない。通常自動 retry は noncommit が確認できる BUSY/LOCKED のみ、100ms/500ms の最大二回追加。backoff は transaction や storage worker を占有せず、close／recovery gate を越えない。

Conversation create は一つの `BEGIN IMMEDIATE` transaction 内で current write admission と store binding を確認し、ConversationId で既存行を lookup する。行があれば domain を検証して immutable 三項目を比較する。exact なら無変更で prior commit を確認し、不一致なら無変更で durable identity conflict とする。行がなければ全 canonical 初期列を明示して INSERT し、その COMMIT を確認する。lookup と条件付き INSERT を別 transaction に分割せず、`INSERT OR REPLACE`、UPSERT、duplicate ID の無条件成功を使わない。create ごとに `store_meta`、`schema_migrations`、bootstrap `E` を変更せず、first Turn、history、ticket も同一 transaction に含めない。

create の `NOT_COMMITTED` は、**当該 physical attempt に新しい create mutation commit がない**と積極的に確定した場合だけ返す。実行前拒否、無変更の exact replay／conflict、BEGIN 不成立の確認、確定した rollback／noncommit が例である。これは同じ logical create が歴史上未 commit だったという意味ではなく、exact replay は `attempt_durability=NOT_COMMITTED` と `create_evidence=CONFIRMED` を同時に持つ。例外、timeout、Future cancellation、close、曖昧な connection state 一つだけから noncommit を推定しない。

この create attempt の commit／noncommit を信頼して決定できなければ `UNKNOWN` とする。成功、discard、通常 retry 許可のどれにも読み替えない。照合前に先行 attempt の必須物理 settlement を完了し、元の immutable command に対して同じ store の startup／recovery gate を通す。mutation を伴わずに durable evidence を調べ、exact row／tombstone なら元 create commit の確認、valid な異なる payload なら identity conflict、信頼できる不在なら観測時点の不在、判定不能なら UNKNOWN／recovery 責任の継続とする。不在は、あらゆる状況で歴史的 create が一度も存在しなかった証明ではない。照合結果は元の UNKNOWN receipt を書き換えず、行の一致だけから複数の physical attempt のどれが commit したかを捏造しない。

v1 schema の意味上の列・制約は次の通り（E-A1C §11）。SQL の書式は固定しない。

| table | 列・制約 |
|---|---|
| `store_meta` | `singleton` INTEGER PK = 1、`format_tag` TEXT NOT NULL = `puella-partner-conversations`、`store_id` TEXT NOT NULL UNIQUE（UUID hex）、`schema_version` INTEGER NOT NULL = 1。`PRAGMA user_version` と一致させる。 |
| `schema_migrations` | `version` INTEGER PK、`applied_at_us` INTEGER NOT NULL、`migration_sha256` TEXT NOT NULL（64 桁 hex）、`maintenance_id` TEXT（既存 store 移行時は対応 ID、新規初期化では NULL 可）。SQL/version/checksum/maintenance 対応を同じ migration transaction で確定する。 |
| `conversations` | `conversation_id` TEXT PK（UUID hex、binary 比較）、`character_id` TEXT NOT NULL（不変・binary 比較）、`title`（LIVE で必須、DELETED で NULL）、`created_at_us` INTEGER NOT NULL（不変）、`updated_at_us` INTEGER NOT NULL（created 以上）、`revision`・`title_revision`・`next_turn_seq` INTEGER NOT NULL（各 1 以上）、`deleted_at_us` INTEGER NULL、`last_rename_op_id` TEXT NULL UNIQUE、`delete_op_id` TEXT NULL UNIQUE（DELETED で必須）。CharacterProfile JSON への FK は設けない。 |
| `turns` | `turn_id` TEXT PK（UUID hex）、`conversation_id` TEXT NOT NULL（FK `ON DELETE CASCADE`）、`turn_seq` INTEGER NOT NULL（1 以上）、`status` TEXT NOT NULL（規定六状態）、`user_text` TEXT NOT NULL（全文・不変）、`user_utf8_bytes` INTEGER NOT NULL（正）、`assistant_text` と `assistant_utf8_bytes`（SUCCEEDED のみ非 NULL、後者は正）、`accepted_at_us` INTEGER NOT NULL、`terminal_at_us` と `terminal_op_id`（terminal のみ非 NULL、後者は UNIQUE）、`reason_code`（非成功 terminal で必須）、`context_policy_version` TEXT NOT NULL、`persona_sha256` TEXT NOT NULL、`context_sha256` TEXT NULL。 |

`UNIQUE(conversation_id, turn_seq)` を設ける。PENDING では assistant・terminal・reason が NULL。SUCCEEDED では非空 assistant と terminal 情報が必須で reason は NULL。非成功 terminal では assistant は NULL、terminal 情報と上記の状態別 `reason_code` 表に合う reason が必須。v1 の persistence / schema validation は未知 code、別状態の code、PENDING / SUCCEEDED の非 NULL reason、非成功 terminal の NULL reason を拒否する。所属・seq・user 本文と terminal の意味は delete 以外で変更しない。Repository は byte 数・digest を検証する。LIVE の CharacterId 変更、`DELETED → LIVE`、tombstone 配下の Turn INSERT/UPDATE は transaction 条件と trigger で拒否する。意味を持つ index は CharacterId 別 LIVE 一覧、会話内 seq UNIQUE、SUCCEEDED の降順 seq partial index、PENDING recovery partial index。未知・metadata 欠落 DB を空 store として上書きしない。

C1B の Conversation-create と C1C-I／C1C-T の Turn write は v1 schema を変更しない。既存の不変な ConversationId、CharacterId、`created_at_us` は通常 tombstone にも残り、create 照合に足りる。Turn の既存 ID／terminal_op_id／seq／nullable digest と Conversation revision で Turn write を表せる。`create_op_id`、`initial_op_id`、別の terminal operation ID、persisted receipt／history／snapshot_revision table・column、operation ledger、provenance-binding column／operation、persisted physical attempt ID を追加しない。DDL、schema version、migration checksum は変更しない。元履歴入力を揮発性の owned result とし、process death 後に provider を再開せず、terminal transaction が digest を保存することがこの判断の前提である。

conversation `revision` は初回 append/seq 割当、terminal、delete、起動時 PENDING recovery の transaction で更新し、rename は expected `title_revision` を照合して title・title revision と conversation revision を更新する。（E-A1C §§9/11/13）

ticket は論理責任、attempt は物理実行、receipt はその結果。ticket の再試行でも attempt は重複実行せず、論理解消後も未回収 attempt があれば physical unsettled。repository revision は session 内の単調 serial であり再起動を越える authority ではない。履歴 read は seq の keyset pagination で最大 100 Turn/page。context は成功候補 metadata を最大 12 件取得してから本文を読む。

C1B の各 concrete storage submission は、transient な `(owner_session_id, attempt_id)` で queue、実行、結果保持、配送、物理 retirement を相関する。同じ logical create の retry は新しい attempt ID を得るが、同じ owned result の再配送は同じ attempt のままである。この ID を create の idempotency 証拠として DB に永続化しない。admission と attempt 登録を close と順序付け、受理済み責任は Future cancellation、caller の参照破棄、UI selection 変更で消えない。先行 attempt が未解決・未回収の間、同じ logical create の重複 physical write を並行させない。

create の結果は次の独立した意味を保つ。enum／class 名の正確な綴りは実装選択でも、意味を一つの成功／失敗 status に潰さない。

| 次元 | 値と意味 |
|---|---|
| `attempt_durability` | 今回の新規 create mutation の `COMMITTED` / `NOT_COMMITTED` / `UNKNOWN` |
| `create_evidence` | 元 create の `CONFIRMED` / `ABSENT_AT_OBSERVATION` / `IDENTITY_CONFLICT` / `UNDETERMINED` |
| `interpretation` | `NEW_COMMIT` / `EXACT_PRIOR_COMMIT` / `CONFLICT` / `REJECTED` / `UNRESOLVED` / `ABSENCE_CONFIRMED` |
| `observed_state` | 信頼できる観測時点の `LIVE` / `DELETED` / `ABSENT` / `NOT_OBSERVED` |
| reason と write stage | typed な分類と到達段階。physical delivery／retirement とは独立 |

| create の結果例 | attempt | create evidence | interpretation | observed state |
|---|---|---|---|---|
| 新規 create | `COMMITTED` | `CONFIRMED` | `NEW_COMMIT` | `LIVE` |
| exact LIVE replay | `NOT_COMMITTED` | `CONFIRMED` | `EXACT_PRIOR_COMMIT` | `LIVE` |
| exact DELETED replay | `NOT_COMMITTED` | `CONFIRMED` | `EXACT_PRIOR_COMMIT` | `DELETED` |
| immutable payload conflict | `NOT_COMMITTED` | `IDENTITY_CONFLICT` | `CONFLICT` | 観測した `LIVE` または `DELETED` |
| admission rejection | `NOT_COMMITTED` | `UNDETERMINED` | `REJECTED` | `NOT_OBSERVED` |
| commit 判定不能 | `UNKNOWN` | `UNDETERMINED` | `UNRESOLVED` | `NOT_OBSERVED` |
| 信頼できる非変更照合で不在 | `NOT_COMMITTED` | `ABSENT_AT_OBSERVATION` | `ABSENCE_CONFIRMED` | `ABSENT` |

最小の immutable create receipt は command kind、logical create identity、expected store identity、実際に検証・観測できた actual store identity、owner session／physical attempt correlation、exact な ConversationId／CharacterId／`created_at_us`、上表の四次元、typed reason／classification、最大 write stage を持つ。未観測の actual store identity／current state を expected 値で埋めない。`observed_state` は信頼できる観測時点の `LIVE`／`DELETED`／`ABSENT`／`NOT_OBSERVED` を報告できるが、配送時点の LIVE を保証しない。C1B の最小 create receipt に title、Turn 本文、history、revision、title_revision、next_turn_seq／counter、persistence-ticket state、runtime authority を含めない。現在の表示・状態情報が必要なら別の現在状態 read で取得し、現在 revision を歴史的 create revision として表さない。変化し得る状態は immutable な create 証拠ではない。receipt は durable DB 事実を報告する値で、receipt 自体を SQLite に保存する必要はなく、喪失時は durable create 証拠から再照合できる。

C1B の typed reason／classification は少なくとも invalid command/domain、admission closed/not ready、store identity mismatch、exact replay、durable identity conflict、proven noncommit の SQLite failure、commit determination unknown、recovery required、recovery blocked、result-delivery failure、physical-settlement failure を区別する。exact replay は prior-commit 確認の成功であり、failure ではない。store identity mismatch は row の immutable payload conflict と分け、identity conflict だけから DB corruption を断定しない。raw exception や SQLite error message、`StartResult.detail` の文字列解析を correctness 契約にしない。

write stage は最大到達点として `ADMISSION`（受付・登録）、`PRECHECK`（command／store binding）、`TRANSACTION_ACTIVE`（BEGIN 成立）、`MUTATION_APPLIED`（新規 INSERT、未 commit）、`COMMIT_ATTEMPTED`（新規 mutation の COMMIT 呼出し）、`COMMIT_CONFIRMED`（その COMMIT 成功確認）を区別する。名前は実装選択でも境界は固定する。stage 単独では rollback 完了、durable 成功、配送、物理 retirement を証明しない。exact replay に新しい mutation の `COMMIT_CONFIRMED` を付けない。result-held／delivery／retirement は別の physical lifecycle で追跡する。

durable DB result、receipt delivery、physical attempt retirement、persistence-ticket の論理解消はそれぞれ別の事実である。`COMMITTED` は Future／callback delivery 前にも成立し、delivery failure は DB failure に変換しない。owner 管理の completion holder が結果を確実な引渡しまで保持し、cancel 可能な Future だけを唯一の結果 owner にしない。配送処理の帰還と receipt 責任の確実な引渡しを確認するまで配送済みとしない。callback が失敗しても引渡し済みの信頼できる receipt は保持し、未回収 callback／handoff／SQLite resource があれば attempt retirement を偽装しない。

| close 開始時の create/write 境界 | 処理 |
|---|---|
| admission 前 | typed admission-closed で拒否し、新しい mutation を始めない。 |
| 受理済み・未実行 | 通常 close は既に受理した FIFO work を drain する。Future cancellation だけで責任を除去しない。 |
| transaction active | 同じ owner が通常実行または必要な rollback／物理 settlement を完了する。close は durable result を書き換えない。 |
| COMMIT confirmed・delivery pending | `COMMITTED` を保持して結果引渡しと物理 accounting を終え、二度目の create mutation を始めない。 |

recovery incident が未開始の business work を禁じる場合は、新規 mutation を始めず typed unexecuted completion で回収する。既に active な transaction は B1-F1 の必須 settlement／finalization を行い、incident 後に成功を目的とする新たな business transaction を始めない。connection close 失敗時の owner 保持、同じ QThread での再駆動、thread の物理帰還確認を維持する。この storage close 契約は R3 consent、persistence-ticket 解消、アプリ全体の shutdown policy を実装しない。

## B1 — ABANDONED_TO_RECOVERY

integrity 破損で結果が unbounded/`UNTRUSTED` のときの、退出 session に限る論理 persistence-ticket 結果である。Turn 状態でも `COMMITTED` / `NOT_COMMITTED` でもない。durable `UNKNOWN` のまま、保存・削除・rename・create 成功を主張しない。Chat/context/provider を再開する許可や再送 queue にもしない。incident を認識したら通常 storage/Chat admission と危険な retry を閉じ、未開始 command は記録された cancel completion で回収する。

別の明示 consent は store/session/shutdown generation、incident、exact ticket/operation/target、payload revision/digest、結果不明と marker failure fallback の受諾範囲を固定する。本文は UI で確認可能にし、記録には写さない。consent 拒否でも必須の物理回収は続けるが ticket/payload を保持し終了を解禁しない。

本文を含まない recovery marker を app-data の `conversations/recovery/<incident_id>/` に置く。形式、世代/checksum、incident/session/store identity と信頼分類、reason、exact ID と digest、既知 artifact inventory、maintenance 関連、事前 inspection 要求だけを記録する。title、preview、SQL parameter、raw exception、credential、replay payload は含めない。完全な durable publication と検証後だけ `PUBLISHED`。失敗・保証不明なら `FALLBACK_REQUIRED` と表示し、明示的な fallback 同意がある場合だけ後続条件へ進む。marker の存在だけでは consent や handoff 完了を証明しない。

owner は attempt/receipt/transaction/connection/thread と marker I/O を物理的に回収する。生存する coordinator が exact consent と late evidence、新たな義務を再照合してから ticket を確定する。信頼できる delete/operation COMMIT があれば R2/通常成功を優先し、bounded UNKNOWN の R3 は別の対応 consent がある場合だけ使う。遅延 initial COMMIT が新 terminal 義務を生めば新しい exact 範囲が必要。payload 解放は consent、全物理回収、marker/fallback、ticket 確定後。旧 payload を restart/replay 用に保持・再構成しない。

## B1-F1 必須の物理 settlement

**MANDATORY PHYSICAL SETTLEMENT** は、受理済み SQLite 処理を既存 owner が安全な物理終端まで回収する責任。**OPTIONAL RECOVERY MUTATION** は追加の検査・repair・cleanup・restore で、別の保全・recovery 許可を要する。C3 の有効な 62.1～62.7 は次の通り。

1. **62.1** 必須 settlement は、copy 未取得の処理前 primary/journal 像の保持に優先する。
2. **62.2** 証拠保全のために active transaction/SQLite owner を生かし続けない。
3. **62.3** 必要な rollback、進行中 commit finalization、statement/handle 回収、lock release、connection close に伴う SQLite-owned primary/journal 変更・削除は任意 cleanup ではない。
4. **62.4** 任意の repair、salvage、restore、cleanup は該当する保全・recovery 許可まで禁止する。
5. **62.5** 保全の対象は安全に取得済みの整合 copy、settlement 後の残存 artifact、その settlement に消費されない既存 maintenance/recovery/診断証拠。未取得の過去像を保全済みと主張しない。
6. **62.6** copy の取得失敗は必須 settlement の延期・省略・完了偽装を許さず、copy 成功を前提条件にしない。
7. **62.7** settlement が未完了なら `ABANDONED_TO_RECOVERY` 確定、B1 payload 解放、storage-settled、safe exit は不可。

未実行の新たな業務 write、abandoned operation 再実行、成功目的の新 commit はこの例外に含まれない。settlement 後も VACUUM、journal-mode conversion、artifact 手動削除、repair、salvage、restore、primary 上書き/切詰め、migration backup cleanup、対応関係を壊す move/rename を勝手に行わない。処理前 copy を安全に作れるなら保持するが、primary と journal を別時点で写しただけで整合 copy としない。marker の早期公開は最終 settlement の証明ではない。settlement 中 crash は safe shutdown でなく、次回 process の新 SQLite access へこの例外を持ち越さない。

## 起動時 recovery

既存 store は marker の有無に関係なく、通常 storage mutation/Chat admission 前に検査する。単独 ownership を取り、primary、rollback journal/WAL 等、recovery marker、migration manifest/backup/copy に加え、上記の `E` と partial/一時公開 artifact を、`C/P` が不在でも **潜在的に変更を起こす SQLite access より先に**発見する。任意の recovery access が証拠を消費し得るなら、影響する整合した集合を事前に保全し、できなければ `RECOVERY_BLOCKED` のまま延期する。曖昧な primary 欠落を新規 DB 作成へ置き換えない。`E` は B1 recovery marker でも migration `COMPLETE` でもなく、保存成功・実行権限・旧 payload replay を与えない。marker 不在や構造上の健全性から歴史的な abandoned operation の結果を推定しない。

identity/format、完全な `integrity_check`、`foreign_key_check`、schema の table/column/index/trigger、user/schema version、migration checksum、Turn 状態・NULL・seq・next_seq・byte 数、title/deleted/tombstone domain を検証する。利用可能な store の残存 `PENDING` だけを `INTERRUPTED` / `unclean_exit` に transaction で移す。書けなければ admission は閉じる。旧 ticket/payload の replay、provider/TTS 再実行、Activation/Session/Runtime authority の復元は行わない。解決済み incident は本文なしの resolution generation で閉じ、失敗すれば blocked。利用可能な現在状態は、失われた歴史的 outcome の証明ではない。

C1AXのtyped failure/stageはADR-0007の後続実装に追加した。C1Bとticket coreは非READYをfail closedとし、`StartResult.detail`はparseしない。上記の一般B1 startup mutationは未実装であり、今回許可したのは検証済み凍結payloadの歴史的復旧と、明示断念済みの元PENDINGだけの次回起動中断である。C1Cのinspection-onlyは非変更照合専用のまま。限定writeは別ADR-0007の独立RECOVERY admissionに従う。

## R5 migration composition

以下の一般契約の再試行条件は[限定v2のphase表](long-character-prompt-v2.md#限定-r5)で限定する。source検出だけでの再migrationは許可しない。

recovery incident と migration maintenance は独立する。app-data の `conversations/maintenance/<maintenance_id>/` に、source store/backup identity、schema versions、ordered SQL/checksum、phase、検証・cleanup 状態を世代/checksum 付き manifest で保存する。`PREPARING`、`BACKUP_READY`、`COMMITTED_UNVERIFIED`、`VERIFIED_CLEANUP_PENDING`、`COMPLETE`、`MAINTENANCE_BLOCKED` を区別し、target schema version だけで通常 admission を開かない。backup は同じ maintenance owner の限定 connection で作成・検証・close し、最後の検証済み copy を retry で上書きしない。commit UNKNOWN は DB の maintenance ID/checksum を照合してから進める。

R5 の順序（E-A1C §14）は、(1) source store identity/schema/整合性確認、(2) source/target version、ordered migration SQL/checksum、backup ID/path、phase を含む manifest の durable `PREPARING` 公開、(3) 同じ maintenance owner の一時 destination connection と SQLite backup API による新規 path の coherent backup 作成、source 対応・schema・quick_check・FK・domain 検証、connection close と checksum 確定、(4) durable `BACKUP_READY` 公開、(5) immutable migration SQL と metadata の一 transaction、(6) DB 内 maintenance ID/checksum/version による commit 確認、(7) primary close/reopen と post-migration 検証、(8) durable `VERIFIED_CLEANUP_PENDING`、(9) 許可された backup/partial copy cleanup と不在確認、(10) durable `COMPLETE` 公開である。`PREPARING` 前、または検証・close 済み backup と `BACKUP_READY` の耐久確定前に migration SQL を始めない。manifest は旧検証済み世代を保持して新世代を耐久公開し、partial/未知記録を有効扱いしない。新しい copy が必要なら別 ID/path を使う。

再起動では `PREPARING` の primary 未変更と partial copy、`BACKUP_READY` の DB 側 migration 記録を照合する。source が確認できれば検証済み backup を維持して同じ migration を retry できる。target と正しい maintenance ID/checksum が確認できれば SQL 再実行をせず `COMMITTED_UNVERIFIED` として検証へ進む。`UNKNOWN` は調査が先で、調査不能なら blocked。検証は store/format、target table/column/index/trigger、schema/user version、migration sequence/checksum/maintenance ID、quick_check・FK、Turn 状態/NULL/seq/next_seq、tombstone、title/deleted、byte 数の domain を含む。`VERIFIED_CLEANUP_PENDING` の再開では必要な再検証後に cleanup を retry する。copy が既に不在なら durable 検証記録と primary 再検証から不在を確認し、検証記録なしの欠落を成功と推測しない。primary を自動 overwrite-restore しない。保守が物理回収済みで再開可能な durable 証拠を残せる場合のみ、通常 admission を閉じたまま次回へ延期して終了できる。失敗は `MAINTENANCE_BLOCKED` として最後の phase/証拠を保持し、ユーザーに保守状態を示す。

general integrity quarantine は任意の migration SQL retry と破壊的 backup cleanup を止める。ただし既に active な migration を含む SQLite transaction は必須の物理 settlement を行う。対象外の backup は守る。B1 consent は migration `COMPLETE` を与えない。general recovery の証拠処分が可能になった後も、R5 の post-migration schema/domain/整合検証、許可された backup cleanup、不在確認、`COMPLETE` 公開が独立に必要。未完了なら maintenance-blocked または既定の durable deferral とし、通常 admission は閉じる。

会話本文を含む migration backup や recovery copy は、保存した時点で処分責任を生む。未解決の本文入り copy を残したまま通常 admission を再開しない。未解決 incident 中は証拠と対応関係を保護し、後の削除は検証済み recovery disposition と、その copy の cleanup を明示的に許可する policy の下で行う（E-A1C2「R5 evidence and cleanup priority」）。B1 の終了同意は migration/recovery copy の任意削除を許可しない。通常の会話本文は規定のローカル SQLite に平文保存し、marker・ログ metadata へ複製しない。アプリの削除保証は管理下の内容に限り、OS backup、外部 copy、媒体の安全消去、provider 側削除を保証しない。（E-A1C §17、E-A1C2、E-A1C3）

## 終了

shutdown latch は新 submission/会話操作/通常 read-write admission を閉じる。未終端 materialized Turn は `INTERRUPTED` を claim し、既決 terminal は維持し、TurnId のない held request は準備 `NOT_MATERIALIZED` として入力の所有責任を保持・引渡しする。initial COMMIT 未確認の ticket も追跡を続け、late COMMIT が判明すれば同じ winner の terminal 保存義務へ接続する。受理済み保存責任の照合・許可された retry は続ける。delete・同意処理は R2/R3/B1 の後続実装がそれぞれの契約を満たした場合に限る。

storage-settled には全 ticket の定義済み論理結果、未開始/実行中 command と全 attempt/receipt の回収、transaction/commit/rollback 終了、全 connection の owner による安全な close、marker/evidence I/O の完了、storage QThread の物理終了、新しい義務が生まれないことが必要。`finished` signal、queue 空、timeout、consent、marker のいずれも単独では足りない。

storage-settled はアプリ全体の barrier の一つにすぎない。`AppCloseCoordinator` は quit 直前に Chat、Speech、Playback、CharacterSession、Runtime、worker、WAV/source release の全 owner を再確認する。[ADR-0006](decisions/0006-executor-owned-physical-return.md) の executor 未帰還 ticket、receipt handoff、observer/pool/runnable cleanup と generation も接続済みである。close-job の thread 帰還と chat delivery の executor receipt は互いを代替しない。論理 ticket 結果を未解決の物理所有権の代わりに使わない。

optional registrationのInput/Binding/Bridge observationとgenerationも同じbarrierへ合成する。
shutdown開始時にcallback-free latchを揃え、accepted held、draft、未保存本文recipient、未受領ack、
停止配送/preparation/callback/render/loadの責任を保持する。移管やlogical cancelからsafe exitを
推定しない。draft/ack/retentionだけではtimerを回さず、実行可能な必須回収は再駆動する。
late obligationとprovisional quit callback後の更新を再確認する。未承認の正常終了時のdiscard/
追加保存/recovery policyを導入せず、未保存責任が残ればBLOCKEDを維持する。
具体APIと検証は [persistence shutdown](persistence-shutdown.md#inputの最終barrier) を参照する。

### Ticket core が公開する typed observation

次は optional storage-integrated AppClose participant が読む最小の observation 契約である。core は関係する storage owner・handoff 先の観測を合成し、本文、SQL、raw exception を公開せず、同じ observation generation に対する整合した値を返す。取得失敗・不明値をゼロ/完了へ正規化しない。adapter の実行責任と participant の close-job／通知責任も [独立の aggregate](persistence-shutdown.md) として合成し、default application には注入しない。

| Field | 型と意味 |
|---|---|
| `new_admission_closed` | bool。新しい user intent の受理と durable preparation が閉じ、reentrant callback でも開かない。既存 obligation の完了許可とは別。 |
| `unresolved_logical_tickets` | 非負件数。terminal 保存、不在証明、明示的な解決を待つ logical ticket。`BLOCKED` も含む。 |
| `pending_physical_work` | 非負件数。未開始/実行中 job、admission rollback、transaction/attempt、delivery callback、retirement 等の未回収責任。queue 長や Future 状態だけで算出しない。 |
| `pending_handoffs` | 非負件数。receipt/history、frozen command、unsaved-data 等の受領未確認の移管責任。 |
| `pending_private_retention` | 非負件数。UNKNOWN captured history と、未解消責任のために保持する private payload／unsaved data。non-materialized-data owner に移管しただけで全体から消さない。 |
| `retry_or_reconciliation_pending` | bool。許可された retry timer、非変更照合、その結果の取り込み等が残っている。 |
| `storage_physically_closed` | bool。全 connection の owner-thread close、exclusive owner release、storage QThread の物理帰還が確認済み。logical outcome や `finished` signal だけでは true にしない。 |
| `obligation_generation` | session 内の単調な世代値。新義務、late evidence、handoff、各完了/閉鎖観測など barrier を変える更新で進め、古い終了判定を失効させる。不活性な相関値であり authority ではない。 |

通常の shutdown は次の順序を守る。

1. 新規 user admission を閉じ、shutdown と exact runtime stop/fence を確立する。
2. 既存 ticket の semantic payload と保存責任を保持したまま、許可された write／retry／照合／handoff を完了させる。必要な義務の登録前に storage の physical close を開始して terminal submission を締め出さない。
3. late evidence を取り込み、新たな terminal 義務や移管先責任を observation/generation に反映する。再び義務が増えれば完了処理へ戻る。
4. 新しい保存義務が生まれないことを確認して storage physical close を完了させる。close が生成する最終 completion/handoff も回収する。
5. quit 直前に最新 generation と全 barrier を再確認する。新 admission は閉鎖、logical/physical/handoff/private-retention 件数は全てゼロ、retry/照合なし、storage physical close 済み、かつ既存の全 runtime owner が終了済みであることを要する。queued quit 前の snapshot だけでは終了しない。

generation の比較だけでは安全を証明せず、owner の predicate を再評価して notification/再入 race を閉じる。逆に物理終了しても logical ticket が残れば storage-settled ではない。incident/UNKNOWN の必須 settlement では、非変更照合の前提として logical resolution より先に元 connection/owner を close することがある。この場合も責任を保持して再観測し、通常 shutdown が完了したとはしない。

R3/B1 が未実装の段階では、retry 不可・枯渇、解消できない UNKNOWN、inspection-only PENDING、handoff/physical close の失敗等で安全に `BLOCKED` のままとなる場合がある。timeout、close 操作、cancelled Future、marker の存在を未実装の discard/abandonment の代わりにしない。BLOCKED 中も実行可能な必須物理回収は続ける。

## 本書が固定しないもの

class/module の配置、正確な UI 文言、OS 固有の durable publication 手段、個々の race-test 関数名、内部 helper 名は、別途承認されなければ実装選択である。全 race matrix を逐語転載しないが、上記の順序・結果・数値・状態・物理境界を満たすテストで検証する。

C1C Turn write の identity、payload、seq／revision、snapshot、receipt、物理照合は本書の C1C 節で確定し、C1C-I → C1C-T の順に実装済みである。本書と ADR-0003 が固定した volatile persistence owner core は実装済みで、R1、provider/UI wiringは明示opt-in製品compositionで接続済みである。storage-integrated AppClose は optional participant として実装し、default 通常送信への保存統合とは区別する。R2/R3/B1/R5 は独立 slice とし、C1AX は B1/R5 具体実装前に行う。

ticket の具象 API/class 配置、non-materialized-data owner の UI/service への配置、typed failure/observation の具象型と通知手段は実装時に定める。inspection-only からの same-session terminalization／limited write recovery は採用せず、導入するなら別 ADR が必要である。これらの未決事項を、既存の正の一意 seq、provider-entry 前の PENDING COMMIT、terminal の一回限りの意味、v1 reason domain、immutable snapshot、物理所有権の緩和に使わない。

S5は[S4固定計画を使う限定実API試験の準備](s5-api-trial.md)を追加する。既定の実通信gateと旧source/issuerはCLOSEDを維持する。
