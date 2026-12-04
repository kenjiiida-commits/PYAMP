"""タグ一括編集の「道具」：画面を使わない計算の部分だけを集めたもの。

パターンで使える記号（EasyTAG と同じ）
  %n トラック番号   %t 曲名   %a アーティスト   %b アルバム
  %z アルバムアーティスト   %y 年   %g ジャンル   %c コメント   %x 読み飛ばす
  / はフォルダの区切り（例：%a/%b/%n - %t → アーティスト名のフォルダ/アルバム名のフォルダ/ファイル名）
"""
import re
import unicodedata
from pathlib import Path

CODES = {"n": "track", "t": "title", "a": "artist", "b": "album", "z": "albumartist",
         "y": "year", "g": "genre", "c": "comment"}
CODE_HELP = "%n 番号　%t 曲名　%a アーティスト　%b アルバム　%z アルバムアーティスト　%y 年　%g ジャンル　%x 読み飛ばす"

FILENAME_TO_TAG_PRESETS = [
    "%n - %t", "%n %t", "%n. %t", "%n - %a - %t", "%n %a - %t", "%a - %t",
    "%a - %b - %n - %t", "%b/%n - %t", "%a/%b/%n - %t", "%a/%b/%n %t",
]
TAG_TO_FILENAME_PRESETS = [
    "%n - %t", "%n %t", "%n. %t", "%n - %a - %t", "%a - %t", "%a - %b - %n - %t",
]

# ----------------------------------------------------------------------
# ファイル名 → タグ
# ----------------------------------------------------------------------
_CODE_RE = re.compile(r"%([ntabzygcx])")


def pattern_to_regex(pattern: str):
    """パターンを正規表現にする。おかしなパターンなら ValueError"""
    if not _CODE_RE.search(pattern):
        raise ValueError("パターンに %t などの記号がありません")
    used = [c for c in _CODE_RE.findall(pattern) if c != "x"]
    if len(used) != len(set(used)):
        raise ValueError("同じ記号が2回使われています")
    parts = []
    pos = 0
    codes = list(_CODE_RE.finditer(pattern))
    for i, m in enumerate(codes):
        parts.append(re.escape(pattern[pos:m.start()]))
        code = m.group(1)
        last = i == len(codes) - 1 and m.end() == len(pattern)
        body = r"[^/]+" if last else r"[^/]+?"
        if code == "n":
            body = r"\d+"
        if code == "x":
            parts.append(f"(?:{body})")
        else:
            parts.append(f"(?P<{CODES[code]}>{body})")
        pos = m.end()
    parts.append(re.escape(pattern[pos:]))
    return re.compile("".join(parts))


def parse_filename(path: str, pattern: str):
    """ファイルの場所をパターンで読み取って {項目: 値} を返す。合わなければ None"""
    rx = pattern_to_regex(pattern)
    depth = pattern.count("/")
    p = Path(path)
    pieces = [p.stem] if depth == 0 else [*p.parent.parts[-depth:], p.stem]
    if len(pieces) != depth + 1:
        return None
    m = rx.fullmatch("/".join(pieces))
    if not m:
        return None
    result = {}
    for key, value in m.groupdict().items():
        value = clean_spaces(value.replace("_", " "))
        if key == "track":
            value = str(int(value))
        if value:
            result[key] = value
    return result


# ----------------------------------------------------------------------
# タグ → ファイル名
# ----------------------------------------------------------------------
_BAD_CHARS = re.compile(r'[/\\\x00-\x1f]')


def safe_name(text: str) -> str:
    """ファイル名に使えない文字を置き換える"""
    text = _BAD_CHARS.sub("-", text)
    text = clean_spaces(text).strip(". ")
    return text[:200]


def format_filename(tags: dict, pattern: str, ext: str, pad=2):
    """タグからファイル名を作る。使う項目が空なら None（その曲は名前を変えない）"""
    missing = []

    def repl(m):
        code = m.group(1)
        if code == "x":
            return ""
        key = CODES[code]
        value = (tags.get(key) or "").strip()
        if key == "track":
            value = value.split("/")[0].strip()
            if value.isdigit():
                value = value.zfill(pad)
        if not value:
            missing.append(key)
        return safe_name(value)

    if "/" in pattern:
        raise ValueError("ファイル名のパターンには / は使えません")
    name = _CODE_RE.sub(repl, pattern)
    name = safe_name(name)
    if missing or not name:
        return None
    return name + ext


# ----------------------------------------------------------------------
# 文字の一括処理
# ----------------------------------------------------------------------
def clean_spaces(text: str) -> str:
    """前後の空白を消し、続いた空白を1つにする（全角空白も）"""
    return re.sub(r"[ 　\t]+", " ", text).strip()


def title_case(text: str) -> str:
    """英単語の先頭だけ大文字（Don't や I'm も正しく）"""
    return re.sub(r"[A-Za-z]+(?:'[A-Za-z]+)?",
                  lambda m: m.group(0)[0].upper() + m.group(0)[1:].lower(), text)


def zenkaku_to_hankaku(text: str) -> str:
    """全角の英数字・記号・空白を半角に（カタカナはそのまま）"""
    out = []
    for c in text:
        o = ord(c)
        if 0xFF01 <= o <= 0xFF5E:
            out.append(chr(o - 0xFEE0))
        elif c == "　":
            out.append(" ")
        else:
            out.append(c)
    return "".join(out)


def hankaku_kana_to_zenkaku(text: str) -> str:
    """半角カタカナ（ｱｲｳ）を全角（アイウ）に"""
    return re.sub(r"[｡-ﾟ]+", lambda m: unicodedata.normalize("NFKC", m.group(0)), text)


TEXT_ACTIONS = {
    "英単語の先頭を大文字（Title Case）": title_case,
    "すべて大文字": str.upper,
    "すべて小文字": str.lower,
    "空白を整理（前後・連続した空白）": clean_spaces,
    "「_」を空白に": lambda s: clean_spaces(s.replace("_", " ")),
    "全角の英数字・記号を半角に": zenkaku_to_hankaku,
    "半角カタカナを全角に": hankaku_kana_to_zenkaku,
}


def renumber(count: int, start=1, with_total=False):
    """トラック番号を順に振った文字列のリスト"""
    return [f"{start + i}/{count}" if with_total else str(start + i) for i in range(count)]
