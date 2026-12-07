"""歌詞の表示（Ctrl+Y）

歌詞は次の順に探します。
  1. 曲と同じ名前の .lrc ファイル（例：坂道とサイダー.mp3 → 坂道とサイダー.lrc）
  2. PYAMP が保存した歌詞（~/.local/share/pyamp/lyrics/）
  3. 曲のファイルに埋め込まれた歌詞（MP3 の USLT、FLAC/Ogg の LYRICS、M4A の ©lyr）
見つからなければ、LRCLIB（https://lrclib.net、無料・登録不要）でネットから探せます。
時間つきの歌詞（LRC）なら、今歌っている行を光らせて自動でスクロールします。
"""
import hashlib
import json
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import mutagen
from PySide6.QtCore import QObject, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter
from PySide6.QtWidgets import (QDialog, QDialogButtonBox, QHBoxLayout, QLabel, QPlainTextEdit,
                               QPushButton, QStackedLayout, QVBoxLayout, QWidget)

import tagedit as T
from radio import VERSION, is_url
from textfix import fix_mojibake

LYRICS_DIR = Path.home() / ".local" / "share" / "pyamp" / "lyrics"
LRCLIB = "https://lrclib.net/api"
USER_AGENT = f"PYAMP/{VERSION} (https://github.com/kenjiiida-commits/PYAMP)"

_TIME = re.compile(r"\[(\d{1,3}):(\d{1,2})(?:[.:](\d{1,3}))?\]")
_OFFSET = re.compile(r"^\[offset:\s*([+-]?\d+)\s*\]\s*$", re.I | re.M)
_META = re.compile(r"^\[[a-z]+:.*\]\s*$", re.I)


# ----------------------------------------------------------------------
# LRC を読む
# ----------------------------------------------------------------------
def parse_lrc(text):
    """歌詞の文字列 → (行のリスト, 時間つきか, offset ミリ秒)

    時間つきなら行は [(ミリ秒, 文字), …]（時間順）、そうでなければ [(None, 文字), …]。
    [00:12.30][01:05.00]サビ のように1行に時間がいくつあっても大丈夫です。
    """
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    m = _OFFSET.search(text)
    offset = int(m.group(1)) if m else 0
    timed, plain = [], []
    for raw in text.split("\n"):
        line = raw.strip()
        stamps = []
        while True:
            t = _TIME.match(line)
            if not t:
                break
            frac = t.group(3) or "0"
            ms = int(frac.ljust(3, "0")[:3]) if len(frac) != 2 else int(frac) * 10
            stamps.append((int(t.group(1)) * 60 + int(t.group(2))) * 1000 + ms)
            line = line[t.end():]
        if stamps:
            line = re.sub(r"<\d+:\d+(?:\.\d+)?>", "", line).strip()   # 拡張 LRC の単語ごとの時間は消す
            timed.extend((s, line) for s in stamps)
        elif not _META.match(line):
            plain.append((None, line))
    if timed:
        timed.sort(key=lambda x: x[0])
        return timed, True, offset
    while plain and not plain[0][1]:
        plain.pop(0)
    while plain and not plain[-1][1]:
        plain.pop()
    return plain, False, 0


def set_offset(text, offset):
    """LRC の [offset:] を書きかえる（なければ先頭に足す）"""
    line = f"[offset:{offset:+d}]"
    if _OFFSET.search(text):
        return _OFFSET.sub(line, text, count=1)
    return line + "\n" + text


def current_index(lines, pos_ms):
    """今の再生位置で歌っている行の番号（まだ始まっていなければ -1）"""
    lo, hi = 0, len(lines)
    while lo < hi:
        mid = (lo + hi) // 2
        if lines[mid][0] <= pos_ms:
            lo = mid + 1
        else:
            hi = mid
    return lo - 1


# ----------------------------------------------------------------------
# 歌詞を探す
# ----------------------------------------------------------------------
def _saved_path(path):
    return LYRICS_DIR / (hashlib.sha1(str(path).encode("utf-8")).hexdigest()[:20] + ".lrc")


def _read_text_file(p):
    data = p.read_bytes()
    for enc in ("utf-8-sig", "cp932", "euc-jp"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            pass
    return data.decode("utf-8", "replace")


def embedded_lyrics(path):
    """曲のファイルに埋め込まれた歌詞。なければ空"""
    try:
        if T.is_mp3(path):
            id3 = T._id3(path)
            frames = id3.getall("USLT")
            if frames:
                f = frames[0]
                text = f.text
                if getattr(f, "encoding", None) == 0:
                    text = fix_mojibake(text)
                return text
            return ""
        f = mutagen.File(path)
        if f is None or f.tags is None:
            return ""
        for key in ("LYRICS", "lyrics", "UNSYNCEDLYRICS", "unsyncedlyrics", "\xa9lyr"):
            try:
                v = f.tags[key]
            except (KeyError, ValueError, TypeError):
                continue
            if isinstance(v, list):
                v = "\n".join(str(x) for x in v)
            if str(v).strip():
                return str(v)
    except Exception:
        pass
    return ""


def lrc_beside(path):
    p = Path(path)
    for cand in (p.with_suffix(".lrc"), p.with_suffix(".LRC")):
        if cand.is_file():
            return cand
    return None


def find_lyrics(path):
    """(歌詞の文字列, どこから, 保存先の .lrc か None) を返す。見つからなければ ("", "", None)"""
    f = lrc_beside(path)
    if f:
        try:
            return _read_text_file(f), f"{f.name}", f
        except OSError:
            pass
    s = _saved_path(path)
    if s.is_file():
        try:
            return _read_text_file(s), "保存した歌詞", s
        except OSError:
            pass
    text = embedded_lyrics(path)
    if text.strip():
        return text, "曲に埋め込まれた歌詞", None
    return "", "", None


def save_lyrics(path, text):
    """曲の隣に .lrc を作る。書けないフォルダなら PYAMP の保存場所に置く。保存した場所を返す"""
    target = Path(path).with_suffix(".lrc")
    try:
        target.write_text(text, encoding="utf-8")
        return target
    except OSError:
        LYRICS_DIR.mkdir(parents=True, exist_ok=True)
        s = _saved_path(path)
        s.write_text(text, encoding="utf-8")
        return s


def track_query(path):
    """ネットで探すための (アーティスト, 曲名, アルバム, 秒)"""
    tags = {}
    try:
        tags = T.read_tags(path)
    except Exception:
        pass
    title, artist = tags.get("title", "").strip(), tags.get("artist", "").strip()
    if not title:                                   # タグがなければ「アーティスト - 曲名.mp3」から
        stem = Path(path).stem
        stem = re.sub(r"^\d+[\s._-]+", "", stem)
        if " - " in stem:
            artist, title = [x.strip() for x in stem.split(" - ", 1)]
        else:
            title = stem
    secs = 0
    try:
        info = mutagen.File(path)
        secs = int(round(info.info.length)) if info is not None else 0
    except Exception:
        pass
    return artist, title, tags.get("album", "").strip(), secs


# ----------------------------------------------------------------------
# LRCLIB
# ----------------------------------------------------------------------
def _http_json(url, timeout=12):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _pick(entry):
    if not entry:
        return ""
    return entry.get("syncedLyrics") or entry.get("plainLyrics") or ""


def fetch_lyrics(artist, title, album="", secs=0, http=_http_json):
    """LRCLIB から歌詞を取ってくる。見つからなければ ""。通信できなければ OSError"""
    if not title:
        return ""
    if artist:
        q = {"track_name": title, "artist_name": artist}
        if album:
            q["album_name"] = album
        if secs:
            q["duration"] = secs
        try:
            text = _pick(http(f"{LRCLIB}/get?" + urllib.parse.urlencode(q)))
            if text:
                return text
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise
    q = {"track_name": title}
    if artist:
        q["artist_name"] = artist
    results = http(f"{LRCLIB}/search?" + urllib.parse.urlencode(q)) or []
    if not results and artist:                      # アーティスト名の書き方が違うこともある
        results = http(f"{LRCLIB}/search?" + urllib.parse.urlencode({"q": f"{artist} {title}"})) or []
    if secs:                                        # 長さの近いものを優先（同じ曲の別バージョン対策）
        results.sort(key=lambda r: abs((r.get("duration") or 0) - secs))
    with_sync = [r for r in results if r.get("syncedLyrics")]
    for r in with_sync + results:
        if secs and r.get("duration") and abs(r["duration"] - secs) > 8:
            continue
        text = _pick(r)
        if text:
            return text
    return ""


class _Relay(QObject):
    done = Signal(object, object)       # (曲のパス, 歌詞 or 例外)


# ----------------------------------------------------------------------
# 画面
# ----------------------------------------------------------------------
class LyricsView(QWidget):
    """時間つきの歌詞を表示して、今の行を光らせながらなめらかにスクロールする"""
    seek_requested = Signal(int)

    def __init__(self):
        super().__init__()
        self.lines = []
        self.index = -1
        self.offset = 0
        self._scroll = 0.0          # 今表示している中心（行番号、小数）
        self._target = 0.0
        self.setFont(QFont(self.font().family(), 13))
        self._anim = QTimer(self)
        self._anim.setInterval(16)
        self._anim.timeout.connect(self._step)
        self.setCursor(Qt.PointingHandCursor)
        self.setToolTip("行をクリックすると、そこから再生します")

    def set_lines(self, lines, offset=0):
        self.lines = lines
        self.offset = offset
        self.index = -1
        self._scroll = self._target = 0.0
        self.update()

    def set_position(self, pos_ms):
        if not self.lines:
            return
        i = current_index(self.lines, pos_ms + self.offset)
        if i != self.index:
            self.index = i
            self._target = max(i, 0)
            if abs(self._target - self._scroll) > 12:     # 大きく飛んだ（シークした）ときはすぐ移る
                self._scroll = self._target
            self._anim.start()
            self.update()

    def _step(self):
        d = self._target - self._scroll
        if abs(d) < 0.01:
            self._scroll = self._target
            self._anim.stop()
        else:
            self._scroll += d * 0.18
        self.update()

    def _line_h(self):
        return QFontMetrics(self.font()).height() * 1.9

    def paintEvent(self, _):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor("#111318"))
        if not self.lines:
            return
        lh = self._line_h()
        cy = self.height() * 0.42
        w = self.width()
        first = max(0, int(self._scroll - cy / lh) - 1)
        last = min(len(self.lines), int(self._scroll + (self.height() - cy) / lh) + 2)
        normal, big = QFont(self.font()), QFont(self.font())
        big.setPointSizeF(self.font().pointSizeF() * 1.25)
        big.setBold(True)
        for i in range(first, last):
            y = cy + (i - self._scroll) * lh
            text = self.lines[i][1] or "♪"
            if i == self.index:
                p.setFont(big)
                p.setPen(QColor("#3cf08e"))
            else:
                dist = abs(i - self._scroll)
                alpha = max(60, 210 - int(dist * 22))
                p.setFont(normal)
                p.setPen(QColor(200, 205, 216, alpha) if i > self.index else QColor(140, 146, 160, alpha))
            p.drawText(QRectF(12, y - lh / 2, w - 24, lh), Qt.AlignCenter | Qt.TextSingleLine, text)

    def mousePressEvent(self, e):
        if not self.lines or e.button() != Qt.LeftButton:
            return
        lh = self._line_h()
        i = round(self._scroll + (e.position().y() - self.height() * 0.42) / lh)
        if 0 <= i < len(self.lines):
            self.seek_requested.emit(max(0, self.lines[i][0] - self.offset))

    def wheelEvent(self, e):
        if self.lines:
            self._scroll = min(max(0.0, self._scroll - e.angleDelta().y() / 120 * 2), len(self.lines) - 1)
            self._target = self._scroll
            self.update()


STYLE = """
    QWidget#LyricsWindow { background: #2a2d35; }
    QLabel { color: #c8cdd8; }
    QLabel#Note { color: #8f96a6; font-size: 11px; }
    QPlainTextEdit { background: #111318; color: #e8ecf4; border: 1px solid #555; }
    QPushButton { background: #3d4252; color: #e8ecf4; border: 1px solid #555; padding: 4px 10px; }
    QPushButton:hover { border-color: #3cf08e; }
    QPushButton:disabled { color: #666; }
    QDialog { background: #2a2d35; }
"""


class LyricsEditDialog(QDialog):
    def __init__(self, parent, text):
        super().__init__(parent)
        self.setWindowTitle("歌詞を入力・修正")
        self.setStyleSheet(STYLE)
        self.resize(480, 560)
        note = QLabel("歌詞を貼り付けてください。[00:12.34] のような時間をつけると、\n"
                      "再生に合わせて光ります（LRC 形式）。曲と同じ名前の .lrc ファイルに保存します。")
        note.setObjectName("Note")
        self.edit = QPlainTextEdit(text)
        bb = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay = QVBoxLayout(self)
        lay.addWidget(note)
        lay.addWidget(self.edit, 1)
        lay.addWidget(bb)


class LyricsWindow(QWidget):
    """今の曲の歌詞を表示する窓"""
    closed = Signal()
    seek_requested = Signal(int)

    def __init__(self, fetch=fetch_lyrics):
        super().__init__()
        self.setObjectName("LyricsWindow")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setWindowTitle("歌詞 - PYAMP")
        self.setStyleSheet(STYLE)
        self.resize(420, 520)
        self._fetch = fetch
        self.path = None
        self.text = ""
        self.file = None            # 歌詞を読んだ .lrc（ずらしを保存する先）
        self.synced = False
        self._relay = _Relay()
        self._relay.done.connect(self._fetched)
        self._searching = None

        self.caption = QLabel()
        self.caption.setAlignment(Qt.AlignCenter)
        self.caption.setWordWrap(True)
        self.view = LyricsView()
        self.view.seek_requested.connect(self.seek_requested)
        self.plain = QPlainTextEdit()
        self.plain.setReadOnly(True)
        self.plain.setFont(QFont(self.font().family(), 12))
        self.empty = QLabel()
        self.empty.setAlignment(Qt.AlignCenter)
        self.empty.setWordWrap(True)
        pages = QWidget()
        self.stack = QStackedLayout(pages)
        for w in (self.empty, self.view, self.plain):
            self.stack.addWidget(w)
        self.note = QLabel()
        self.note.setObjectName("Note")
        self.search_btn = QPushButton("ネットで探す")
        self.search_btn.setToolTip("LRCLIB（lrclib.net）で歌詞を探して、曲の隣に .lrc で保存します")
        self.search_btn.clicked.connect(self.search_online)
        self.edit_btn = QPushButton("入力・修正")
        self.edit_btn.clicked.connect(self.edit_lyrics)
        self.earlier = QPushButton("◀ 0.5秒")
        self.earlier.setToolTip("歌詞が遅れて出るときに（歌詞を早める）")
        self.earlier.clicked.connect(lambda: self.shift(500))
        self.later = QPushButton("0.5秒 ▶")
        self.later.setToolTip("歌詞が早く出すぎるときに（歌詞を遅らせる）")
        self.later.clicked.connect(lambda: self.shift(-500))
        row = QHBoxLayout()
        row.addWidget(self.search_btn)
        row.addWidget(self.edit_btn)
        row.addStretch(1)
        row.addWidget(self.earlier)
        row.addWidget(self.later)
        lay = QVBoxLayout(self)
        lay.addWidget(self.caption)
        lay.addWidget(pages, 1)
        lay.addWidget(self.note)
        lay.addLayout(row)
        self.show_track(None, "")

    # --- 表示 ----------------------------------------------------------
    def show_track(self, path, title):
        self.path = path
        self.caption.setText(title or "")
        self.file = None
        if not path:
            self._set_text("", "")
            self.empty.setText("曲を再生すると、ここに歌詞が出ます")
        elif is_url(path):
            self._set_text("", "")
            self.empty.setText("ネットラジオの歌詞は出せません")
        else:
            text, source, self.file = find_lyrics(path)
            self._set_text(text, source)
            if not text:
                self.empty.setText("歌詞が見つかりませんでした。\n\n「ネットで探す」を押すか、\n"
                                   "「入力・修正」で貼り付けてください。")
        local = bool(path) and not is_url(path)
        self.search_btn.setEnabled(local and self._searching is None)
        self.edit_btn.setEnabled(local)

    def _set_text(self, text, source):
        self.text = text
        lines, self.synced, offset = parse_lrc(text)
        if not text.strip():
            self.stack.setCurrentIndex(0)
            self.note.setText("")
        elif self.synced:
            self.view.set_lines(lines, offset)
            self.stack.setCurrentIndex(1)
            self.note.setText(f"{source}（時間つき）" + (f"　ずらし {offset / 1000:+.1f}秒" if offset else ""))
        else:
            self.plain.setPlainText("\n".join(t for _, t in lines))
            self.stack.setCurrentIndex(2)
            self.note.setText(f"{source}（時間なし）")
        self.earlier.setEnabled(self.synced)
        self.later.setEnabled(self.synced)

    def set_position(self, pos_ms):
        if self.synced:
            self.view.set_position(pos_ms)

    # --- 操作 ----------------------------------------------------------
    def shift(self, delta):
        """歌詞の出るタイミングをずらす。.lrc から読んだならファイルにも書く"""
        if not self.synced:
            return
        offset = self.view.offset + delta
        self.text = set_offset(self.text, offset)
        self.view.offset = offset
        self.view.index = -2                       # 次の位置で行を選びなおす
        saved = ""
        if self.path:
            try:
                self.file = Path(save_lyrics(self.path, self.text)) if self.file is None else self.file
                if self.file.suffix.lower() == ".lrc":
                    self.file.write_text(self.text, encoding="utf-8")
                    saved = "（保存しました）"
            except OSError:
                pass
        self.note.setText(f"ずらし {offset / 1000:+.1f}秒{saved}")

    def edit_lyrics(self):
        if not self.path:
            return
        dlg = LyricsEditDialog(self, self.text)
        if dlg.exec() == QDialog.Accepted:
            text = dlg.edit.toPlainText()
            if text.strip():
                self.file = save_lyrics(self.path, text)
                self._set_text(text, self.file.name)
            elif self.file is not None and self.file.suffix.lower() == ".lrc":
                try:
                    self.file.unlink()               # 空にしたら .lrc を消す
                except OSError:
                    pass
                self.show_track(self.path, self.caption.text())

    def search_online(self):
        if not self.path or is_url(self.path) or self._searching:
            return
        path = self.path
        self._searching = path
        self.search_btn.setEnabled(False)
        q = track_query(path)
        self.note.setText(f"「{q[0] + ' - ' if q[0] else ''}{q[1]}」をネットで探しています…")

        def work():
            try:
                result = self._fetch(*q)
            except Exception as e:                  # 通信エラーなど
                result = e
            self._relay.done.emit(path, result)
        threading.Thread(target=work, daemon=True).start()

    def _fetched(self, path, result):
        self._searching = None
        self.search_btn.setEnabled(bool(self.path) and not is_url(self.path))
        if path != self.path:                       # 探している間に曲が変わった
            if isinstance(result, str) and result.strip():
                save_lyrics(path, result)
            return
        if isinstance(result, Exception):
            self.note.setText(f"ネットにつながりませんでした（{type(result).__name__}）")
        elif not result.strip():
            self.note.setText("ネットでも見つかりませんでした。「入力・修正」で貼り付けられます。")
        else:
            self.file = save_lyrics(path, result)
            self._set_text(result, f"ネットから（{self.file.name} に保存）")

    def closeEvent(self, e):
        self.closed.emit()
        super().closeEvent(e)
