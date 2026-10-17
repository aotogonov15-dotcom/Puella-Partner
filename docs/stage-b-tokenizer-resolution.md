# Stage B Tokenizer の Registry 依存解決

2026-10-17。製品 graph 外の Stage B real binding だけに適用する。
Registry guard、availability policy、installed package、upstream は変更しない。
実 GPU・実 checkpoint・TTS・API を使った検証は本変更の証拠に含めない。

## 確認した原因と歴史的証拠の限界

installed Transformers 4.57.6 では、次の import chain がある。

```text
PretrainedTextTokenizer.from_pretrained
  -> transformers.AutoTokenizer
  -> models.auto.tokenization_auto -> models.auto.auto_factory
  -> [torch available] generation.GenerationMixin -> generation.utils
  -> generation.candidate_generator
  -> [sklearn available] sklearn.metrics.roc_curve
  -> sklearn.utils.fixes -> pandas -> dateutil.tz -> dateutil.tz.win
  -> _settzkeyname -> winreg.ConnectRegistry(None, HKEY_LOCAL_MACHINE)
```

dateutil は Windows timezone support の module import 時に Registry 接続を行う。
接続後に Time Zones key の存在を調べる実装だが、最初の ConnectRegistry audit event は
個別 subkey/access を持たず、既存 guard が native 実行前に拒否する。
この例外は dateutil の `except ImportError` では捕捉されない。
一方、同じ下流 probe の `platform.win32_ver` による Windows version key の拒否は
`except OSError` に捕捉され、最終的に停止を起こす拒否とは区別できる。

前回の GPU-free probe はこの Registry 拒否を再現した。
今回の cold probe は Torch の available 分岐を型だけの Fake で有効にし、旧 AutoTokenizer が
generation import に進むことを確認する。実 generation/Torch を実行する前に tripwire が拒否する。
元の実 GPU report は Registry の実 event/対象を保存していないので、
**依存機構は CONFIRMED、歴史的 run との同一性は PARTIAL**。実 GPU での確認はしていない。

この timezone 初期化は汎用 model factory の optional 依存による副作用であり、
固定 fast tokenizer の local 初期化・文字列から ID への変換に必要な処理ではない。
後述の cold probe は直接 API 経路の初期化中に Registry event がゼロであることを検査する。

## 代替案の比較

| 案 | 判断と理由 |
|---|---|
| Registry 接続や hive 読取りを許可 | 不採用。ConnectRegistry の引数では key/access を限定できず、安全契約を緩める |
| guard 前の timezone 初期化 | 不採用。安全境界の迂回となる |
| sklearn の availability masking / Torch 無効化 | 不採用。不要な optional 経路は避けられるが、process 全体の機能判定を変更し、他 component への影響と保守負担を増やす |
| dateutil の Windows module を stub/monkeypatch | 不採用。timezone の意味を変え、依存の内部構造に依存する |
| tokenizers の低水準 backend を直接読み、special-token 設定を再実装 | 不採用。保存済み設定、added tokens、標準初期化の意味を重複実装する必要がある |
| 宣言済み `PreTrainedTokenizerFast.from_pretrained` と upstream wrapper constructor | 採用。公開 API の class を明示し、既存の saved-tokenizer 読取りと wrapper 契約を再利用できる |

## binding と安全境界

[LocalFastTokenizer](../app/smoke/stage_b_tokenizer.py) は stdlib だけで import できる。
[real binding](../app/smoke/stage_b_real.py) が既存 upstream wrapper を注入する。
Transformers の import は `tokenizer_load` の owned slot 内まで遅延し、
binding 時の先行初期化や global patch は行わない。

呼出し元の既存 LoadPlan/asset admission が固定4ファイルの identity/hash を検証する前提を維持する。
固定 snapshot の `tokenizer_config.json` は class を `PreTrainedTokenizerFast` と宣言している。
installed AutoTokenizer の `tokenizer_class_from_name` も、この名前には同じ公開 class を即座に返す。
選択済み class の `from_pretrained` を直接呼ぶため、Tokenizer の実装や保存設定を別物に置き換えない。
adapter はこの宣言と `tokenizer.json` を確認し、未知 class、class 欠落、auto_map、別ファイル指定・
別形式への切替指定を拒否する。推測や汎用 AutoTokenizer への fallback は追加しない。
絶対 local path、bool の add_bos、local_files_only=True を要求する。

公開 class の `from_pretrained` へ local_files_only=True / trust_remote_code=False / token=False を渡し、
fast backend であることを確認してから既存 `PretrainedTextTokenizer` constructor を呼ぶ。
constructor が行う right padding、pad の EOS fallback、BOS の必須判定、
`vocab_size = len(tokenizer)`（added tokens を含む）を維持する。
wrapper の encode/batch_encode を置換しない。通常アプリの Tokenizer/Runtime には適用しない。

資産や class を更新するときは、この明示 binding と cold 回帰を再審査する。
公開 API に限定することで private import helper/stack 判定への依存を増やさない。
未知の将来形式は失敗として扱い、暗黙の対応拡大をしない。
既存の固定 source/asset admission、TOCTOU と native I/O 完全隔離の限界は変わらない。

## GPU-free 検証

[回帰](../tests/test_stage_b_tokenizer_resolution.py)と[cold child](../tests/stage_b_tokenizer_probe.py)は
既存 DiagnosticJob と exact process return の owner を使う。`-I -B -S`、専用 CWD/HOME/cache/temp、
offline 環境で guard を先に設置してから installed Transformers を初期化する。
実 Torch/backend/SDK の実行を追加 finder と既存 guard で拒否する。

Torch available のケースにはテスト内だけの型・pytree 登録・Python list の facade を用いる。
native/CUDA を持たず、実 backend の代替実行や本番の availability 変更には使わない。
safetensors.torch の save function も tripwire の Fake で、実モデル操作を行わない。
実 Torch ABI や GPU 動作を検証したとは扱わない。

- 旧 AutoTokenizer の available/unavailable 差と、直接公開 API の両分岐を確認する。
- 6 token の合成 WordLevel fixture で adapter を通し、Registry 初期化 event ゼロを確認する。
- 実 checkpoint を使わず、pin 検証した upstream tokenizer.py だけを fixture module として読み、
  eager model/lora import を持つ package `__init__` は実行しない。
- added token のある fixture で旧 AutoTokenizer と直接 binding の token ID、special tokens、
  BOS と追加 token を含む vocabulary count を比較する。pad fallback / missing BOS も確認する。
- その後の負例で Registry の hive/key/権限/類似表記、mutation event、OpenAI/SilentCipher/
  forbidden module import の拒否と NUL 限定許可を確認する。初期化中の予期しない拒否を隠さない。
- 新 adapter の拒否から、元の dependency 分類、固定 UNKNOWN fallback、残り cleanup、
  parent schema までを fault injection で確認する。

既存の診断 schema v1/v2、元例外分類の順序、report publication の fail-closed、
cleanup 二次例外の分離、exact OS 帰還のコードは変更しない。
Registry の実読み取り・設定変更は行わず、mutation の検証は audit event のみを使う。
生 key/value、任意の例外 message/traceback、秘密を新しい診断へ保存しない。

検証 command は README の開発節に従い、Stage B/Isolated Smoke の temp は repository 外の専用領域にする。
全件では実 SDK を import する既存
`test_owned_sdk_client_is_created_with_retry_zero_and_closed` を明示除外する。
前回の raw 全件でこの test が import guard により 1 FAIL になった履歴は保持し、無条件 PASS としない。
各実行の件数・除外・skip・HEAD・Usage は Task 報告と ignored output に記録する。

## Astra High Review Handoff

重点: class 宣言の検証と標準 API 選択が固定資産に適合すること、
wrapper の BOS/pad/vocabulary semantics が保たれること、通常 app や availability を変更しないこと。
guard 設置後の cold 初期化、Torch available facade の限界、不要 import tripwire、
初期化中の Registry event ゼロと、その後の負例拒否を独立に確認する。
元原因と cleanup/diagnostic failure の分離、残り close、exact process return、
import/NUL/SilentCipher、API3/保存先分離/default persistence OFF の回帰も確認する。

未検証: 歴史的実 run との同一性、実 checkpoint/実 Torch ABI/GPU/VRAM/Codec。
`C:CON`/`C:PRN`、TOCTOU/native I/O 完全隔離は別件のまま。
本変更は実 GPU 再実行の承認ではなく、独立レビュー後も別の明示承認を必要とする。

公開 API の根拠: [Transformers 4.57.6 source](https://github.com/huggingface/transformers/blob/v4.57.6/src/transformers/tokenization_utils_fast.py)、
[Auto class の役割](https://huggingface.co/docs/transformers/v4.57.1/en/model_doc/auto)。
判断と実行証拠はローカル installed source と固定資産 metadata を優先する。
