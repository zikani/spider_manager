"""frameless_dialog.py - Reusable modern frameless dialog & message box base classes."""

from __future__ import annotations

from PyQt6.QtCore import Qt, QPoint
from PyQt6.QtWidgets import (
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QSizeGrip,
    QVBoxLayout,
    QWidget,
)

from resources.icons.icons import Icons
from ui.themes.theme_manager import apply_theme_to_window
from utils.icon_manager import icons


class FramelessDialog(QDialog):
    """Base QDialog with frameless rounded chrome, custom draggable title bar, and resize support."""

    def __init__(
        self,
        parent=None,
        *,
        stays_on_top: bool = False,
        resizable: bool = True,
        show_minimize: bool = False,
        tool_window: bool = False,
    ):
        super().__init__(parent)
        self._stays_on_top = bool(stays_on_top)
        self._resizable = bool(resizable)
        self._show_minimize = bool(show_minimize)
        self._tool_window = bool(tool_window)
        self._drag_pos: QPoint | None = None

        self._apply_frameless_flags(super().windowFlags())
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setWindowIcon(icons.get_icon(Icons.SPIDER_LOGO))

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self._container = QFrame(self)
        self._container.setObjectName("dialogContainer")
        outer.addWidget(self._container)

        container_layout = QVBoxLayout(self._container)
        container_layout.setContentsMargins(0, 0, 0, 0)
        container_layout.setSpacing(0)

        # Custom modern title bar
        self._title_bar = QFrame(self._container)
        self._title_bar.setObjectName("dialogTitleBar")
        self._title_bar.setFixedHeight(38)
        tb_layout = QHBoxLayout(self._title_bar)
        tb_layout.setContentsMargins(12, 0, 8, 0)
        tb_layout.setSpacing(8)

        self._title_icon_label = QLabel(self._title_bar)
        self._title_icon_label.setFixedSize(18, 18)
        self._title_icon_label.setPixmap(icons.get_icon(Icons.SPIDER_LOGO).pixmap(18, 18))
        self._title_icon_label.setStyleSheet("background: transparent; border: none;")
        tb_layout.addWidget(self._title_icon_label)

        self._title_bar_label = QLabel(self.windowTitle() or "Spider Manager", self._title_bar)
        self._title_bar_label.setObjectName("dialogTitleLabel")
        self._title_bar_label.setStyleSheet("background: transparent; border: none;")
        tb_layout.addWidget(self._title_bar_label, stretch=1)

        if self._show_minimize:
            self._min_btn = QPushButton("−", self._title_bar)
            self._min_btn.setObjectName("dialogMinBtn")
            self._min_btn.setFixedSize(26, 26)
            self._min_btn.setToolTip("Minimize")
            self._min_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self._min_btn.clicked.connect(self.showMinimized)
            tb_layout.addWidget(self._min_btn)

        self._close_btn = QPushButton("✕", self._title_bar)
        self._close_btn.setObjectName("dialogCloseBtn")
        self._close_btn.setFixedSize(26, 26)
        self._close_btn.setToolTip("Close")
        self._close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._close_btn.clicked.connect(self.reject)
        tb_layout.addWidget(self._close_btn)

        container_layout.addWidget(self._title_bar)

        # Content body
        self._body_widget = QWidget(self._container)
        self._body_widget.setObjectName("dialogBody")
        self.body_layout = QVBoxLayout(self._body_widget)
        self.body_layout.setContentsMargins(16, 14, 16, 16)
        self.body_layout.setSpacing(10)
        container_layout.addWidget(self._body_widget, stretch=1)

        self._size_grip: QSizeGrip | None = None
        if self._resizable:
            grip_row = QHBoxLayout()
            grip_row.setContentsMargins(0, 0, 4, 4)
            grip_row.addStretch()
            self._size_grip = QSizeGrip(self._container)
            self._size_grip.setFixedSize(14, 14)
            grip_row.addWidget(
                self._size_grip, 0, Qt.AlignmentFlag.AlignBottom | Qt.AlignmentFlag.AlignRight
            )
            container_layout.addLayout(grip_row)

        self._title_bar.mousePressEvent = self._title_mouse_press  # type: ignore[method-assign]
        self._title_bar.mouseMoveEvent = self._title_mouse_move  # type: ignore[method-assign]
        self._title_bar.mouseReleaseEvent = self._title_mouse_release  # type: ignore[method-assign]
        self._title_bar.mouseDoubleClickEvent = self._title_double_click  # type: ignore[method-assign]

        apply_theme_to_window(self)

    def _apply_frameless_flags(self, base_flags: Qt.WindowType) -> None:
        win_type = Qt.WindowType.Tool if self._tool_window else Qt.WindowType.Dialog
        flags = base_flags | win_type | Qt.WindowType.FramelessWindowHint
        if self._stays_on_top:
            flags |= Qt.WindowType.WindowStaysOnTopHint
        super().setWindowFlags(flags)

    def setWindowFlags(self, flags: Qt.WindowType) -> None:
        if Qt.WindowType.WindowStaysOnTopHint in flags:
            self._stays_on_top = True
        if Qt.WindowType.Tool in flags:
            self._tool_window = True
        self._apply_frameless_flags(flags)

    def setWindowTitle(self, title: str | None) -> None:
        super().setWindowTitle(title)
        if hasattr(self, "_title_bar_label") and self._title_bar_label is not None:
            self._title_bar_label.setText(title or "")

    def setWindowIcon(self, icon) -> None:
        super().setWindowIcon(icon)
        if (
            hasattr(self, "_title_icon_label")
            and self._title_icon_label is not None
            and icon is not None
        ):
            self._title_icon_label.setPixmap(icon.pixmap(18, 18))

    def _title_mouse_press(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_pos = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            event.accept()

    def _title_mouse_move(self, event) -> None:
        if self._drag_pos is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            self.move(event.globalPosition().toPoint() - self._drag_pos)
            event.accept()

    def _title_mouse_release(self, event) -> None:
        self._drag_pos = None
        event.accept()

    def _title_double_click(self, event) -> None:
        if self._resizable and event.button() == Qt.MouseButton.LeftButton:
            if self.isMaximized():
                self.showNormal()
            else:
                self.showMaximized()


class FramelessMessageBox(FramelessDialog):
    """Modern frameless replacement for QMessageBox prompts."""

    StandardButton = QMessageBox.StandardButton

    def __init__(
        self,
        parent=None,
        title: str = "Notice",
        text: str = "",
        buttons: QMessageBox.StandardButton = QMessageBox.StandardButton.Ok,
        default_button: QMessageBox.StandardButton = QMessageBox.StandardButton.NoButton,
        kind: str = "info",
    ):
        super().__init__(parent, stays_on_top=(parent is None), resizable=False)
        self.setWindowTitle(title)
        self.setMinimumWidth(360)
        self.setMaximumWidth(520)
        self._clicked_button: QMessageBox.StandardButton = (
            default_button
            if default_button != QMessageBox.StandardButton.NoButton
            else QMessageBox.StandardButton.Cancel
        )

        row = QHBoxLayout()
        row.setSpacing(12)

        badge_map = {
            "info": ("i", "#1f6feb"),
            "warning": ("!", "#d29922"),
            "critical": ("✕", "#f85149"),
            "question": ("?", "#a371f7"),
        }
        sym, color = badge_map.get(kind, ("i", "#1f6feb"))
        badge = QLabel(sym)
        badge.setFixedSize(32, 32)
        badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        badge.setStyleSheet(
            f"background: {color}; color: #ffffff; border-radius: 16px; "
            f"font-size: 15px; font-weight: 700;"
        )
        row.addWidget(badge, 0, Qt.AlignmentFlag.AlignTop)

        msg_lbl = QLabel(text)
        msg_lbl.setWordWrap(True)
        msg_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        row.addWidget(msg_lbl, stretch=1)
        self.body_layout.addLayout(row)

        btn_row = QHBoxLayout()
        btn_row.addStretch()

        specs = [
            (QMessageBox.StandardButton.Yes, "Yes", True),
            (QMessageBox.StandardButton.Ok, "OK", True),
            (QMessageBox.StandardButton.No, "No", False),
            (QMessageBox.StandardButton.Cancel, "Cancel", False),
        ]
        for std_btn, label, primary in specs:
            if buttons & std_btn:
                btn = QPushButton(label)
                if primary and std_btn in (
                    QMessageBox.StandardButton.Ok,
                    QMessageBox.StandardButton.Yes,
                ):
                    btn.setObjectName("primary")
                if default_button == std_btn:
                    btn.setDefault(True)
                btn.clicked.connect(lambda _=False, b=std_btn: self._finish(b))
                btn_row.addWidget(btn)

        self.body_layout.addLayout(btn_row)

    def _finish(self, btn: QMessageBox.StandardButton) -> None:
        self._clicked_button = btn
        if btn in (QMessageBox.StandardButton.Ok, QMessageBox.StandardButton.Yes):
            self.accept()
        else:
            self.reject()

    @classmethod
    def show_message(
        cls,
        parent,
        title: str,
        text: str,
        buttons: QMessageBox.StandardButton = QMessageBox.StandardButton.Ok,
        default_button: QMessageBox.StandardButton = QMessageBox.StandardButton.NoButton,
        kind: str = "info",
    ) -> QMessageBox.StandardButton:
        dlg = cls(
            parent,
            title=title,
            text=text,
            buttons=buttons,
            default_button=default_button,
            kind=kind,
        )
        dlg.exec()
        return dlg._clicked_button

    @classmethod
    def information(cls, parent, title: str, text: str) -> QMessageBox.StandardButton:
        return cls.show_message(parent, title, text, kind="info")

    @classmethod
    def warning(cls, parent, title: str, text: str) -> QMessageBox.StandardButton:
        return cls.show_message(parent, title, text, kind="warning")

    @classmethod
    def critical(cls, parent, title: str, text: str) -> QMessageBox.StandardButton:
        return cls.show_message(parent, title, text, kind="critical")

    @classmethod
    def question(
        cls,
        parent,
        title: str,
        text: str,
        buttons: QMessageBox.StandardButton = QMessageBox.StandardButton.Yes
        | QMessageBox.StandardButton.No,
        default_button: QMessageBox.StandardButton = QMessageBox.StandardButton.No,
    ) -> QMessageBox.StandardButton:
        return cls.show_message(
            parent, title, text, buttons=buttons, default_button=default_button, kind="question"
        )


class FramelessInputDialog(FramelessDialog):
    """Modern frameless replacement for QInputDialog.getText."""

    def __init__(self, parent=None, title: str = "Input", label: str = "", text: str = ""):
        super().__init__(parent, stays_on_top=(parent is None), resizable=False)
        from PyQt6.QtWidgets import QLineEdit

        self.setWindowTitle(title)
        self.setMinimumWidth(380)

        if label:
            lbl = QLabel(label)
            lbl.setWordWrap(True)
            self.body_layout.addWidget(lbl)

        self._edit = QLineEdit(text)
        self.body_layout.addWidget(self._edit)

        btn_row = QHBoxLayout()
        btn_row.addStretch()
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        ok_btn = QPushButton("OK")
        ok_btn.setObjectName("primary")
        ok_btn.setDefault(True)
        ok_btn.clicked.connect(self.accept)
        btn_row.addWidget(cancel_btn)
        btn_row.addWidget(ok_btn)
        self.body_layout.addLayout(btn_row)

        self._edit.setFocus()

    @classmethod
    def get_text(cls, parent, title: str, label: str, text: str = "") -> tuple[str, bool]:
        dlg = cls(parent, title=title, label=label, text=text)
        ok = dlg.exec() == FramelessDialog.DialogCode.Accepted
        return dlg._edit.text(), ok
