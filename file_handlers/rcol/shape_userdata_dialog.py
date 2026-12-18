from PySide6.QtCore import QEvent, QSignalBlocker, Qt, QTimer
from PySide6.QtWidgets import (
    QComboBox, QCompleter, QDialog, QDialogButtonBox, QHBoxLayout, QLabel,
    QLineEdit, QListView, QPushButton, QVBoxLayout, QWidget,
)

from ui.editor_widgets import search_field, styled_label


class ShapeUserDataDialog(QDialog):
    """Switch between common shape types and a persistent completion list."""

    def __init__(self, parent, label, choices, current, all_types, *, allow_empty):
        super().__init__(parent)
        self._all_types = all_types
        self._completer = None
        self._previous = current
        self.selected_type = None
        self.setWindowTitle(parent.tr("Add Shape"))
        self.setMinimumWidth(450)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(label))

        self.presets = QComboBox()
        self.presets.setEditable(True)
        self.presets.setInsertPolicy(QComboBox.NoInsert)
        self.presets.addItems(choices)
        self._browse_index = self.presets.count()
        self.presets.addItem(parent.tr("Browse all UserData types…"))
        if allow_empty:
            self.presets.addItem(parent.tr("Add shape only (no UserData)"))
        self.presets.setCurrentIndex(current)
        # Keep action labels out of type-name completion.
        presets = QCompleter(choices, self.presets)
        presets.setCaseSensitivity(Qt.CaseInsensitive)
        presets.setFilterMode(Qt.MatchContains)
        self.presets.setCompleter(presets)
        self.presets.activated.connect(self._activate)
        layout.addWidget(self.presets)

        self.browser = QWidget(self)
        panel = QVBoxLayout(self.browser)
        panel.setContentsMargins(0, 0, 0, 0)
        header = QHBoxLayout()
        self.search = search_field(QLineEdit())
        self.search.setPlaceholderText(self.tr("Filter UserData types · Tab to complete"))
        self.search.installEventFilter(self)
        header.addWidget(self.search, 1)
        back = QPushButton(self.tr("Back to common types"))
        back.setAutoDefault(False)
        back.clicked.connect(self._back)
        header.addWidget(back)
        panel.addLayout(header)

        self.matches = QListView()
        self.matches.setEditTriggers(QListView.NoEditTriggers)
        self.matches.setUniformItemSizes(True)
        self.matches.setMinimumHeight(240)
        self.matches.clicked.connect(self._complete)
        self.matches.doubleClicked.connect(self.accept)
        panel.addWidget(self.matches)
        self.status = styled_label("", tone="muted")
        panel.addWidget(self.status)
        layout.addWidget(self.browser)
        self.browser.hide()
        self.buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)
        self.presets.setFocus()

    def _activate(self, index):
        if index != self._browse_index:
            self._previous = index
            return
        if self._completer is None:
            # Use the completion model directly so the results stay in the
            # dialog even when the search field is empty or loses focus.
            self._completer = QCompleter(self._all_types(), self)
            self._completer.setCaseSensitivity(Qt.CaseInsensitive)
            self._completer.setFilterMode(Qt.MatchContains)
            self.matches.setModel(self._completer.completionModel())
            self.search.textChanged.connect(self._filter)
            self.matches.selectionModel().currentChanged.connect(self._update_ok)
        self.presets.hide()
        self.browser.show()
        self.search.clear()
        self._filter("")
        self.adjustSize()
        # The combo popup restores focus when its activation handler returns.
        QTimer.singleShot(0, self.search, self.search.setFocus)

    def _back(self):
        self.browser.hide()
        self.presets.setCurrentIndex(self._previous)
        self.presets.show()
        self.presets.setFocus()
        self.buttons.button(QDialogButtonBox.Ok).setEnabled(True)
        self.adjustSize()

    def _filter(self, text):
        query = text.strip()
        self._completer.setCompletionPrefix(query)
        model = self.matches.model()
        count = model.rowCount()
        self.matches.setCurrentIndex(model.index(0 if query else -1, 0))
        self.matches.scrollToTop()
        self.status.setText(self.tr("{count} matching types").format(count=count) if count
                            else self.tr("No matching types"))
        self._update_ok()

    def _update_ok(self):
        self.buttons.button(QDialogButtonBox.Ok).setEnabled(self.matches.currentIndex().isValid())

    def _complete(self, index):
        if index.isValid():
            with QSignalBlocker(self.search):
                self.search.setText(index.data())
            self.search.setFocus()
            self.search.selectAll()

    def eventFilter(self, obj, event):
        if obj is self.search and event.type() == QEvent.KeyPress and self._completer:
            key = event.key()
            index = self.matches.currentIndex()
            if key == Qt.Key_Tab and index.isValid() and self.search.text() != index.data():
                self._complete(index)
                return True
            if key in (Qt.Key_Up, Qt.Key_Down):
                row = index.row() + (1 if key == Qt.Key_Down else -1)
                model = self.matches.model()
                self.matches.setCurrentIndex(model.index(max(0, min(row, model.rowCount() - 1)), 0))
                return True
        return super().eventFilter(obj, event)

    def accept(self):
        if not self.browser.isHidden():
            index = self.matches.currentIndex()
            if not index.isValid():
                return
            self.selected_type = index.data()
        else:
            text = self.presets.currentText().strip()
            if text == self.presets.itemText(self._browse_index):
                self._activate(self._browse_index)
                return
            if not text:
                return
            self.selected_type = "" if text == self.presets.itemText(self._browse_index + 1) else text
        super().accept()
