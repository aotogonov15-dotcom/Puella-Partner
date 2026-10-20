# ADR-0008: Character Profileの明示保存とユーザー設定優先

- 状態: 承認済みの限定設計。実装は独立レビュー待ち。
- 日付: 2026-10-20

## 背景

CharacterProfileにはJSON loaderと辞書化があるが、製品用writerがなかった。
通常起動のUserSettings writeは二つのUI設定に限られ、ConversationStoreはProfile本文の保存先ではない。
GUIの手動作成・編集には、この既存権限を流用せず、限定したCharacter JSON保存が必要だった。

## 判断

ユーザーの追加承認に基づき、通常起動と`--persistent`の両方で、明示操作によるCharacter JSON保存を認める。
保存先はWindows local app-dataの固定identity `PuellaPartner/characters/`。
同梱configは変更せず、有効なユーザー設定を同じCharacter IDのoverrideとして優先する。
ユーザーnamespaceが破損・不正・曖昧な場合は全体を利用不可とし、同梱設定へ黙って戻さない。
既存の同梱namespaceの曖昧さも自動修復しない。

新規Character IDはUUID hexで発行する。編集は元のCharacter IDを保持する。
ファイル名はそのIDのUTF-8 SHA-256であり、pathへの入力や新たなidentityではない。
既存JSONへのoptional text field追加だけとし、既存ファイルやConversation DBの移行を行わない。

保存は共通QLockFile下で、読込時のexact file digestと現在値の比較、同directoryの一時fileへの
write/flush/fsync、atomic replace、exact readbackを行う。publicationの可能性がある失敗はUNKNOWNとし、
無条件retryしない。再確認は非変更readだけとし、後から加えた未保存編集を破棄しない。

Profile I/O threadは既存MainWindowのChat終了barrierから観測し、元threadの物理帰還とGUI callback frameの
終了までnativeを破棄しない。新しいRuntime/activation/AppClose ownerは作らない。
未保存editorの通常closeは明示確認を要し、権威的な終了開始後も未保存入力は明示破棄まで終了を閉じる。

## 制約と帰結

- Characterの明示保存はConversation保存の有効化ではない。default persistence OFFを維持する。
- 保存容量はJSON全体8 MiB。起動時のbounded readとメモリ負荷を目的とし、50,000字を十分扱える。
  会話のrecent-pairs-v1 persona上限16,384 UTF-8 bytesは緩和しない。
- 原文を保存し、上限超過は明示拒否する。要約・Unicode正規化・切詰めは行わない。
- 編集反映は次の明示Character選択/openから既存reactivation/READY経路で行う。
  accepted requestのinstructionsや既存のConversation/Turn/history/contextを差し替えない。
- 実ユーザーデータの削除、AI検索/生成、API/GPU/TTS、依存変更、既存データ移行は含まない。

操作・検証と限界は[Character作成・編集](../character-creation-editing.md)を参照。
