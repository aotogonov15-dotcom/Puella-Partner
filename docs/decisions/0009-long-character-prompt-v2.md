# ADR-0009: 全文 Character Prompt v2 と限定 schema upgrade

状態: ユーザー承認済み。実装の独立レビュー待ち。

50,000文字規模の全文投入に独立 v2 snapshot／command／schema verifier を追加する。
既存 Conversation を同じ DB で継続し、旧 canonical bytes／digest／DDL／checksum／domain を
凍結する。容量、期限、R5 遷移表は [実装契約](../long-character-prompt-v2.md) に置く。

ADR-0008 の保存と投入上限の分離を維持し、新規送信を v2 へ変更する。通常 Speech は完成
確認と最終受理の後に変更する。ADR-0007 の元 v1 command への限定 Recovery は維持し、
復旧後の通常 READY は upgrade 完了まで閉じる。

既存 Store QThread、ProductComposition／ProductPersistence、file worker、AppClose を再利用する。
権限は隔離 fixture の1→2と新規 test backup cleanup のみ。実 DB upgrade、既存 backup 処分、
一般 migration engine、別 DB owner、restore／downgrade、実 API／GPU／TTS、Git 統合は含まない。
