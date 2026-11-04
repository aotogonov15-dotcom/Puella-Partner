"""GUI intents for whole-store copies on the existing storage owner."""
from .backup import BackupResult

_MESSAGES = {
    "backup_complete": "バックアップを作成し、内容の整合性を確認しました。",
    "restore_complete": "新しい保存先に復元しました。現在のデータは変更していません。",
    "backup_verified": "バックアップの形式・ハッシュ・データ整合性を確認しました。",
}

_REASONS = {
    "backup_destination_exists": "指定した出力先は既に存在します。別の新しいフォルダー名を指定してください。",
    "backup_destination_parent_missing": "親フォルダーが見つかりません。既存フォルダー内の新しい名前を指定してください。",
    "backup_destination_related": "元の保存先やその配下は出力先にできません。別の場所を指定してください。",
    "backup_failed": "書き込み権限・空き容量・保存先の状態を確認してください。",
    "restore_failed": "書き込み権限・空き容量・保存先の状態を確認してください。",
    "backup_size_limit": "件数または容量が対応上限を超えています。データは切り捨てません。",
    "backup_hash_mismatch": "バックアップの内容が変更または破損しています。元のバックアップを保全してください。",
    "backup_unsafe_path": "リンクされたファイルや保存先は対象外です。通常のフォルダーを指定してください。",
    "backup_source_unsettled": "保存結果が未決着です。会話・記憶の保存結果を確認してください。",
    "backup_source_unavailable": "保存先の状態を確認できません。保留中の保存結果を先に確認してください。",
}


class DataProtectionControls:
    def _protection_init(self):
        self._protection_job = None
        self.protection_result = None
        self.protection_operation = ""

    @property
    def protection_busy(self):
        return self._protection_job is not None

    @property
    def can_protect_data(self):
        return bool(self.idle_boundary() and self.snapshot is not None
                    and not self.shutdown_unconfirmed and self._memory_database_available
                    and not self._jobs and self.can_configure_audio)

    def protect_data(self, operation, *paths):
        self._owner()
        if operation not in ("create_backup", "restore_backup", "verify_backup"):
            return False
        if not self.can_protect_data:
            return False
        self._revoke_access()
        self.protection_result = None
        self.protection_operation = operation
        # Install the busy boundary before notifying any UI/reentrant observer.
        future = self.storage.submit(operation, *paths)
        self._protection_job = future
        self._announce("data_protection", "データを検証しています。処理中は会話・設定変更を待ってください。")
        return True

    def _poll_protection(self):
        future = self._protection_job
        if future is None or not future.done():
            return
        try:
            result = future.result()
            if type(result) is not BackupResult:
                raise ValueError()
        except Exception:
            result = BackupResult("unknown", "operation_unknown", None)
        self._protection_job = None
        self.protection_result = result
        if result.outcome == "complete":
            text = _MESSAGES.get(result.code, "データの検証が完了しました。")
        elif result.outcome == "rejected":
            text = "処理できません。形式・整合性・保存先の状態を確認してください。既存データは置換しません。"
        elif result.outcome == "partial":
            text = "処理は完了していません。新しい出力先に途中のファイルが残る場合があります。既存データは置換しません。"
        else:
            text = "処理結果は未確認です。成功として扱わず、出力先を確認してください。既存データは置換しません。"
        self.notice = text
        if not self.closing:
            self._announce("idle", text)
        self.protection_completed.emit(result)
        self.changed.emit()
