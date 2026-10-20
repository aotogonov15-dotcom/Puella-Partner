# Character作成・編集

状態: **Implementation Complete / Independent Review Pending**。
保存権限と読込優先規則の限定承認は[ADR-0008](decisions/0008-character-profile-storage.md)に記す。

## 操作

通常起動・`--persistent`起動の両方で、タイトルを通過後、ホームの「新しいキャラクターを作成」を押す。
キャラクター選択画面にも同じ作成ボタンと、各Characterの「…を編集」ボタンがある。
会話から編集する場合は既存の安全な画面切替でキャラクター選択へ戻る。未保存の会話本文や進行中の責任が
ある場合のNavigation保護を通過しないと編集画面は開かない。

1. 基本情報: 名前（必須）、一人称、ユーザーの呼び方、概要。
2. 性格・口調: 性格、話し方、感情表現、セリフ例、避けたい表現・会話ルール。
3. 世界観・詳細設定: 背景、生い立ち、ユーザー/他の登場人物との関係、時間軸、詳細プロンプト。
4. 確認・保存: 各段階へ戻って修正し、最後に「保存」を押す。

名前以外は省略可能。一人称の初期値・空欄時の値は「わたし」。空のoptional項目から追加指示は生成しない。
既存のrelationship空欄は従来どおり空の見出しで表現される。性格・話し方・会話ルールは1行1項目で編集し、
未変更なら、埋込改行や空要素を含む元listを保持する。音声、LoRA、未認識の将来fieldは変更しない。

「戻る」「次へ」と確認画面の修正ボタンで入力は保持される。「キャンセル」とwindow closeは、
未保存変更があれば既定Noの破棄確認を出す。作成途中の自動的な永続draftは作らない。
保存中は二重保存・画面切替・editor closeを拒否する。通常のアプリcloseも保存を破棄しない。

## 保存先・読込・失敗

製品entry pointは`CharacterProfiles`を明示構築し、既存compositionへ注入する。
テストと個別compositionは専用rootのrepositoryを注入でき、未注入の既存compositionに保存権限は加えない。
通常起動でもConversationStoreは構築せず、Character保存で会話永続化を有効にしない。

保存先は原則`%LOCALAPPDATA%\PuellaPartner\characters\`。Qtの固定GenericDataLocationがWindowsの
`AppData/Local`と一致することを確認する。予期しないlayoutでは別の保存先を選ばずエラーにする。
通常の読込ではdirectoryを作成しない。rootとJSONへのsymlink/reparse pointは拒否する。

`config/characters/`は同梱設定として読み取り専用。有効なユーザーJSONは同一IDの同梱設定を上書きして表示する。
ID/filename不一致、duplicate key、重複ID、壊れたJSON、schema不正、上限超過等があれば、ユーザーnamespace全体を
利用不可にして選択画面にエラーを表示する。Characterの同梱設定へのfallbackや、破損fileの削除・自動修復はしない。
設定fileを修復した後に再起動する。保存データはprivateなユーザー領域にあり、repositoryへcommitしない。

更新は読込時digestと現在のuser file digestを共通process間lock下で比較する。異なる場合やlock競合では
CONFLICTとなり、元fileを上書きしない。同directoryの一時fileをflush/fsync後atomic replaceし、原文のexact readbackで
CONFIRMEDとなったときだけ成功にする。残存する他操作の一時fileを整理・削除しない。

FAILEDは入力を保持する。CONFLICTは設定を開き直して最新値を確認する。UNKNOWNは自動再保存せず、
「保存状態を再確認」で非変更readを行う。保存attemptと完全一致するときだけ保存を確認できる。
UNKNOWNの後に加えた編集があれば、その入力を保持し、確認済みrevisionに対する次の明示保存を可能にする。
未確認・不一致・読込失敗では成功にしない。未保存入力は標準のコピー操作で退避できる。

## 原文・容量と会話への投入

新規optional fieldは`user_address`、`summary`、`conversation_traits`、`dialogue_examples`、`world_setting`、
`backstory`、`other_relationships`、`timeline`、`detailed_prompt`。旧JSONには不要で、移行はない。
長い原文は`detailed_prompt`のstringに置き、既存の個別fieldと共存する。

`ExactTextEdit`はQtの表示用テキストとは別に原文と位置対応を保持する。CRLF/CR/LF、Unicodeの段落区切り・NBSP、
絵文字、タブ、記号を、paste、copy、前後移動、native編集、Undo/Redo、保存、読戻しで保持する。
ユーザーの同意なしに要約・整形・Unicode正規化を行わない。list項目を実際に編集した場合だけ行分割を使う。

保存上限は**UTF-8のJSON file全体8 MiB（8,388,608 bytes）**。文字数ではなく、JSON key、構造、escapeも含む。
起動時の無制限読込とメモリ負荷を避けつつ、50,000字の設定を十分扱うための上限である。
最大sizeを超えるfileはbounded readで拒否し、保存時の超過は原文を切り詰めず、未保存のまま保持する。
QLineEditの名前・一人称はQt標準の32,767 UTF-16 code units、複数行欄にそれより小さい文字数制限は設けない。
原文用Undo履歴は編集差分を保持し、各打鍵で長文の全snapshotを積み上げない。

会話への投入は別の上限である。既存の`recent-pairs-v1`は、組立て後の**instructions全体16,384 UTF-8 bytes**、
context全体65,536 unitsを要求する。fieldだけの文字数制限やサービス側model token上限とは異なる。
今回はこのローカル投入上限を通常/永続のCharacter選択で明示し、超過した設定からの会話を拒否する。
保存は可能でも利用できない理由を確認画面・選択時に示し、黙った切詰め、重要設定の脱落、policy緩和をしない。

会話の設定経路は既存の`build_instructions()` → immutable `CharacterActivationPlan` → exact accepted request →
（永続経路は`ChatContextSnapshot`）→ providerを維持する。既存のservice/context経路を置換しない。
保存後は選択画面へ戻り、次の明示選択から新planをreactivateする。現在のaccepted requestの設定は変更しない。
同一Characterの保存済み会話を開く際も、編集前planを再利用せずREADYを通る。通常選択は従来どおりmainを開き、
既存subはそのexact ConversationRefから再開する。Character/Conversation/Turn IDと履歴・contextの付替えはしない。

手動editorはモデルのdraftを受け取り、明示保存前の確認先として利用できる。AI検索・設定生成・長期記憶schema・
将来専用Adapterは追加していない。

## 検証と限界

専用rootの合成データとFake providerだけを使用。実ユーザーSQLite/HKCU、外部API、実TTS/GPU、checkpoint、
依存環境の変更は行っていない。証拠はignored `outputs/character-creation-editing/` に保持する。

- `test_character_editing.py`: 最小作成、省略、前後移動、修正、cancel、再編集、保存失敗、UNKNOWN、競合、
  readonly再確認、追加draft保全、重複作成防止、stale callback、同期再入、保存threadの物理帰還、AppClose、
  namespace破損、音声/LoRA/将来field保全、UTF-8/8 MiB境界。
- `test_character_editing_exec.py`: 4つの別PID・実`app.exec()`。作成→main/sub保存→編集→正常終了→別PID復元。
  Character/main/sub ID、履歴分離、編集前後のimmutable instructionsとFake contextを照合する。
  通常起動の作成/編集→正常終了→別PID復元でもDB非構築を確認する。
- 10,000字/50,000字のUnicode原文保存・完全一致読戻しを確認。50,000字の新規作成と再起動復元もE2Eで検証。
  50,000字の合成入力の計測例はload約12 ms、末尾native編集約10 ms。性能保証値ではない。
- focused最終確認と起動先/タイトル、READY、Navigation、main/sub、rename、Stop、activation/session、AppCloseの
  関連回帰結果は実装報告に記す。Qt画面画像で操作部品・上限理由の表示も確認した。

途中のtest setup不備・回帰FAIL・中断した一括実行を削除していない。選択画面の不要な末尾改行を修正し、
関連moduleを隔離processで再実行した。UNKNOWN再確認時の追加draft消失は隔離した修正前sourceで1 FAILを確認し、
修正後の回帰testはPASS。

既存clipboard FAIL、Qt app-data layout FAIL、native abort/watchdog原因UNKNOWN、continuous full suite未確認は
継続管理する。本機能のコピー確認はQMimeData/selectionであり、実Windows clipboardの既存FAIL解消の証拠ではない。
今回の実Qt検証はoffscreen/Fakeであり、実APIの生成品質、実音声、実ユーザー環境の権限/電源断耐性は未検証。
本検証をcontinuous full suiteの成功とは扱わない。

## 独立レビューへの重点

1. 同梱/user namespaceの優先と、破損時にfallbackしないこと。digest競合・atomic publication・UNKNOWN readback。
2. Qtの原文位置対応とUndo/Redo、長文・Unicode・未変更list/音声/LoRA/unknown fieldの保持。
3. UNKNOWN後の追加draft、保存中/終了開始中の再入、exact thread帰還とGUI callback frameのbarrier。
4. 編集後の同IDへの再activation、main/sub参照と履歴分離、stale menu/panel callback、READY/Stop/Navigation。
5. default persistence OFF、実資産・ユーザーデータを使わないテスト、明示保存だけの限定権限。
