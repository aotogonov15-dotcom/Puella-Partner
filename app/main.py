"""Application entry point for Irodori Partner."""

from __future__ import annotations

import sys

from PySide6.QtWidgets import QApplication, QMessageBox

from app.main_window import MainWindow
from app.services.character_profile_loader import (
    CharacterProfileError,
    load_character_profile,
)


def main() -> int:
    app = QApplication(sys.argv)
    try:
        character_profile = load_character_profile()
    except CharacterProfileError as exc:
        QMessageBox.critical(
            None,
            "起動エラー",
            f"キャラクター設定を読み込めませんでした。\n{exc}",
        )
        return 1

    window = MainWindow(character_profile=character_profile)
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
