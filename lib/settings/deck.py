from __future__ import annotations

from typing import Any

from aqt.qt import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLineEdit,
    QMessageBox,
    QVBoxLayout,
)

from ..common import category_label, collection, deck_query
from ..config import (
    CATEGORIES,
    COUNTING_MODES,
    COUNTING_PERCENT_COMPLETED,
    DEFAULT_CATEGORY,
    DEFAULT_COUNTING,
    FIELD_COUNTING,
)


class DeckDialog(QDialog):
    """Configure how one deck contributes to a category."""

    def __init__(self, parent, entry: dict[str, Any] | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Deck Settings")
        self.setMinimumWidth(480)

        self._entry: dict[str, Any] = dict(entry or {})
        self._notetypes: list[dict[str, Any]] = []
        col = collection()

        layout = QVBoxLayout(self)
        form = QFormLayout()

        # Deck
        self.deck_combo = QComboBox()
        self.deck_combo.setEditable(True)
        deck_names = [deck.name for deck in col.decks.all_names_and_ids()]
        self.deck_combo.addItems(sorted(deck_names))
        self.deck_combo.setCurrentText(str(self._entry.get("deck") or ""))

        # Category
        self.category_combo = QComboBox()
        for category in CATEGORIES:
            self.category_combo.addItem(category_label(category), category)
        self._select_data(
            self.category_combo,
            self._entry.get("category", DEFAULT_CATEGORY),
        )

        # Count
        self.counting_combo = QComboBox()

        # Note type
        self.notetype_combo = QComboBox()
        self.field_combo = QComboBox()
        self.field_combo.setEditable(True)
        self.field_combo.setToolTip("Choose the written word or kanji field for the Shinchoku kanji grid.")
        self._update_counting_choices(self._entry.get("counting", DEFAULT_COUNTING))

        # Expression
        self.expression = QLineEdit(str(self._entry.get("expression") or ""))
        self.expression.setPlaceholderText("-is:suspended")

        # Subdecks
        self.subdecks = QCheckBox("")
        self.subdecks.setChecked(bool(self._entry.get("include_subdecks", True)))

        self._reload_fields(
            keep_notetype=str(self._entry.get("notetype") or ""),
            keep_field=str(self._entry.get("field") or ""),
        )

        form.addRow("Deck", self.deck_combo)
        form.addRow("Category", self.category_combo)
        form.addRow("Count", self.counting_combo)
        form.addRow("Note type", self.notetype_combo)
        form.addRow("Field", self.field_combo)
        form.addRow("Expression", self.expression)
        form.addRow("Include subdecks", self.subdecks)

        layout.addLayout(form)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        layout.addWidget(buttons)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)

        self.counting_combo.currentIndexChanged.connect(self._update_mode_state)
        self.category_combo.currentIndexChanged.connect(
            lambda _: self._update_counting_choices(self._counting())
        )
        self.notetype_combo.currentIndexChanged.connect(self._notetype_changed)
        self.deck_combo.activated.connect(lambda _index: self._deck_changed())
        line_edit = self.deck_combo.lineEdit()
        if line_edit is not None:
            line_edit.editingFinished.connect(self._deck_changed)
        self.subdecks.stateChanged.connect(lambda _state: self._deck_changed())
        self._update_mode_state()

    @staticmethod
    def _select_data(combo: QComboBox, value) -> None:
        index = combo.findData(value)
        if index >= 0:
            combo.setCurrentIndex(index)

    def _deck_query(self) -> str:
        deck = self.deck_combo.currentText().strip()
        if not deck:
            return ""
        return deck_query(deck, self.subdecks.isChecked())

    def _available_notetypes(self) -> list[dict[str, Any]]:
        col = collection()
        query = self._deck_query()
        if not query:
            return list(col.models.all())

        note_ids = col.find_notes(query)
        if not note_ids:
            return list(col.models.all())

        notetypes: list[dict[str, Any]] = []
        seen: set[int] = set()
        for note_id in note_ids:
            note = col.get_note(note_id)
            if note.mid in seen:
                continue
            seen.add(note.mid)
            notetype = col.models.get(note.mid)
            if notetype:
                notetypes.append(notetype)

        return notetypes

    def _fields_for_notetype(self, name: str) -> list[str]:
        col = collection()
        fields: list[str] = []

        if name:
            for notetype in self._notetypes:
                if notetype["name"] == name:
                    return list(col.models.field_names(notetype))
            return fields

        for notetype in self._notetypes:
            for field in col.models.field_names(notetype):
                if field not in fields:
                    fields.append(field)

        return fields

    def _reload_fields(
        self,
        keep_notetype: str = "",
        keep_field: str = "",
    ) -> None:
        self._notetypes = self._available_notetypes()
        names = sorted(
            (notetype["name"] for notetype in self._notetypes),
            key=str.lower,
        )

        self.notetype_combo.blockSignals(True)
        self.notetype_combo.clear()
        self.notetype_combo.addItem("Any note type", "")
        for name in names:
            self.notetype_combo.addItem(name, name)
        index = self.notetype_combo.findData(keep_notetype)
        self.notetype_combo.setCurrentIndex(max(index, 0))
        self.notetype_combo.blockSignals(False)

        self._populate_fields(keep_field)

    def _populate_fields(self, keep: str = "") -> None:
        fields = self._fields_for_notetype(str(self.notetype_combo.currentData() or ""))

        self.field_combo.blockSignals(True)
        self.field_combo.clear()
        self.field_combo.addItems(fields)

        if keep and keep in fields:
            self.field_combo.setCurrentText(keep)
        elif fields:
            self.field_combo.setCurrentIndex(0)
        elif keep:
            self.field_combo.setCurrentText(keep)

        self.field_combo.blockSignals(False)

    def _deck_changed(self) -> None:
        self._reload_fields(
            keep_notetype=str(self.notetype_combo.currentData() or ""),
            keep_field=self.field_combo.currentText().strip(),
        )

    def _notetype_changed(self) -> None:
        self._populate_fields(self.field_combo.currentText().strip())

    def _update_counting_choices(self, previous: str) -> None:
        grammar = self.category_combo.currentData() == "grammar"
        self.counting_combo.blockSignals(True)
        self.counting_combo.clear()
        for value, label in COUNTING_MODES:
            if (value == COUNTING_PERCENT_COMPLETED) == grammar:
                self.counting_combo.addItem(label, value)
        self._select_data(self.counting_combo, previous)
        self.counting_combo.blockSignals(False)
        self._update_mode_state()

    def _counting(self) -> str:
        return str(self.counting_combo.currentData() or DEFAULT_COUNTING)

    def _update_mode_state(self) -> None:
        self.field_combo.setEnabled(self.category_combo.currentData() != "grammar")

    def entry(self) -> dict[str, Any]:
        return {
            "deck": self.deck_combo.currentText().strip(),
            "category": str(self.category_combo.currentData() or DEFAULT_CATEGORY),
            "counting": self._counting(),
            "notetype": str(self.notetype_combo.currentData() or ""),
            "field": self.field_combo.currentText().strip(),
            "expression": self.expression.text().strip(),
            "include_subdecks": self.subdecks.isChecked(),
        }

    def accept(self) -> None:
        if not self.deck_combo.currentText().strip():
            QMessageBox.warning(self, "Shinchoku", "Please choose a deck.")
            return

        if (
            self._counting() in FIELD_COUNTING
            and not self.field_combo.currentText().strip()
        ):
            QMessageBox.warning(
                self,
                "Shinchoku",
                "Please choose the field to count.",
            )
            return

        super().accept()
