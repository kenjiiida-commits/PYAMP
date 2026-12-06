"""Ubuntu の音楽コントロール（MPRIS）に対応する部分。

Ubuntu（GNOME）は、画面上の通知エリアの「音楽コントロール」やキーボードの再生キーを、
D-Bus という仕組みで「MPRIS」に対応した音楽ソフトにつなぎます。
ここでは PYAMP を MPRIS 対応ソフトとして名乗り出て、
  ・再生 / 一時停止 / 次 / 前 / 停止 / シーク / 音量 などの操作を受け取る
  ・今の曲名・アーティスト・アルバム・長さ・アルバムアートを知らせる
を行います。
"""
import hashlib
from pathlib import Path

import gi

gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib  # noqa: E402

BUS_NAME = "org.mpris.MediaPlayer2.pyamp"
OBJ_PATH = "/org/mpris/MediaPlayer2"
ART_DIR = Path.home() / ".cache" / "pyamp" / "art"

INTROSPECTION = """
<node>
  <interface name="org.mpris.MediaPlayer2">
    <method name="Raise"/>
    <method name="Quit"/>
    <property name="CanQuit" type="b" access="read"/>
    <property name="CanRaise" type="b" access="read"/>
    <property name="HasTrackList" type="b" access="read"/>
    <property name="Identity" type="s" access="read"/>
    <property name="DesktopEntry" type="s" access="read"/>
    <property name="SupportedUriSchemes" type="as" access="read"/>
    <property name="SupportedMimeTypes" type="as" access="read"/>
  </interface>
  <interface name="org.mpris.MediaPlayer2.Player">
    <method name="Next"/>
    <method name="Previous"/>
    <method name="Pause"/>
    <method name="PlayPause"/>
    <method name="Stop"/>
    <method name="Play"/>
    <method name="Seek"><arg direction="in" type="x" name="Offset"/></method>
    <method name="SetPosition">
      <arg direction="in" type="o" name="TrackId"/><arg direction="in" type="x" name="Position"/>
    </method>
    <method name="OpenUri"><arg direction="in" type="s" name="Uri"/></method>
    <signal name="Seeked"><arg type="x" name="Position"/></signal>
    <property name="PlaybackStatus" type="s" access="read"/>
    <property name="LoopStatus" type="s" access="readwrite"/>
    <property name="Rate" type="d" access="readwrite"/>
    <property name="Shuffle" type="b" access="readwrite"/>
    <property name="Metadata" type="a{sv}" access="read"/>
    <property name="Volume" type="d" access="readwrite"/>
    <property name="Position" type="x" access="read"/>
    <property name="MinimumRate" type="d" access="read"/>
    <property name="MaximumRate" type="d" access="read"/>
    <property name="CanGoNext" type="b" access="read"/>
    <property name="CanGoPrevious" type="b" access="read"/>
    <property name="CanPlay" type="b" access="read"/>
    <property name="CanPause" type="b" access="read"/>
    <property name="CanSeek" type="b" access="read"/>
    <property name="CanControl" type="b" access="read"/>
  </interface>
</node>
"""
ROOT_IFACE = "org.mpris.MediaPlayer2"
PLAYER_IFACE = "org.mpris.MediaPlayer2.Player"


class Mpris:
    """PYAMP のメインウィンドウ（app）と D-Bus の間をつなぐ係"""

    def __init__(self, app):
        self.app = app
        self.conn = None
        self._reg_ids = []
        self._owner_id = 0
        self._track_no = 0
        self._last = {}
        try:
            self._info = Gio.DBusNodeInfo.new_for_xml(INTROSPECTION)
            self._owner_id = Gio.bus_own_name(Gio.BusType.SESSION, BUS_NAME, Gio.BusNameOwnerFlags.NONE,
                                              self._on_bus, None, None)
        except Exception as ex:      # D-Bus が使えない環境でも PYAMP 自体は動かす
            print("MPRIS を使えませんでした:", ex)

    def _on_bus(self, conn, name):
        self.conn = conn
        for iface in self._info.interfaces:
            self._reg_ids.append(conn.register_object(OBJ_PATH, iface, self._on_call, self._on_get, self._on_set))

    def close(self):
        if self.conn:
            for rid in self._reg_ids:
                self.conn.unregister_object(rid)
        if self._owner_id:
            Gio.bus_unown_name(self._owner_id)
        self._owner_id = 0

    # ------------------------------------------------------------------
    # 外から呼ばれた操作
    # ------------------------------------------------------------------
    def _on_call(self, conn, sender, path, iface, method, params, invocation):
        """D-Bus から届いた操作。すぐに返事をして、実際の操作は Qt 側で少しあとに行う"""
        invocation.return_value(None)
        from PySide6.QtCore import QTimer
        QTimer.singleShot(0, lambda: self._do(method, params))

    def _do(self, method, params):
        a = self.app
        if True:
            if method == "Raise":
                a.showNormal()
                a.raise_()
                a.activateWindow()
            elif method == "Quit":
                a.close()
            elif method == "Next":
                a.next_track()
            elif method == "Previous":
                a.prev_track()
            elif method == "Pause":
                if a.player.state() == "playing":
                    a.player.pause()
            elif method == "PlayPause":
                if a.player.state() == "playing":
                    a.player.pause()
                else:
                    a.play()
            elif method == "Play":
                if a.player.state() != "playing":
                    a.play()
            elif method == "Stop":
                a.stop()
            elif method == "Seek":
                offset_us = params.unpack()[0]
                a.player.seek(max(0, a.player.position() + offset_us // 1000))
                self.seeked()
            elif method == "SetPosition":
                track_id, pos_us = params.unpack()
                if track_id == self._track_path():
                    a.player.seek(pos_us // 1000)
                    self.seeked()
            elif method == "OpenUri":
                uri = params.unpack()[0]
                if uri.startswith("file://"):
                    a.play_paths([Gio.File.new_for_uri(uri).get_path()])
                else:
                    a.play_urls([(uri, uri)])

    def _on_get(self, conn, sender, path, iface, prop):
        return self._props(iface).get(prop)

    def _on_set(self, conn, sender, path, iface, prop, value):
        a = self.app
        v = value.unpack()
        if prop == "Volume":
            a.set_volume(round(max(0.0, min(1.0, v)) * 100))
        elif prop == "Shuffle":
            if bool(v) != a.shuffle:
                a.toggle_shuffle()
        elif prop == "LoopStatus":
            want = v != "None"
            if want != a.repeat:
                a.toggle_repeat()
        self.update()
        return True

    # ------------------------------------------------------------------
    # 今の状態
    # ------------------------------------------------------------------
    def _track_path(self):
        return f"/org/pyamp/track/{self._track_no}"

    def _props(self, iface):
        a = self.app
        if iface == ROOT_IFACE:
            return {
                "CanQuit": GLib.Variant("b", True),
                "CanRaise": GLib.Variant("b", True),
                "HasTrackList": GLib.Variant("b", False),
                "Identity": GLib.Variant("s", "PYAMP"),
                "DesktopEntry": GLib.Variant("s", "pyamp"),
                "SupportedUriSchemes": GLib.Variant("as", ["file", "http", "https"]),
                "SupportedMimeTypes": GLib.Variant("as", ["audio/mpeg", "audio/ogg", "audio/flac",
                                                          "audio/x-wav", "audio/mp4"]),
            }
        state = a.player.state()
        has_track = a.playlist.count() > 0
        return {
            "PlaybackStatus": GLib.Variant("s", {"playing": "Playing", "paused": "Paused"}.get(state, "Stopped")),
            "LoopStatus": GLib.Variant("s", "Playlist" if a.repeat else "None"),
            "Rate": GLib.Variant("d", 1.0),
            "Shuffle": GLib.Variant("b", a.shuffle),
            "Metadata": GLib.Variant("a{sv}", self._metadata()),
            "Volume": GLib.Variant("d", a.volume / 100),
            "Position": GLib.Variant("x", a.player.position() * 1000 if state != "stopped" else 0),
            "MinimumRate": GLib.Variant("d", 1.0),
            "MaximumRate": GLib.Variant("d", 1.0),
            "CanGoNext": GLib.Variant("b", has_track),
            "CanGoPrevious": GLib.Variant("b", has_track),
            "CanPlay": GLib.Variant("b", has_track),
            "CanPause": GLib.Variant("b", True),
            "CanSeek": GLib.Variant("b", a.duration > 0),
            "CanControl": GLib.Variant("b", True),
        }

    def _metadata(self):
        a = self.app
        row = a.playlist.current_row()
        path = a.playlist.path_at(row) if row >= 0 else None
        if not path:
            return {"mpris:trackid": GLib.Variant("o", "/org/mpris/MediaPlayer2/TrackList/NoTrack")}
        md = {"mpris:trackid": GLib.Variant("o", self._track_path())}
        title, artist, album = a.playlist.title_at(row), "", ""
        if not path.startswith(("http://", "https://")):
            try:
                import tagedit
                tags = tagedit.read_tags(path)
                title = tags.get("title") or Path(path).stem
                artist, album = tags.get("artist", ""), tags.get("album", "")
            except Exception:
                pass
            md["xesam:url"] = GLib.Variant("s", Path(path).as_uri())
            art = self._art_url(path)
            if art:
                md["mpris:artUrl"] = GLib.Variant("s", art)
        else:
            md["xesam:url"] = GLib.Variant("s", path)
            if a.stream_title:                      # ネットラジオ：局名と今流れている曲
                album, title = title, a.stream_title
        md["xesam:title"] = GLib.Variant("s", title)
        if artist:
            md["xesam:artist"] = GLib.Variant("as", [artist])
        if album:
            md["xesam:album"] = GLib.Variant("s", album)
        if a.duration > 0:
            md["mpris:length"] = GLib.Variant("x", a.duration * 1000)
        return md

    def _art_url(self, path):
        """アルバムアートを一時ファイルに書き出して、その場所を返す（GNOME はファイルで受け取る）"""
        try:
            import tagedit
            hit = tagedit.read_cover(path)
            if hit:
                data = hit[0]
                ART_DIR.mkdir(parents=True, exist_ok=True)
                f = ART_DIR / (hashlib.sha1(data).hexdigest()[:16] + (".png" if data[:4] == b"\x89PNG" else ".jpg"))
                if not f.exists():
                    f.write_bytes(data)
                return f.as_uri()
            f = tagedit.folder_cover(path)
            return f.as_uri() if f else None
        except Exception:
            return None

    # ------------------------------------------------------------------
    # 変化を知らせる
    # ------------------------------------------------------------------
    def track_changed(self):
        self._track_no += 1
        self.update()

    def update(self):
        """変わった値だけを PropertiesChanged で知らせる"""
        if not self.conn:
            return
        props = self._props(PLAYER_IFACE)
        del props["Position"]                        # 位置は毎回変わるので知らせない決まり
        changed = {}
        for k, v in props.items():
            key = v.print_(True)
            if self._last.get(k) != key:
                self._last[k] = key
                changed[k] = v
        if changed:
            self.conn.emit_signal(None, OBJ_PATH, "org.freedesktop.DBus.Properties", "PropertiesChanged",
                                  GLib.Variant("(sa{sv}as)", (PLAYER_IFACE, changed, [])))

    def seeked(self):
        if self.conn:
            self.conn.emit_signal(None, OBJ_PATH, PLAYER_IFACE, "Seeked",
                                  GLib.Variant("(x)", (self.app.player.position() * 1000,)))
