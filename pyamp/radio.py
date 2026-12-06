"""ネットラジオ（Ctrl+L）：URL を開く・Radio Browser（世界のネットラジオ局の無料データベース）で局を探す。

Radio Browser のお願いに合わせて、
  ・どのソフトからの接続か分かるように「PYAMP/バージョン」と名乗る
  ・局を再生したら /json/url/局ID を呼んで「よく聴かれている局」の集計に協力する
をしています。
"""
import json
import re
import threading
import urllib.parse
import urllib.request

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import (QAbstractItemView, QComboBox, QDialog, QHBoxLayout, QHeaderView,
                               QLabel, QLineEdit, QPushButton, QTableWidget, QTableWidgetItem,
                               QTabWidget, QVBoxLayout, QWidget)

from tagwindow import STYLE

VERSION = "1.6.0"
USER_AGENT = f"PYAMP/{VERSION} (+https://github.com/kenjiiida-commits/PYAMP)"
SERVERS = ["https://de1.api.radio-browser.info", "https://de2.api.radio-browser.info",
           "https://nl1.api.radio-browser.info", "https://at1.api.radio-browser.info"]
COUNTRIES = [("日本", "JP"), ("すべての国", ""), ("アメリカ", "US"), ("イギリス", "GB"), ("韓国", "KR"),
             ("フランス", "FR"), ("ドイツ", "DE"), ("ブラジル", "BR"), ("台湾", "TW")]
GENRES = ["", "jpop", "anime", "jazz", "classical", "rock", "pop", "news", "ambient", "lounge",
          "electronic", "80s", "90s", "lofi", "talk"]


def is_url(path: str) -> bool:
    return isinstance(path, str) and path.startswith(("http://", "https://"))


def _get(url, timeout=10):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def api(path, params=None):
    """Radio Browser に問い合わせる。1つのサーバーがだめなら次を試す"""
    query = "?" + urllib.parse.urlencode(params) if params else ""
    last = None
    for server in SERVERS:
        try:
            return json.loads(_get(server + path + query).decode("utf-8"))
        except Exception as ex:
            last = ex
    raise ConnectionError(f"ラジオ局の一覧に接続できませんでした（{last}）")


def count_click(station_uuid):
    """「この局が聴かれた」と知らせる（結果は待たない）"""
    if station_uuid:
        threading.Thread(target=lambda: _safe(lambda: api(f"/json/url/{station_uuid}")), daemon=True).start()


def _safe(fn):
    try:
        fn()
    except Exception:
        pass


def resolve_playlist_url(url):
    """.pls や .m3u（ラジオ局の案内ファイル）のURLなら、中に書かれた本当の放送URLを取り出す"""
    low = urllib.parse.urlparse(url).path.lower()
    if not low.endswith((".pls", ".m3u")):
        return url
    text = _get(url).decode("utf-8", "replace")
    for line in text.splitlines():
        line = line.strip()
        m = re.match(r"File\d+=(.+)", line, re.I)
        cand = m.group(1).strip() if m else line
        if is_url(cand):
            return cand
    raise ValueError("案内ファイルの中に放送のURLが見つかりませんでした")


class _Worker(QObject):
    done = Signal(object, str)     # 結果, エラー文


class RadioDialog(QDialog):
    """ネットラジオの局を探す／URLを開く画面"""

    def __init__(self, app):
        super().__init__(app)
        self.app = app
        self.setWindowTitle("ネットラジオ - PYAMP")
        self.setStyleSheet("QWidget { background: #2a2d35; color: #dfe3ec; }" + STYLE + """
            QTabWidget::pane { border: 1px solid #4a4f5e; }
            QTableWidget, QComboBox { background: #111318; color: #e8ecf4; border: 1px solid #555; }
            QHeaderView::section { background: #3a3f4d; color: #e8ecf4; border: none; padding: 3px; }
            QTabBar::tab { background: #3a3f4d; color: #e8ecf4; padding: 5px 12px; }
            QTabBar::tab:selected { background: #2f6f4a; }
            QTableWidget::item:selected { background: #1e3d73; }
        """)
        self.resize(820, 520)
        self._stations = []
        self._worker = _Worker()
        self._worker.done.connect(self._on_result)

        tabs = QTabWidget()
        tabs.addTab(self._make_search(), "局を探す")
        tabs.addTab(self._make_url(), "URL を開く")
        lay = QVBoxLayout(self)
        lay.addWidget(tabs)
        self.search()                       # 最初は日本の人気局を表示

    # --- 局を探す ---------------------------------------------------------
    def _make_search(self):
        w = QWidget()
        self.q = QLineEdit()
        self.q.setPlaceholderText("局の名前（空なら人気順）")
        self.q.returnPressed.connect(self.search)
        self.country = QComboBox()
        for name, code in COUNTRIES:
            self.country.addItem(name, code)
        self.genre = QComboBox()
        self.genre.setEditable(True)
        self.genre.addItems(GENRES)
        self.genre.setToolTip("ジャンル（英語のタグ）。例：jpop, anime, jazz")
        btn = QPushButton("探す")
        btn.clicked.connect(self.search)
        top = QHBoxLayout()
        top.addWidget(self.q, 2)
        top.addWidget(QLabel("国"))
        top.addWidget(self.country)
        top.addWidget(QLabel("ジャンル"))
        top.addWidget(self.genre, 1)
        top.addWidget(btn)

        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["局の名前", "国", "ジャンル", "形式"])
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.verticalHeader().hide()
        hh = self.table.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.Stretch)
        for c, width in ((1, 60), (2, 220), (3, 110)):
            self.table.setColumnWidth(c, width)
        self.table.doubleClicked.connect(lambda _: self.play_selected())

        self.info = QLabel()
        self.info.setObjectName("Note")
        play = QPushButton("再生")
        play.clicked.connect(self.play_selected)
        add = QPushButton("プレイリストに追加")
        add.clicked.connect(lambda: self.play_selected(add_only=True))
        bottom = QHBoxLayout()
        bottom.addWidget(self.info, 1)
        bottom.addWidget(add)
        bottom.addWidget(play)

        lay = QVBoxLayout(w)
        lay.addLayout(top)
        lay.addWidget(self.table, 1)
        lay.addLayout(bottom)
        note = QLabel("局の情報は Radio Browser（radio-browser.info）から取得しています。"
                      "流れない局もあります。そのときは別の局を試してください。")
        note.setObjectName("Note")
        note.setWordWrap(True)
        lay.addWidget(note)
        return w

    def search(self):
        params = {"hidebroken": "true", "order": "clickcount", "reverse": "true", "limit": "200"}
        if self.q.text().strip():
            params["name"] = self.q.text().strip()
        if self.country.currentData():
            params["countrycode"] = self.country.currentData()
        if self.genre.currentText().strip():
            params["tag"] = self.genre.currentText().strip().lower()
        self.info.setText("探しています…")
        self.table.setRowCount(0)

        def work():
            try:
                self._worker.done.emit(api("/json/stations/search", params), "")
            except Exception as ex:
                self._worker.done.emit(None, str(ex))
        threading.Thread(target=work, daemon=True).start()

    def _on_result(self, stations, error):
        if error:
            self.info.setText(f"⚠ {error}")
            return
        self._stations = [s for s in stations if s.get("url_resolved") or s.get("url")]
        self.table.setRowCount(len(self._stations))
        for r, s in enumerate(self._stations):
            fmt = s.get("codec", "")
            if s.get("bitrate"):
                fmt += f" {s['bitrate']}kbps"
            for c, text in enumerate([s.get("name", "").strip(), s.get("countrycode", ""),
                                      s.get("tags", "")[:60], fmt]):
                item = QTableWidgetItem(text)
                item.setToolTip(text)
                self.table.setItem(r, c, item)
        self.info.setText(f"{len(self._stations)} 局見つかりました。ダブルクリックで再生します。"
                          if self._stations else "見つかりませんでした。条件を変えてみてください。")

    def play_selected(self, add_only=False):
        rows = sorted({i.row() for i in self.table.selectedIndexes()})
        if not rows:
            return
        entries = []
        for r in rows:
            s = self._stations[r]
            entries.append((s.get("url_resolved") or s["url"], s.get("name", "").strip() or "ネットラジオ"))
            count_click(s.get("stationuuid"))
        self.app.play_urls(entries, play=not add_only)
        if not add_only:
            self.info.setText(f"再生：{entries[0][1]}")

    # --- URL を開く --------------------------------------------------------
    def _make_url(self):
        w = QWidget()
        self.url = QLineEdit()
        self.url.setPlaceholderText("https://… （放送のURL、または .pls / .m3u の案内ファイルのURL）")
        self.url_name = QLineEdit()
        self.url_name.setPlaceholderText("名前（なくても大丈夫）")
        self.url_msg = QLabel()
        self.url_msg.setObjectName("Note")
        self.url_msg.setWordWrap(True)
        btn = QPushButton("開いて再生")
        btn.clicked.connect(self.open_url)
        self.url.returnPressed.connect(self.open_url)
        lay = QVBoxLayout(w)
        lay.addWidget(QLabel("ネットラジオや音声ファイルのURL"))
        lay.addWidget(self.url)
        lay.addWidget(self.url_name)
        lay.addWidget(btn, 0, Qt.AlignRight)
        lay.addWidget(self.url_msg)
        lay.addStretch()
        return w

    def open_url(self):
        url = self.url.text().strip()
        if not is_url(url):
            self.url_msg.setText("⚠ http:// か https:// で始まるURLを入れてください")
            return
        name = self.url_name.text().strip() or url
        self.url_msg.setText("開いています…")
        worker = _Worker(self)

        def work():
            try:
                worker.done.emit(resolve_playlist_url(url), "")
            except Exception as ex:
                worker.done.emit(None, str(ex))

        def finished(real, error):
            if error:
                self.url_msg.setText(f"⚠ 開けませんでした：{error}")
                return
            self.app.play_urls([(real, name)])
            self.url_msg.setText(f"再生：{name}")
        worker.done.connect(finished)
        threading.Thread(target=work, daemon=True).start()
