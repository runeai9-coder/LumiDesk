"""Skills page: built-in and custom one-click Ember commands."""

from __future__ import annotations

import uuid
from typing import Callable, Dict, List, Optional

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFrame,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

_SLOTS = ["orchestrator", "coder", "backup", "vision"]

BUILTIN_SKILLS: List[Dict[str, str]] = [
    {
        "id": "builtin-screen-check",
        "name": "Screen check",
        "description": "Ember looks at the focused window and suggests the next step.",
        "slot": "orchestrator",
        "prompt": "Look at my screen and tell me what app/window is focused, what is happening on it, and the safest next step.",
        "builtin": True,
    },
    {
        "id": "builtin-second-opinion",
        "name": "Second opinion",
        "description": "Routes to the Backup model for a careful independent review.",
        "slot": "backup",
        "prompt": "Ember, second opinion: {topic}",
        "builtin": True,
    },
    {
        "id": "builtin-code-mode",
        "name": "Code mode",
        "description": "Routes coding work to the Coder model with IDE-aware detection.",
        "slot": "coder",
        "prompt": "Ember, code mode. {topic}",
        "builtin": True,
    },
    {
        "id": "builtin-blender",
        "name": "Blender script",
        "description": "Writes a temporary Blender Python script and renders it headlessly.",
        "slot": "coder",
        "prompt": "Write and run a Blender Python script that {topic}",
        "builtin": True,
    },
    {
        "id": "builtin-note",
        "name": "Quick note",
        "description": "Saves a note instantly — no model needed.",
        "slot": "orchestrator",
        "prompt": "note to self: {topic}",
        "builtin": True,
    },
    {
        "id": "builtin-file-summary",
        "name": "Summarise a file",
        "description": "Reads a local file and summarises it (path in the topic box).",
        "slot": "orchestrator",
        "prompt": "Read the file {topic} and summarise it in plain language.",
        "builtin": True,
    },
]


class _SkillDialog(QDialog):
    def __init__(self, skill: Optional[Dict] = None, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Edit skill" if skill else "New skill")
        self.setMinimumWidth(460)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.name_edit = QLineEdit(skill.get("name", "") if skill else "", self)
        form.addRow("Name", self.name_edit)
        self.desc_edit = QLineEdit(skill.get("description", "") if skill else "", self)
        form.addRow("Description", self.desc_edit)
        self.slot_combo = QComboBox(self)
        self.slot_combo.addItems(_SLOTS)
        if skill:
            index = self.slot_combo.findText(str(skill.get("slot") or "orchestrator"))
            if index >= 0:
                self.slot_combo.setCurrentIndex(index)
        form.addRow("Preferred slot", self.slot_combo)
        self.prompt_edit = QPlainTextEdit(skill.get("prompt", "") if skill else "", self)
        self.prompt_edit.setPlaceholderText("Prompt sent to Ember. Use {topic} for the topic box on the card.")
        self.prompt_edit.setMinimumHeight(90)
        form.addRow("Prompt", self.prompt_edit)
        layout.addLayout(form)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel, self)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def values(self) -> Dict[str, str]:
        return {
            "name": self.name_edit.text().strip(),
            "description": self.desc_edit.text().strip(),
            "slot": self.slot_combo.currentText(),
            "prompt": self.prompt_edit.toPlainText().strip(),
        }


class SkillsPage(QWidget):
    """One-click command cards.  Custom skills persist in ``config['skills']``."""

    skill_run_requested = Signal(str)
    skills_changed = Signal()

    def __init__(
        self,
        config: dict,
        save_callback: Optional[Callable[[dict], None]] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.config = config
        self._save_callback = save_callback

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 14, 18, 14)
        root.setSpacing(10)
        header = QHBoxLayout()
        title = QLabel("Skills", self)
        title.setObjectName("Heading")
        header.addWidget(title)
        header.addStretch(1)
        self.add_btn = QPushButton("New skill", self)
        self.add_btn.setObjectName("Primary")
        self.add_btn.clicked.connect(self._add_skill)
        header.addWidget(self.add_btn)
        root.addLayout(header)
        hint = QLabel(
            "Skills send a ready-made prompt to Ember. “{topic}” is replaced with the "
            "text in the card's topic box. Built-in skills cannot be deleted; your own skills are saved in settings.",
            self,
        )
        hint.setObjectName("Dim")
        hint.setWordWrap(True)
        root.addWidget(hint)

        self.scroll = QScrollArea(self)
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.NoFrame)
        self.host = QWidget(self.scroll)
        self.host_layout = QVBoxLayout(self.host)
        self.host_layout.setContentsMargins(2, 2, 2, 2)
        self.host_layout.setSpacing(10)
        self.host_layout.addStretch(1)
        self.scroll.setWidget(self.host)
        root.addWidget(self.scroll, 1)
        self.refresh()

    # ------------------------------------------------------------------ #
    def _all_skills(self) -> List[Dict]:
        custom = self.config.get("skills") or []
        skills: List[Dict] = []
        for item in BUILTIN_SKILLS:
            skills.append(dict(item))
        for item in custom:
            if isinstance(item, dict) and item.get("name"):
                merged = dict(item)
                merged.setdefault("id", uuid.uuid4().hex)
                merged.setdefault("description", "")
                merged.setdefault("slot", "orchestrator")
                merged.setdefault("prompt", "")
                merged["builtin"] = False
                skills.append(merged)
        return skills

    def refresh(self) -> None:
        while self.host_layout.count() > 1:
            item = self.host_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        for skill in self._all_skills():
            self.host_layout.insertWidget(self.host_layout.count() - 1, self._make_card(skill))

    def _make_card(self, skill: Dict) -> QFrame:
        card = QFrame(self.host)
        card.setObjectName("Card")
        card.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        layout = QVBoxLayout(card)
        top = QHBoxLayout()
        name = QLabel(str(skill.get("name") or "Skill"), card)
        name.setObjectName("Subheading")
        top.addWidget(name)
        badge = QLabel("built-in" if skill.get("builtin") else "mine", card)
        badge.setObjectName("Dim")
        top.addWidget(badge)
        slot_label = QLabel(str(skill.get("slot") or "orchestrator").upper(), card)
        slot_label.setObjectName("Dim")
        top.addWidget(slot_label)
        top.addStretch(1)
        layout.addLayout(top)

        desc = QLabel(str(skill.get("description") or ""), card)
        desc.setWordWrap(True)
        layout.addWidget(desc)

        row = QHBoxLayout()
        topic = QLineEdit(card)
        topic.setPlaceholderText("Topic (optional) — replaces {topic}")
        row.addWidget(topic, 1)
        run_btn = QPushButton("Run", card)
        run_btn.setObjectName("Primary")
        run_btn.clicked.connect(
            lambda _checked=False, s=dict(skill), t=topic: self._run(s, t.text())
        )
        row.addWidget(run_btn)
        if not skill.get("builtin"):
            edit_btn = QPushButton("Edit", card)
            edit_btn.clicked.connect(lambda _checked=False, s=dict(skill): self._edit_skill(s))
            row.addWidget(edit_btn)
            delete_btn = QPushButton("Delete", card)
            delete_btn.setObjectName("Danger")
            delete_btn.clicked.connect(lambda _checked=False, s=dict(skill): self._delete_skill(s))
            row.addWidget(delete_btn)
        layout.addLayout(row)
        return card

    def _run(self, skill: Dict, topic: str) -> None:
        prompt = str(skill.get("prompt") or "")
        replacement = (topic or "").strip() or "the current task"
        text = prompt.replace("{topic}", replacement).strip()
        if text:
            self.skill_run_requested.emit(text)

    def _persist(self) -> None:
        if self._save_callback is not None:
            try:
                self._save_callback(self.config)
            except Exception:  # noqa: BLE001
                pass
        self.skills_changed.emit()
        self.refresh()

    def _add_skill(self) -> None:
        dialog = _SkillDialog(parent=self)
        if dialog.exec() != QDialog.Accepted:
            return
        values = dialog.values()
        if not values["name"] or not values["prompt"]:
            return
        skills = list(self.config.get("skills") or [])
        values["id"] = uuid.uuid4().hex
        values["builtin"] = False
        skills.append(values)
        self.config["skills"] = skills
        self._persist()

    def _edit_skill(self, skill: Dict) -> None:
        dialog = _SkillDialog(skill, parent=self)
        if dialog.exec() != QDialog.Accepted:
            return
        values = dialog.values()
        if not values["name"] or not values["prompt"]:
            return
        skills = list(self.config.get("skills") or [])
        for index, item in enumerate(skills):
            if isinstance(item, dict) and str(item.get("id")) == str(skill.get("id")):
                merged = dict(item)
                merged.update(values)
                skills[index] = merged
                break
        self.config["skills"] = skills
        self._persist()

    def _delete_skill(self, skill: Dict) -> None:
        skills = [
            item
            for item in (self.config.get("skills") or [])
            if not (isinstance(item, dict) and str(item.get("id")) == str(skill.get("id")))
        ]
        self.config["skills"] = skills
        self._persist()
