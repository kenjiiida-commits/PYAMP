"""曲のタグ（曲名・アーティストなど）とアルバムアート（曲に入っている画像）の読み書き。

- MP3：ID3 タグを読み書き（画像も変更・削除できる）
  保存するときは ID3v2.3 + UTF-16 で書く → Windows や多くのプレイヤーで文字化けしない
  古い Shift_JIS の文字化けタグも、保存すると正しい文字で書き直される
- FLAC / OGG / M4A など：文字のタグだけ読み書き（画像は表示のみ）
- 画像が入っていない曲は、同じフォルダの cover.jpg / folder.jpg なども探す
"""
import base64
from pathlib import Path

import mutagen
from mutagen.id3 import (APIC, COMM, ID3, TALB, TCON, TDRC, TIT2, TPE1, TPE2, TRCK,
                         ID3NoHeaderError)

from textfix import fix_mojibake

# 画面に出す項目：(キー, 表示名, ID3 のフレーム, 簡易モードの名前)
FIELDS = [
    ("title", "曲名", TIT2, "title"),
    ("artist", "アーティスト", TPE1, "artist"),
    ("album", "アルバム", TALB, "album"),
    ("albumartist", "アルバムアーティスト", TPE2, "albumartist"),
    ("year", "年", TDRC, "date"),
    ("track", "トラック番号", TRCK, "tracknumber"),
    ("genre", "ジャンル", TCON, "genre"),
    ("comment", "コメント", COMM, None),
]

COVER_NAMES = ["cover", "folder", "front", "album", "albumart", "albumartsmall"]
IMAGE_EXTS = [".jpg", ".jpeg", ".png", ".webp", ".bmp"]


def is_mp3(path):
    return Path(path).suffix.lower() == ".mp3"


def image_mime(data: bytes) -> str:
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:2] == b"BM":
        return "image/bmp"
    return "image/jpeg"


# ----------------------------------------------------------------------
# 読む
# ----------------------------------------------------------------------
def _id3(path):
    try:
        return ID3(path)
    except ID3NoHeaderError:
        return ID3()


def _frame_text(frame):
    text = "; ".join(str(t) for t in frame.text) if hasattr(frame, "text") else str(frame)
    if getattr(frame, "encoding", None) == 0:      # Latin-1 扱いの文字 → 文字化けかもしれない
        text = fix_mojibake(text)
    return text


def read_tags(path) -> dict:
    """{キー: 文字列} を返す。読めなければ空の値"""
    tags = {key: "" for key, *_ in FIELDS}
    if is_mp3(path):
        id3 = _id3(path)
        for key, _label, frame_cls, _easy in FIELDS:
            if frame_cls is COMM:
                comms = [f for f in id3.getall("COMM") if f.desc == ""] or id3.getall("COMM")
                if comms:
                    tags[key] = _frame_text(comms[0])
            else:
                frame = id3.get(frame_cls.__name__)
                if frame is not None:
                    tags[key] = _frame_text(frame)
        return tags
    f = mutagen.File(path, easy=True)
    if f is not None and f.tags is not None:
        for key, _label, _frame, easy in FIELDS:
            if easy and easy in f.tags:
                tags[key] = "; ".join(f.tags[easy])
    return tags


def read_cover(path):
    """曲に入っている画像を (データ, MIMEタイプ) で返す。なければ None"""
    try:
        if is_mp3(path):
            pics = _id3(path).getall("APIC")
            if pics:
                front = [p for p in pics if p.type == 3]   # 3 = 表紙
                pic = (front or pics)[0]
                return pic.data, pic.mime or image_mime(pic.data)
            return None
        f = mutagen.File(path)
        if f is None:
            return None
        pictures = getattr(f, "pictures", None)          # FLAC
        if pictures:
            return pictures[0].data, pictures[0].mime
        if f.tags is not None:
            covr = f.tags.get("covr")                     # M4A
            if covr:
                data = bytes(covr[0])
                return data, image_mime(data)
            blocks = f.tags.get("metadata_block_picture")  # OGG / OPUS
            if blocks:
                from mutagen.flac import Picture
                pic = Picture(base64.b64decode(blocks[0]))
                return pic.data, pic.mime
    except Exception:
        return None
    return None


def folder_cover(path):
    """同じフォルダにある cover.jpg / folder.jpg などを探す。見つかればファイルの場所"""
    folder = Path(path).parent
    try:
        files = {f.name.lower(): f for f in folder.iterdir() if f.is_file()}
    except OSError:
        return None
    for name in COVER_NAMES:
        for ext in IMAGE_EXTS:
            if name + ext in files:
                return files[name + ext]
    return None


def find_cover(path):
    """曲の画像を探す：(データ, 説明) を返す。曲の中 → フォルダの画像 の順"""
    hit = read_cover(path)
    if hit:
        return hit[0], "曲に入っている画像"
    f = folder_cover(path)
    if f:
        try:
            return f.read_bytes(), f"フォルダの画像（{f.name}）"
        except OSError:
            pass
    return None, ""


def display_title(tags, path):
    title, artist = tags.get("title", "").strip(), tags.get("artist", "").strip()
    if title:
        return f"{artist} - {title}" if artist else title
    return Path(path).stem


# ----------------------------------------------------------------------
# 書く
# ----------------------------------------------------------------------
KEEP = object()   # 画像は変えない


def write_tags(path, changes: dict, cover=KEEP):
    """changes: 変える項目だけ {キー: 新しい文字}（空文字ならその項目を消す）
    cover: KEEP（変えない）/ None（消す）/ bytes（この画像にする）"""
    if is_mp3(path):
        _write_id3(path, changes, cover)
    else:
        _write_easy(path, changes)


def _write_id3(path, changes, cover):
    id3 = _id3(path)
    # 文字化けしている古いタグ（Latin-1 扱いの Shift_JIS）も、正しい文字にして書き直す
    for frame in list(id3.values()):
        if getattr(frame, "encoding", None) == 0 and hasattr(frame, "text"):
            frame.text = [fix_mojibake(str(t)) for t in frame.text]
            frame.encoding = 1
    for key, _label, frame_cls, _easy in FIELDS:
        if key not in changes:
            continue
        value = changes[key].strip()
        name = frame_cls.__name__
        if frame_cls is COMM:
            id3.delall("COMM")
            if value:
                id3.add(COMM(encoding=1, lang="jpn", desc="", text=[value]))
            continue
        id3.delall(name)
        if value:
            id3.add(frame_cls(encoding=1, text=[value]))
    if cover is not KEEP:
        id3.delall("APIC")
        if cover:
            id3.add(APIC(encoding=1, mime=image_mime(cover), type=3, desc="Cover", data=cover))
    id3.save(path, v2_version=3)


def _write_easy(path, changes):
    f = mutagen.File(path, easy=True)
    if f is None:
        raise ValueError("このファイルの形式はタグの書き込みに対応していません")
    if f.tags is None:
        f.add_tags()
    for key, _label, _frame, easy in FIELDS:
        if key in changes and easy:
            value = changes[key].strip()
            if value:
                f.tags[easy] = [value]
            elif easy in f.tags:
                del f.tags[easy]
    f.save()


# ----------------------------------------------------------------------
# ReplayGain（曲ごとの音量差をそろえるための「調整値」）
# ----------------------------------------------------------------------
def analyze_replaygain(path, cancel=lambda: False):
    """曲を最後まで（高速で）調べて、(調整値dB, ピーク) を返す。GStreamer の rganalysis を使う"""
    import gi
    gi.require_version("Gst", "1.0")
    from gi.repository import Gst
    Gst.init(None)
    pipe = Gst.ElementFactory.make("playbin", None)
    pipe.set_property("flags", 0x2)                       # 音声だけ
    sink = Gst.parse_bin_from_description(
        "audioconvert ! audioresample ! rganalysis forced=true ! fakesink sync=false", True)
    pipe.set_property("audio-sink", sink)
    pipe.set_property("uri", Gst.filename_to_uri(path))
    pipe.set_state(Gst.State.PLAYING)
    bus = pipe.get_bus()
    gain = peak = None
    try:
        while True:
            if cancel():
                raise InterruptedError("中止しました")
            msg = bus.timed_pop_filtered(200 * Gst.MSECOND,
                                         Gst.MessageType.EOS | Gst.MessageType.ERROR | Gst.MessageType.TAG)
            if msg is None:
                continue
            if msg.type == Gst.MessageType.ERROR:
                raise RuntimeError(msg.parse_error()[0].message)
            # 解析結果は曲の最後（終わりの合図の直前）に届く。曲にもともと書かれていた値より後なので、
            # 最後に届いた値を使う
            if msg.type == Gst.MessageType.TAG:
                tags = msg.parse_tag()
                ok_g, g = tags.get_double("replaygain-track-gain")
                ok_p, pk = tags.get_double("replaygain-track-peak")
                if ok_g:
                    gain = g
                if ok_p:
                    peak = pk
            if msg.type == Gst.MessageType.EOS:
                break
    finally:
        pipe.set_state(Gst.State.NULL)
    if gain is None:
        raise RuntimeError("音量を解析できませんでした")
    return gain, peak or 1.0


def write_replaygain(path, gain, peak):
    """調整値をタグに書く（MP3 は TXXX、FLAC / OGG はコメント）"""
    from mutagen.id3 import TXXX
    g, pk = f"{gain:+.2f} dB", f"{peak:.6f}"
    if is_mp3(path):
        id3 = _id3(path)
        for desc, val in (("REPLAYGAIN_TRACK_GAIN", g), ("REPLAYGAIN_TRACK_PEAK", pk)):
            id3.delall(f"TXXX:{desc}")
            id3.add(TXXX(encoding=1, desc=desc, text=[val]))
        id3.save(path, v2_version=3)
        return
    f = mutagen.File(path)
    if f is None or f.tags is None or not hasattr(f.tags, "keys") or \
            type(f).__name__ not in ("FLAC", "OggVorbis", "OggOpus", "OggFLAC"):
        raise ValueError("この形式には音量の調整値を書けません（MP3・FLAC・OGG に対応）")
    f.tags["REPLAYGAIN_TRACK_GAIN"] = [g]
    f.tags["REPLAYGAIN_TRACK_PEAK"] = [pk]
    f.save()


def read_replaygain(path):
    """書かれている調整値（dB）。なければ None"""
    try:
        if is_mp3(path):
            fr = _id3(path).get("TXXX:REPLAYGAIN_TRACK_GAIN")
            text = str(fr.text[0]) if fr else None
        else:
            f = mutagen.File(path)
            vals = f.tags.get("REPLAYGAIN_TRACK_GAIN") if f is not None and f.tags is not None else None
            text = vals[0] if vals else None
        return float(text.split()[0]) if text else None
    except Exception:
        return None
