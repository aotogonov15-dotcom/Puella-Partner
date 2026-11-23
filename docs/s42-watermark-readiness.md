# S42 透かし方式の候補判定

2026-11-23 JST。S41 `b536ac20f6384e668685bb958de9971f66ad2f3a` を基準とする。**AudioSealは現在の固定版では採用保留。次に検証する候補はWavMark。通常RealTTSはNO-GO。** Sony SilentCipherの対象重みは正式許諾UNKNOWN。S38の限定実行と過去の判定は引き継ぐ。 [S41受入案](s41-managed-voice-acceptance.md) · [Sonyへの照会](https://github.com/sony/silentcipher/issues/9)

## AudioSealの固定版を保留する理由

Metaは重みにもMITを適用すると明記している。一方、`facebook/audioseal@3c19eba53390776cf2cc9ed5f6c9ac67ce72ecba` の `generator_base.pth` と `detector_base.pth` はPickleの `omegaconf.dictconfig.DictConfig` を含む。公式issue #107には、この組をPyTorch 2.10.0の `weights_only=True` で読めなかった再現報告がある。2026-11-23 JSTに確認した公開スレッドでは、権利者によるテンソル専用配布の案内を確認できなかった。固定ソース `e63a8a0e5cdf7bb797159c92ba15961557fe9bd2` の公式ローダーは `weights_only=False` を指定する。 [Meta公式説明](https://github.com/facebookresearch/audioseal#-key-updates) · [固定版ファイル一覧](https://huggingface.co/facebook/audioseal/tree/3c19eba53390776cf2cc9ed5f6c9ac67ce72ecba) · [報告 #107](https://github.com/facebookresearch/audioseal/issues/107) · [固定ローダー](https://raw.githubusercontent.com/facebookresearch/audioseal/e63a8a0e5cdf7bb797159c92ba15961557fe9bd2/src/audioseal/loader.py)

S38の固定環境を配布metadataだけで照合した。`torch 2.10.0+cu128`、`torchaudio 2.10.0+cu128`、`numpy 2.2.6`、`safetensors 0.7.0` は存在し、`audioseal` と `omegaconf` は未導入。配布情報と既報に基づく判定で、今回の実ロード結果は未取得。読み込みの制限を維持し、権利者が固定版に対応するテンソル専用重みを配布した場合に再評価する。

## WavMarkの候補と照合値

| 対象 | 固定候補 |
| --- | --- |
| 実装 | `wavmark/wavmark@6ab3bf7ce0679e5b5cfeff3a62e8df9cd2024b37`。同revisionのソースとMIT文書を保持し、公開metadataに基づく出所・版の記録を付ける |
| 推論重み | `M4869/WavMark@0ad3c7b74f641bddb61f6b85cdf2de0d93a5bfef` の `step59000_snr39.99_pesq4.35_BERP_none0.30_mean1.81_std1.81.model.pkl` 1点。公開サイズ10,019,039バイト、公開SHA-256 `7a3d873d115c2c644685fb4cf109bdb299718296b88c871d3cf1c8e4cbc13144`。モデルカードのMIT表記を保全する |
| 補助依存 | S38環境には `librosa 0.11.0`、`numba 0.68.1`、`tqdm 4.70.1` があり、`wavmark` と `resampy` は未導入。隔離評価で必要な `resampy` は0.4.3のwheel、公開SHA-256 `ad2ed64516b140a122d96704e32bc0f92b23f45419e8b8f478e5a05f83edcebd` を候補とする |

この推論ファイルの公開検査欄にあるPickle参照はPyTorchのテンソル再構成・`FloatStorage`・`OrderedDict` の3種類。これは公開metadataであり、ローカルhash検証や制限付きロードの成功は実機で確認する。別に公開されている学習用 `.pkl` は評価範囲外。実装のMIT文書には著作権者名と年のプレースホルダーが残るため、文面を保持し、重みの表示と出所を別に記録する。 [固定ソース](https://github.com/wavmark/wavmark/tree/6ab3bf7ce0679e5b5cfeff3a62e8df9cd2024b37) · [実装のLICENSE](https://github.com/wavmark/wavmark/blob/6ab3bf7ce0679e5b5cfeff3a62e8df9cd2024b37/LICENSE) · [推論ファイルと公開ハッシュ](https://huggingface.co/M4869/WavMark/blob/0ad3c7b74f641bddb61f6b85cdf2de0d93a5bfef/step59000_snr39.99_pesq4.35_BERP_none0.30_mean1.81_std1.81.model.pkl) · [resampyの配布情報](https://pypi.org/project/resampy/0.4.3/#files)

WavMarkの固定実装は16 kHzの1秒区間に0.10秒の余裕を足して処理する。高水準エンコーダーが処理する最短区間は16 kHzで17,600フレーム。48 kHzでは厳密な3対1変換の場合に52,800フレームに相当する。短い入力は保留し、検出できない場合は出力を公開しない。低SNRで区間をスキップし、端数は元の波形を返すため、encoderに処理済み区間があり、最終WAVで検出できることの両方を求める。集約値だけで矛盾する区間を見落とさない。固定エンコーダー内部ではSNR調整のため1区間を最大11回処理し得る。候補評価でも入力件数と処理時間を制限する。 [固定エンコーダー](https://github.com/wavmark/wavmark/blob/6ab3bf7ce0679e5b5cfeff3a62e8df9cd2024b37/src/wavmark/utils/wm_add_util.py) · [固定デコーダー](https://github.com/wavmark/wavmark/blob/6ab3bf7ce0679e5b5cfeff3a62e8df9cd2024b37/src/wavmark/utils/wm_decode_util.py)

## 一括で進める候補評価の範囲

1. 上表の公開ソース・推論重み1点・必要なwheelを新しい隔離ディレクトリへ取得し、出所、revision、hash、依存・noticeを照合する。対象wheelは隔離ディレクトリにだけ展開する。S38固定環境は読み取り専用として維持する。
2. ソースと依存をレビューした後、CPUで推論重みを `weights_only=True` かつ追加のPickle許可設定なしで制限付きロードし、CPU上のモデルへ厳密に適用する。試験中はネットワーク取得を止め、モデル読込の不一致や例外で中止する。現行のSilentCipher binding、GUI、保存経路に新方式を接続する判断はこのCPU評価と分ける。
3. 新規の合成PCMだけで、短すぎる入力、未処理の対照、透かし済みの候補を評価する。48 kHz mono PCM16での入力・最終候補の長さと形式の一致、クリップ増加の有無、50・100・200 msの末尾量、元データとの変化を測る。48 kHz PCM16にした同じWAVを検出器へ渡し、期待した印・payloadを確認する。未処理の対照で印が出る、処理区間0、payload不明・矛盾、形式や長さの逸脱は不合格。評価量は実測として記録し、日本語の実音声の聴感は次の限定受入で確認する。 [既存の末尾計測](../app/s11/audio_tail_metrics.py)

取得、隔離展開、CPU評価は対象を明示した承認の下でまとめて実施する。S41の実音声受入に進むには、CPU評価の合格、方式の採用設計・独立レビュー、固定出力と停止条件、参照音源の利用・保持条件、実行範囲の承認が必要。

実装採用の検討では、Irodoriの初期化時点から透かし方式を固定する。現在の初期化はSilentCipherを読みに行くため、後段で別の透かしを掛けるだけでは代替にならない。対象の生成結果への付与、同じ最終WAVの検出、出力公開と所有者の帰還まで既存の契約を引き継ぐ。 [現行binding](../app/normal/irodori_entry.py)

既存の透かし必須、PCM末尾計測、S41の音源照合を含むオフライン回帰は81件PASS。Astra / xhighの独立レビューは、この候補評価計画についてGO。実モデル、音質、実機受入は未実施。
