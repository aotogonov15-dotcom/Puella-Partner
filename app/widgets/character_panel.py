"""Character portrait panel for the desktop UI."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import QLabel, QSizePolicy, QWidget


PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PORTRAIT_PATH = (
    PROJECT_ROOT / "assets" / "private" / "madoka" / "portrait_neutral.png"
)
DEFAULT_IMAGE_SCALE = 1.0
DEFAULT_MISSING_MESSAGE = "立ち絵が見つかりません"


class CharacterPanel(QLabel):
    """A panel that keeps the source portrait scaled to the available space."""

    def __init__(
        self,
        image_path: Path | str = DEFAULT_PORTRAIT_PATH,
        image_scale: float = DEFAULT_IMAGE_SCALE,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._source_pixmap: QPixmap | None = None
        self._image_path = Path(image_path)
        self._image_scale = image_scale

        self.setAlignment(Qt.AlignCenter)
        self.setMinimumWidth(360)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setStyleSheet(
            """
            QLabel {
                background: #f6f1eb;
                border-right: 1px solid #d7d1c9;
                color: #5c554c;
                font-size: 16px;
            }
            """
        )

        self.load_portrait(self._image_path)

    @property
    def image_path(self) -> Path:
        return self._image_path

    @property
    def image_scale(self) -> float:
        return self._image_scale

    def set_image_scale(self, image_scale: float) -> None:
        self._image_scale = image_scale
        self._update_scaled_pixmap()

    def load_portrait(self, image_path: Path | str) -> None:
        self._image_path = Path(image_path)

        if not self._image_path.exists():
            self._show_missing_portrait()
            return

        pixmap = QPixmap(str(self._image_path))
        if pixmap.isNull():
            self._show_missing_portrait()
            return

        self._source_pixmap = pixmap
        self.setText("")
        self._update_scaled_pixmap()

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt override name
        super().resizeEvent(event)
        self._update_scaled_pixmap()

    def _show_missing_portrait(self) -> None:
        self._source_pixmap = None
        self.setPixmap(QPixmap())
        self.setText(DEFAULT_MISSING_MESSAGE)

    def _update_scaled_pixmap(self) -> None:
        if self._source_pixmap is None:
            return

        target_size = QSize(
            int(self.width() * self._image_scale),
            int(self.height() * self._image_scale),
        )
        scaled = self._source_pixmap.scaled(
            target_size,
            Qt.KeepAspectRatio,
            Qt.SmoothTransformation,
        )
        self.setPixmap(scaled)
