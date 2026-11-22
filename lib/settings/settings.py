from __future__ import annotations

from typing import Any

from aqt import mw
from aqt.operations import QueryOp
from aqt.qt import (
    QAbstractItemView,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from ..client import Client, DEFAULT_URL
from ..common import PROFILE_REQUIRED, as_int, category_label
from ..config import (
    CATEGORIES,
    COUNTING_LABELS,
    DEFAULT_CATEGORY,
    DEFAULT_COUNTING,
    load_config,
    normalize_language,
    save_config,
)
from ..progress import count_deck_safe, invalidate_progress, refresh_progress
from .deck import DeckDialog


class SettingsDialog(QDialog):
    def __init__(self, parent=None) -> None:
        super().__init__(parent or mw)
        self.setWindowTitle("Shinchoku Settings")
        self.setMinimumSize(880, 760)

        self.config = load_config()
        self.decks: list[dict[str, Any]] = [
            dict(entry) for entry in self.config.get("decks", [])
        ]
        self._value_texts: list[str] | None = None
        self._value_generation = 0
        self._closed = False

        layout = QVBoxLayout(self)

        # Server
        server_group = QGroupBox("Server")
        server_form = QFormLayout(server_group)

        server = self.config.get("server", {})

        self.server_enabled = QCheckBox("")
        self.server_enabled.setChecked(bool(server.get("enabled", True)))
        server_form.addRow("Enabled", self.server_enabled)

        self.server_url = QLineEdit(str(server.get("url") or ""))
        self.server_url.setPlaceholderText(DEFAULT_URL)
        server_form.addRow("Server URL", self.server_url)

        self.username = QLineEdit(str(server.get("username") or ""))
        server_form.addRow("Username", self.username)

        self.password = QLineEdit(str(server.get("password") or ""))
        self.password.setEchoMode(QLineEdit.EchoMode.Password)
        server_form.addRow("Password", self.password)

        self.language = QLineEdit(str(server.get("language") or "ja"))
        self.language.setMaxLength(35)
        server_form.addRow("Language tag", self.language)

        server_hint = QLabel(
            "Use the password you set after signing in to Shinchoku. "
            "The first sync records existing matching items."
        )
        server_hint.setWordWrap(True)
        server_form.addRow(server_hint)

        layout.addWidget(server_group)

        # Decks
        decks_group = QGroupBox("Decks")
        decks_layout = QVBoxLayout(decks_group)

        self.extract_vocabulary_kanji = QCheckBox("Extract kanji from vocabulary (Japanese)")
        self.extract_vocabulary_kanji.setChecked(bool(self.config.get("extract_vocabulary_kanji", True)))
        self.extract_vocabulary_kanji.setToolTip("Include vocabulary kanji in the kanji metric and grid.")
        decks_layout.addWidget(self.extract_vocabulary_kanji)

        self.table = QTableWidget(0, 7)
        self.table.setHorizontalHeaderLabels(
            [
                "Deck",
                "Category",
                "Counting",
                "Field",
                "Expression",
                "Subdecks",
                "Value",
            ]
        )
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        vertical = self.table.verticalHeader()
        if vertical is not None:
            vertical.setVisible(False)

        header = self.table.horizontalHeader()
        if header is not None:
            header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
            for column in range(1, 7):
                header.setSectionResizeMode(
                    column,
                    QHeaderView.ResizeMode.ResizeToContents,
                )

        decks_layout.addWidget(self.table)

        deck_buttons = QHBoxLayout()
        add_button = QPushButton("Add deck...")
        edit_button = QPushButton("Edit...")
        remove_button = QPushButton("Remove")

        add_button.clicked.connect(self._add_deck)
        edit_button.clicked.connect(self._edit_deck)
        remove_button.clicked.connect(self._remove_deck)
        self.table.cellDoubleClicked.connect(lambda *_: self._edit_deck())

        deck_buttons.addWidget(add_button)
        deck_buttons.addWidget(edit_button)
        deck_buttons.addWidget(remove_button)
        deck_buttons.addStretch(1)
        decks_layout.addLayout(deck_buttons)

        layout.addWidget(decks_group)

        # Baselines
        baseline_group = QGroupBox("Baselines")
        baseline_form = QFormLayout(baseline_group)

        baseline_hint = QLabel(
            "Starting counts are added on the first sync for each metric. "
            "Grammar is a percentage used when no grammar deck is configured."
        )
        baseline_hint.setWordWrap(True)
        baseline_form.addRow(baseline_hint)

        baselines = self.config.get("baselines", {})
        self.baseline_spins: dict[str, QSpinBox] = {}
        for category in CATEGORIES:
            spin = QSpinBox()
            spin.setRange(0, 100 if category == "grammar" else 10_000_000)
            spin.setValue(max(0, as_int(baselines.get(category), 0)))
            self.baseline_spins[category] = spin
            baseline_form.addRow(category_label(category), spin)

        layout.addWidget(baseline_group)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        layout.addWidget(buttons)
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)

        self._refresh_table()

    def _value_text(self, row: int) -> str:
        if self._value_texts and row < len(self._value_texts):
            return self._value_texts[row]
        return "..."

    def _update_value_cells(self) -> None:
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 6)
            if item is None:
                item = QTableWidgetItem()
                self.table.setItem(row, 6, item)
            item.setText(self._value_text(row))

    def _refresh_table(self) -> None:
        self._value_texts = None
        self.table.setRowCount(len(self.decks))

        for row, entry in enumerate(self.decks):
            category = str(entry.get("category") or DEFAULT_CATEGORY)
            counting = str(entry.get("counting") or DEFAULT_COUNTING)
            expression = str(entry.get("expression") or "").strip()

            values = [
                str(entry.get("deck") or ""),
                category_label(category),
                COUNTING_LABELS.get(counting, counting),
                str(entry.get("field") or ""),
                expression,
                "Yes" if entry.get("include_subdecks", True) else "No",
                self._value_text(row),
            ]

            for column, value in enumerate(values):
                self.table.setItem(row, column, QTableWidgetItem(value))

        self._calculate_values()

    def _calculate_values(self) -> None:
        entries = [dict(entry) for entry in self.decks]
        self._value_generation += 1
        generation = self._value_generation
        self._value_texts = None

        if not entries:
            return

        QueryOp(
            parent=mw,
            op=lambda col: [count_deck_safe(col, entry) for entry in entries],
            success=lambda values: self._values_ready(generation, values),
        ).failure(lambda exc: self._values_failed(generation, exc)).run_in_background()

    def _values_ready(
        self,
        generation: int,
        values: list[tuple[float, int | None] | None],
    ) -> None:
        if self._closed or generation != self._value_generation:
            return

        texts: list[str] = []
        for result in values:
            if result is None:
                texts.append("error")
                continue

            value, total = result
            if total is None:
                texts.append(str(max(0, round(value))))
            else:
                formatted = f"{value:.2f}".rstrip("0").rstrip(".")
                texts.append(f"{formatted}%")

        self._value_texts = texts
        self._update_value_cells()

    def _values_failed(self, generation: int, exc: Exception) -> None:
        if self._closed or generation != self._value_generation:
            return

        print(f"Shinchoku: could not calculate deck values: {exc}")
        self._value_texts = ["?" for _ in self.decks]
        self._update_value_cells()

    def _selected_row(self) -> int:
        row = self.table.currentRow()
        if row < 0 or row >= len(self.decks):
            QMessageBox.information(
                self,
                "Shinchoku",
                "Select a deck first.",
            )
            return -1
        return row

    def _run_deck_dialog(
        self, entry: dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        dialog = DeckDialog(self, entry)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return None

        result = dialog.entry()
        return result if result["deck"] else None

    def _add_deck(self) -> None:
        entry = self._run_deck_dialog()
        if entry is not None:
            self.decks.append(entry)
            self._refresh_table()

    def _edit_deck(self) -> None:
        row = self._selected_row()
        if row < 0:
            return

        entry = self._run_deck_dialog(self.decks[row])
        if entry is not None:
            self.decks[row] = entry
            self._refresh_table()

    def _remove_deck(self) -> None:
        row = self._selected_row()
        if row < 0:
            return

        del self.decks[row]
        self._refresh_table()

    def _save(self) -> None:
        server = dict(self.config["server"])
        server.update(
            enabled=self.server_enabled.isChecked(),
            url=self.server_url.text().strip(),
            username=self.username.text().strip(),
            password=self.password.text(),
        )
        try:
            server["language"] = normalize_language(self.language.text())
            if server["enabled"]:
                server["url"] = Client(server).origin
        except ValueError as error:
            QMessageBox.warning(self, "Shinchoku", str(error))
            return

        self.config["server"] = server
        self.config["extract_vocabulary_kanji"] = self.extract_vocabulary_kanji.isChecked()
        self.config["decks"] = [dict(entry) for entry in self.decks]
        self.config["baselines"] = {
            category: self.baseline_spins[category].value() for category in CATEGORIES
        }

        save_config(self.config)
        invalidate_progress()
        refresh_progress(force=True)
        self.accept()

    def done(self, result: int) -> None:
        self._closed = True
        super().done(result)


def open_settings() -> None:
    if mw.col is None:
        QMessageBox.information(
            mw,
            "Shinchoku",
            PROFILE_REQUIRED,
        )
        return

    SettingsDialog(mw).exec()
