"""タグ一括編集の窓（EasyTAG 風）。

  左：フォルダの木　　中央：曲の表（セルを直接書き換えられる）　　右：道具のタブ
  変更はすぐには保存されない。変わったセルは色が付き、「保存」（Ctrl+S）でまとめて書き込む。
  Ctrl+Z で1つずつ元に戻せる（ファイル名の変更も）。
"""
import os
from pathlib import Path

from PySide6.QtCore import QDir, QStandardPaths, Qt, Signal
from PySide6.QtGui import QBrush, QColor, QFont, QKeySequence, QShortcut
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QCheckBox, QComboBox,
                               QFileDialog, QFileSystemModel, QFormLayout, QGroupBox,
                               QHBoxLayout, QHeaderView, QLabel, QLineEdit, QListWidget,
                               QMessageBox, QProgressDialog, QPushButton, QSpinBox, QSplitter,
                               QTableWidget, QTableWidgetItem, QTabWidget, QTreeView,
                               QVBoxLayout, QWidget)

import tagedit as TE
import tagtools as TT
from playlist import AUDIO_EXTS

FIELD_KEYS = [key for key, *_ in TE.FIELDS]
FIELD_LABELS = {key: label for key, label, *_ in TE.FIELDS}
COLUMNS = ["ファイル名"] + [FIELD_LABELS[k] for k in FIELD_KEYS] + ["画像"]
COL_FILE, COL_COVER = 0, len(COLUMNS) - 1
CHANGED_BG = QBrush(QColor("#5a4a12"))

STYLE = """
    QWidget { background: #2a2d35; color: #dfe3ec; }
    QTableWidget, QTreeView, QListWidget, QLineEdit, QComboBox, QSpinBox {
        background: #15171c; color: #e8ecf4; border: 1px solid #4a4f5e;
        selection-background-color: #1e3d73; selection-color: #ffffff; }
    QHeaderView::section { background: #3a3f4d; color: #e8ecf4; border: none;
        border-right: 1px solid #2a2d35; padding: 3px 6px; }
    QPushButton { background: #3d4252; border: 1px solid #555b6c; padding: 4px 10px; }
    QPushButton:hover { border-color: #3cf08e; }
    QPushButton#Primary { background: #2f6f4a; border-color: #3cf08e; font-weight: bold; }
    QPushButton:disabled { color: #6b7080; border-color: #3a3f4d; }
    QTabWidget::pane { border: 1px solid #4a4f5e; }
    QTabBar::tab { background: #3a3f4d; padding: 5px 10px; border: 1px solid #4a4f5e; }
    QTabBar::tab:selected { background: #2f6f4a; }
    QGroupBox { border: 1px solid #4a4f5e; margin-top: 10px; padding-top: 6px; }
    QGroupBox::title { subcontrol-origin: margin; left: 8px; color: #3cf08e; }
    QLabel#Note { color: #8f96a6; }
"""


def music_folder():
    loc = QStandardPaths.writableLocation(QStandardPaths.MusicLocation)
    return loc if loc and Path(loc).is_dir() else str(Path.home())



def _move_lrc(old, new):
    """曲の名前を変えたら、隣の歌詞ファイル（.lrc）も同じ名前にする"""
    lo, ln = Path(old).with_suffix(".lrc"), Path(new).with_suffix(".lrc")
    if lo.is_file() and not ln.exists():
        try:
            os.rename(lo, ln)
        except OSError:
            pass

class TagStudio(QWidget):
    """タグ一括編集の窓"""
    closed = Signal()

    def __init__(self, app=None):
        super().__init__()
        self.app = app                     # PYAMP のメインウィンドウ（保存・名前変更を知らせる）
        self.setWindowTitle("タグの一括編集 - PYAMP")
        self.setStyleSheet(STYLE)
        self.resize(1250, 720)
        self.rows = []                     # [{"path", "orig": {...}, "cur": {...}, "cover": bool}]
        self.undo_stack = []               # [[操作, ...], ...]
        self._loading = False

        # --- 上の道具バー ---
        bar = QHBoxLayout()
        self.btn_open = QPushButton("フォルダを開く…")
        self.btn_open.clicked.connect(self._choose_folder)
        self.chk_sub = QCheckBox("サブフォルダも")
        self.chk_sub.toggled.connect(lambda _: self.current_folder and self.load_folder(self.current_folder))
        self.btn_save = QPushButton("保存 (Ctrl+S)")
        self.btn_save.setObjectName("Primary")
        self.btn_save.clicked.connect(self.save)
        self.btn_undo = QPushButton("元に戻す (Ctrl+Z)")
        self.btn_undo.clicked.connect(self.undo)
        self.btn_revert = QPushButton("変更を取り消す")
        self.btn_revert.setToolTip("まだ保存していない変更を全部捨てる")
        self.btn_revert.clicked.connect(self.revert_all)
        self.btn_play = QPushButton("PYAMPで再生")
        self.btn_play.setToolTip("選んだ曲（選んでいなければ全部）をプレイリストに入れて再生")
        self.btn_play.clicked.connect(self._play_in_pyamp)
        self.btn_play.setEnabled(app is not None)
        for w in (self.btn_open, self.chk_sub):
            bar.addWidget(w)
        bar.addStretch()
        for w in (self.btn_play, self.btn_revert, self.btn_undo, self.btn_save):
            bar.addWidget(w)

        # --- 左：フォルダの木 ---
        self.fs = QFileSystemModel(self)
        self.fs.setFilter(QDir.AllDirs | QDir.NoDotAndDotDot)
        home = str(Path.home())
        self.fs.setRootPath(home)
        self.tree = QTreeView()
        self.tree.setModel(self.fs)
        self.tree.setRootIndex(self.fs.index(home))     # ホームフォルダから下だけを表示
        for col in (1, 2, 3):
            self.tree.hideColumn(col)
        self.tree.setHeaderHidden(True)
        self.tree.clicked.connect(lambda idx: self.load_folder(self.fs.filePath(idx)))
        start = self.fs.index(music_folder())
        self.tree.setCurrentIndex(start)
        self.tree.scrollTo(start)
        self.tree.expand(start)

        # --- 中央：曲の表 ---
        self.table = QTableWidget(0, len(COLUMNS))
        self.table.setHorizontalHeaderLabels(COLUMNS)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.DoubleClicked | QAbstractItemView.EditKeyPressed
                                   | QAbstractItemView.AnyKeyPressed)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Interactive)
        self.table.horizontalHeader().setStretchLastSection(False)
        widths = [240, 200, 150, 160, 130, 50, 60, 90, 120, 44]
        for i, w in enumerate(widths):
            self.table.setColumnWidth(i, w)
        self.table.verticalHeader().setDefaultSectionSize(24)
        self.table.itemChanged.connect(self._cell_changed)
        self.table.itemSelectionChanged.connect(self._update_status)
        self.table.itemSelectionChanged.connect(self._refresh_previews)   # プレビューも選んだ曲に合わせる
        self.table.cellDoubleClicked.connect(self._double_clicked)

        # --- 右：道具 ---
        self.tabs = QTabWidget()
        self.tabs.addTab(self._make_fn2tag(), "ファイル名→タグ")
        self.tabs.addTab(self._make_tag2fn(), "タグ→ファイル名")
        self.tabs.addTab(self._make_batch(), "一括処理")
        self.tabs.setMinimumWidth(330)

        split = QSplitter()
        split.addWidget(self.tree)
        split.addWidget(self.table)
        split.addWidget(self.tabs)
        split.setSizes([220, 700, 330])
        split.setStretchFactor(1, 1)

        self.status = QLabel()
        self.status.setObjectName("Note")

        lay = QVBoxLayout(self)
        lay.addLayout(bar)
        lay.addWidget(split, 1)
        lay.addWidget(self.status)

        QShortcut(QKeySequence("Ctrl+S"), self).activated.connect(self.save)
        QShortcut(QKeySequence("Ctrl+Z"), self).activated.connect(self.undo)
        QShortcut(QKeySequence("Ctrl+A"), self).activated.connect(self.table.selectAll)
        self.current_folder = None
        self._update_status()

    # ==================================================================
    # 道具のタブ
    # ==================================================================
    def _target_note(self):
        lab = QLabel("※ 曲を選んでいなければ、表の全部の曲が対象です。\n"
                     "※ 表に入るだけで、ファイルへの書き込みは「保存」を押したときです。")
        lab.setObjectName("Note")
        lab.setWordWrap(True)
        return lab

    def _make_fn2tag(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        self.fn2tag_pattern = QComboBox()
        self.fn2tag_pattern.setEditable(True)
        self.fn2tag_pattern.addItems(TT.FILENAME_TO_TAG_PRESETS)
        self.fn2tag_pattern.currentTextChanged.connect(lambda _: self._preview_fn2tag())
        help_ = QLabel(TT.CODE_HELP + "\n/ でフォルダ名も使えます（例：%a/%b/%n - %t）")
        help_.setObjectName("Note")
        help_.setWordWrap(True)
        self.fn2tag_preview = QListWidget()
        self.fn2tag_preview.setWordWrap(True)
        btn = QPushButton("表に入れる")
        btn.setObjectName("Primary")
        btn.clicked.connect(self.apply_fn2tag)
        lay.addWidget(QLabel("ファイル名のパターン"))
        lay.addWidget(self.fn2tag_pattern)
        lay.addWidget(help_)
        lay.addWidget(QLabel("プレビュー"))
        lay.addWidget(self.fn2tag_preview, 1)
        lay.addWidget(btn)
        lay.addWidget(self._target_note())
        return w

    def _make_tag2fn(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        self.tag2fn_pattern = QComboBox()
        self.tag2fn_pattern.setEditable(True)
        self.tag2fn_pattern.addItems(TT.TAG_TO_FILENAME_PRESETS)
        self.tag2fn_pattern.currentTextChanged.connect(lambda _: self._preview_tag2fn())
        self.tag2fn_pad = QSpinBox()
        self.tag2fn_pad.setRange(1, 3)
        self.tag2fn_pad.setValue(2)
        self.tag2fn_pad.setPrefix("番号の桁数 ")
        self.tag2fn_pad.valueChanged.connect(lambda _: self._preview_tag2fn())
        help_ = QLabel(TT.CODE_HELP + "\n使う項目が空の曲は名前を変えません。")
        help_.setObjectName("Note")
        help_.setWordWrap(True)
        self.tag2fn_preview = QListWidget()
        self.tag2fn_preview.setWordWrap(True)
        btn = QPushButton("ファイル名を変更する")
        btn.setObjectName("Primary")
        btn.clicked.connect(self.apply_tag2fn)
        note = QLabel("※ 曲を選んでいなければ全部の曲が対象です。\n"
                      "※ ファイル名の変更はすぐに行います（Ctrl+Z で戻せます）。\n"
                      "※ 表のタグ（保存前の変更も含む）を使って名前を作ります。")
        note.setObjectName("Note")
        note.setWordWrap(True)
        lay.addWidget(QLabel("ファイル名のパターン"))
        lay.addWidget(self.tag2fn_pattern)
        lay.addWidget(self.tag2fn_pad)
        lay.addWidget(help_)
        lay.addWidget(QLabel("プレビュー（今の名前 → 新しい名前）"))
        lay.addWidget(self.tag2fn_preview, 1)
        lay.addWidget(btn)
        lay.addWidget(note)
        return w

    def _field_combo(self, with_all=True):
        c = QComboBox()
        if with_all:
            c.addItem("文字の項目すべて", None)
        for k in FIELD_KEYS:
            c.addItem(FIELD_LABELS[k], k)
        return c

    def _make_batch(self):
        w = QWidget()
        lay = QVBoxLayout(w)

        g1 = QGroupBox("トラック番号を振り直す")
        f1 = QFormLayout(g1)
        self.num_start = QSpinBox()
        self.num_start.setRange(0, 999)
        self.num_start.setValue(1)
        self.num_total = QCheckBox("「3/12」のように総数も付ける")
        b1 = QPushButton("表の上から順に番号を入れる")
        b1.clicked.connect(self.apply_renumber)
        f1.addRow("最初の番号", self.num_start)
        f1.addRow(self.num_total)
        f1.addRow(b1)

        g2 = QGroupBox("同じ値を入れる")
        f2 = QFormLayout(g2)
        self.set_field = self._field_combo(with_all=False)
        self.set_value = QLineEdit()
        self.set_value.setPlaceholderText("例：アルバム名（空にすると消す）")
        b2 = QPushButton("入れる")
        b2.clicked.connect(self.apply_set_value)
        f2.addRow("項目", self.set_field)
        f2.addRow("値", self.set_value)
        f2.addRow(b2)

        g3 = QGroupBox("文字を整える")
        f3 = QFormLayout(g3)
        self.text_field = self._field_combo()
        self.text_action = QComboBox()
        self.text_action.addItems(list(TT.TEXT_ACTIONS))
        b3 = QPushButton("整える")
        b3.clicked.connect(self.apply_text_action)
        f3.addRow("項目", self.text_field)
        f3.addRow("やること", self.text_action)
        f3.addRow(b3)

        g4 = QGroupBox("検索して置き換え")
        f4 = QFormLayout(g4)
        self.rep_field = self._field_combo()
        self.rep_from = QLineEdit()
        self.rep_to = QLineEdit()
        b4 = QPushButton("置き換える")
        b4.clicked.connect(self.apply_replace)
        f4.addRow("項目", self.rep_field)
        f4.addRow("検索", self.rep_from)
        f4.addRow("置き換え", self.rep_to)
        f4.addRow(b4)

        g5 = QGroupBox("曲ごとの音量をそろえる（ReplayGain）")
        f5 = QVBoxLayout(g5)
        b5 = QPushButton("音量を解析して、調整値を曲に書き込む")
        b5.clicked.connect(self.apply_replaygain)
        n5 = QLabel("曲を最後まで調べて、大きすぎる・小さすぎる曲の「調整値」をタグに書きます"
                    "（すぐに書き込みます）。PYAMP のメニュー「曲のつなぎ方」→「曲ごとの音量差をそろえる」を"
                    "ON にすると、この値で音量がそろいます。")
        n5.setObjectName("Note")
        n5.setWordWrap(True)
        f5.addWidget(b5)
        f5.addWidget(n5)

        for g in (g1, g2, g3, g4, g5):
            lay.addWidget(g)
        lay.addWidget(self._target_note())
        lay.addStretch()
        return w

    # ==================================================================
    # 読み込み
    # ==================================================================
    def _choose_folder(self):
        d = QFileDialog.getExistingDirectory(self, "フォルダを開く", self.current_folder or music_folder())
        if d:
            idx = self.fs.index(d)
            self.tree.setCurrentIndex(idx)
            self.tree.scrollTo(idx)
            self.load_folder(d)

    def load_folder(self, folder):
        if not self._confirm_discard():
            return
        folder = Path(folder)
        it = folder.rglob("*") if self.chk_sub.isChecked() else folder.iterdir()
        try:
            files = sorted((f for f in it if f.is_file() and f.suffix.lower() in AUDIO_EXTS),
                           key=lambda f: str(f).lower())
        except OSError as ex:
            QMessageBox.warning(self, "フォルダ", f"フォルダを読めませんでした：\n{ex}")
            return
        self.current_folder = str(folder)
        idx = self.fs.index(str(folder))
        if idx.isValid():                                  # 左の木でも、開いたフォルダを選んだ状態にする
            self.tree.setCurrentIndex(idx)
            self.tree.scrollTo(idx)
        self._load([str(f) for f in files])

    def load_files(self, paths):
        """PYAMP のプレイリストから選んだ曲を開く"""
        if not self._confirm_discard():
            return
        self.current_folder = None
        self._load(list(dict.fromkeys(p for p in paths if Path(p).is_file())))

    def _load(self, paths):
        progress = None
        if len(paths) > 150:
            progress = QProgressDialog("タグを読み込んでいます…", "中止", 0, len(paths), self)
            progress.setWindowModality(Qt.WindowModal)
            progress.setMinimumDuration(300)
        self.rows = []
        for i, p in enumerate(paths):
            if progress:
                progress.setValue(i)
                if progress.wasCanceled():
                    break
            try:
                tags = TE.read_tags(p)
            except Exception:
                tags = {k: "" for k in FIELD_KEYS}
            try:
                cover = TE.read_cover(p) is not None
            except Exception:
                cover = False
            self.rows.append({"path": p, "orig": dict(tags), "cur": dict(tags), "cover": cover})
        if progress:
            progress.close()
        self.undo_stack.clear()
        self._fill_table()
        self._refresh_previews()

    def _fill_table(self):
        self._loading = True
        self.table.setRowCount(len(self.rows))
        for r, row in enumerate(self.rows):
            item = QTableWidgetItem(Path(row["path"]).name)
            item.setFlags(item.flags() & ~Qt.ItemIsEditable)
            item.setToolTip(row["path"])
            self.table.setItem(r, COL_FILE, item)
            for c, key in enumerate(FIELD_KEYS, start=1):
                self.table.setItem(r, c, QTableWidgetItem(row["cur"][key]))
            cov = QTableWidgetItem("✓" if row["cover"] else "")
            cov.setFlags(cov.flags() & ~Qt.ItemIsEditable)
            cov.setTextAlignment(Qt.AlignCenter)
            cov.setToolTip("ダブルクリックで画像を見る・変更する")
            self.table.setItem(r, COL_COVER, cov)
            self._style_row(r)
        self._loading = False
        self._update_status()

    # ==================================================================
    # 表の値の変更（元に戻せるように記録しながら）
    # ==================================================================
    def _set_value(self, r, key, value, ops):
        row = self.rows[r]
        if row["cur"][key] == value:
            return
        ops.append(("cell", r, key, row["cur"][key], value))
        row["cur"][key] = value
        self._loading = True
        self.table.item(r, 1 + FIELD_KEYS.index(key)).setText(value)
        self._loading = False
        self._style_row(r)

    def _cell_changed(self, item):
        if self._loading or item.column() in (COL_FILE, COL_COVER):
            return
        r, key = item.row(), FIELD_KEYS[item.column() - 1]
        old = self.rows[r]["cur"][key]
        if item.text() != old:
            self.undo_stack.append([("cell", r, key, old, item.text())])
            self.rows[r]["cur"][key] = item.text()
            self._style_row(r)
            self._update_status()
            self._refresh_previews()

    def _commit(self, ops, what):
        if ops:
            self.undo_stack.append(ops)
        self._update_status()
        self._refresh_previews()
        changed_rows = len({op[1] for op in ops})
        if not ops:
            self.status.setText(f"{what}：変わる曲はありませんでした")
        elif ops[0][0] == "rename":
            self.status.setText(f"{what}：{changed_rows}曲のファイル名を変更しました（Ctrl+Z で戻せます）")
        else:
            self.status.setText(f"{what}：{changed_rows}曲を変更しました（まだ保存していません。保存は Ctrl+S）")

    def _style_row(self, r):
        row = self.rows[r]
        changed = False
        for c, key in enumerate(FIELD_KEYS, start=1):
            item = self.table.item(r, c)
            if item is None:
                continue
            diff = row["cur"][key] != row["orig"][key]
            changed |= diff
            item.setBackground(CHANGED_BG if diff else QBrush())
            item.setToolTip(f"元の値：{row['orig'][key]}" if diff else "")
        head = QTableWidgetItem("●" if changed else str(r + 1))
        if changed:
            head.setForeground(QBrush(QColor("#ffd34d")))
        self.table.setVerticalHeaderItem(r, head)

    def changed_rows(self):
        return [r for r, row in enumerate(self.rows)
                if any(row["cur"][k] != row["orig"][k] for k in FIELD_KEYS)]

    def target_rows(self):
        sel = sorted({i.row() for i in self.table.selectedIndexes()})
        return sel or list(range(len(self.rows)))

    def undo(self):
        if not self.undo_stack:
            return
        ops = self.undo_stack.pop()
        renamed = {}
        for op in reversed(ops):
            if op[0] == "cell":
                _, r, key, old, _new = op
                self.rows[r]["cur"][key] = old
                self._loading = True
                self.table.item(r, 1 + FIELD_KEYS.index(key)).setText(old)
                self._loading = False
                self._style_row(r)
            elif op[0] == "rename":
                _, r, old_path, new_path = op
                if Path(new_path).exists() and not Path(old_path).exists():
                    os.rename(new_path, old_path)
                    _move_lrc(new_path, old_path)
                    self._set_row_path(r, old_path)
                    renamed[new_path] = old_path
        if renamed and self.app is not None:
            self.app.paths_renamed(renamed)
        self._update_status()
        self._refresh_previews()
        self.status.setText("1つ前の操作を元に戻しました")

    def revert_all(self):
        if not self.changed_rows():
            return
        if QMessageBox.question(self, "変更を取り消す", "まだ保存していない変更を全部捨てますか？") != QMessageBox.Yes:
            return
        for row in self.rows:
            row["cur"] = dict(row["orig"])
        self.undo_stack = [ops for ops in self.undo_stack if all(op[0] == "rename" for op in ops)]
        self._fill_table()
        self._refresh_previews()

    # ==================================================================
    # 道具の実行
    # ==================================================================
    def _fn2tag_results(self):
        pattern = self.fn2tag_pattern.currentText().strip()
        try:
            TT.pattern_to_regex(pattern)
        except ValueError as ex:
            return None, str(ex)
        return [(r, TT.parse_filename(self.rows[r]["path"], pattern)) for r in self.target_rows()], ""

    def _preview_fn2tag(self):
        self.fn2tag_preview.clear()
        results, err = self._fn2tag_results()
        if results is None:
            self.fn2tag_preview.addItem(f"⚠ {err}")
            return
        for r, tags in results[:200]:
            name = Path(self.rows[r]["path"]).name
            if tags:
                text = "　".join(f"{FIELD_LABELS[k]}：{v}" for k, v in tags.items())
                self.fn2tag_preview.addItem(f"{name}\n　→ {text}")
            else:
                self.fn2tag_preview.addItem(f"{name}\n　→ （パターンに合いません）")

    def apply_fn2tag(self):
        results, err = self._fn2tag_results()
        if results is None:
            QMessageBox.warning(self, "ファイル名→タグ", err)
            return
        ops = []
        for r, tags in results:
            for key, value in (tags or {}).items():
                self._set_value(r, key, value, ops)
        self._commit(ops, "ファイル名→タグ")

    def _tag2fn_plan(self):
        """[(行, 今の場所, 新しい場所 or None, 理由)]"""
        pattern = self.tag2fn_pattern.currentText().strip()
        try:
            TT.pattern_to_regex(pattern)
        except ValueError as ex:
            return None, str(ex)
        plan, taken = [], set()
        for r in self.target_rows():
            old = Path(self.rows[r]["path"])
            try:
                name = TT.format_filename(self.rows[r]["cur"], pattern, old.suffix.lower(),
                                          self.tag2fn_pad.value())
            except ValueError as ex:
                return None, str(ex)
            if not name:
                plan.append((r, old, None, "使う項目が空"))
                continue
            new = old.with_name(name)
            if new == old:
                plan.append((r, old, None, "同じ名前"))
            elif (new.exists() and new.resolve() != old.resolve()) or str(new) in taken:
                plan.append((r, old, None, "同じ名前のファイルがある"))
            else:
                taken.add(str(new))
                plan.append((r, old, new, ""))
        return plan, ""

    def _preview_tag2fn(self):
        self.tag2fn_preview.clear()
        plan, err = self._tag2fn_plan()
        if plan is None:
            self.tag2fn_preview.addItem(f"⚠ {err}")
            return
        for r, old, new, why in plan[:200]:
            self.tag2fn_preview.addItem(f"{old.name}\n　→ {new.name if new else '（変えない：' + why + '）'}")

    def apply_tag2fn(self):
        plan, err = self._tag2fn_plan()
        if plan is None:
            QMessageBox.warning(self, "タグ→ファイル名", err)
            return
        todo = [(r, old, new) for r, old, new, _ in plan if new]
        if not todo:
            QMessageBox.information(self, "タグ→ファイル名", "名前が変わる曲はありません。")
            return
        if QMessageBox.question(self, "タグ→ファイル名",
                                f"{len(todo)}曲のファイル名を変更します。よろしいですか？\n（Ctrl+Z で元に戻せます）") \
                != QMessageBox.Yes:
            return
        ops, renamed, errors = [], {}, []
        for r, old, new in todo:
            try:
                if new.exists():
                    raise FileExistsError("同じ名前のファイルがあります")
                os.rename(old, new)
                _move_lrc(old, new)
            except OSError as ex:
                errors.append(f"{old.name}：{ex}")
                continue
            ops.append(("rename", r, str(old), str(new)))
            renamed[str(old)] = str(new)
            self._set_row_path(r, str(new))
        if renamed and self.app is not None:
            self.app.paths_renamed(renamed)
        self._commit(ops, "タグ→ファイル名")
        if errors:
            QMessageBox.warning(self, "タグ→ファイル名", "変更できなかったファイル：\n\n" + "\n".join(errors))

    def _set_row_path(self, r, path):
        self.rows[r]["path"] = path
        item = self.table.item(r, COL_FILE)
        item.setText(Path(path).name)
        item.setToolTip(path)

    def apply_renumber(self):
        rows = self.target_rows()
        numbers = TT.renumber(len(rows), self.num_start.value(), self.num_total.isChecked())
        ops = []
        for r, n in zip(rows, numbers):
            self._set_value(r, "track", n, ops)
        self._commit(ops, "トラック番号")

    def apply_set_value(self):
        key = self.set_field.currentData()
        ops = []
        for r in self.target_rows():
            self._set_value(r, key, self.set_value.text().strip(), ops)
        self._commit(ops, f"{FIELD_LABELS[key]}に同じ値")

    def _keys(self, combo):
        key = combo.currentData()
        return FIELD_KEYS if key is None else [key]

    def apply_text_action(self):
        fn = TT.TEXT_ACTIONS[self.text_action.currentText()]
        ops = []
        for r in self.target_rows():
            for key in self._keys(self.text_field):
                self._set_value(r, key, fn(self.rows[r]["cur"][key]), ops)
        self._commit(ops, self.text_action.currentText())

    def apply_replace(self):
        src, dst = self.rep_from.text(), self.rep_to.text()
        if not src:
            return
        ops = []
        for r in self.target_rows():
            for key in self._keys(self.rep_field):
                self._set_value(r, key, self.rows[r]["cur"][key].replace(src, dst), ops)
        self._commit(ops, "置き換え")

    def apply_replaygain(self):
        """選んだ曲（なければ全部）の音量を解析して、ReplayGain の調整値を書き込む"""
        import threading
        rows = self.target_rows()
        if not rows:
            return
        if QMessageBox.question(self, "音量をそろえる",
                                f"{len(rows)}曲の音量を解析して、調整値を曲に書き込みます。よろしいですか？") \
                != QMessageBox.Yes:
            return
        progress = QProgressDialog("音量を解析しています…", "中止", 0, len(rows), self)
        progress.setWindowModality(Qt.WindowModal)
        progress.setMinimumDuration(0)
        results, errors, state = {}, [], {"i": 0, "cancel": False}

        def work():                                     # 解析は別スレッドで（画面を止めない）
            for r in rows:
                if state["cancel"]:
                    break
                path = self.rows[r]["path"]
                try:
                    results[path] = TE.analyze_replaygain(path, lambda: state["cancel"])
                except Exception as ex:
                    errors.append(f"{Path(path).name}：{ex}")
                state["i"] += 1
        th = threading.Thread(target=work, daemon=True)
        th.start()
        while th.is_alive():
            progress.setValue(state["i"])
            QApplication.processEvents()
            if progress.wasCanceled():
                state["cancel"] = True
            th.join(0.05)
        progress.close()
        # 書き込み（再生中の曲も安全に）
        def writer(path):
            TE.write_replaygain(path, *results[path])
        if self.app is not None:
            errors += self.app.write_files_safely(list(results), writer)
        else:
            for path in results:
                try:
                    writer(path)
                except Exception as ex:
                    errors.append(f"{Path(path).name}：{ex}")
        ok = len(results) - len([e for e in errors if e.split("：")[0] in {Path(p).name for p in results}])
        lines = [f"{Path(p).name}：{g:+.1f} dB" for p, (g, _pk) in list(results.items())[:15]]
        msg = f"{ok}曲に音量の調整値を書き込みました。\n\n" + "\n".join(lines)
        if len(results) > 15:
            msg += f"\n…ほか {len(results) - 15}曲"
        if errors:
            msg += "\n\nできなかった曲：\n" + "\n".join(errors[:10])
        QMessageBox.information(self, "音量をそろえる", msg)
        self.status.setText(f"音量の調整値：{ok}曲に書き込みました")

    def _refresh_previews(self):
        self._preview_fn2tag()
        self._preview_tag2fn()

    # ==================================================================
    # 保存
    # ==================================================================
    def save(self):
        rows = self.changed_rows()
        if not rows:
            self.status.setText("保存する変更はありません")
            return True
        changes = {}
        for r in rows:
            row = self.rows[r]
            changes[row["path"]] = {k: row["cur"][k] for k in FIELD_KEYS if row["cur"][k] != row["orig"][k]}
        if self.app is not None:
            errors = self.app.write_tags_many(changes)
        else:
            errors = []
            for path, ch in changes.items():
                try:
                    TE.write_tags(path, ch)
                except Exception as ex:
                    errors.append(f"{Path(path).name}：{ex}")
        failed = {e.split("：")[0] for e in errors}
        for r in rows:
            row = self.rows[r]
            if Path(row["path"]).name not in failed:
                row["orig"] = dict(row["cur"])
            self._style_row(r)
        self._update_status()
        if errors:
            QMessageBox.warning(self, "保存", "保存できなかった曲があります：\n\n" + "\n".join(errors))
            return False
        self.status.setText(f"{len(rows)}曲のタグを保存しました")
        return True

    def _confirm_discard(self):
        if not self.changed_rows():
            return True
        ans = QMessageBox.question(self, "まだ保存していない変更",
                                   f"{len(self.changed_rows())}曲に保存していない変更があります。保存しますか？",
                                   QMessageBox.Save | QMessageBox.Discard | QMessageBox.Cancel)
        if ans == QMessageBox.Save:
            return self.save()
        return ans == QMessageBox.Discard

    # ==================================================================
    # その他
    # ==================================================================
    def _update_status(self):
        n = len(self.rows)
        sel = len({i.row() for i in self.table.selectedIndexes()})
        changed = len(self.changed_rows())
        where = self.current_folder or "プレイリストから"
        self.status.setText(f"{where}　｜　{n}曲　選択 {sel}曲　｜　未保存の変更 {changed}曲")
        self.btn_save.setEnabled(changed > 0)
        self.btn_undo.setEnabled(bool(self.undo_stack))
        self.btn_revert.setEnabled(changed > 0)

    def _double_clicked(self, r, c):
        if c != COL_COVER:
            return
        if self.rows[r]["path"] and self.app is not None:
            if r in self.changed_rows() and not self.save():
                return
            self.app.edit_tags_for_paths([self.rows[r]["path"]])
            path = self.rows[r]["path"]
            tags = TE.read_tags(path)
            self.rows[r].update(orig=dict(tags), cur=dict(tags), cover=TE.read_cover(path) is not None)
            self._loading = True
            for cc, key in enumerate(FIELD_KEYS, start=1):
                self.table.item(r, cc).setText(tags[key])
            self.table.item(r, COL_COVER).setText("✓" if self.rows[r]["cover"] else "")
            self._loading = False
            self._style_row(r)

    def _play_in_pyamp(self):
        rows = sorted({i.row() for i in self.table.selectedIndexes()}) or range(len(self.rows))
        paths = [self.rows[r]["path"] for r in rows]
        if paths and self.app is not None:
            self.app.play_paths(paths)

    def closeEvent(self, e):
        if not self._confirm_discard():
            e.ignore()
            return
        self.closed.emit()
        super().closeEvent(e)
