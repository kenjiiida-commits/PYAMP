"""ライブラリ（Alt+L）

決めたフォルダ（ふつうは「ミュージック」）の曲をまとめて調べて、
アーティスト → アルバム、ジャンル、最近追加した曲 などから選んで再生できるようにします。
調べた結果は ~/.local/share/pyamp/library.db（SQLite）に保存し、2回目からは
変わったファイルだけを調べなおすので速くなります。
"""
import os
import re
import sqlite3
import threading
import time
from pathlib import Path

import mutagen
from PySide6.QtCore import (QAbstractTableModel, QModelIndex, QObject, QStandardPaths, Qt, QTimer,
                            Signal)
from PySide6.QtWidgets import (QAbstractItemView, QDialog, QDialogButtonBox, QFileDialog, QHBoxLayout,
                               QHeaderView, QLabel, QLineEdit, QListWidget, QMenu, QPushButton,
                               QSplitter, QTableView, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget)

import tagedit as T
from jump import normalize

DB_FILE = Path.home() / ".local" / "share" / "pyamp" / "library.db"
AUDIO_EXTS = {".mp3", ".ogg", ".oga", ".opus", ".flac", ".wav", ".m4a", ".aac", ".wma"}
UNKNOWN_ARTIST = "（アーティスト不明）"
UNKNOWN_ALBUM = "（アルバム不明）"
UNKNOWN_GENRE = "（ジャンルなし）"
RECENT_DAYS = 30

COLUMNS = [("title", "曲名"), ("artist", "アーティスト"), ("album", "アルバム"), ("track", "#"),
           ("duration", "時間"), ("genre", "ジャンル"), ("year", "年")]

SCHEMA = """
CREATE TABLE IF NOT EXISTS tracks (
    path TEXT PRIMARY KEY, mtime REAL, size INTEGER,
    title TEXT, artist TEXT, album TEXT, albumartist TEXT, genre TEXT, year TEXT,
    track INTEGER, duration REAL, added REAL, search TEXT
);
CREATE INDEX IF NOT EXISTS tracks_artist ON tracks(albumartist, artist);
CREATE INDEX IF NOT EXISTS tracks_album ON tracks(album);
"""


def default_folders():
    music = QStandardPaths.writableLocation(QStandardPaths.MusicLocation)
    for cand in (music, str(Path.home() / "ミュージック"), str(Path.home() / "Music")):
        if cand and Path(cand).is_dir():
            return [cand]
    return [music or str(Path.home() / "Music")]


def _track_no(text):
    m = re.match(r"\s*(\d+)", text or "")
    return int(m.group(1)) if m else 0


def read_entry(path):
    """1曲ぶんの情報を調べる"""
    try:
        tags = T.read_tags(path)
    except Exception:
        tags = {}
    title = tags.get("title", "").strip()
    artist = tags.get("artist", "").strip()
    if not title:                                   # タグがなければファイル名から
        stem = re.sub(r"^\d+[\s._-]+", "", Path(path).stem)
        if " - " in stem and not artist:
            artist, title = [x.strip() for x in stem.split(" - ", 1)]
        else:
            title = stem
    duration = 0.0
    try:
        f = mutagen.File(path)
        if f is not None and f.info is not None:
            duration = float(f.info.length or 0)
    except Exception:
        pass
    e = {"title": title, "artist": artist, "album": tags.get("album", "").strip(),
         "albumartist": tags.get("albumartist", "").strip(), "genre": tags.get("genre", "").strip(),
         "year": tags.get("year", "").strip()[:4], "track": _track_no(tags.get("track", "")),
         "duration": duration}
    e["search"] = normalize(" ".join([e["title"], e["artist"], e["album"], e["albumartist"],
                                      e["genre"], Path(path).stem]))
    return e


def album_artist(row):
    return row["albumartist"] or row["artist"] or UNKNOWN_ARTIST


class Library:
    def __init__(self, db_file=DB_FILE):
        self.db_file = Path(db_file)
        self.db_file.parent.mkdir(parents=True, exist_ok=True)
        self.db = self._connect()

    def _connect(self):
        db = sqlite3.connect(str(self.db_file), timeout=30)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript(SCHEMA)
        return db

    # --- 調べる ----------------------------------------------------------
    def scan(self, folders, progress=lambda done, total: None, cancel=lambda: False):
        """フォルダの中を調べてデータベースを最新にする（別のスレッドから呼ぶ）。
        (新しく入った曲, 調べなおした曲, 消えた曲) の数を返す"""
        db = self._connect()
        try:
            known = {r["path"]: (r["mtime"], r["size"]) for r in db.execute("SELECT path, mtime, size FROM tracks")}
            found = {}
            for folder in folders:
                for root, dirs, files in os.walk(folder, followlinks=False):
                    if cancel():
                        return None
                    dirs[:] = [d for d in dirs if not d.startswith(".")]
                    for name in files:
                        if Path(name).suffix.lower() in AUDIO_EXTS:
                            p = os.path.join(root, name)
                            try:
                                st = os.stat(p)
                            except OSError:
                                continue
                            found[p] = (st.st_mtime, st.st_size)
            todo = [p for p, ms in found.items() if known.get(p) != ms]
            new = sum(1 for p in todo if p not in known)
            now = time.time()
            for i, p in enumerate(todo):
                if cancel():
                    db.commit()
                    return None
                e = read_entry(p)
                mtime, size = found[p]
                db.execute("""INSERT INTO tracks (path, mtime, size, title, artist, album, albumartist, genre,
                                year, track, duration, added, search)
                              VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                              ON CONFLICT(path) DO UPDATE SET mtime=excluded.mtime, size=excluded.size,
                                title=excluded.title, artist=excluded.artist, album=excluded.album,
                                albumartist=excluded.albumartist, genre=excluded.genre, year=excluded.year,
                                track=excluded.track, duration=excluded.duration, search=excluded.search""",
                           (p, mtime, size, e["title"], e["artist"], e["album"], e["albumartist"], e["genre"],
                            e["year"], e["track"], e["duration"], now, e["search"]))
                if i % 50 == 49:
                    db.commit()
                    progress(i + 1, len(todo))
            # 決めたフォルダの中にあったのに、もうない曲・フォルダから外した曲を消す
            gone = [p for p in known if p not in found]
            for p in gone:
                db.execute("DELETE FROM tracks WHERE path=?", (p,))
            db.commit()
            progress(len(todo), len(todo))
            return new, len(todo) - new, len(gone)
        finally:
            db.close()

    def add_paths(self, paths):
        """新しく作った曲（CD の取り込みなど）をライブラリに入れる"""
        now = time.time()
        for p in paths:
            if not os.path.exists(p) or Path(p).suffix.lower() not in AUDIO_EXTS:
                continue
            st = os.stat(p)
            e = read_entry(p)
            self.db.execute("""INSERT INTO tracks (path, mtime, size, title, artist, album, albumartist, genre,
                                 year, track, duration, added, search) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                               ON CONFLICT(path) DO UPDATE SET mtime=excluded.mtime, size=excluded.size,
                                 title=excluded.title, artist=excluded.artist, album=excluded.album,
                                 albumartist=excluded.albumartist, genre=excluded.genre, year=excluded.year,
                                 track=excluded.track, duration=excluded.duration, search=excluded.search""",
                            (p, st.st_mtime, st.st_size, e["title"], e["artist"], e["album"], e["albumartist"],
                             e["genre"], e["year"], e["track"], e["duration"], now, e["search"]))
        self.db.commit()

    def update_paths(self, paths):
        """アプリでタグを書いたあと：その曲だけ調べなおす（ライブラリに入っている曲だけ）"""
        changed = False
        for p in paths:
            row = self.db.execute("SELECT added FROM tracks WHERE path=?", (p,)).fetchone()
            if row is None or not os.path.exists(p):
                continue
            st = os.stat(p)
            e = read_entry(p)
            self.db.execute("""UPDATE tracks SET mtime=?, size=?, title=?, artist=?, album=?, albumartist=?,
                               genre=?, year=?, track=?, duration=?, search=? WHERE path=?""",
                            (st.st_mtime, st.st_size, e["title"], e["artist"], e["album"], e["albumartist"],
                             e["genre"], e["year"], e["track"], e["duration"], e["search"], p))
            changed = True
        self.db.commit()
        return changed

    def rename_paths(self, mapping):
        changed = False
        for old, new in mapping.items():
            cur = self.db.execute("UPDATE OR REPLACE tracks SET path=? WHERE path=?", (new, old))
            changed |= cur.rowcount > 0
        self.db.commit()
        if changed:
            self.update_paths(list(mapping.values()))
        return changed

    def remove_paths(self, paths):
        for p in paths:
            self.db.execute("DELETE FROM tracks WHERE path=?", (p,))
        self.db.commit()

    # --- 読む ------------------------------------------------------------
    def count(self):
        return self.db.execute("SELECT COUNT(*) FROM tracks").fetchone()[0]

    def total_seconds(self):
        return self.db.execute("SELECT COALESCE(SUM(duration), 0) FROM tracks").fetchone()[0]

    def tracks(self, kind="all", key=None, sub=None, search=""):
        """kind: all / recent / artist(key, sub=アルバム) / album(key=アルバム, sub=アーティスト) / genre(key)"""
        where, args = [], []
        order = "COALESCE(NULLIF(albumartist,''), artist), album, track, title"
        if kind == "recent":
            where.append("added >= ?")
            args.append(time.time() - RECENT_DAYS * 86400)
            order = "added DESC, " + order
        elif kind == "artist":
            if key == UNKNOWN_ARTIST:
                where.append("COALESCE(NULLIF(albumartist,''), artist, '') = ''")
            else:
                where.append("COALESCE(NULLIF(albumartist,''), artist) = ?")
                args.append(key)
            if sub is not None:
                where.append("album = ?")
                args.append("" if sub == UNKNOWN_ALBUM else sub)
            order = "year, album, track, title"
        elif kind == "album":
            where.append("album = ?")
            args.append("" if key == UNKNOWN_ALBUM else key)
            if sub is not None:
                if sub == UNKNOWN_ARTIST:
                    where.append("COALESCE(NULLIF(albumartist,''), artist, '') = ''")
                else:
                    where.append("COALESCE(NULLIF(albumartist,''), artist) = ?")
                    args.append(sub)
            order = "track, title"
        elif kind == "genre":
            where.append("genre = ?")
            args.append("" if key == UNKNOWN_GENRE else key)
        sql = "SELECT * FROM tracks"
        if where:
            sql += " WHERE " + " AND ".join(where)
        rows = [dict(r) for r in self.db.execute(f"{sql} ORDER BY {order}", args)]
        words = normalize(search).split()
        if words:
            rows = [r for r in rows if all(w in (r["search"] or "") for w in words)]
        return rows

    def artists(self):
        """[(アーティスト, [アルバム, …], 曲数)]"""
        result = {}
        for r in self.db.execute("""SELECT COALESCE(NULLIF(albumartist,''), NULLIF(artist,''), ?) AS a,
                                           album, COUNT(*) AS n, MIN(year) AS y
                                    FROM tracks GROUP BY a, album""", (UNKNOWN_ARTIST,)):
            albums, n = result.setdefault(r["a"], ([], [0]))
            albums.append((r["y"] or "", r["album"] or UNKNOWN_ALBUM))
            n[0] += r["n"]
        out = []
        for a in sorted(result, key=lambda x: (x == UNKNOWN_ARTIST, normalize(x))):
            albums, n = result[a]
            out.append((a, [name for _, name in sorted(albums)], n[0]))
        return out

    def albums(self):
        """[(アルバム, アーティスト, 曲数)]"""
        rows = self.db.execute("""SELECT album, COALESCE(NULLIF(albumartist,''), NULLIF(artist,''), ?) AS a,
                                         COUNT(*) AS n FROM tracks GROUP BY album, a""", (UNKNOWN_ARTIST,))
        out = [((r["album"] or UNKNOWN_ALBUM), r["a"], r["n"]) for r in rows]
        return sorted(out, key=lambda x: (x[0] == UNKNOWN_ALBUM, normalize(x[0]), normalize(x[1])))

    def genres(self):
        rows = self.db.execute("SELECT genre, COUNT(*) AS n FROM tracks GROUP BY genre")
        out = [((r["genre"] or UNKNOWN_GENRE), r["n"]) for r in rows]
        return sorted(out, key=lambda x: (x[0] == UNKNOWN_GENRE, normalize(x[0])))

    def recent_count(self):
        return self.db.execute("SELECT COUNT(*) FROM tracks WHERE added >= ?",
                               (time.time() - RECENT_DAYS * 86400,)).fetchone()[0]

    def close(self):
        self.db.close()


# ----------------------------------------------------------------------
# 画面
# ----------------------------------------------------------------------
def fmt_time(sec):
    sec = int(round(sec or 0))
    h, m, s = sec // 3600, sec // 60 % 60, sec % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def fmt_total(sec):
    sec = int(sec or 0)
    if sec >= 86400:
        return f"{sec // 86400}日{sec // 3600 % 24}時間"
    if sec >= 3600:
        return f"{sec // 3600}時間{sec // 60 % 60}分"
    return f"{sec // 60}分{sec % 60}秒" if sec < 600 else f"{sec // 60}分"


class TrackModel(QAbstractTableModel):
    def __init__(self):
        super().__init__()
        self.rows = []
        self.current = None

    def set_rows(self, rows):
        self.beginResetModel()
        self.rows = rows
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QModelIndex()):
        return len(COLUMNS)

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if orientation == Qt.Horizontal and role == Qt.DisplayRole:
            return COLUMNS[section][1]
        return None

    def data(self, index, role=Qt.DisplayRole):
        r = self.rows[index.row()]
        key = COLUMNS[index.column()][0]
        if role == Qt.DisplayRole:
            v = r[key]
            if key == "duration":
                return fmt_time(v) if v else ""
            if key == "track":
                return str(v) if v else ""
            return v or ""
        if role == Qt.TextAlignmentRole and key in ("track", "duration", "year"):
            return int(Qt.AlignRight | Qt.AlignVCenter)
        if role == Qt.ToolTipRole:
            return r["path"]
        if role == Qt.ForegroundRole and r["path"] == self.current:
            from PySide6.QtGui import QColor
            return QColor("#3cf08e")
        return None

    def sort(self, column, order=Qt.AscendingOrder):
        key = COLUMNS[column][0]
        if key in ("track", "duration"):
            k = lambda r: (r[key] or 0)
        else:
            k = lambda r: normalize(str(r[key] or "￿"))
        self.layoutAboutToBeChanged.emit()
        self.rows.sort(key=k, reverse=order == Qt.DescendingOrder)
        self.layoutChanged.emit()

    def set_current(self, path):
        if path != self.current:
            self.current = path
            if self.rows:
                self.dataChanged.emit(self.index(0, 0), self.index(len(self.rows) - 1, len(COLUMNS) - 1))


STYLE = """
    QWidget#LibraryWindow, QDialog { background: #2a2d35; }
    QLabel { color: #c8cdd8; }
    QLabel#Note { color: #8f96a6; font-size: 11px; }
    QLineEdit { background: #111318; color: #e8ecf4; border: 1px solid #555; padding: 4px; }
    QLineEdit:focus { border-color: #3cf08e; }
    QPushButton { background: #3d4252; color: #e8ecf4; border: 1px solid #555; padding: 4px 10px; }
    QPushButton:hover { border-color: #3cf08e; }
    QPushButton:disabled { color: #666; }
    QTreeWidget, QTableView, QListWidget { background: #111318; color: #d6dae4; border: 1px solid #444;
        alternate-background-color: #171a21; selection-background-color: #1f4a8a; selection-color: #fff; }
    QHeaderView::section { background: #3d4252; color: #e8ecf4; border: 0; border-right: 1px solid #2a2d35;
        padding: 3px 6px; }
    QSplitter::handle { background: #2a2d35; }
"""


class FolderDialog(QDialog):
    def __init__(self, parent, folders):
        super().__init__(parent)
        self.setWindowTitle("ライブラリのフォルダ")
        self.setStyleSheet(STYLE)
        self.resize(520, 320)
        note = QLabel("このフォルダの中の曲（サブフォルダも）をライブラリに入れます。")
        note.setObjectName("Note")
        self.list = QListWidget()
        self.list.addItems(folders)
        add = QPushButton("フォルダを追加…")
        add.clicked.connect(self.add)
        rm = QPushButton("外す")
        rm.clicked.connect(lambda: [self.list.takeItem(self.list.row(i)) for i in self.list.selectedItems()])
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        row = QHBoxLayout()
        row.addWidget(add)
        row.addWidget(rm)
        row.addStretch(1)
        row.addWidget(bb)
        lay = QVBoxLayout(self)
        lay.addWidget(note)
        lay.addWidget(self.list, 1)
        lay.addLayout(row)

    def add(self):
        d = QFileDialog.getExistingDirectory(self, "ライブラリに入れるフォルダ", str(Path.home()))
        if d and d not in self.folders():
            self.list.addItem(d)

    def folders(self):
        return [self.list.item(i).text() for i in range(self.list.count())]


class _Relay(QObject):
    progress = Signal(int, int)
    done = Signal(object)


class LibraryWindow(QWidget):
    closed = Signal()

    def __init__(self, app, library, folders):
        super().__init__()
        self.app = app
        self.library = library
        self.folders = list(folders)
        self.setObjectName("LibraryWindow")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setWindowTitle("ライブラリ - PYAMP")
        self.setStyleSheet(STYLE)
        self.resize(1000, 620)
        self._scanning = None
        self._cancel = False
        self._relay = _Relay()
        self._relay.progress.connect(self._on_progress)
        self._relay.done.connect(self._on_scanned)
        self._sel = ("all", None, None)

        self.search = QLineEdit()
        self.search.setPlaceholderText("さがす（曲名・アーティスト・アルバム・ジャンル。ひらがな／カタカナ どちらでも）")
        self.search.setClearButtonEnabled(True)
        self._search_timer = QTimer(self, singleShot=True, interval=200)
        self._search_timer.timeout.connect(self.refresh_tracks)
        self.search.textChanged.connect(lambda _: self._search_timer.start())
        self.search.returnPressed.connect(self.play_all)

        self.tree = QTreeWidget()
        self.tree.setHeaderHidden(True)
        self.tree.currentItemChanged.connect(self._tree_changed)
        self.tree.itemDoubleClicked.connect(lambda *_: self.play_all())

        self.model = TrackModel()
        self.table = QTableView()
        self.table.setModel(self.model)
        self.table.setSortingEnabled(True)
        self.table.horizontalHeader().setSortIndicatorShown(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(22)
        self.table.setShowGrid(False)
        self.table.setWordWrap(False)
        hh = self.table.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.Stretch)
        for c, w in ((1, 170), (2, 190), (3, 36), (4, 56), (5, 100), (6, 50)):
            self.table.setColumnWidth(c, w)
        self.table.doubleClicked.connect(lambda idx: self.play_all(start=idx.row()))
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._menu)

        split = QSplitter()
        split.addWidget(self.tree)
        split.addWidget(self.table)
        split.setStretchFactor(1, 1)
        split.setSizes([250, 750])

        self.status = QLabel()
        self.status.setObjectName("Note")
        play = QPushButton("再生")
        play.setToolTip("表示している曲でプレイリストを作りなおして再生します")
        play.clicked.connect(lambda: self.play_all(start=self._first_selected()))
        add = QPushButton("プレイリストに追加")
        add.clicked.connect(self.add_selected)
        self.rescan_btn = QPushButton("更新")
        self.rescan_btn.setToolTip("フォルダの中を調べなおします（変わったファイルだけ）")
        self.rescan_btn.clicked.connect(self.rescan)
        folders = QPushButton("フォルダ…")
        folders.clicked.connect(self.edit_folders)
        bottom = QHBoxLayout()
        bottom.addWidget(self.status, 1)
        bottom.addWidget(folders)
        bottom.addWidget(self.rescan_btn)
        bottom.addWidget(add)
        bottom.addWidget(play)

        lay = QVBoxLayout(self)
        lay.addWidget(self.search)
        lay.addWidget(split, 1)
        lay.addLayout(bottom)
        self.refresh_tree()

    # --- 表示 ----------------------------------------------------------
    def refresh_tree(self):
        lib = self.library
        keep = self._sel
        self.tree.blockSignals(True)
        self.tree.clear()
        mk = lambda parent, text, sel: self._item(parent, text, sel)
        n = lib.count()
        mk(self.tree, f"♪ すべての曲（{n}）", ("all", None, None))
        mk(self.tree, f"🕘 最近追加した曲（{lib.recent_count()}）", ("recent", None, None))
        artists = lib.artists()
        top = mk(self.tree, f"アーティスト（{len(artists)}）", None)
        for a, albums, cnt in artists:
            ai = mk(top, f"{a}（{cnt}）", ("artist", a, None))
            if len(albums) > 1 or albums[0] != UNKNOWN_ALBUM:
                for al in albums:
                    mk(ai, al, ("artist", a, al))
        albums = lib.albums()
        top = mk(self.tree, f"アルバム（{len(albums)}）", None)
        for al, a, cnt in albums:
            mk(top, f"{al} ― {a}（{cnt}）", ("album", al, a))
        genres = lib.genres()
        top = mk(self.tree, f"ジャンル（{len(genres)}）", None)
        for g, cnt in genres:
            mk(top, f"{g}（{cnt}）", ("genre", g, None))
        self.tree.blockSignals(False)
        # 前に選んでいたところを選びなおす
        it = self._find(keep) or self.tree.topLevelItem(0)
        self.tree.setCurrentItem(it)
        self._tree_changed(it, None)
        self._update_status()

    def _item(self, parent, text, sel):
        it = QTreeWidgetItem(parent, [text])
        it.setData(0, Qt.UserRole, sel)
        return it

    def _find(self, sel):
        if sel is None:
            return None
        stack = [self.tree.topLevelItem(i) for i in range(self.tree.topLevelItemCount())]
        while stack:
            it = stack.pop()
            if it.data(0, Qt.UserRole) == sel:
                return it
            stack.extend(it.child(i) for i in range(it.childCount()))
        return None

    def _tree_changed(self, item, _prev):
        if item is None:
            return
        sel = item.data(0, Qt.UserRole)
        if sel is None:                             # 見出し（アーティスト など）は開くだけ
            item.setExpanded(True)
            return
        self._sel = tuple(sel)
        self.refresh_tracks()

    def refresh_tracks(self):
        kind, key, sub = self._sel
        rows = self.library.tracks(kind, key, sub, self.search.text())
        self.model.set_rows(rows)
        cur = self.app.playlist.path_at(self.app.playlist.current_row()) if self.app else None
        self.model.set_current(cur)
        self._update_status()

    def _update_status(self):
        if self._scanning:
            return
        rows = self.model.rows
        total = sum(r["duration"] or 0 for r in rows)
        lib_n = self.library.count()
        if lib_n == 0:
            self.status.setText("まだ曲がありません。「フォルダ…」で音楽のフォルダを選んで「更新」を押してください。")
        else:
            self.status.setText(f"{len(rows)} 曲・{fmt_total(total)}　（ライブラリ全体 {lib_n} 曲・"
                                f"{fmt_total(self.library.total_seconds())}）")

    def set_current_path(self, path):
        self.model.set_current(path)

    # --- 操作 ----------------------------------------------------------
    def _selected_rows(self):
        return sorted({i.row() for i in self.table.selectionModel().selectedRows()})

    def _first_selected(self):
        rows = self._selected_rows()
        return rows[0] if len(rows) == 1 else 0

    def _paths(self, rows=None):
        rs = self.model.rows
        return [rs[i]["path"] for i in (range(len(rs)) if rows is None else rows)]

    def play_all(self, start=0):
        """表示している曲でプレイリストを作りなおして、start 番目から再生する"""
        paths = self._paths()
        if paths:
            self.app.play_library(paths, start)

    def add_selected(self):
        rows = self._selected_rows()
        paths = self._paths(rows or None)
        if paths:
            self.app.playlist.add_paths(paths)
            self.status.setText(f"プレイリストに {len(paths)} 曲を追加しました")

    def _menu(self, pos):
        rows = self._selected_rows()
        if not rows:
            return
        paths = self._paths(rows)
        m = QMenu(self)
        m.addAction("ここから再生", lambda: self.play_all(start=rows[0]))
        m.addAction("選んだ曲だけ再生", lambda: self.app.play_library(paths, 0))
        m.addAction("プレイリストに追加", self.add_selected)
        m.addSeparator()
        m.addAction("タグの一括編集で開く (Ctrl+T)", lambda: self.app.open_tag_studio(paths))
        m.addAction("フォルダを開く", lambda: self._open_folder(paths[0]))
        m.exec(self.table.viewport().mapToGlobal(pos))

    def _open_folder(self, path):
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path(path).parent)))

    def edit_folders(self):
        dlg = FolderDialog(self, self.folders)
        if dlg.exec() == QDialog.Accepted:
            self.folders = dlg.folders()
            if self.app is not None:
                self.app.library_folders = self.folders
            self.rescan()

    # --- 調べる ----------------------------------------------------------
    def rescan(self):
        if self._scanning is not None:
            return
        folders = [f for f in self.folders if Path(f).is_dir()]
        self._cancel = False
        self.rescan_btn.setEnabled(False)
        self.status.setText("フォルダを調べています…")
        relay, lib = self._relay, self.library

        def work():
            try:
                result = lib.scan(folders, progress=lambda d, t: relay.progress.emit(d, t),
                                  cancel=lambda: self._cancel)
            except Exception as e:
                result = e
            relay.done.emit(result)
        self._scanning = threading.Thread(target=work, daemon=True)
        self._scanning.start()

    def _on_progress(self, done, total):
        if total:
            self.status.setText(f"曲を調べています… {done} / {total}")

    def _on_scanned(self, result):
        self._scanning = None
        self.rescan_btn.setEnabled(True)
        if result is None:
            return
        self.refresh_tree()
        if isinstance(result, Exception):
            self.status.setText(f"調べられませんでした：{result}")
            return
        new, changed, gone = result
        if new or changed or gone:
            parts = [f"{k} {v} 曲" for k, v in (("新しく", new), ("変更", changed), ("なくなった", gone)) if v]
            self.status.setText(self.status.text() + "　更新：" + "、".join(parts))

    def wait_scan(self, timeout=30):
        """テスト用：調べ終わるのを待つ"""
        if self._scanning is not None:
            self._scanning.join(timeout)

    def closeEvent(self, e):
        self._cancel = True
        self.closed.emit()
        super().closeEvent(e)
