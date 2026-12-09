"""Qt signals for download lifecycle (main thread)."""

from PyQt6.QtCore import QObject, pyqtSignal


class DownloadBridge(QObject):
    """Emitted from asyncio callbacks; receivers run on GUI thread."""

    tasks_changed = pyqtSignal()  # type: ignore[call-arg]
    tasks_loaded = pyqtSignal()  # type: ignore[call-arg]
    stats_changed = pyqtSignal()  # type: ignore[call-arg]
    task_progress = pyqtSignal(str)  # type: ignore[call-arg]
    pause_resume_requested = pyqtSignal(str)  # type: ignore[call-arg]
