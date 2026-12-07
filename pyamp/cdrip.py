"""CD の取り込み（Ctrl+R）― Asunder のような機能

  1. CD を入れて「CD を読む」を押すと、曲の数と長さを調べて、
     MusicBrainz（日本の CD にも強い）と CDDB（freedb.dbpoweramp.com）で曲名を探します
  2. 曲名・アーティスト・アルバムは表で直せます。オムニバス（曲ごとにアーティストが違う）にも対応
  3. MP3・FLAC・Ogg Vorbis・Opus・WAV を、いくつでも同時に作れます
  4. 取り込んだ曲にはタグとジャケット画像（Cover Art Archive）を入れて、ライブラリにも登録します

CD の読み取りは GStreamer の cdparanoiasrc（傷のある CD も丁寧に読む cdparanoia）を使います。
"""
import base64
import fcntl
import glob
import hashlib
import json
import os
import re
import shutil
import struct
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (QCheckBox, QComboBox, QFileDialog, QGridLayout, QGroupBox, QHBoxLayout,
                               QHeaderView, QLabel, QLineEdit, QMessageBox, QProgressBar, QPushButton,
                               QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)

import tagedit as T
from radio import VERSION
from tagtools import safe_name

USER_AGENT = f"PYAMP/{VERSION} ( https://github.com/kenjiiida-commits/PYAMP )"
MB_URL = "https://musicbrainz.org/ws/2"
CDDB_URL = "http://freedb.dbpoweramp.com/~cddb/cddb.cgi"
COVER_URL = "https://coverartarchive.org/release/{}/front-500"

# Linux の CD-ROM ioctl（linux/cdrom.h）
CDROMEJECT = 0x5309
CDROMCLOSETRAY = 0x5319
CDROMREADTOCHDR = 0x5305
CDROMREADTOCENTRY = 0x5306
CDROM_DRIVE_STATUS = 0x5326
CDROM_LBA = 0x01
CDROM_LEADOUT = 0xAA
CDROM_DATA_TRACK = 0x04
CDSL_CURRENT = 0x7FFFFFFF
CDS_NO_DISC, CDS_TRAY_OPEN, CDS_DRIVE_NOT_READY, CDS_DISC_OK = 1, 2, 3, 4
_TOCENTRY = "BBBxiB3x"          # struct cdrom_tocentry（12 バイト）


class CdError(Exception):
    pass


# ----------------------------------------------------------------------
# 曲の目次（TOC）
# ----------------------------------------------------------------------
class Toc:
    """CD の目次。offsets は各トラックの始まり（フレーム、1秒 = 75、先頭の 150 を含む）"""

    def __init__(self, first, last, offsets, leadout, data=()):
        self.first, self.last = first, last
        self.offsets = dict(zip(range(first, last + 1), offsets))
        self.leadout = leadout
        self.data = set(data)                       # データトラック（CD-EXTRA の PC 用部分など）

    @property
    def audio_tracks(self):
        return [n for n in range(self.first, self.last + 1) if n not in self.data]

    def _end(self, n):
        if n < self.last:
            end = self.offsets[n + 1]
            if n + 1 in self.data:                  # 音楽の後ろにデータがある CD は 11400 フレームのすき間
                end -= 11400
            return end
        return self.leadout

    def seconds(self, n):
        return max(0, self._end(n) - self.offsets[n]) / 75

    @property
    def mb_last(self):
        tracks = self.audio_tracks
        return tracks[-1] if tracks else self.last

    @property
    def mb_leadout(self):
        last = self.mb_last
        return self._end(last) if last < self.last else self.leadout


def drives():
    """つながっている CD/DVD ドライブ（/dev/sr0 など）"""
    return sorted(glob.glob("/dev/sr[0-9]*"))


def _open(device):
    try:
        return os.open(device, os.O_RDONLY | os.O_NONBLOCK)
    except OSError as e:
        raise CdError(f"ドライブ {device} を開けません（{e.strerror}）")


def read_toc(device):
    fd = _open(device)
    try:
        try:
            status = fcntl.ioctl(fd, CDROM_DRIVE_STATUS, CDSL_CURRENT)
        except OSError:
            status = CDS_DISC_OK                    # 状態を返さないドライブもある
        if status == CDS_TRAY_OPEN:
            raise CdError("トレイが開いています。CD を入れて閉じてください")
        if status == CDS_NO_DISC:
            raise CdError("CD が入っていません")
        if status == CDS_DRIVE_NOT_READY:
            raise CdError("ドライブの準備ができていません。少し待ってからもう一度押してください")
        try:
            hdr = fcntl.ioctl(fd, CDROMREADTOCHDR, bytes(2))
        except OSError:
            raise CdError("CD の目次が読めません（音楽 CD ではないかもしれません）")
        first, last = hdr[0], hdr[1]
        offsets, data = [], []
        for n in list(range(first, last + 1)) + [CDROM_LEADOUT]:
            buf = struct.pack(_TOCENTRY, n, 0, CDROM_LBA, 0, 0)
            track, adr_ctrl, _fmt, lba, _mode = struct.unpack(_TOCENTRY, fcntl.ioctl(fd, CDROMREADTOCENTRY, buf))
            if n == CDROM_LEADOUT:
                leadout = lba + 150
            else:
                offsets.append(lba + 150)
                if (adr_ctrl >> 4) & CDROM_DATA_TRACK:
                    data.append(n)
        toc = Toc(first, last, offsets, leadout, data)
        if not toc.audio_tracks:
            raise CdError("音楽のトラックがありません（データ用の CD のようです）")
        return toc
    finally:
        os.close(fd)


def eject(device):
    fd = _open(device)
    try:
        fcntl.ioctl(fd, CDROMEJECT, 0)
    except OSError as e:
        raise CdError(f"CD を出せませんでした（{e.strerror}）")
    finally:
        os.close(fd)


def musicbrainz_id(toc):
    """MusicBrainz の Disc ID（28文字）"""
    first, last = toc.first, toc.mb_last
    s = "%02X%02X%08X" % (first, last, toc.mb_leadout)
    s += "".join("%08X" % (toc.offsets[i] if first <= i <= last else 0) for i in range(1, 100))
    digest = hashlib.sha1(s.encode("ascii")).digest()
    return base64.b64encode(digest).decode("ascii").translate(str.maketrans("+/=", "._-"))


def musicbrainz_toc(toc):
    return " ".join(str(x) for x in [toc.first, toc.mb_last, toc.mb_leadout] +
                    [toc.offsets[i] for i in range(toc.first, toc.mb_last + 1)])


def cddb_id(toc):
    """CDDB（freedb）の Disc ID（8桁の16進数）"""
    offs = [toc.offsets[i] for i in range(toc.first, toc.last + 1)]
    n = sum(sum(int(c) for c in str(o // 75)) for o in offs)
    t = toc.leadout // 75 - offs[0] // 75
    return "%08x" % (((n % 0xFF) << 24) | (t << 8) | len(offs))


# ----------------------------------------------------------------------
# 曲名を探す
# ----------------------------------------------------------------------
def http_get(url, timeout=15):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _credit(ac):
    return "".join(c.get("name", "") + c.get("joinphrase", "") for c in ac or []).strip()


def parse_musicbrainz(data, discid, ntracks):
    """MusicBrainz の返事 → 候補のリスト"""
    out = []
    for rel in data.get("releases", []):
        media = rel.get("media", [])
        medium = next((m for m in media if any(d.get("id") == discid for d in m.get("discs", []))), None)
        if medium is None:
            medium = next((m for m in media if m.get("track-count") == ntracks), None)
        if medium is None or not medium.get("tracks"):
            continue
        album_artist = _credit(rel.get("artist-credit"))
        tracks = []
        for t in medium["tracks"][:ntracks]:
            artist = _credit(t.get("artist-credit")) or _credit(t.get("recording", {}).get("artist-credit"))
            tracks.append((t.get("title") or t.get("recording", {}).get("title", ""), artist or album_artist))
        title = rel.get("title", "")
        if len(media) > 1:
            title += f"（Disc {medium.get('position', 1)}）"
        date = rel.get("date", "")
        out.append({"source": "MusicBrainz", "title": title, "artist": album_artist, "year": date[:4],
                    "genre": "", "tracks": tracks, "mbid": rel.get("id"),
                    "label": " ／ ".join(x for x in (rel.get("country", ""), date) if x)})
    return out


def lookup_musicbrainz(toc, http=http_get):
    discid = musicbrainz_id(toc)
    q = urllib.parse.urlencode({"toc": musicbrainz_toc(toc), "inc": "recordings artist-credits",
                                "fmt": "json", "cdstubs": "no"})
    try:
        data = json.loads(http(f"{MB_URL}/discid/{discid}?{q}").decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return []
        raise
    return parse_musicbrainz(data, discid, len(toc.audio_tracks))


def _decode(raw):
    for enc in ("utf-8", "cp932", "euc-jp"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            pass
    return raw.decode("latin-1")


def parse_xmcd(text, ntracks):
    """CDDB の曲情報（xmcd 形式）→ 候補"""
    fields = {}
    for line in text.splitlines():
        if "=" in line and not line.startswith("#"):
            k, v = line.split("=", 1)
            fields[k] = fields.get(k, "") + v           # 長い値は何行かに分かれている
    dtitle = fields.get("DTITLE", "")
    artist, _, album = dtitle.partition(" / ")
    if not album:
        artist, album = "", dtitle
    tracks = []
    for i in range(ntracks):
        t = fields.get(f"TTITLE{i}", "").strip()
        a, sep, rest = t.partition(" / ")
        tracks.append((rest.strip(), a.strip()) if sep and artist.lower() in ("various", "various artists", "v.a.", "va", "オムニバス")
                      else (t, artist.strip()))
    return {"source": "CDDB", "title": album.strip(), "artist": artist.strip(), "year": fields.get("DYEAR", "").strip(),
            "genre": fields.get("DGENRE", "").strip(), "tracks": tracks, "mbid": None, "label": ""}


def lookup_cddb(toc, http=http_get, limit=3):
    offs = [toc.offsets[i] for i in range(toc.first, toc.last + 1)]
    hello = "&hello=pyamp+localhost+PYAMP+" + VERSION + "&proto=6"
    cmd = "cddb query " + " ".join([cddb_id(toc), str(len(offs))] + [str(o) for o in offs] + [str(toc.leadout // 75)])
    lines = _decode(http(f"{CDDB_URL}?cmd={urllib.parse.quote_plus(cmd)}{hello}")).splitlines()
    if not lines:
        return []
    code = lines[0][:3]
    if code == "200":
        hits = [lines[0][4:]]
    elif code in ("210", "211"):
        hits = [ln for ln in lines[1:] if ln.strip() and ln.strip() != "."]
    else:
        return []
    out = []
    for hit in hits[:limit]:
        parts = hit.split(" ", 2)
        if len(parts) < 2:
            continue
        cat, did = parts[0], parts[1]
        text = _decode(http(f"{CDDB_URL}?cmd={urllib.parse.quote_plus(f'cddb read {cat} {did}')}{hello}"))
        if text[:3] == "210":
            out.append(parse_xmcd(text, len(offs)))
    # データトラックの分を外す
    audio_idx = [i for i, n in enumerate(range(toc.first, toc.last + 1)) if n not in toc.data]
    for r in out:
        r["tracks"] = [r["tracks"][i] for i in audio_idx]
    return out


def lookup_all(toc, http=http_get):
    """MusicBrainz と CDDB の両方で探す。(候補のリスト, 失敗したところのメッセージ)"""
    results, errors = [], []
    for name, fn in (("MusicBrainz", lookup_musicbrainz), ("CDDB", lookup_cddb)):
        try:
            results += fn(toc, http=http)
        except Exception as e:
            errors.append(f"{name}：{type(e).__name__}")
    return results, errors


def fetch_cover(mbid, http=http_get):
    if not mbid:
        return None
    try:
        data = http(COVER_URL.format(mbid), timeout=20)
        return data if data[:3] == b"\xff\xd8\xff" or data[:8] == b"\x89PNG\r\n\x1a\n" else None
    except Exception:
        return None


# ----------------------------------------------------------------------
# ファイル名
# ----------------------------------------------------------------------
PATTERN_HELP = "%A アルバムアーティスト　%a 曲のアーティスト　%L アルバム　%N 曲番号　%T 曲名　%Y 年　%G ジャンル"


def expand(pattern, tags, fallback=True):
    """%A/%L/%N %T などを置きかえる。/ でフォルダを分ける"""
    values = {"A": tags.get("albumartist") or tags.get("artist", ""), "a": tags.get("artist", ""),
              "L": tags.get("album", ""), "T": tags.get("title", ""), "Y": tags.get("year", ""),
              "G": tags.get("genre", ""), "N": tags.get("track", "").split("/")[0].zfill(2)}
    if fallback:
        values["A"] = values["A"] or "アーティスト不明"
        values["a"] = values["a"] or values["A"]
        values["L"] = values["L"] or "アルバム不明"
    parts = []
    for part in pattern.split("/"):
        s = re.sub(r"%([AaLTYGN])", lambda m: safe_name(values[m.group(1)]), part)
        s = safe_name(s)
        if s:
            parts.append(s)
    return parts


def destination(base, dir_pattern, file_pattern, tags, ext):
    folder = Path(base).joinpath(*expand(dir_pattern, tags))
    name = "/".join(expand(file_pattern, tags)).replace("/", "-") or f"トラック{tags.get('track', '')}"
    return folder / (name + ext)


# ----------------------------------------------------------------------
# 取り込み（GStreamer）
# ----------------------------------------------------------------------
MP3_QUALITY = [("高音質（VBR 約190kbps）", "lamemp3enc target=quality quality=2 ! xingmux"),
               ("最高音質（320kbps）", "lamemp3enc target=bitrate bitrate=320 cbr=true"),
               ("ふつう（192kbps）", "lamemp3enc target=bitrate bitrate=192 cbr=true"),
               ("小さめ（VBR 約130kbps）", "lamemp3enc target=quality quality=5 ! xingmux")]
FORMATS = [("mp3", "MP3", ".mp3", None),
           ("flac", "FLAC（音質そのまま）", ".flac", "flacenc quality=5"),
           ("ogg", "Ogg Vorbis", ".ogg", "vorbisenc quality=0.6 ! oggmux"),
           ("opus", "Opus", ".opus", "audioresample ! opusenc bitrate=160000 ! oggmux"),
           ("wav", "WAV", ".wav", "wavenc")]
RAW = "audioconvert ! audio/x-raw,format=S16LE,channels=2,rate=44100"


class Cancelled(Exception):
    pass


def run_pipeline(desc, setup, progress=lambda f: None, cancel=lambda: False):
    """GStreamer で desc を最後まで流す。setup(pipeline) で場所などを設定"""
    import gi
    gi.require_version("Gst", "1.0")
    from gi.repository import Gst
    Gst.init(None)
    pipe = Gst.parse_launch(desc)
    setup(pipe)
    bus = pipe.get_bus()
    pipe.set_state(Gst.State.PLAYING)
    try:
        while True:
            msg = bus.timed_pop_filtered(200 * Gst.MSECOND, Gst.MessageType.ERROR | Gst.MessageType.EOS)
            if cancel():
                raise Cancelled()
            if msg is None:
                ok, pos = pipe.query_position(Gst.Format.TIME)
                ok2, dur = pipe.query_duration(Gst.Format.TIME)
                if ok and ok2 and dur > 0:
                    progress(min(1.0, pos / dur))
                continue
            if msg.type == Gst.MessageType.ERROR:
                err, _dbg = msg.parse_error()
                raise CdError(err.message)
            progress(1.0)
            return
    finally:
        pipe.set_state(Gst.State.NULL)


def cd_source(device, paranoia):
    """CD の n 曲目を読むパイプラインの頭"""
    def make(n):
        mode = " paranoia-mode=255" if paranoia else ""
        return f"cdparanoiasrc name=cd device={device} track={n}{mode}", lambda pipe: None
    return make


def _set(pipe, name, **props):
    el = pipe.get_by_name(name)
    for k, v in props.items():
        el.set_property(k.replace("_", "-"), v)


def write_file_tags(path, tags, cover):
    changes = {k: tags.get(k, "") for k in ("title", "artist", "album", "albumartist", "year", "genre", "track")}
    try:
        T.write_tags(str(path), changes, cover=cover if (cover and T.is_mp3(str(path))) else T.KEEP)
    except Exception:
        pass                                        # WAV などタグを書けない形式はそのまま


def rip(jobs, source, formats, mp3_quality, cover=None, m3u=False,
        progress=lambda i, stage, frac: None, cancel=lambda: False):
    """jobs: [(トラック番号, タグ, {形式: 保存先})]。できたファイルを返す {形式: [パス, …]}"""
    tmpdir = Path(tempfile.mkdtemp(prefix="pyamp-rip-"))
    done = {f: [] for f in formats}
    enc = {key: (MP3_QUALITY[mp3_quality][1] if key == "mp3" else e) for key, _l, _x, e in FORMATS}
    try:
        for i, (n, tags, dests) in enumerate(jobs):
            wav = tmpdir / f"track{n:02d}.wav"
            head, prepare = source(n)
            progress(i, "read", 0.0)
            try:
                run_pipeline(f"{head} ! {RAW} ! wavenc ! filesink name=out",
                             lambda p: (prepare(p), _set(p, "out", location=str(wav))),
                             lambda f: progress(i, "read", f), cancel)
            except CdError as e:
                raise CdError(f"{n} 曲目を CD から読めませんでした。CD が入っているか確かめてください（{e}）")
            for k, fmt in enumerate(formats):
                dest = Path(dests[fmt])
                dest.parent.mkdir(parents=True, exist_ok=True)
                part = dest.with_name(dest.name + ".part")
                progress(i, f"enc:{fmt}", 0.0)
                run_pipeline(f"filesrc name=in ! wavparse ! audioconvert ! {enc[fmt]} ! filesink name=out",
                             lambda p: (_set(p, "in", location=str(wav)), _set(p, "out", location=str(part))),
                             lambda f: progress(i, f"enc:{fmt}", f), cancel)
                os.replace(part, dest)
                write_file_tags(dest, tags, cover)
                done[fmt].append(str(dest))
            wav.unlink(missing_ok=True)
            progress(i, "done", 1.0)
        # ジャケット画像をフォルダにも置く（MP3 以外の形式でも表示されるように）
        if cover:
            for fmt, paths in done.items():
                if paths:
                    target = Path(paths[0]).parent / ("cover" + (".png" if T.image_mime(cover) == "image/png" else ".jpg"))
                    if not target.exists():
                        target.write_bytes(cover)
        if m3u:
            for fmt, paths in done.items():
                if paths:
                    folder = Path(paths[0]).parent
                    name = safe_name(jobs[0][1].get("album") or "playlist") + (f"（{fmt}）" if len(formats) > 1 else "")
                    lines = ["#EXTM3U"] + [os.path.relpath(p, folder) for p in paths]
                    (folder / f"{name}.m3u").write_text("\n".join(lines) + "\n", encoding="utf-8")
        return done
    finally:
        for p in Path(tmpdir).glob("*"):
            p.unlink(missing_ok=True)
        shutil.rmtree(tmpdir, ignore_errors=True)
        # 途中でやめたときの書きかけを消す
        for _n, _t, dests in jobs:
            for d in dests.values():
                Path(str(d) + ".part").unlink(missing_ok=True)


# ----------------------------------------------------------------------
# 画面
# ----------------------------------------------------------------------
STYLE = """
    QWidget#CdRipWindow { background: #2a2d35; }
    QLabel, QCheckBox { color: #c8cdd8; }
    QLabel#Note { color: #8f96a6; font-size: 11px; }
    QGroupBox { color: #c8cdd8; border: 1px solid #444; margin-top: 8px; padding-top: 6px; }
    QGroupBox::title { subcontrol-origin: margin; left: 8px; padding: 0 4px; }
    QLineEdit, QComboBox { background: #111318; color: #e8ecf4; border: 1px solid #555; padding: 3px; }
    QLineEdit:focus { border-color: #3cf08e; }
    QComboBox QAbstractItemView { background: #111318; color: #e8ecf4; selection-background-color: #1f4a8a; }
    QPushButton { background: #3d4252; color: #e8ecf4; border: 1px solid #555; padding: 4px 10px; }
    QPushButton:hover { border-color: #3cf08e; }
    QPushButton:disabled { color: #666; }
    QPushButton#Go { background: #1f6a3e; font-weight: bold; padding: 6px 18px; }
    QTableWidget { background: #111318; color: #d6dae4; border: 1px solid #444; gridline-color: #2a2d35;
        selection-background-color: #1f4a8a; }
    QHeaderView::section { background: #3d4252; color: #e8ecf4; border: 0; border-right: 1px solid #2a2d35;
        padding: 3px 6px; }
    QProgressBar { background: #111318; color: #e8ecf4; border: 1px solid #555; text-align: center; height: 16px; }
    QProgressBar::chunk { background: #2f8f5a; }
"""

DEFAULTS = {"formats": ["mp3"], "mp3_quality": 0, "folder": "", "dir_pattern": "%A/%L", "file_pattern": "%N %T",
            "paranoia": True, "eject": True, "m3u": False, "play": False}


class _Relay(QObject):
    toc = Signal(object)
    found = Signal(object, object)
    cover = Signal(object, object)
    progress = Signal(int, str, float)
    finished = Signal(object)


class CdRipWindow(QWidget):
    closed = Signal()

    def __init__(self, app, settings, toc_reader=read_toc, lookup=lookup_all, cover_fetch=fetch_cover,
                 source=None, drive_list=drives):
        super().__init__()
        self.app = app
        self.settings = {**DEFAULTS, **(settings or {})}
        if not self.settings["folder"]:
            self.settings["folder"] = (getattr(app, "library_folders", None) or [str(Path.home() / "Music")])[0]
        self._toc_reader, self._lookup, self._cover_fetch = toc_reader, lookup, cover_fetch
        self._source = source
        self.toc = None
        self.results = []
        self.cover = None
        self._busy = None
        self._cancel = False
        self.setObjectName("CdRipWindow")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setWindowTitle("CD の取り込み - PYAMP")
        self.setStyleSheet(STYLE)
        self.resize(880, 720)
        r = self._relay = _Relay()
        r.toc.connect(self._got_toc)
        r.found.connect(self._got_results)
        r.cover.connect(self._got_cover)
        r.progress.connect(self._on_progress)
        r.finished.connect(self._on_finished)

        # --- ドライブ
        self.drive = QComboBox()
        for d in drive_list():
            self.drive.addItem(d)
        if self.drive.count() == 0:
            self.drive.addItem("/dev/sr0")
        self.read_btn = QPushButton("CD を読む")
        self.read_btn.clicked.connect(self.read_cd)
        self.eject_btn = QPushButton("取り出す")
        self.eject_btn.clicked.connect(self.eject_cd)
        self.info = QLabel("CD を入れて「CD を読む」を押してください")
        top = QHBoxLayout()
        top.addWidget(QLabel("ドライブ"))
        top.addWidget(self.drive)
        top.addWidget(self.read_btn)
        top.addWidget(self.eject_btn)
        top.addWidget(self.info, 1)

        # --- アルバムの情報
        self.release = QComboBox()
        self.release.currentIndexChanged.connect(self._apply_release)
        self.relookup = QPushButton("曲名を探しなおす")
        self.relookup.clicked.connect(self.lookup)
        self.album_artist = QLineEdit()
        self.album = QLineEdit()
        self.year = QLineEdit()
        self.year.setMaximumWidth(70)
        self.genre = QLineEdit()
        self.genre.setMaximumWidth(140)
        self.various = QCheckBox("曲ごとにアーティストが違う（オムニバス）")
        self.various.toggled.connect(self._various_changed)
        self.cover_label = QLabel()
        self.cover_label.setFixedSize(110, 110)
        self.cover_label.setAlignment(Qt.AlignCenter)
        self.cover_label.setStyleSheet("background:#111318; border:1px solid #444; color:#666;")
        self.cover_label.setText("ジャケット")
        g = QGridLayout()
        g.addWidget(QLabel("候補"), 0, 0)
        rel = QHBoxLayout()
        rel.addWidget(self.release, 1)
        rel.addWidget(self.relookup)
        g.addLayout(rel, 0, 1, 1, 3)
        g.addWidget(QLabel("アーティスト"), 1, 0)
        g.addWidget(self.album_artist, 1, 1, 1, 3)
        g.addWidget(QLabel("アルバム"), 2, 0)
        g.addWidget(self.album, 2, 1, 1, 3)
        g.addWidget(QLabel("年"), 3, 0)
        yg = QHBoxLayout()
        yg.addWidget(self.year)
        yg.addWidget(QLabel("ジャンル"))
        yg.addWidget(self.genre)
        yg.addWidget(self.various)
        yg.addStretch(1)
        g.addLayout(yg, 3, 1, 1, 3)
        head = QHBoxLayout()
        head.addLayout(g, 1)
        head.addWidget(self.cover_label)

        # --- 曲の表
        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["#", "曲名", "アーティスト", "時間", "状態"])
        self.table.verticalHeader().hide()
        hh = self.table.horizontalHeader()
        hh.setSectionResizeMode(1, QHeaderView.Stretch)
        for c, w in ((0, 52), (2, 190), (3, 56), (4, 150)):
            self.table.setColumnWidth(c, w)
        self.table.setColumnHidden(2, True)
        self.all_check = QCheckBox("全部選ぶ")
        self.all_check.setChecked(True)
        self.all_check.toggled.connect(self._check_all)

        # --- 設定
        box = QGroupBox("保存のしかた")
        self.fmt_checks = {}
        fl = QHBoxLayout()
        fl.addWidget(QLabel("形式"))
        for key, label, _ext, _e in FORMATS:
            cb = QCheckBox(label)
            cb.setChecked(key in self.settings["formats"])
            self.fmt_checks[key] = cb
            fl.addWidget(cb)
            if key == "mp3":
                self.mp3_quality = QComboBox()
                self.mp3_quality.addItems([q for q, _ in MP3_QUALITY])
                self.mp3_quality.setCurrentIndex(self.settings["mp3_quality"])
                fl.addWidget(self.mp3_quality)
                cb.toggled.connect(self.mp3_quality.setEnabled)
                self.mp3_quality.setEnabled(cb.isChecked())
        fl.addStretch(1)
        self.folder = QLineEdit(self.settings["folder"])
        browse = QPushButton("参照…")
        browse.clicked.connect(self._browse)
        self.dir_pattern = QLineEdit(self.settings["dir_pattern"])
        self.file_pattern = QLineEdit(self.settings["file_pattern"])
        for w in (self.dir_pattern, self.file_pattern, self.album_artist, self.album, self.year, self.genre):
            w.textChanged.connect(self._update_example)
        self.example = QLabel()
        self.example.setObjectName("Note")
        help_ = QLabel(PATTERN_HELP)
        help_.setObjectName("Note")
        self.paranoia = QCheckBox("傷のある CD も丁寧に読む（時間がかかります）")
        self.paranoia.setChecked(self.settings["paranoia"])
        self.eject_after = QCheckBox("終わったら CD を出す")
        self.eject_after.setChecked(self.settings["eject"])
        self.m3u = QCheckBox("プレイリスト（.m3u）も作る")
        self.m3u.setChecked(self.settings["m3u"])
        self.play_after = QCheckBox("終わったらプレイリストに入れる")
        self.play_after.setChecked(self.settings["play"])
        bg = QGridLayout(box)
        bg.addLayout(fl, 0, 0, 1, 3)
        bg.addWidget(QLabel("保存先"), 1, 0)
        bg.addWidget(self.folder, 1, 1)
        bg.addWidget(browse, 1, 2)
        bg.addWidget(QLabel("フォルダ名"), 2, 0)
        bg.addWidget(self.dir_pattern, 2, 1, 1, 2)
        bg.addWidget(QLabel("ファイル名"), 3, 0)
        bg.addWidget(self.file_pattern, 3, 1, 1, 2)
        bg.addWidget(help_, 4, 1, 1, 2)
        bg.addWidget(self.example, 5, 1, 1, 2)
        opts = QHBoxLayout()
        for w in (self.paranoia, self.eject_after, self.m3u, self.play_after):
            opts.addWidget(w)
        opts.addStretch(1)
        bg.addLayout(opts, 6, 0, 1, 3)

        # --- 下
        self.bar = QProgressBar()
        self.bar.setRange(0, 1000)
        self.bar.setValue(0)
        self.bar.setFormat("")
        self.go = QPushButton("取り込み開始")
        self.go.setObjectName("Go")
        self.go.clicked.connect(self.start)
        self.stop_btn = QPushButton("中止")
        self.stop_btn.clicked.connect(self.stop)
        self.stop_btn.setEnabled(False)
        bottom = QHBoxLayout()
        bottom.addWidget(self.all_check)
        bottom.addWidget(self.bar, 1)
        bottom.addWidget(self.stop_btn)
        bottom.addWidget(self.go)

        lay = QVBoxLayout(self)
        lay.addLayout(top)
        lay.addLayout(head)
        lay.addWidget(self.table, 1)
        lay.addWidget(box)
        lay.addLayout(bottom)
        self._set_enabled()
        self._update_example()

    # --- 状態 ------------------------------------------------------------
    def _set_enabled(self):
        busy = self._busy is not None
        has = self.toc is not None
        self.read_btn.setEnabled(not busy)
        self.eject_btn.setEnabled(not busy)
        self.drive.setEnabled(not busy)
        self.relookup.setEnabled(has and not busy)
        self.go.setEnabled(has and not busy)
        self.stop_btn.setEnabled(self._busy == "rip")
        self.release.setEnabled(len(self.results) > 1 and not busy)

    def _run(self, kind, fn):
        self._busy = kind
        self._set_enabled()
        threading.Thread(target=fn, daemon=True).start()

    # --- CD を読む --------------------------------------------------------
    def read_cd(self):
        dev = self.drive.currentText()
        self.info.setText("CD を読んでいます…")
        relay, reader = self._relay, self._toc_reader

        def work():
            try:
                relay.toc.emit(reader(dev))
            except Exception as e:
                relay.toc.emit(e)
        self._run("toc", work)

    def _got_toc(self, toc):
        self._busy = None
        if isinstance(toc, Exception):
            self.toc = None
            self.info.setText(str(toc) if isinstance(toc, CdError) else f"読めませんでした：{toc}")
            self._set_enabled()
            return
        self.toc = toc
        self.results, self.cover = [], None
        self.release.blockSignals(True)
        self.release.clear()
        self.release.blockSignals(False)
        self._show_cover(None)
        tracks = toc.audio_tracks
        total = sum(toc.seconds(n) for n in tracks)
        self.info.setText(f"{len(tracks)} 曲・{int(total // 60)}分{int(total % 60):02d}秒")
        self.table.setRowCount(len(tracks))
        for r, n in enumerate(tracks):
            num = QTableWidgetItem(str(n))
            num.setFlags(Qt.ItemIsEnabled | Qt.ItemIsUserCheckable)
            num.setCheckState(Qt.Checked)
            self.table.setItem(r, 0, num)
            self.table.setItem(r, 1, QTableWidgetItem(f"トラック {n}"))
            self.table.setItem(r, 2, QTableWidgetItem(""))
            s = toc.seconds(n)
            t = QTableWidgetItem(f"{int(s // 60)}:{int(s % 60):02d}")
            t.setFlags(Qt.ItemIsEnabled)
            t.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            self.table.setItem(r, 3, t)
            st = QTableWidgetItem("")
            st.setFlags(Qt.ItemIsEnabled)
            self.table.setItem(r, 4, st)
        self.lookup()

    def lookup(self):
        if self.toc is None:
            return
        self.info.setText(self.info.text().split("　")[0] + "　曲名を探しています…")
        relay, toc, fn = self._relay, self.toc, self._lookup

        def work():
            try:
                results, errors = fn(toc)
            except Exception as e:
                results, errors = [], [type(e).__name__]
            relay.found.emit(results, errors)
        self._run("lookup", work)

    def _got_results(self, results, errors):
        self._busy = None
        self.results = results
        base = self.info.text().split("　")[0]
        if results:
            self.info.setText(f"{base}　{len(results)} 件見つかりました")
        elif errors and len(errors) >= 2:
            self.info.setText(f"{base}　ネットにつながらず曲名を探せませんでした。手で入力できます")
        else:
            self.info.setText(f"{base}　曲名が見つかりませんでした。手で入力できます")
        self.release.blockSignals(True)
        self.release.clear()
        for r in results:
            extra = "　".join(x for x in (r["label"], r["source"]) if x)
            self.release.addItem(f"{r['artist']} ― {r['title']}（{extra}）")
        self.release.blockSignals(False)
        self._set_enabled()
        if results:
            self.release.setCurrentIndex(0)
            self._apply_release(0)

    def _apply_release(self, idx):
        if not (0 <= idx < len(self.results)):
            return
        r = self.results[idx]
        self.album_artist.setText(r["artist"])
        self.album.setText(r["title"])
        self.year.setText(r["year"])
        if r["genre"] or not self.genre.text():
            self.genre.setText(r["genre"])
        various = any(a and a != r["artist"] for _t, a in r["tracks"])
        for row, (title, artist) in enumerate(r["tracks"][:self.table.rowCount()]):
            self.table.item(row, 1).setText(title)
            self.table.item(row, 2).setText(artist if artist != r["artist"] else "")
        self.various.setChecked(various)
        self._show_cover(None)
        self.cover = None
        if r.get("mbid"):
            relay, mbid, fetch = self._relay, r["mbid"], self._cover_fetch
            threading.Thread(target=lambda: relay.cover.emit(mbid, fetch(mbid)), daemon=True).start()
        self._update_example()

    def _got_cover(self, mbid, data):
        idx = self.release.currentIndex()
        if 0 <= idx < len(self.results) and self.results[idx].get("mbid") == mbid and data:
            self.cover = data
            self._show_cover(data)

    def _show_cover(self, data):
        pm = QPixmap()
        if data and pm.loadFromData(data):
            self.cover_label.setPixmap(pm.scaled(108, 108, Qt.KeepAspectRatio, Qt.SmoothTransformation))
        else:
            self.cover_label.setPixmap(QPixmap())
            self.cover_label.setText("ジャケット")

    def _various_changed(self, on):
        self.table.setColumnHidden(2, not on)

    def _check_all(self, on):
        for r in range(self.table.rowCount()):
            self.table.item(r, 0).setCheckState(Qt.Checked if on else Qt.Unchecked)

    def eject_cd(self):
        try:
            eject(self.drive.currentText())
            self.info.setText("CD を出しました")
        except CdError as e:
            self.info.setText(str(e))

    def _browse(self):
        d = QFileDialog.getExistingDirectory(self, "保存先", self.folder.text() or str(Path.home()))
        if d:
            self.folder.setText(d)

    # --- 取り込み ----------------------------------------------------------
    def _tags(self, row):
        total = self.table.rowCount()
        aa = self.album_artist.text().strip()
        artist = self.table.item(row, 2).text().strip() if self.various.isChecked() else ""
        return {"title": self.table.item(row, 1).text().strip(), "artist": artist or aa,
                "albumartist": aa if self.various.isChecked() else "", "album": self.album.text().strip(),
                "year": self.year.text().strip(), "genre": self.genre.text().strip(),
                "track": f"{self.table.item(row, 0).text()}/{total}"}

    def _formats(self):
        return [k for k, _l, _x, _e in FORMATS if self.fmt_checks[k].isChecked()]

    def _update_example(self):
        if self.toc is not None and self.table.rowCount():
            tags = self._tags(0)
        else:
            tags = {"title": "曲名", "artist": self.album_artist.text() or "アーティスト",
                    "album": self.album.text() or "アルバム", "track": "1"}
        ext = next((x for k, _l, x, _e in FORMATS if k in (self._formats() or ["mp3"])), ".mp3")
        p = destination(self.folder.text() or "~", self.dir_pattern.text(), self.file_pattern.text(), tags, ext)
        self.example.setText(f"例：{p}")

    def current_settings(self):
        return {"formats": self._formats(), "mp3_quality": self.mp3_quality.currentIndex(),
                "folder": self.folder.text(), "dir_pattern": self.dir_pattern.text(),
                "file_pattern": self.file_pattern.text(), "paranoia": self.paranoia.isChecked(),
                "eject": self.eject_after.isChecked(), "m3u": self.m3u.isChecked(), "play": self.play_after.isChecked()}

    def start(self):
        formats = self._formats()
        if not formats:
            QMessageBox.information(self, "CD の取り込み", "保存する形式を1つ以上選んでください")
            return
        rows = [r for r in range(self.table.rowCount()) if self.table.item(r, 0).checkState() == Qt.Checked]
        if not rows:
            QMessageBox.information(self, "CD の取り込み", "取り込む曲を選んでください")
            return
        base = self.folder.text().strip() or str(Path.home())
        jobs, exists = [], []
        for r in rows:
            tags = self._tags(r)
            dests = {}
            for key, _l, ext, _e in FORMATS:
                if key in formats:
                    d = destination(base, self.dir_pattern.text(), self.file_pattern.text(), tags, ext)
                    dests[key] = str(d)
                    if d.exists():
                        exists.append(d.name)
            jobs.append((int(self.table.item(r, 0).text()), tags, dests))
        if exists:
            ans = QMessageBox.question(self, "CD の取り込み",
                                       f"同じ名前のファイルが {len(exists)} 個あります（{exists[0]} など）。\n上書きしますか？")
            if ans != QMessageBox.Yes:
                return
        if self.app is not None:
            self.app.cdrip_settings = self.current_settings()
        self._rows = rows
        self._formats_now = formats
        self._cancel = False
        for r in range(self.table.rowCount()):
            self.table.item(r, 4).setText("待っています" if r in rows else "")
        source = self._source or cd_source(self.drive.currentText(), self.paranoia.isChecked())
        relay, mp3q, cover, m3u = self._relay, self.mp3_quality.currentIndex(), self.cover, self.m3u.isChecked()

        def work():
            try:
                result = rip(jobs, source, formats, mp3q, cover, m3u,
                             progress=lambda i, stage, f: relay.progress.emit(i, stage, f),
                             cancel=lambda: self._cancel)
            except Exception as e:
                result = e
            relay.finished.emit(result)
        self._run("rip", work)

    def stop(self):
        self._cancel = True
        self.info.setText("止めています…")

    def _on_progress(self, i, stage, frac):
        rows, nfmt = self._rows, len(self._formats_now)
        if i >= len(rows):
            return
        item = self.table.item(rows[i], 4)
        if stage == "read":
            item.setText(f"CD から読んでいます {int(frac * 100)}%")
            part = frac * 0.7
        elif stage.startswith("enc:"):
            fmt = stage[4:]
            k = self._formats_now.index(fmt)
            item.setText(f"{dict((a, b) for a, b, _x, _e in FORMATS)[fmt].split('（')[0]} に変換中 {int(frac * 100)}%")
            part = 0.7 + 0.3 * (k + frac) / nfmt
        else:
            item.setText("✓ できました")
            part = 1.0
        self.bar.setValue(int(1000 * (i + part) / len(rows)))
        self.bar.setFormat(f"{i + 1} / {len(rows)} 曲目")

    def _on_finished(self, result):
        self._busy = None
        self._set_enabled()
        if isinstance(result, Cancelled):
            self.info.setText("取り込みを中止しました")
            for r in self._rows:
                it = self.table.item(r, 4)
                if not it.text().startswith("✓"):
                    it.setText("中止")
            self.bar.setFormat("中止")
            return
        if isinstance(result, Exception):
            self.info.setText(f"取り込めませんでした：{result}")
            self.bar.setFormat("エラー")
            return
        paths = [p for f in self._formats_now for p in result[f]]
        self.bar.setValue(1000)
        self.bar.setFormat("完了")
        folder = Path(paths[0]).parent if paths else None
        self.info.setText(f"{len(result[self._formats_now[0]])} 曲を取り込みました" + (f"（{folder}）" if folder else ""))
        if self.app is not None:
            self.app.cd_ripped(paths, result[self._formats_now[0]] if self.play_after.isChecked() else [])
        if self.eject_after.isChecked() and self._source is None:
            try:
                eject(self.drive.currentText())
            except CdError:
                pass

    def closeEvent(self, e):
        if self._busy == "rip":
            ans = QMessageBox.question(self, "CD の取り込み", "取り込みの途中です。中止して閉じますか？")
            if ans != QMessageBox.Yes:
                e.ignore()
                return
            self._cancel = True
        if self.app is not None:
            self.app.cdrip_settings = self.current_settings()
        self.closed.emit()
        super().closeEvent(e)
