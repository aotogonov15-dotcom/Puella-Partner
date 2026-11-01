# Personal Local — Windows OS読取境界 / Offline

基準0b169f2。既存consent/source/単回消費へWindows観測を追加する。
本番issuer、本人承認、鍵供給、namespace provisionは引き続きCLOSED。実認可未発行、旧source CLOSED、RealTTS NO-GO。

## 境界と責任

`WindowsConsentObserver.native()`は読取専用observerを作る。作成時はOSを呼ばず、明示した
`snapshot()`/`check()`だけがOSを読む。設定SID/pathや環境変数LOCALAPPDATAは採用しない。
実backendの結果はconsent receiptやLaunchではない。`from_windows_fixture`は登録済みfixture observerだけを受け、
native observer/APIから合成発行へ入る経路を拒否する。本番の四つの入口と`source_key(REAL)`は変更しない。

`_WindowsReadAPI`は既存`WindowsPrivacy(strict_release=True)`のprocess token SID取得・厳格releaseを使う。
thread impersonation tokenがある、取得結果が不明、想定したローカル/domain account SIDでない場合は拒否する。
現在のconsent SID形式は既存契約のS-1-5-21系を維持し、他account種別を自動採用しない。
SIDはOSアカウント識別であり、本人の在席・意思や同一SIDの悪意あるコードへの防御の証明にはならない。

`windows_local_appdata()`はKnown Folder APIのFOLDERID_LocalAppData、DONT_VERIFYを使う。
作成flagやfallbackはなく、HRESULT不成功、空値、非正規pathは拒否する。
shell32/ole32はSYSTEM32検索でロードする。戻されたメモリは同じ呼出しの中で一度だけ解放する。
既存launcherのCSIDL関数と挙動は変更しない。

## namespace観測

固定namespaceは`<OS取得LocalAppData>\PuellaPartnerRealTTSAuthority\v1\`。
Known Folder自体のowner SIDと祖先実体identityをsnapshotへ固定する。
namespace親・v1・consumption・marker/database/ready・予約directory/recordには既存の厳格private DACL policyを使う。
OS共通祖先にはprivate directory用DACLを要求せず、reparse・canonical名・実体identityを検査する。

同じ短期HANDLE custodyで全祖先を順に開き、delete sharingを拒否する。handleからreparse/type/link/delete状態、
128-bit file ID、canonical DOS名を読む。末端の同じhandleへGetSecurityInfoでownerとDACLを要求し、
owner SIDを照合し、既存`check_private_dacl`へ渡す。返却前にも同じhandle群のidentityを確認する。
予約前に限るmissing観測は、確定したFILE/PATH_NOT_FOUNDと既存祖先の完全なprefixがある場合だけ許す。
通常のcurrent/reopenで欠落を許さない。未知の取得結果をmissingへ変換しない。

期待identityは不変データとして保持するが、正の判定はキャッシュしない。毎回現在のOS観測を照合する。
SID/Known Folder/owner/DACL/identityの不一致・UNKNOWNはobserverを不可逆に失効する。
新しい保存先や初期化へfallbackしない。取得/解放のUNKNOWNは既存のnative custody保持を再利用し、
未確認HANDLEや割当を二度解放して成功へ変換しない。

HANDLEによる保証は各観測scopeに限る。返却後の任意path操作全体をOS transactionにするものではない。
敵対的な同時path交換に対するsandbox、同一SIDの攻撃、台帳全体の削除/巻戻し、媒体/電源断耐性を追加保証しない。
LocalAppData全体のACL変更・修復や、OS共有祖先へ新policyを適用する操作はない。

## 既存承認への接続

合成Windows observerはOS APIと同じvalidatorを通す明示fixtureで、実アカウントとは別realmである。
`SyntheticConsentEnvironment.from_windows_fixture`は観測SID/pathから環境を作り、不変Windows bindingを保持する。
表示する`ConsentSubject`へこのbindingを含め、同じdigestを既存source予約/envelopeへ結ぶ。
表示後と各currentでSID/path/bindingを再照合し、trial rootとnamespaceの重複も拒否する。

sourceの既存排他registry、writer、予約・発行順、単回予算は再実装しない。
各内部gateは新規予約をしない。失効は新規effectを閉じるが、既存asset leaseのrelease、Native owner、
保存・WAV・AppCloseのcleanup責任を閉じない。旧Real、通常Local、旧Fakeを緩和しない。

## 検証範囲

Native読取関数もFake DLL/Win32事実で実行し、実SID/ACL/Known Folderへのnative呼出しは行わない。
合成OS観測と実filesystemのfixture identity検査は、実OSのSID/owner/DACL効力の実証ではない。
実namespace・鍵を作成/変更/読取しない。実runtime/assets/Worker/GPU/TTS/APIは使わない。

focused/関連回帰、Astra Highレビュー、途中FAIL/TIMEOUTは`outputs/local-windows-task-p01/report.json`に記録する。
最初のfocusedは180秒Host TIMEOUTで未完了。部分PASSを全体成功へ昇格させない。
元のGUI連続準備FAIL、REQUEST/AV/scale、過去cleanup UNKNOWNは保持し、再調査しない。
全repository/Windows全module/scale、実OSのABI/ACL効力、本番provisionと鍵・本人承認は別条件として残る。

## 今回の判定

限定Offline STOP。OS境界の合成検証とコードレビューは成立したが、必要な既存Native回帰が未到達である。

| Evidence（outputs配下） | 結果 | 意味 |
|---|---|---|
| local-windows-api-p01 | 23 PASS / verification valid | Fake DLLのWin32読取関数、正常Fake発行、realm拒否 |
| local-windows-contract-p01 | 128 PASS / valid | OS不一致、再開、別PID/root競合、UNKNOWN、既存consent/launcher |
| local-windows-custody-p01 | 26 PASS / valid | identity swap、close UNKNOWN、失効後の既存asset scope解放2例 |
| local-windows-astra-red-p01 | 2 FAIL | 公開subject構築による重複検査迂回の反例 |
| local-windows-final-related-p01 | 21 PASS / 1 FAIL | 修正反例2/正常分離/OS変更12はPASS、旧Native試験はACTIVE前で失敗 |
| local-windows-native-cleanup-p01 | 1 FAIL | 限定単独条件もACTIVE前で失敗。revoke後queue/WAV cleanup未到達 |

最後の2 runはworker_lost/process_start_timeout、approval/source revoked=False。
原因はUNKNOWN。新OS分岐を使わない旧経路だが、それだけで無関係・環境要因とは断定しない。
追加再試行やtimeout変更・推測の製品修正は行わない。verification.jsonも未生成で、全成功として扱わない。
失敗runのnative-exact-return completeとHost帰還/Job0は、未到達の正常revoke回帰を代替しない。

Astra HighのP2（capture以外の公開dataclass constructor/replaceでtrial/namespace重複検査を迂回）は、
独立して有効なconfig/specを使う2反例で確認した。captureと共通の表示前/後検証へ同じ条件を適用し、
修正後2 PASSを確認。追加コードblockingは0だが、統合READYは保留という再レビュー判定を維持する。
Reviewer自身の実行は0。初期focusedは16 partial PASS/1 FAIL後TIMEOUTで、末尾asset scope帰還は未観測。

レビュー済みOS境界のlocal commitは、残るNative回帰・実OS確認・本番承認source・鍵・provisionの承認を意味しない。
