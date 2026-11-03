# S9 Irodori Worker接続基盤（オフライン）

2026-11-03。基準main: `766161376bf4c079c6e74069866e966e48b6d8db`。
開発方針2026-11-02、採用済み製品仕様補遺、PUELLA-S0-20261102、S8を基準とする。
実Irodori・GPU・API・資格情報を使う試験ではない。

## 通常GUIからの確認

通常入口は `python -m app.normal` のまま。音声は既定無効、接続方式はS8のFake確認音。
音声を無効化して資源終了を確認すると、「Irodori Worker模擬（実モデルなし）」へ切り替えられる。
`synthetic-a / synthetic-b` はFake processの識別子であり、配布モデル名やdownload指示ではない。
明示有効化で準備を開始し、protocol確認・preload・character claimを終えてからREADYを表示する。
同一キャラクターは準備を再利用し、別キャラクターでは旧processの帰還後に新しいclaimを作る。
モデル選択の変更も、無効化と旧process/I/Oの帰還後にのみ行う。
接続方式・模擬モデル・音声許可を保存しない。再起動時はFake確認音・無効へ戻る。

今回も鳴るのは短いPCM確認音であり、人の声や実Irodoriの合成音声ではない。
接続方式の選択だけではprocessを起動しない。実TTSを選ぶGUI/CLI項目や環境変数による解除はない。
LLM・保存の責任と、有料APIの同意・失効処理は変更しない。

## 再利用判断

| 対象 | 判断 |
| --- | --- |
| `irodori_tts/local_worker.py` | sourceをread-onlyで確認。JSONL protocol v4のrequest/reply形式を新adapterで使用。module importは行わない |
| `irodori_worker_settings.normalize_settings/normalize_payload` | runtime不要の型・有限値・参照設定正規化を再利用 |
| S8 AudioPipeline / 下位AudioPlayer / WAV検査 | 発話抽出・順序・DRAIN・後着破棄・clip枠・WAV所有・再生・DB終了barrierを維持して拡張 |
| 旧TtsService / NativeTtsProcess / NativeResources | 旧exact認可・Owner・lease・Job帰還へ結合しているため、全体を移植しない。旧コードとgateは維持 |
| 既存smoke Fake Worker | protocolの参考。claim固定・mode・参照revisionの差があるため、今回の検証peerとして丸ごとは採用しない |

確認したupstream LocalWorkerのSHA256:
`88b666e1ed7cad5c3a6e5e4eef4eca30bace1a3ead0594c8c2efde9907d521c8`。
LocalWorkerはtop-levelでVoiceEngine、さらにruntime依存をimportする。
VoiceEngine.loadはdownload・cuda/bf16・Runtime生成へ到達し得るため、protocol調査でも実moduleをimportしない。

## protocolと責任

`app/normal/tts_worker.py` のWorkerSynthesizerは構築時に無資源で、S8の単一Python workerだけが操作する。
既定のreal peer factoryは起動前に常時CLOSEDとして拒否する。
明示offline factoryだけが、固定first-party `fake_tts_worker.py` を既存Pythonの
`-I -S -B -u`、最小system環境、Windowsでは非表示processで起動する。
実モデル・参照音声を自動探索せず、既存キーやprivate環境変数を子へ継承しない。

- `preload` でprotocol version、必要capabilities、READY、runtime generation、explicit modeを照合する。
- `claim_character` はruntime generationと新しいcharacter sessionへ固定する。
- 単一参照の設定を指定した場合は `prepare_voice` でhandle/revisionを取得する。参照なしでは `no_ref:true` を使う。
- `generate` はrequest ID、runtime/session、参照handle/revision、要求したoutput pathを照合する。
- Workerに存在しないcancel/model-switch RPCは作らない。設定・キャラクター切替は旧peer終了後の再準備で扱う。

実WorkerのCLI起動はモデルロードではない。READYはpreload中のengine.load帰還後に返る。
explicit claimはworker lifetime中、別session/voiceへ変更できない。
base model/deviceをrequestの架空fieldで切り替えない。実起動構成の選択は将来の許可済みfactory側の責任となる。

## 取消・世代・終了

S8へoptional `prepare_cancellable / generate_cancellable` seamを追加した。
GUIは取消Eventを設定するだけで、workerのI/Oやjoin、Qtを別threadから操作しない。
準備要求はcharacter・設定revision・worker・epochを固定し、exact ticketが現在も有効な時だけREADYを採用する。
取消済みでも、処理帰還まではpending準備を追跡する。

adapterのgenerateがreturn/raiseする時は、対応するwriterが帰還していることを必須にする。
取消・timeout後に書込み中WAVの所有を先に解放しない。
Fake transportでは必要なら固定Fake processを停止し、exitとpipe/reader/writer帰還を確認してから戻る。
この限定Fakeの停止方法を、実Nativeや実GPUの帰還証明として採用しない。
READYを失った場合はcoreへ先に通知し、古い発話を再送せず、次の新しい操作だけを準備し直す。

通常の新発話DB commitによるDRAINと、新clip検査後の旧音声取消はS8のまま。
明示Stop、切替、復帰、終了は全取消し、音声故障で成功本文・保存を失わせない。
設定交換はdisabled、idle、非busy、物理終了確認済みの場合だけ許可する。
新factoryを未帰還の旧workerと重ねて起動しない。

終了成功はshutdown ACKだけではなく、processと全I/Oの帰還を意味する。
実Workerのclose_failed後はlaneが終了し、再shutdownを正常ACKで上書きできない。
同じpeerへの再確認は実帰還だけに限定し、失敗履歴を保持する。
音声終了UNKNOWNならGUIとDB所有を保持し、正常終了扱いにしない。

## 検証記録

対象: `tests/test_s9_tts_worker.py`、`test_s9_audio.py`、`test_s9_integration.py`。
S9対象54件PASS（worker33・audio16・通常GUI統合5）。
S8の全49件を含む最終対象103件を再検証してPASS。
Astra / Very High指定の別コンテキスト独立レビューはGO、残るblocking findingは0。
関連回帰は342件PASS、追加回帰10件と合わせ重複を除く352件がPASSした。
通常GUI統合はoffscreen Qtと実際の固定Fake子process、注入playerで行い、
モデル/character切替前の旧process帰還、本文保存、restartでの音声既定無効も確認した。
実デバイス再生の再試験は行っていない。

独立レビューの参照前処理findingを、主担当の追加回帰（修正前5 FAIL/1 PASS）で再現した。
settings由来の前処理とreference側の前処理をpeer作成前に検証・統合し、
prepare/generateの同一reference revisionへ固定して解消した。
キャッシュ再取得では新handleにcache_hit=True/Falseの両方があり得る上流仕様を確認し、
runtime・reference_revision・cachedによる相関を維持する。正規fallbackと不一致拒否を追加検証した。
cache_hitだけで要求handle一致を強制する案はprotocolと整合しないため採用しない。

途中の試験setupではbasetemp親未作成、環境stubの共有osへの作用を修正した。
モデル切替のGUI試験は、process帰還に加えGUI側のclosed通知処理が済むまで待つ形へ修正した。
製品timeoutや許可境界を緩めて成功扱いにしたものではない。
Fake成功は実Irodori、GPU、Native Job、ABI、音響品質の証明ではない。
base claimと単一参照が今回の接続範囲で、LoRA実接続・実launch factoryは未接続のままである。

## 残る旧Native課題と限定実TTS試験の条件

[旧Windows境界の記録](personal-local-windows-offline.md)では、関連runが21 PASS/1 FAIL、
Native cleanup単独もACTIVE前のworker_lost/process_start_timeoutで失敗している。
source revoked=False、原因UNKNOWN、verification未生成で、正常revoke cleanup回帰は未到達のためREADY保留である。
[準備済み起動の記録](real-tts-prepared-startup.md)にも隔離tokenのNamed Pipe client error 5とUNKNOWNが残る。
今回のprotocol/Fake成功で、これらを解決済みへ変更しない。

限定実TTS試験には、少なくとも次の別判断・明示承認が必要。

1. 実行SHA、実Worker/モデル/codec等の対象、ロード構成、settings、参照音声と権利・許諾を固定する。
2. 新通常経路の実launch factoryと、実process tree/Job・pipe・writer・GPU資源の帰還条件をレビューする。
   現在のreal factoryを設定だけで解除することはできず、実起動の差分・オフライン検証・独立レビューが必要。
3. downloadを伴わない事前配置、ネットワーク方針、GPU/VRAM、回数・文章・時間・出力先・再生有無を決める。
   依存導入・driver/runtime変更・モデル複製は今回承認されていない。
4. READY失敗、取消未帰還、保存/再生異常、UNKNOWN時の停止条件と、追加試行禁止の扱いを固定する。

Irodori/upstream read-only、RealTTS NO-GO、旧Native READY保留、既存CLOSEDを維持する。
Qtクラッシュの原因未特定範囲、実音の品質・実Irodoriの準備時間や停止時間も未検証のままである。
