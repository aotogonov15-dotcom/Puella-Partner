# Secure Fresh Rootとオフライン実行経路

2026-10-24 JST。開始HEAD `872b5ec50692dd9a142f267ee19f389fae4865d3`、
branch `codex/current-v2-bounded-real-llm-prep`。実SID/ACL/credential、実helper/T0、
正式登録/発行、実source有効化、実API/GPU/TTSは今回実行しない。

## 作成責任と安全契約

Response03の適用前Astraレビューは、完全pin照合PASS／実行STOPであった。
正式initializeのRootとAuthority directoryが通常mkdirで作られ、本人/SYSTEM限定private DACLを
作成時点で保証しなかったことがblockingである。旧trialのhelper枠とT0は再利用しない。

既存`WindowsPrivacy`のDACL契約を再利用する、排他的`fresh_directory` contextを追加した。
既存の`directory()`による採用やACL修復とは別の操作で、既存objectは開かない。
`NtCreateFile(FILE_CREATE)`へprotected DACLを渡し、同じ呼出しで新規directoryのhandleを受け取る。
Rootを先に作ってfresh条件を回避することはない。

- 全祖先をreparse非追跡で開き、directory属性、link数1、delete-pendingでないこと、File ID、最終DOS pathを検証する。
  delete sharingを許可しないhandleを保持し、祖先のrename/置換を拒否する。
- 最も近い親handleに対するleaf名で原子的に作成する。FILE_OPEN_IF等へのfallbackはない。
  新規handleの属性/link数/identity/pathとhandle-based DACLが成功するまで使用しない。
  保持したhandleで検証を完結させ、別descriptor解放責任を持つ既存path-based検査へ委譲しない。
- `PreparedRealTrialPaths`の正式initialize内でだけcontextを保持する。Authority新trial directoryは
  PREPARING/Registry publicationより前、Rootは子ディレクトリ/Store使用より前に作成・検査する。
  既存Registry排他/完全pin/source singleton/credential ownerを変更しない。
- Rootと当該Authority directoryのhandleは、bootstrap子の帰還、Store/Settings物理回収、登録readbackまで保持する。
  終了時に新規objectのidentity/DACLと全祖先のidentityを再検査し、handleは一度だけ閉じる。
- UNKNOWNのCloseHandle/LocalFree、NtCreateFileの帰還喪失、予期しないSTATUS_PENDINGは同一frameで責任を保持し、
  再close/再作成・正常終了へ進まない。既存登録callerも戻らず保持される。
  部分作成は削除/修復/採用せず、既存fresh-root/Registry検査で後続を拒否する。

共有のSmoke/Fake pathsには既存の作成方式を維持し、正式real pathsだけがprivate作成hookを使う。
認可・保存schema・送信枠・cleanup owner・default persistenceには変更がない。

APIの根拠はMicrosoftの[NtCreateFile](https://learn.microsoft.com/en-us/windows/win32/api/winternl/nf-winternl-ntcreatefile)、
[OBJECT_ATTRIBUTES](https://learn.microsoft.com/en-us/windows/win32/api/ntdef/ns-ntdef-_object_attributes)、
[CreateFileW sharing](https://learn.microsoft.com/en-us/windows/win32/api/fileapi/nf-fileapi-createfilew)を参照。
これらの仕様照合とMock試験は、実Windows DACL成功の証拠ではない。
特にdirectory用CreateOptionsの組合せ、ABI、Windowsのsharing/DACLの実挙動は未検証であり、
実作成の拒否・UNKNOWNをMockのPASSで解消したとは扱わない。

## 一連のオフライン検証

`test_secure_offline_pipeline.py`は、既存Native Isolationを全Python PIDのimport/collection前に設置する。
実SID/ACL/credential/network/SDK/GPU/保護先アクセス拒否は維持する。
合成identity/Mock credential/Mock clock、repository外の新しい専用fixtureだけを使う。
実source fileはNone/空集合のまま、各テストprocessのglobalへ合成literalだけを供給する。

helper main/T0 marker公開/同一window/完全pin生成から始め、helperが生成した各singleton sourceの
literalを照合し、実際のoperation guardへ渡す。正式アルゴリズムのfresh Root/Authority作成、
別PIDのbootstrap/Store/main Conversation/Settings/readback、Registry/内外予算の一度限りの発行、
通常Windows Qt送信ボタンを一連に通す。
新規fixture Authorityへだけ既存begin実装を供給するtest専用substitutionを使い、実外部Authorityには触れない。
SDK境界は固定Fakeであり、実通信はNative guardでも拒否される。

成功経路はCompleted表示とSUCCEEDEDの本文一致、final-only Fake Speech、未送信draftの正式file保存、
AppClose中の新規送信拒否、Store/Settings/client/lease/WAV/Fake worker/Qtの物理回収を照合する。
模擬provider TIMEOUT経路は再送なし、FAILED保存、内外枠1の消費保持、Speechなし、正常回収を照合する。
UNKNOWN時の責任保持・保存失敗/凍結draft/取下げはfocused回帰でも確認する。

実native作成関数の別テストは、in-memory Win32/NT Mockだけでdescriptor付き原子作成、並行競合、
reparse、path/identity置換、ACL不一致、partial/return loss、UNKNOWN回収を検証する。
合成privacy substituteによるE2Eを、実NT handle/DACLの成功へ読み替えない。
Gitの固定3値envとQt初回importの親PATH差分は既存fresh-process合成probeを併せて検証する。

最終件数・途中FAIL/ERROR/TIMEOUT・独立レビュー実行証拠・commit・Usageは、このTaskの
`outputs/secure-fresh-root-01/`へ記録する。過去の異常を後続PASSで消さず、continuous full suiteとも区別する。

## 次の実試験へ進む条件

実Windows DACL/native作成、実SID/credential/Registry/認可/SDK/APIは未検証・未認可のまま。
次は新HEADを対象に、新trial/root/private Evidence、操作回数、T0/期限/費用/停止条件への新たな明示承認を要する。
旧trialの枠/T0や保護済み証拠を転用せず、完全pinとactivation/reseal差分を適用前Astraレビューする。
実行時のprivate新規作成/検査とidentity/credential一致が成立した場合のみ、承認された最大1送信へ進む。
不一致/UNKNOWN/cleanup未完は停止し、再作成・再発行・自動trial切替は行わない。
