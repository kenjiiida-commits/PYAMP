"""タグ編集の画面（Alt+3）と、アルバムアートの窓（Alt+A）"""
import os
from pathlib import Path

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, Qt, Signal
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import (QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QHBoxLayout,
                               QLabel, QLineEdit, QMenu, QMessageBox, QPushButton, QVBoxLayout,
                               QWidget)

import tagedit as T

MAX_COVER_PX = 1000       # これより大きい画像は縮めてから入れる（曲のファイルが重くならないように）

STYLE = """
    QDialog, QWidget#ArtWindow { background: #2a2d35; }
    QLabel { color: #c8cdd8; }
    QLabel#Cover { background: #111318; border: 1px solid #555; color: #777; }
    QLabel#Note { color: #8f96a6; font-size: 11px; }
    QLineEdit { background: #111318; color: #e8ecf4; border: 1px solid #555; padding: 3px; }
    QLineEdit:focus { border-color: #3cf08e; }
    QPushButton { background: #3d4252; color: #e8ecf4; border: 1px solid #555; padding: 4px 10px; }
    QPushButton:hover { border-color: #3cf08e; }
    QPushButton:disabled { color: #666; }
"""


def pixmap_from_bytes(data):
    pix = QPixmap()
    if data:
        pix.loadFromData(data)
    return pix


def shrink_image(data):
    """大きすぎる画像は MAX_COVER_PX に縮めて JPEG にする。(データ, 縮めたか)"""
    img = QImage.fromData(data)
    if img.isNull():
        raise ValueError("画像として読めないファイルです")
    if max(img.width(), img.height()) <= MAX_COVER_PX and T.image_mime(data) in ("image/jpeg", "image/png"):
        return data, False
    img = img.scaled(MAX_COVER_PX, MAX_COVER_PX, Qt.KeepAspectRatio, Qt.SmoothTransformation)
    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QIODevice.WriteOnly)
    img.convertToFormat(QImage.Format_RGB32).save(buf, "JPG", 90)
    return bytes(ba), True


def save_image_dialog(parent, data, base_name="cover"):
    ext = ".png" if T.image_mime(data) == "image/png" else ".jpg"
    f, _ = QFileDialog.getSaveFileName(parent, "画像を保存", os.path.expanduser(f"~/ピクチャ/{base_name}{ext}"),
                                       "画像 (*.jpg *.jpeg *.png)")
    if f:
        Path(f).write_bytes(data)


class CoverLabel(QLabel):
    """画像を表示する枠。画像ファイルをドロップすると image_dropped を出す"""
    image_dropped = Signal(str)

    def __init__(self, size):
        super().__init__()
        self.setObjectName("Cover")
        self.setFixedSize(size, size)
        self.setAlignment(Qt.AlignCenter)
        self.setAcceptDrops(True)
        self._pix = QPixmap()

    def set_image(self, data, empty_text="画像なし"):
        self._pix = pixmap_from_bytes(data)
        if self._pix.isNull():
            self.setPixmap(QPixmap())
            self.setText(empty_text)
        else:
            self.setText("")
            self.setPixmap(self._pix.scaled(self.width() - 4, self.height() - 4,
                                            Qt.KeepAspectRatio, Qt.SmoothTransformation))

    def dragEnterEvent(self, e):
        if e.mimeData().hasUrls():
            e.acceptProposedAction()

    def dropEvent(self, e):
        urls = [u.toLocalFile() for u in e.mimeData().urls() if u.isLocalFile()]
        if urls:
            self.image_dropped.emit(urls[0])


class TagEditorDialog(QDialog):
    """1曲、または選んだ複数の曲のタグを編集する。
    複数のときは、書き換えた項目だけが全部の曲に入る（触らなかった項目はそのまま）"""

    def __init__(self, parent, paths):
        super().__init__(parent)
        self.paths = list(paths)
        self.multi = len(self.paths) > 1
        self.setWindowTitle(f"タグの編集（{len(self.paths)}曲）" if self.multi else "タグの編集")
        self.setStyleSheet(STYLE)
        self.changes = {}
        self.cover = T.KEEP
        self._dirty = set()
        self.all_mp3 = all(T.is_mp3(p) for p in self.paths)

        tags_list = []
        for p in self.paths:
            try:
                tags_list.append(T.read_tags(p))
            except Exception:
                tags_list.append({key: "" for key, *_ in T.FIELDS})

        # --- 左：画像 ---
        self.cover_label = CoverLabel(240)
        self.cover_label.image_dropped.connect(self._set_cover_file)
        self._cover_data, how = T.find_cover(self.paths[0])
        self._show_cover(self._cover_data)
        self.cover_note = QLabel()
        self.cover_note.setObjectName("Note")
        self.cover_note.setWordWrap(True)
        self.cover_note.setFixedWidth(240)
        note = how
        if self.multi:
            note = "1曲目の画像を表示中。変更すると選んだ全部の曲に入ります"
        self.cover_note.setText(note)

        self.btn_change = QPushButton("画像を変更…")
        self.btn_change.clicked.connect(self._choose_cover)
        self.btn_remove = QPushButton("画像を削除")
        self.btn_remove.clicked.connect(self._remove_cover)
        self.btn_save = QPushButton("画像を保存…")
        self.btn_save.clicked.connect(lambda: self._cover_data and save_image_dialog(self, self._cover_data))
        if not self.all_mp3:
            for b in (self.btn_change, self.btn_remove):
                b.setEnabled(False)
                b.setToolTip("画像の変更は MP3 のみ対応です")
        left = QVBoxLayout()
        left.addWidget(self.cover_label)
        left.addWidget(self.cover_note)
        row = QHBoxLayout()
        row.addWidget(self.btn_change)
        row.addWidget(self.btn_remove)
        left.addLayout(row)
        left.addWidget(self.btn_save)
        left.addStretch()

        # --- 右：文字の項目 ---
        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignRight)
        self.edits = {}
        for key, label, _frame, easy in T.FIELDS:
            edit = QLineEdit()
            values = {t[key] for t in tags_list}
            if len(values) == 1:
                edit.setText(values.pop())
            else:
                edit.setPlaceholderText("（曲ごとに違う値・書き換えなければそのまま）")
            edit.textEdited.connect(lambda _t, k=key: self._dirty.add(k))
            if not easy and not self.all_mp3:
                edit.setEnabled(False)
                edit.setPlaceholderText("MP3 のみ対応")
            self.edits[key] = edit
            form.addRow(label, edit)
        right = QVBoxLayout()
        right.addLayout(form)
        if self.multi:
            info = f"{len(self.paths)}曲を選択中。書き換えた項目だけが全部の曲に入ります。"
        else:
            info = f"ファイル：{self.paths[0]}"
        info_label = QLabel(info)
        info_label.setObjectName("Note")
        info_label.setWordWrap(True)
        info_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        right.addWidget(info_label)
        hint = QLabel("保存すると、古い文字化けタグも正しい文字で書き直されます（ID3v2.3・UTF-16）")
        hint.setObjectName("Note")
        hint.setWordWrap(True)
        right.addWidget(hint)
        right.addStretch()

        buttons = QDialogButtonBox()
        buttons.addButton("保存", QDialogButtonBox.AcceptRole)
        buttons.addButton("キャンセル", QDialogButtonBox.RejectRole)
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        right.addWidget(buttons)

        lay = QHBoxLayout(self)
        lay.addLayout(left)
        lay.addLayout(right, 1)
        self.resize(720, 380)
        self.edits["title"].setFocus()

    def _show_cover(self, data):
        self.cover_label.set_image(data, "画像なし\n（画像ファイルをここに\nドラッグして入れられます）"
                                   if self.all_mp3 else "画像なし")

    def _set_cover_file(self, path):
        if not self.all_mp3:
            return
        try:
            data, shrunk = shrink_image(Path(path).read_bytes())
        except (OSError, ValueError) as ex:
            QMessageBox.warning(self, "画像", f"画像を読み込めませんでした：\n{ex}")
            return
        self.cover = data
        self._cover_data = data
        self._show_cover(data)
        self.cover_note.setText("新しい画像（保存すると曲に入ります）"
                                + ("。大きい画像だったので縮小しました" if shrunk else ""))

    def _choose_cover(self):
        f, _ = QFileDialog.getOpenFileName(self, "画像を選ぶ", os.path.expanduser("~/ピクチャ"),
                                           "画像 (*.jpg *.jpeg *.png *.webp *.bmp)")
        if f:
            self._set_cover_file(f)

    def _remove_cover(self):
        self.cover = None
        self._cover_data = None
        self._show_cover(None)
        self.cover_note.setText("画像を削除します（保存すると曲から消えます）")

    def _accept(self):
        self.changes = {k: self.edits[k].text() for k in self._dirty}
        self.accept()


class AlbumArtWindow(QWidget):
    """今の曲のアルバムアートを表示する窓"""
    edit_requested = Signal()
    closed = Signal()

    def __init__(self):
        super().__init__()
        self.setObjectName("ArtWindow")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setWindowTitle("アルバムアート - PYAMP")
        self.setStyleSheet(STYLE)
        self.resize(360, 400)
        self._data = None
        self._path = None
        self.image = QLabel("曲を再生すると、ここに画像が出ます")
        self.image.setAlignment(Qt.AlignCenter)
        self.image.setMinimumSize(120, 120)
        self.caption = QLabel()
        self.caption.setAlignment(Qt.AlignCenter)
        self.caption.setWordWrap(True)
        self.note = QLabel()
        self.note.setObjectName("Note")
        self.note.setAlignment(Qt.AlignCenter)
        lay = QVBoxLayout(self)
        lay.addWidget(self.image, 1)
        lay.addWidget(self.caption)
        lay.addWidget(self.note)

    def show_track(self, path, title):
        self._path = path
        self.caption.setText(title or "")
        if not path:
            self._data = None
            self.note.setText("")
            self._refresh()
            return
        self._data, how = T.find_cover(path)
        album = ""
        try:
            album = T.read_tags(path).get("album", "")
        except Exception:
            pass
        self.note.setText("　".join(x for x in (album, how) if x))
        self._refresh()

    def _refresh(self):
        pix = pixmap_from_bytes(self._data)
        if pix.isNull():
            self.image.setPixmap(QPixmap())
            self.image.setText("画像なし" if self._path else "曲を再生すると、ここに画像が出ます")
        else:
            self.image.setText("")
            self.image.setPixmap(pix.scaled(self.image.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation))

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._refresh()

    def contextMenuEvent(self, e):
        m = QMenu(self)
        act = m.addAction("画像を保存…", lambda: save_image_dialog(self, self._data))
        act.setEnabled(bool(self._data))
        m.addAction("タグを編集… (Alt+3)", self.edit_requested.emit)
        m.exec(e.globalPos())

    def mouseDoubleClickEvent(self, e):
        self.edit_requested.emit()

    def closeEvent(self, e):
        self.closed.emit()
        super().closeEvent(e)
