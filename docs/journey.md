# チャット画面から Windows 版の配布まで

2026年8月1日から12月18日までの約4か月半を振り返ります。開発元の [12月18日時点](https://github.com/aotogonov15-dotcom/Puella-Partner/tree/54f9ace901bce0b426b606362d1c791017f01319) には、初回から502件のコミットがあります。以下の日付は日本時間です。

| 時期 | 到達点 | 当時の記録 |
| --- | --- | --- |
| 8月1日〜14日 | チャット画面、キャラクター設定、応答の逐次表示 | [最初のコミット](https://github.com/aotogonov15-dotcom/Puella-Partner/commit/287b91710621fe633afe426cacdecf582a656ba0) · [最初の課題 #1](https://github.com/aotogonov15-dotcom/Puella-Partner/issues/1) · [逐次表示 #12](https://github.com/aotogonov15-dotcom/Puella-Partner/pull/12) |
| 9月7日〜13日 | ローカル音声合成の待ち時間を測り、中断と終了を検証 | [計測 #19](https://github.com/aotogonov15-dotcom/Puella-Partner/issues/19#issuecomment-5599292025) · [一連の検証 #24](https://github.com/aotogonov15-dotcom/Puella-Partner/pull/24) |
| 10月3日・14日 | 保存の責任範囲を決め、復旧中に次の送信を受け付ける条件を整理 | [保存の設計判断](https://github.com/aotogonov15-dotcom/Puella-Partner/commit/872a661dd40e878da25193c8f601bc2ed165bc92) · [復旧時の処理](https://github.com/aotogonov15-dotcom/Puella-Partner/commit/46a812bc6021cf7ea35f6494227ba82170af974b) |
| 11月2日〜4日 | 会話を保存する画面から、接続の制御と複数の話題の管理へ | [会話の保存](https://github.com/aotogonov15-dotcom/Puella-Partner/commit/b35a9b3f007221cc3fba651d2678e1220f5deffe) · [接続の許可](https://github.com/aotogonov15-dotcom/Puella-Partner/commit/68e14ce1188611e86c902d9edce52f0feba5432b) · [メインとサブ](https://github.com/aotogonov15-dotcom/Puella-Partner/commit/f27f930e74045f9f72df9dc15b2201b013a39ae2) |
| 12月18日 | 試作画面を紹介し、Windows x64 用 ZIP と対応ソースを公開 | [PuellaLab の画面](puellalab-preview.png) · [v0.1.0 のソース](https://github.com/aotogonov15-dotcom/PuellaPartner/tree/v0.1.0) · [Release](https://github.com/aotogonov15-dotcom/PuellaPartner/releases/tag/v0.1.0) |

## 8月から9月の Issue と PR

当時の Issue 11件と PR 13件です。#19 の計測結果は Issue のコメントに、#20 の実装は4本の PR に分かれています。

| 取り組んだ課題 | 記録 |
|---|---|
| [Issue #1](https://github.com/aotogonov15-dotcom/Puella-Partner/issues/1)　デスクトップのチャット画面を作る | [PR #2](https://github.com/aotogonov15-dotcom/Puella-Partner/pull/2) |
| [Issue #3](https://github.com/aotogonov15-dotcom/Puella-Partner/issues/3)　UI を再利用可能な部品に分ける | [PR #4](https://github.com/aotogonov15-dotcom/Puella-Partner/pull/4) |
| [Issue #5](https://github.com/aotogonov15-dotcom/Puella-Partner/issues/5)　OpenAI のテキスト応答を接続する | [PR #6](https://github.com/aotogonov15-dotcom/Puella-Partner/pull/6) |
| [Issue #7](https://github.com/aotogonov15-dotcom/Puella-Partner/issues/7)　キャラクター設定を応答に反映する | [PR #8](https://github.com/aotogonov15-dotcom/Puella-Partner/pull/8) |
| [Issue #9](https://github.com/aotogonov15-dotcom/Puella-Partner/issues/9)　応答の待ち時間を測って改善する | [PR #10](https://github.com/aotogonov15-dotcom/Puella-Partner/pull/10) |
| [Issue #11](https://github.com/aotogonov15-dotcom/Puella-Partner/issues/11)　応答を逐次表示する | [PR #12](https://github.com/aotogonov15-dotcom/Puella-Partner/pull/12) |
| [Issue #13](https://github.com/aotogonov15-dotcom/Puella-Partner/issues/13)　開発版でローカル音声合成を接続する | [PR #14](https://github.com/aotogonov15-dotcom/Puella-Partner/pull/14) |
| [Issue #15](https://github.com/aotogonov15-dotcom/Puella-Partner/issues/15)　合成と再生の時間を別々に記録する | [PR #16](https://github.com/aotogonov15-dotcom/Puella-Partner/pull/16) |
| [Issue #17](https://github.com/aotogonov15-dotcom/Puella-Partner/issues/17)　初回の待ち時間を減らすために事前読み込みする | [PR #18](https://github.com/aotogonov15-dotcom/Puella-Partner/pull/18) |
| [Issue #19](https://github.com/aotogonov15-dotcom/Puella-Partner/issues/19)　事前読み込み後の待ち時間を3種類の文章長で比較する | [計測結果のコメント](https://github.com/aotogonov15-dotcom/Puella-Partner/issues/19#issuecomment-5599292025) |
| [Issue #20](https://github.com/aotogonov15-dotcom/Puella-Partner/issues/20)　文単位の音声処理を、基盤・統合・中断と終了・受入条件の4段階に分ける | [PR #21](https://github.com/aotogonov15-dotcom/Puella-Partner/pull/21) · [PR #22](https://github.com/aotogonov15-dotcom/Puella-Partner/pull/22) · [PR #23](https://github.com/aotogonov15-dotcom/Puella-Partner/pull/23) · [PR #24](https://github.com/aotogonov15-dotcom/Puella-Partner/pull/24) |

## 最初の文字が見えるまでの時間を測る

[Issue #11](https://github.com/aotogonov15-dotcom/Puella-Partner/issues/11) では、返答が完成するまでの時間と、ユーザーが読み始められるまでの時間を分けて測ることにしました。受信した文字を同じ発言欄に追加し、返信の途中で行が増え続けるのを防ぎます。

[PR #12 の手動確認](https://github.com/aotogonov15-dotcom/Puella-Partner/pull/12) では、ある長い返答で API の完了は開始から15.197秒後、最初の文字が画面に出たのは1.552秒後でした。開発中に一度測定した値で、条件によって変わります。

## 長い返答をどこで区切るか

開発版では、テキストが表示されてから音声が聞こえるまでの待ち時間が課題になりました。事前読み込み後の実験では、90文字の入力を処理するのに1.508秒、257文字では18.473秒かかりました。いずれも同じ条件で3回測った生成処理の中央値です。長い方では生成された音声の長さが3回とも上限の30秒に達しました。[当時の計測記録](https://github.com/aotogonov15-dotcom/Puella-Partner/issues/19#issuecomment-5599292025) に条件と各回の結果があります。

そこで、返答を文ごとに処理する仕組みを段階的に作りました。[処理の土台](https://github.com/aotogonov15-dotcom/Puella-Partner/pull/21) と [チャットとの統合](https://github.com/aotogonov15-dotcom/Puella-Partner/pull/22) に続いて、[中断と終了](https://github.com/aotogonov15-dotcom/Puella-Partner/pull/23)、[完了条件の検証](https://github.com/aotogonov15-dotcom/Puella-Partner/pull/24) を別々の PR で扱いました。この計測値は開発当時のローカル音声合成のものです。Windows 配布版は PC 内の音声で保存済みの返答を読み上げます。

## 終了しても会話を続けられるようにする

その後は、返答の途中で中断した場合や保存に失敗した場合を扱いました。送信直後の入力、画面に表示中の返答、保存できた結果は別々の時点で確定します。保存結果が分からないときに同じ依頼を再送すると、外部サービスを二度呼ぶおそれがあります。[保存に関する設計判断](decisions/0003-persistence-orchestration.md) と [配布版の処理の順序](https://github.com/aotogonov15-dotcom/PuellaPartner/blob/v0.1.0/docs/partner/DESIGN.md) でこの区別を説明しています。

| ユーザーが試せる操作 | 開発中の判断 | 配布版で確かめるテスト |
|---|---|---|
| 一度閉じて会話を再開する | [入力の保存と確定](s1-fake-text.md) | [同じ ID と本文で再開する](https://github.com/aotogonov15-dotcom/PuellaPartner/blob/v0.1.0/tests/test_partner_desktop.py#L97-L110) |
| 話題を切り替えてから戻る | [メインとサブ](s16-main-sub.md) | [履歴を混ぜない](https://github.com/aotogonov15-dotcom/PuellaPartner/blob/v0.1.0/tests/test_partner_desktop.py#L167-L180) |
| AI の接続先を選ぶ | [起動中だけの利用許可](decisions/0010-normal-gui-session-access.md) | [選択だけで送信しない](https://github.com/aotogonov15-dotcom/PuellaPartner/blob/v0.1.0/tests/test_partner_desktop.py#L112-L120) |
| 読み上げ中に画面を離れる | [読み上げの対象を確認する](https://github.com/aotogonov15-dotcom/PuellaPartner/blob/v0.1.0/app/normal/partner_reader.py#L32-L53) | [手動再生と停止](https://github.com/aotogonov15-dotcom/PuellaPartner/blob/v0.1.0/tests/test_partner_desktop.py#L139-L152) |

## 12月の配布で選んだ機能

試作画面 PuellaLab のレイアウトを引き継ぎ、初回は API キーも外部モデルも使わずに会話を保存・再開できる体験モードにしました。画像にはプロジェクト用に描いた [うさぎ](https://github.com/aotogonov15-dotcom/PuellaPartner/blob/v0.1.0/app/normal/lab_art/starlight.svg) を使っています。

9月の音声実験で扱った「文章のどこまでが確定したか」「いつ再生を止めるか」という問題は、配布版の手動読み上げにも関係します。配布版の [読み上げ処理](https://github.com/aotogonov15-dotcom/PuellaPartner/blob/v0.1.0/app/normal/partner_reader.py#L32-L53) は、最後の返答が保存に成功し、画面でほかの処理が進んでいないときにボタンを有効にします。会話を移ると読み上げを止めます。音声は PC にインストール済みのものを利用します。

[ビルド処理](https://github.com/aotogonov15-dotcom/PuellaPartner/blob/v0.1.0/scripts/build_partner.py) で同梱ファイルを指定し、個人の録音や音声モデルを含めないようにしました。配布版の [権利表示](https://github.com/aotogonov15-dotcom/PuellaPartner/blob/v0.1.0/docs/partner/THIRD_PARTY.txt) と、開発時の [第三者の資料と出典](../app/smoke/stage_b_notices/manifest.json) も確認できます。

### 同じ配布物か確かめる

[リリースページ](https://github.com/aotogonov15-dotcom/PuellaPartner/releases/tag/v0.1.0) にある Windows ZIP と `SHA256SUMS.txt` を同じフォルダーに保存し、その場所で PowerShell を開きます。Qt の対応ソース ZIP は、必要な場合だけ同じ場所に保存してください。

```powershell
Get-FileHash -Algorithm SHA256 -LiteralPath .\PuellaPartner-v0.1.0-windows-x64.zip
Get-Content -LiteralPath .\SHA256SUMS.txt
```

同じファイル名の行のハッシュ値と比較します。大文字と小文字の違いは無視できます。値が一致しない場合は実行せず、ファイルとバージョンを確認してください。

[配布したソース](https://github.com/aotogonov15-dotcom/PuellaPartner/tree/b7c79b4351d29bbb34a0f612d75b5665c5656bf6) の [オフラインテスト](https://github.com/aotogonov15-dotcom/PuellaPartner/blob/v0.1.0/tests/test_partner_desktop.py) は、一時保存先とテスト用の音声処理で会話の再開や読み上げの停止を確認します。[配布時の起動検査](https://github.com/aotogonov15-dotcom/PuellaPartner/blob/v0.1.0/scripts/verify_partner_release.py) では、展開したアプリを2回起動し、送信から終了、再開までを確認しました。別の物理 PC での起動や音声の実出力は未検証です。

## リリース後の整理

このページは [Issue #26](https://github.com/aotogonov15-dotcom/Puella-Partner/issues/26) で、配布後に当時の記録をまとめたものです。従来の開発画面で個人の素材を用意せずに試せるようにする作業は [Issue #25](https://github.com/aotogonov15-dotcom/Puella-Partner/issues/25) と [PR #27](https://github.com/aotogonov15-dotcom/Puella-Partner/pull/27) で扱っています。過去の版には当時の試作設定が残っています。

[README に戻る](../README.md)
