# 隔離Smoke基盤（fakeのみ）

このLauncherは実製品と同じ `compose_persistent_application`、Startup custody、
Input/Binding/TurnPersistenceOwner/Bridge、Speech、AppCloseを使う。
通常起動と明示 `--persistent` の既定動作は変えない。default persistenceはdisabled。
実OpenAI request、実Irodori worker、CUDA初期化、model load、依存導入はこの作業で行わない。

```powershell
.\.venv\Scripts\python.exe -B -m scripts.isolated_smoke `
  --root C:\onseiAi\Puella-Smoke\runs\synthetic-001 `
  --model gpt-5-mini --max-output-tokens 32768 --fake
```

モデル名とtoken上限は必須で、環境変数からモデルを補完しない。上のモデル名は
fake transportに渡す検証値であり、現在の利用可否や実行承認を意味しない。
実API/TTSを有効にするCLI引数はない。Characterメニューで `Smoke Test — 音声` を
選択し、メインチャットを明示作成する。再起動時の復元は既存Startup設定に従う。
合成データ以外を入力・配置しない。rootを別にすれば別実験になるため、同一実Smokeは
同じrootを継続使用する必要がある。

## 管理するpath

| 対象 | 専用root内の配置 |
|---|---|
| Conversation DB / journal / WAL / SHM | `PuellaPartner/conversations/` |
| Storage control slot | `.PuellaPartner.conversations.intent.v1` 等の既存契約 |
| Emergency file / lock / disposition | `PuellaPartnerEmergency/` |
| Settings | `settings.ini`（明示INI、fallback無効） |
| Settings lock | `settings.ini.product-settings.lock`、Qt内部INI lockも同じ親 |
| Character catalogue | `characters/*.json` |
| Voice profile / reference | `voices/*.json` / `assets/synthetic.wav` |
| portrait | `assets/synthetic-portrait.png`（未配置は既存missing表示） |
| WAV / ownership manifest | `wav/` 以下の既存OwnedWavRegistry session |
| 送信枠 | `request-budget.sqlite3` とそのSQLite journal |
| 診断 | `diagnostics/launches.jsonl`（event / PIDだけ） |
| worker CWD / 一時file | `worker/` / `tmp/` |
| HF / Torch / Numba / CUDA / Triton等 | `cache/` 以下 |

rootは正規化した絶対local pathを必須とする。相対path、UNC/device path、dot component、
Windows曖昧名、repository、既定upstream/CUDA環境、既定production dataの配下や保護対象の
祖先を拒否する。既存全祖先と管理treeを `lstat` し、symlink/junction/reparse point、
通常fileの `st_nlink != 1`、特殊fileを拒否する。アクセス不明時も継続しない。
入力rootと全保護pathは、未作成suffixを分離し、最も近い既存directory祖先を
Windowsのread-only `CreateFileW(OPEN_EXISTING, FILE_FLAG_OPEN_REPARSE_POINT |
FILE_FLAG_BACKUP_SEMANTICS)` handleで確認する。`GetFileInformationByHandleEx` の
属性と128-bit FileIdInfo、および `GetFinalPathNameByHandleW` の
`FILE_NAME_NORMALIZED | VOLUME_NAME_DOS` を取得し、返された通常名を再openして
volume/file identityを照合する。その実体表記に未作成suffixを付けて包含判定するため、
8.3短縮名と通常名が同じ保護directoryを指す場合はともに拒否する。
`Path.resolve()`だけには依存しない。取得失敗、権限不足、identity不明・不一致、
非local/取得不能の正規化名は拒否し、OPENED名や文字列比較だけへのfallbackはしない。
返された通常名にも曖昧component検査を適用し、extended形式を外すと意味が変わる
末尾ドット/空白・予約名などを通常DOS pathとして使わない。
APIの仕様は [GetFinalPathNameByHandleW](https://learn.microsoft.com/en-us/windows/win32/api/fileapi/nf-fileapi-getfinalpathnamebyhandlew) /
[GetFileInformationByHandleEx](https://learn.microsoft.com/en-us/windows/win32/api/fileapi/nf-fileapi-getfileinformationbyhandleex) を参照。
空rootだけを初期化し、合成Character/無音WAVと送信枠を作った後に専用markerを公開する。
非空の未登録root、marker不正、送信枠欠落は採用・修復・再作成しない。初期化中crashで
非空/markerなしになったrootも起動拒否する。既存user dataをcopy/importしない。

Character catalogueとVoice loaderは明示注入し、既定 `config/characters` /
`config/voices` / `assets/private` を読まない。private portraitの既定参照も置き換える。
Smokeではinline voice、LoRA、任意voice backend/preprocessing optionsを拒否し、
参照音声のroot内在と実在をactivation解決時にも再検査する。

## 注入と所有責任

`compose_persistent_application(character_catalogue=...)` が明示catalogueを受ける。
`compose_application` から `voice_profile_loader` / `legacy_project_root` を既存
CharacterSessionManagerへ渡す。`portrait_path` は既存MainWindowの引数へ渡す。
`tts_options` / `audio_options` でfactory内部からruntimeをconstructするため、
TTS/Playerの部分構築も既存ProductCompositionが保持する。
Launcherは別のStore保存owner、shutdown participant、独自quit barrierを作らない。
表示開始・event loop入口の例外も同じProductCompositionの `abort_factory()` へ渡し、
既存の正式AppCloseとQt owner-threadの回収が終わってからエラーを返す。

## 通算3送信とAPI controls

Smoke serviceはv2対応のexact `gpt-5-mini`、`store=False`、`max_output_tokens=32768` と
`before_send=RequestBudget.reserve` を持つ。v2モデル容量契約は通常呼出しにも適用し、
RequestBudgetによる通算回数制御はSmokeだけに適用する。新規OpenAI clientとstreaming clientは `max_retries=0`、Smokeの
非streaming injected clientにも `with_options(max_retries=0)` を適用する。
snapshot経路のConversationと歴史pair/current inputは既存のimmutable snapshotから
組み立て、再構築や別Conversationへのfallbackはしない。

API transport入口の直前に専用SQLiteへ `BEGIN IMMEDIATE`、固定identityと3 slotの検査、
未使用slotの消費、`synchronous=FULL` のCOMMITを完了する。同時thread/processの
予約はtransactionで直列化する。毎回既存DBを `mode=rw` で開き、欠落・破損・不明は拒否する。
COMMIT不明、provider例外、stream受理不明、crash、cancelでも枠を返さない。
clientのstream manager構築時点から接続が始まる可能性があるため、その前に予約する。
3枠消費後はtransportを呼ばない。再起動で枠を再初期化しない。
本文、key、request payloadは枠DBや専用診断に記録しない。

これはSmoke専用の送信制限であり、Turnのsemantic/provider-entry authorityや保存ownerを
代替しない。拒否は既存provider error/terminal保存経路へ戻す。UNKNOWN/Recoveryの
blind retry、新たな再送・復旧権限は作らない。
同じWindowsユーザーによるledger削除・改変・古いbackupへの巻戻しや新root作成への
耐tamper保証はない。アプリの3送信上限は厳密な金額上限ではなく、実行前にAPI projectの
予算と権限を別途確認する。`store=false`はAPI側の全データ保持を無効化する保証ではない。
[Responses controls](https://developers.openai.com/api/reference/python/resources/responses/methods/create) /
[SDK retry設定](https://developers.openai.com/api/reference/python) を参照。

## TTS bootstrapと未検証部分

2026-10-16の[Stage B準備](stage-b-model-load.md)は、この製品Launcherとは独立したfake診断。
公開3系統cacheを準備し、Sony checkpointを明示除外する。以下の製品bootstrapと
`--real-disabled`、既存ownerの責任は維持し、実workerの許可へ読み替えない。

TtsServiceに任意の `worker_environment` と `worker_cwd` を追加し、全generationの
QProcess開始前に設定する。未指定の製品動作は従来どおり。
fake workerはPartner Pythonの `-I -B` と絶対bootstrap scriptで起動する。
環境はSystemRoot/WINDIRと専用cache/temp/home、最小PATHから組み立て、親のAPI key、
cloud秘密、proxy、PYTHONPATH/PYTHONHOMEを継承しない。HF offline/telemetry無効も設定する。
`-I`はPYTHON系envを無視するため、bytecode禁止は `-B` とbootstrapの状態検査でも保証する。
upstreamのCWDを使わず、QProcessの起動・終了・物理帰還は既存TTS/Session/AppCloseが持つ。

`worker_launch(..., fake=False, upstream=..., python=...)` は将来用の**実行不能plan**だけを
作る。`IRODORI_TTS_ROOT` / `IRODORI_TTS_PYTHON` は両方明示必須で、upstream `.venv` への
fallbackをしない。bootstrapは明示sourceを検証して探索pathへ設定し、実worker import前に
拒否する。将来のimport有効化には別承認とレビューを要する。

read-only監査したSilentCipher 1.0.4 `server.py:get_model` の既定pathは
`../Models/44_1_khz/73999_iteration` と同配下の `hparams.yaml`。専用 `root/worker` CWDなら
`root/Models` を指し、不在なら `snapshot_download("sony/silentcipher")` に進む。
このfallbackは専用HF cacheとoffline設定でfail closedになるが、upstreamはその例外を
watermark準備失敗として扱える。透かしを含む実動作が成立したとは判定しない。
外部依存の任意file IO、設定YAMLのcheckpoint参照、site `.pth`、native libraryのcacheは
実モデル未実行のため完全監査していない。これらを回避するためのcopy、patch、downloadはしない。

CUDA候補 `C:\onseiAi\Irodori-TTS-cuda-demo`（Python 3.10.20、torch/torchaudio
2.10.0+cu128）の流用判定は**PARTIAL**のまま。今回そのPython/torchの実行・import、
GPU model load、推論、環境変更を行っていない。実cache/environment隔離の結論も**PARTIAL**。

## 検証範囲と限界

`tests/test_isolated_smoke.py` はpath/junction/hardlink、asset escape、fallback拒否、
thread競合、12 process同時予約（3通過・9拒否）、予約直後process death、COMMIT後の
return喪失と再起動での枠保持、fake transportのcontrols、
部分構築・表示開始・event loop入口の例外cleanupを検証する。`isolated_smoke_probe.py` は実Qt event loopと製品graphで
2往復→AppClose→別process復元→3送信目→4件目transport前拒否→再起動を行う。
同じConversationへのSUCCEEDED、履歴snapshot、fake Speech/Playback、GUI tick、
QObject破棄thread、Storage/Settingsの帰還、QProcess/QThread不在を検証する。

Windowsの観測は、Python audit hookのfile/SQLiteイベント、SettingsWorkerの明示INI/lock
入口、既定Local data file metadataとHKCU `Software\PuellaPartner` subtreeの
QueryInfoKey（value本文は読まない）の前後一致に限る。Qt C++、native codec/driver、
全Win32 syscallの完全traceやProcMon/ETWの監査は行っていない。
その経路を「全アクセス分離確認済み」とはしない。

path検査は同一Windowsユーザーの全file/registryアクセスをOSで禁止するsandboxではない。
`tests/test_smoke_path_identity.py` は実保護領域の通常名/8.3名をconstructorだけで拒否検証し、
書込みを伴う攻撃再現は合成保護directoryに限定する。未作成suffix、短縮名の既存祖先、
保護path側の短縮名、非保護rootの初期化/再起動、API失敗とidentity不一致も検査する。
初期化の書込み前にrootを再正規化し、そこで見えるjunction/reparse交換を拒否する。
ただし検査handleは保持せず、各IOをdirectory handle相対でatomicに行う構造でもない。
検査と使用の間の交換、同じ名前への通常directoryの置換、検査後のhardlink追加などを
完全には防がず、identity照合もその観測時点に限る。8.3対策はこのTOCTOU制限を解消しない。
検査後の敵対的なpath交換・mount変更、外部process、OS backup、悪意ある依存、
権限を持つユーザーの改変を防止しない。実Smoke承認前に必要なら専用Windows accountや
OS tracingによる追加検証を行う。既存のACL/cacheを変更して解決しない。

```powershell
# 新規の短いtemporary pathを毎回指定。既存診断/pytest cacheは上書きしない。
.\.venv\Scripts\python.exe -B -m pytest tests/test_smoke_path_identity.py tests/test_isolated_smoke.py `
  -p no:cacheprovider --basetemp <new-absolute-temp-path> -q
.\.venv\Scripts\python.exe -B -X faulthandler -m pytest tests `
  -p no:cacheprovider --basetemp <another-new-absolute-temp-path> -vv -ra
```

実行件数・Windows native終了コード・exact HEADはTask最終報告と新規の診断logに記録する。
既知native abortやNavigation watchdog、Windows長pathを新規失敗と混同せず、
分割PASSを全件一括PASSへ読み替えない。

## Astra High Review Handoff

重点はrootの初期化/再採用、全祖先とhardlink検査の限界、private portraitを含む既定参照の
排除、SQLite送信枠のAPI前COMMITとcrash/同時実行、stream入口の配置、Startup途中例外と
runtime construct custody、AppCloseのowner-thread物理帰還。ADR-0001〜0007、UNKNOWN、
Recovery、B1/R3、Navigation authorityを変更していないことを実コードで独立確認する。
fake multi-process検証と関連回帰を再実行し、全件結果はnative終了コードまで確認する。
残件は実依存/nativeアクセスの監査、SilentCipherと外部CUDA Pythonの実動作、実API projectの
予算/権限確認。実API/TTS Smokeは独立レビューとユーザーの別承認まで開始しない。
