"""Review local Desktop projects before committing one peer's selected items."""
from __future__ import annotations

from unicodedata import category

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QComboBox, QDialog, QHBoxLayout, QTreeWidget, QTreeWidgetItem, QVBoxLayout

from ..widgets import button, label


def _display(value: str) -> str:
    return "".join(ascii(c)[1:-1] if category(c) in {"Cc", "Cf", "Zl", "Zp"} else c for c in value)


class ProjectImportDialog(QDialog):
    def __init__(self, host, *, automatic=False):
        super().__init__(host)
        self.host = host
        self.automatic = automatic
        self.t = host.catalog.text
        self.writing = False
        self.plans = ()
        self.excluded = set()
        self.preferred_source = None
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setWindowTitle(self.t("projects.import.open"))
        self.resize(760, 510)
        layout = QVBoxLayout(self)
        self.source = QComboBox()
        self.source.currentIndexChanged.connect(self.render_plan)
        layout.addWidget(self.source)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels([self.t("projects.import.contents"), self.t("projects.import.state")])
        self.tree.setColumnWidth(0, 460)
        self.tree.setTextElideMode(Qt.ElideMiddle)
        self.tree.itemChanged.connect(self.update_selection)
        layout.addWidget(self.tree, 1)
        self.status = label(wrap=True)
        self.status.setTextFormat(Qt.PlainText)
        layout.addWidget(self.status)
        actions = QHBoxLayout()
        self.refresh = button(self.t("action.refresh"))
        self.refresh.clicked.connect(self.load)
        actions.addWidget(self.refresh)
        self.catalogue = button(self.t("sync.link.codex"))
        self.catalogue.clicked.connect(self.open_catalogue)
        actions.addWidget(self.catalogue)
        actions.addStretch()
        self.later = button(self.t("projects.import.later"))
        self.later.clicked.connect(self.reject)
        actions.addWidget(self.later)
        self.apply_button = button(self.t("projects.import.apply"), primary=True)
        self.apply_button.clicked.connect(self.apply_selected)
        actions.addWidget(self.apply_button)
        layout.addLayout(actions)
        for action in (self.refresh, self.catalogue, self.later, self.apply_button):
            action.setAutoDefault(False)

    def open_catalogue(self):
        self.reject()
        self.host.go_to("recovery", "codex")

    def reject(self):
        if not self.writing:
            super().reject()

    def load(self):
        if self.plans:
            self.preferred_source = self.plans[self.source.currentIndex()].source
        self.plans = ()
        self.catalogue.hide()
        self.later.setText(self.t("projects.import.later"))
        self.source.clear()
        self.tree.clear()
        self.refresh.setEnabled(False)
        self.apply_button.setEnabled(False)
        self.status.setText(self.t("job.project_import_preview"))
        self.host.run("projects", self.host.controller.project_imports, self.loaded,
                      cancellable=True, kind="project_import_preview")

    def loaded(self, model, outcome):
        if self.host.import_dialog is not self:
            return
        if self.automatic:
            self.automatic = False
            if outcome.ok and not outcome.value:
                self.reject()
                return
            self.open()
        self.refresh.setEnabled(True)
        if not outcome.ok:
            self.status.setText(self.host.screen("projects").failure_text(outcome))
            return
        self.plans = outcome.value
        if not self.plans:
            self.status.setText(self.t("projects.import.empty"))
            self.later.setText(self.t("common.close"))
            return
        for plan in self.plans:
            self.source.addItem(f"{_display(plan.source)} → {_display(plan.target)}", plan.source)
        preferred = self.source.findData(self.preferred_source)
        if preferred >= 0:
            self.source.setCurrentIndex(preferred)

    def render_plan(self, index):
        self.tree.clear()
        if index < 0:
            return
        plan = self.plans[index]
        waiting = any(chat.status == "WAITING_FOR_INDEX" for item in plan.projects for chat in item.chats)
        self.catalogue.setVisible(waiting)
        self.tree.blockSignals(True)
        for item in plan.projects:
            action = "new" if item.create_project else "existing"
            title = self.t("projects.import." + action, count=len(item.chats))
            parent = QTreeWidgetItem(self.tree, [_display(item.name), title])
            parent.setToolTip(0, _display(item.project_key))
            for root in item.roots:
                self.detail(parent, root.destination or root.source, root.status)
            for chat in item.chats:
                self.detail(parent, chat.thread_id, chat.status)
            for code in item.codes:
                self.detail(parent, self.t("projects.import.review"), code)
            parent.setExpanded(True)
            if item.ready and not plan.volatile:
                excluded = (plan.source, item.project_key) in self.excluded
                parent.setCheckState(0, Qt.Unchecked if excluded else Qt.Checked)
            else:
                parent.setDisabled(True)
        self.tree.blockSignals(False)
        message = "indexing_help" if waiting else "running" if plan.volatile else "notice"
        self.status.setText(self.t("projects.import." + message))
        self.update_selection()

    def detail(self, parent, value, code):
        key = "projects.import." + code
        translated = self.t(key)
        child = QTreeWidgetItem(parent, [_display(value), translated if translated != key else code])
        child.setToolTip(0, _display(value))
        child.setToolTip(1, code)

    def selected(self):
        plan = self.plans[self.source.currentIndex()]
        return tuple(item for index, item in enumerate(plan.projects)
                     if item.ready and not plan.volatile
                     and self.tree.topLevelItem(index).checkState(0) == Qt.Checked)

    def update_selection(self, changed=None, column=0):
        if self.plans and self.source.currentIndex() >= 0:
            if changed is not None:
                plan = self.plans[self.source.currentIndex()]
                item = plan.projects[self.tree.indexOfTopLevelItem(changed)]
                key = (plan.source, item.project_key)
                if changed.checkState(0) == Qt.Checked:
                    self.excluded.discard(key)
                else:
                    self.excluded.add(key)
            self.apply_button.setEnabled(not self.writing and bool(self.selected()))

    def apply_selected(self):
        plan = self.plans[self.source.currentIndex()]
        selected = self.selected()
        if self.writing or not selected:
            return
        lines = []
        for item in selected:
            lines.append(_display(item.name))
            lines.extend("  " + _display(root.destination) for root in item.roots)
            lines.extend("  " + _display(chat.thread_id) for chat in item.chats if chat.status == "READY")
        if not self.host.confirm(self.windowTitle(), self.t("projects.import.notice"),
                                 self.apply_button.text(), details="\n".join(lines)):
            return
        keys = tuple(item.project_key for item in selected)
        controller = self.host.controller
        self.writing = True
        self.catalogue.hide()
        self.status.setText(self.t("job.project_import"))
        for widget in (self.source, self.tree, self.refresh, self.later, self.apply_button):
            widget.setEnabled(False)
        self.host.run("projects", lambda: controller.import_projects(plan.source, plan.plan_id, keys),
                      self.completed, kind="project_import")

    def completed(self, model, outcome):
        self.writing = False
        self.refresh.setEnabled(True)
        self.later.setEnabled(True)
        self.later.setText(self.t("common.close"))
        self.source.setEnabled(True)
        self.tree.setEnabled(True)
        self.plans = ()
        self.source.clear()
        self.tree.clear()
        screen = self.host.screen("projects")
        if outcome.ok:
            self.status.setText(self.t("projects.import.done", path=str(outcome.value)))
            model.reset_plans()
            screen.refresh()
        else:
            self.status.setText(screen.failure_text(outcome))
