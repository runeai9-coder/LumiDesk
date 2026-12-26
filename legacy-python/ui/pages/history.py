"""History page: past chat sessions and the tool audit log."""

from __future__ import annotations

from typing import Dict, List, Optional

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)


def _short_time(value: object) -> str:
    text = str(value or "")
    return text[:16].replace("T", " ")


class HistoryPage(QWidget):
    """Session browser + audit-log viewer over the SQLite ``Storage``."""

    def __init__(self, storage, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.storage = storage
        self._sessions: List[Dict] = []
        self._current_session_id: Optional[str] = None

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 14, 18, 14)
        root.setSpacing(10)
        title = QLabel("History", self)
        title.setObjectName("Heading")
        root.addWidget(title)

        self.tabs = QTabWidget(self)

        # Sessions tab -------------------------------------------------- #
        sessions_tab = QWidget(self.tabs)
        sessions_layout = QVBoxLayout(sessions_tab)
        sessions_layout.setContentsMargins(6, 8, 6, 6)
        row = QHBoxLayout()
        self.session_list = QListWidget(sessions_tab)
        self.session_list.setMinimumWidth(280)
        self.session_list.currentItemChanged.connect(lambda *_a: self._load_selected_session())
        row.addWidget(self.session_list, 1)
        right = QVBoxLayout()
        self.session_viewer = QPlainTextEdit(sessions_tab)
        self.session_viewer.setReadOnly(True)
        self.session_viewer.setPlaceholderText("Select a session to read it.")
        right.addWidget(self.session_viewer, 1)
        button_row = QHBoxLayout()
        self.delete_session_btn = QPushButton("Delete session", sessions_tab)
        self.delete_session_btn.setObjectName("Danger")
        self.delete_session_btn.clicked.connect(self.delete_selected_session)
        button_row.addWidget(self.delete_session_btn)
        self.clear_history_btn = QPushButton("Clear all history", sessions_tab)
        self.clear_history_btn.setObjectName("Danger")
        self.clear_history_btn.clicked.connect(self.clear_history)
        button_row.addWidget(self.clear_history_btn)
        button_row.addStretch(1)
        right.addLayout(button_row)
        row.addLayout(right, 2)
        sessions_layout.addLayout(row)
        self.tabs.addTab(sessions_tab, "Chat sessions")

        # Audit tab ----------------------------------------------------- #
        audit_tab = QWidget(self.tabs)
        audit_layout = QVBoxLayout(audit_tab)
        audit_layout.setContentsMargins(6, 8, 6, 6)
        filter_row = QHBoxLayout()
        filter_row.addWidget(QLabel("Show", audit_tab))
        self.audit_filter = QComboBox(audit_tab)
        self.audit_filter.addItems(["All events", "Failures only", "Needed confirmation"])
        self.audit_filter.currentIndexChanged.connect(lambda _i: self.refresh_audit())
        filter_row.addWidget(self.audit_filter)
        filter_row.addStretch(1)
        self.refresh_audit_btn = QPushButton("Refresh", audit_tab)
        self.refresh_audit_btn.clicked.connect(self.refresh_audit)
        filter_row.addWidget(self.refresh_audit_btn)
        self.clear_audit_btn = QPushButton("Clear audit log", audit_tab)
        self.clear_audit_btn.setObjectName("Danger")
        self.clear_audit_btn.clicked.connect(self.clear_audit)
        filter_row.addWidget(self.clear_audit_btn)
        audit_layout.addLayout(filter_row)

        self.audit_table = QTableWidget(0, 6, audit_tab)
        self.audit_table.setHorizontalHeaderLabels(
            ["Time", "Tool", "OK", "Confirmation", "Seconds", "Preview"]
        )
        self.audit_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.audit_table.setSelectionBehavior(QTableWidget.SelectRows)
        header = self.audit_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(5, QHeaderView.Stretch)
        self.audit_table.itemSelectionChanged.connect(self._show_audit_detail)
        audit_layout.addWidget(self.audit_table, 1)
        self.audit_detail = QPlainTextEdit(audit_tab)
        self.audit_detail.setReadOnly(True)
        self.audit_detail.setMaximumHeight(110)
        self.audit_detail.setPlaceholderText("Select an audit row for full arguments/result.")
        audit_layout.addWidget(self.audit_detail)
        self.tabs.addTab(audit_tab, "Audit log")

        root.addWidget(self.tabs, 1)
        self.refresh()

    # ------------------------------------------------------------------ #
    # Sessions
    # ------------------------------------------------------------------ #
    def refresh(self) -> None:
        try:
            self._sessions = list(self.storage.list_sessions(limit=200))
        except Exception:  # noqa: BLE001
            self._sessions = []
        self.session_list.blockSignals(True)
        self.session_list.clear()
        for session in self._sessions:
            title_text = str(session.get("title") or "Untitled session")
            label = f"{title_text}\n{_short_time(session.get('updated_at'))} · {session.get('message_count', 0)} messages"
            if session.get("model_slot"):
                label += f" · {session.get('model_slot')}"
            item = QListWidgetItem(label)
            item.setData(Qt.UserRole, str(session.get("id") or ""))
            self.session_list.addItem(item)
        self.session_list.blockSignals(False)
        if self._sessions and self.session_list.count():
            self.session_list.setCurrentRow(0)
            self._load_selected_session()
        else:
            self.session_viewer.clear()
        self.refresh_audit()

    def _load_selected_session(self) -> None:
        item = self.session_list.currentItem()
        if item is None:
            return
        session_id = str(item.data(Qt.UserRole) or "")
        self._current_session_id = session_id or None
        try:
            messages = self.storage.list_messages(session_id)
        except Exception:  # noqa: BLE001
            messages = []
        lines: List[str] = []
        for message in messages:
            role = str(message.get("role") or "")
            when = _short_time(message.get("created_at"))
            content = str(message.get("content") or "")
            lines.append(f"[{when}] {role.upper()}\n{content}\n")
        self.session_viewer.setPlainText("\n".join(lines) if lines else "(empty session)")

    def delete_selected_session(self) -> None:
        if not self._current_session_id:
            return
        try:
            self.storage.delete_session(self._current_session_id)
        except Exception:  # noqa: BLE001
            pass
        self._current_session_id = None
        self.refresh()

    def clear_history(self) -> None:
        answer = QMessageBox.question(
            self,
            "Clear all history?",
            "Delete every saved chat session and message? Notes and the audit "
            "log are kept. This cannot be undone.",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return
        try:
            self.storage.clear_history()
        except Exception:  # noqa: BLE001
            pass
        self._current_session_id = None
        self.refresh()

    # ------------------------------------------------------------------ #
    # Audit log
    # ------------------------------------------------------------------ #
    def refresh_audit(self) -> None:
        mode = self.audit_filter.currentText() if hasattr(self, "audit_filter") else "All events"
        try:
            if mode == "Failures only":
                rows = self.storage.list_audit(limit=300, ok=False)
            else:
                rows = self.storage.list_audit(limit=300)
        except Exception:  # noqa: BLE001
            rows = []
        if mode == "Needed confirmation":
            rows = [r for r in rows if str(r.get("confirmation_status")) in ("required", "approved", "granted")]
        self.audit_table.setRowCount(0)
        for row_data in rows:
            row = self.audit_table.rowCount()
            self.audit_table.insertRow(row)
            status = str(row_data.get("confirmation_status") or "")
            if mode == "Needed confirmation" and status not in ("required", "approved", "granted"):
                continue
            values = [
                _short_time(row_data.get("timestamp")),
                str(row_data.get("tool") or ""),
                "yes" if row_data.get("ok") else "NO",
                status,
                f"{float(row_data.get('duration_sec') or 0):.2f}",
                str(row_data.get("result_preview") or "")[:160],
            ]
            for col, value in enumerate(values):
                cell = QTableWidgetItem(value)
                if col == 2:
                    cell.setTextAlignment(Qt.AlignCenter)
                self.audit_table.setItem(row, col, cell)
            # Stash the full row for the detail pane.
            self.audit_table.item(row, 0).setData(Qt.UserRole, row_data)

    def _show_audit_detail(self) -> None:
        selected = self.audit_table.selectedItems()
        if not selected:
            return
        row_data = selected[0].data(Qt.UserRole)
        if not isinstance(row_data, dict):
            return
        import json

        try:
            arguments = json.dumps(row_data.get("arguments") or {}, indent=2, ensure_ascii=False, default=str)
        except Exception:  # noqa: BLE001
            arguments = str(row_data.get("arguments") or "")
        self.audit_detail.setPlainText(
            f"tool: {row_data.get('tool')}\n"
            f"ok: {row_data.get('ok')}  confirmation: {row_data.get('confirmation_status')}\n"
            f"error: {row_data.get('error') or '-'}\n"
            f"arguments:\n{arguments}\n"
            f"result preview:\n{row_data.get('result_preview') or ''}"
        )

    def clear_audit(self) -> None:
        answer = QMessageBox.question(
            self,
            "Clear audit log?",
            "Delete every audit record? Tool actions will still be checked "
            "before they run; this only erases the history.",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return
        try:
            self.storage.clear_audit()
        except Exception:  # noqa: BLE001
            pass
        self.refresh_audit()
