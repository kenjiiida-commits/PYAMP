"""メインウィンドウ：メイン画面・EQ・プレイリストを縦に並べ、
再生エンジン・キー操作・メニュー・スキン・設定の保存をまとめる。"""
import json
import shutil
from pathlib import Path

from PySide6.QtCore import QEvent, Qt, QTimer, QUrl
from PySide6.QtGui import QAction, QActionGroup, QDesktopServices, QKeySequence, QShortcut
from PySide6.QtWidgets import QFileDialog, QMenu, QMessageBox, QVBoxLayout, QWidget

from equalizer import EqualizerPanel
from jump import JumpDialog
from main_panel import MainPanel
from playback import PlayerPair
from playlist import PlaylistPanel
from skin import Skin
from trackinfo import TrackInfoScanner

CONFIG_DIR = Path.home() / ".config" / "pyamp"
SETTINGS_FILE = CONFIG_DIR / "settings.json"
PLAYLIST_FILE = CONFIG_DIR / "playlist.m3u8"
SKIN_DIR = CONFIG_DIR / "skins"
TRACKINFO_FILE = CONFIG_DIR / "trackinfo.json"
APP_NAME = "PYAMP"


class MainWindow(QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(APP_NAME)
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.Window)
        self.setAcceptDrops(True)
        self.setFocusPolicy(Qt.StrongFocus)

        # --- 状態（画面はここを見て描く）---
        self.scale = 2
        self.skin = Skin()
        self.volume = 80
        self.balance = 0
        self.shuffle = False
        self.repeat = True
        self.show_eq = False
        self.show_pl = True
        self.show_remaining = False
        self.eq_on = True
        self.eq_auto = False
        self.eq_gains = [0] * 10
        self.preamp = 0
        self.auto_presets = {}          # AUTO 用：曲ごとの EQ
        self.position = 0
        self.duration = 0
        self.kbps = self.khz = self.channels = 0
        self.marquee_text = ""
        self._compact_saved = None

        self.player = PlayerPair(self)    # 2台の再生エンジン（クロスフェード用）
        self.scanner = TrackInfoScanner(TRACKINFO_FILE, self)
        self.main = MainPanel(self)
        self.eq = EqualizerPanel(self)
        self.playlist = PlaylistPanel(self)
        self.playlist.play_requested.connect(self.play_row)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        for w in (self.main, self.eq, self.playlist):
            lay.addWidget(w)

        p = self.player
        p.position_changed.connect(self._on_position)
        p.state_changed.connect(lambda s: self.refresh())
        p.spectrum_changed.connect(self.main.feed_spectrum)
        p.title_changed.connect(self._on_title)
        p.info_changed.connect(self._on_info)
        p.finished.connect(self._on_finished)
        p.error.connect(self._on_error)

        self.vis_window = None
        self.art_window = None
        self.lyrics_window = None
        self.library_window = None
        self._library = None
        self.cdrip_window = None
        self.stream_title = ""          # ネットラジオで今流れている曲名
        self.crossfade = 0              # クロスフェードの秒数（0 ならすき間なし再生）
        self.replaygain = False         # 曲ごとの音量差をそろえる
        self._queued_row = -1
        p.advanced.connect(self._on_advanced)
        pm = self.playlist.view.model()
        for sig in (pm.rowsInserted, pm.rowsRemoved, pm.rowsMoved):
            sig.connect(lambda *_: QTimer.singleShot(0, self._queue_next))
        self._make_shortcuts()
        self._load_settings()

        # Ubuntu の音楽コントロール（MPRIS）
        from mpris import Mpris
        self.mpris = Mpris(self)
        p.state_changed.connect(lambda _s: self.mpris.update())

    # ==================================================================
    # 画面の更新・大きさ
    # ==================================================================
    def refresh(self):
        for w in (self.main, self.eq, self.playlist):
            w.update()

    def fit_window(self):
        self.eq.setVisible(self.show_eq)
        self.playlist.setVisible(self.show_pl)
        h = self.main.height()
        if self.show_eq:
            h += self.eq.height()
        if self.show_pl:
            h += self.playlist.height()
        self.setFixedSize(self.main.width(), h)
        self.refresh()

    def set_scale(self, scale):
        self.scale = scale
        for w in (self.main, self.eq, self.playlist):
            w.update_size()
        self.playlist.apply_skin(self.skin)
        self.fit_window()

    def cycle_scale(self):
        self.set_scale({1: 2, 2: 3, 3: 1}[self.scale])

    def changeEvent(self, e):
        if e.type() == QEvent.ActivationChange:
            self.refresh()        # タイトルバーの色（選択中/非選択）を切り替える
        super().changeEvent(e)

    # ==================================================================
    # スキン
    # ==================================================================
    def apply_skin(self, path=None):
        try:
            self.skin = Skin(path)
        except Exception as ex:  # 壊れたスキンでも落ちないように
            QMessageBox.warning(self, "スキン", f"スキンを読み込めませんでした:\n{ex}")
            self.skin = Skin()
        self.playlist.apply_skin(self.skin)
        self.refresh()

    def installed_skins(self):
        SKIN_DIR.mkdir(parents=True, exist_ok=True)
        items = [p for p in SKIN_DIR.iterdir()
                 if p.is_dir() or p.suffix.lower() in (".wsz", ".zip")]
        return sorted(items, key=lambda p: p.name.lower())

    def add_skin_file(self):
        f, _ = QFileDialog.getOpenFileName(self, "Winamp スキンを追加", str(Path.home() / "Downloads"),
                                           "Winamp スキン (*.wsz *.zip)")
        if f:
            SKIN_DIR.mkdir(parents=True, exist_ok=True)
            dest = SKIN_DIR / Path(f).name
            if Path(f).resolve() != dest.resolve():
                shutil.copy(f, dest)
            self.apply_skin(dest)

    # ==================================================================
    # メニュー
    # ==================================================================
    def show_main_menu(self, pos):
        m = QMenu(self)
        m.addAction("ファイルを開く… (L)", self.open_files)
        m.addAction("フォルダを追加… (Shift+L)", self.playlist.open_folder_dialog)
        m.addAction("曲にジャンプ… (J)", self.jump_to_file)
        m.addAction("ネットラジオ… (Ctrl+L)", self.open_radio)
        m.addAction("CD の取り込み… (Ctrl+R)", self.open_cdrip)
        from radio import load_favorites
        favs = load_favorites()
        if favs:                                   # お気に入りの局をメニューからすぐ再生
            fm = m.addMenu("★ お気に入りのラジオ局")
            for f in favs[:30]:
                fm.addAction(f["name"], lambda f=f: self.play_urls([(f["url"], f["name"])]))
        m.addAction("ビジュアライザー (Ctrl+Shift+K)", self.open_visualizer)
        m.addAction("タグを編集… (Alt+3)", lambda: self.edit_tags())
        m.addAction("アルバムアート (Alt+A)", self.toggle_album_art)
        m.addAction("歌詞 (Ctrl+Y)", self.toggle_lyrics)
        m.addAction("ライブラリ (Alt+L)", self.toggle_library)
        m.addAction("タグの一括編集（EasyTAG 風）… (Ctrl+T)", lambda: self.open_tag_studio())
        m.addSeparator()

        sm = m.addMenu("スキン")
        group = QActionGroup(sm)
        current = self.skin.path

        def add_skin_action(label, path):
            act = QAction(label, sm, checkable=True, checked=(current == (str(path) if path else None)))
            act.triggered.connect(lambda _=False, p=path: self.apply_skin(p))
            group.addAction(act)
            sm.addAction(act)

        add_skin_action("PYAMP 標準", None)
        for p in self.installed_skins():
            add_skin_action(p.stem, p)
        sm.addSeparator()
        sm.addAction("スキンファイル (.wsz) を追加…", self.add_skin_file)
        sm.addAction("スキンフォルダを開く", lambda: QDesktopServices.openUrl(
            QUrl.fromLocalFile(str(SKIN_DIR))))
        sm.addAction("スキンを探す（Winamp Skin Museum）", lambda: QDesktopServices.openUrl(
            QUrl("https://skins.webamp.org/")))

        zm = m.addMenu("表示サイズ")
        zg = QActionGroup(zm)
        for s in (1, 2, 3):
            act = QAction(f"{s}倍", zm, checkable=True, checked=(self.scale == s))
            act.triggered.connect(lambda _=False, s=s: self.set_scale(s))
            zg.addAction(act)
            zm.addAction(act)

        pm_ = m.addMenu("曲のつなぎ方")
        pg = QActionGroup(pm_)
        for sec, label in [(0, "すき間なしでつなぐ（ギャップレス）"), (2, "クロスフェード 2秒"),
                           (4, "クロスフェード 4秒"), (6, "クロスフェード 6秒"), (8, "クロスフェード 8秒")]:
            act = QAction(label, pm_, checkable=True, checked=(self.crossfade == sec))
            act.triggered.connect(lambda _=False, sec=sec: self.set_crossfade(sec))
            pg.addAction(act)
            pm_.addAction(act)
        pm_.addSeparator()
        rg = QAction("曲ごとの音量差をそろえる（ReplayGain）", pm_, checkable=True, checked=self.replaygain)
        rg.triggered.connect(lambda on: self.set_replaygain(on))
        pm_.addAction(rg)
        m.addSeparator()
        for label, checked, fn in [("シェードモード (Ctrl+W)", self.main.shade, self.toggle_shade),
                                   ("イコライザー (Alt+G)", self.show_eq, self.toggle_eq),
                                   ("プレイリスト (Alt+E)", self.show_pl, self.toggle_pl),
                                   ("残り時間で表示", self.show_remaining, self._toggle_remaining)]:
            act = QAction(label, m, checkable=True, checked=checked)
            act.triggered.connect(lambda _=False, fn=fn: fn())
            m.addAction(act)
        m.addAction("キー操作の一覧", self._show_keys)
        m.addSeparator()
        m.addAction("終了 (Ctrl+Q)", self.close)
        m.exec(pos)

    def _show_keys(self):
        QMessageBox.information(self, "キー操作", (
            "Z：前の曲　X：再生　C：一時停止　V：停止　B：次の曲\n"
            "L：ファイルを開く　Shift+L：フォルダを追加\n"
            "S：シャッフル　R：リピート\n"
            "←/→：5秒戻る/進む　↑/↓：音量\n"
            "Alt+G：イコライザー　Alt+E：プレイリスト\n"
            "J：曲名で探してジャンプ　Ctrl+L：ネットラジオ\n"
            "Ctrl+Shift+K：ビジュアライザー（曲に合わせて動く模様）\n"
            "Alt+3：タグの編集　Alt+A：アルバムアート（曲の画像）　Ctrl+Y：歌詞　Alt+L：ライブラリ　Ctrl+R：CD の取り込み\n"
            "Ctrl+T：タグの一括編集（フォルダごと・ファイル名とタグの変換）\n"
            "Delete：選んだ曲を一覧から外す\n\n"
            "時間表示をクリック：残り時間表示に切り替え\n"
            "スペクトラムをクリック：表示の ON/OFF\n"
            "タイトルバーをダブルクリック・Ctrl+W：シェードモード（細長い表示）\n"
            "Ctrl+D：表示サイズ（1倍・2倍・3倍）の切り替え\n"
            "プレイリスト右下をドラッグ：高さを変える\n"
            "右クリック：メニュー（スキン変更など）"))

    # ==================================================================
    # キー操作
    # ==================================================================
    def _make_shortcuts(self):
        keys = {
            "Z": self.prev_track, "X": self.play, "C": self.pause, "V": self.stop, "B": self.next_track,
            "L": self.open_files, "Shift+L": self.playlist.open_folder_dialog,
            "S": self.toggle_shuffle, "R": self.toggle_repeat,
            "Alt+G": self.toggle_eq, "Alt+E": self.toggle_pl,
            "J": self.jump_to_file,
            "Ctrl+Shift+K": self.open_visualizer,
            "Alt+3": lambda: self.edit_tags(),
            "Alt+A": self.toggle_album_art,
            "Ctrl+Y": self.toggle_lyrics,
            "Alt+L": self.toggle_library,
            "Ctrl+R": self.open_cdrip,
            "Ctrl+T": lambda: self.open_tag_studio(),
            "Ctrl+L": self.open_radio,
            "Ctrl+W": self.toggle_shade,
            "Ctrl+D": self.cycle_scale,
            "Left": lambda: self.player.seek(self.player.position() - 5000),
            "Right": lambda: self.player.seek(self.player.position() + 5000),
            "Ctrl+Q": self.close,
        }
        for key, slot in keys.items():
            QShortcut(QKeySequence(key), self).activated.connect(slot)

    def keyPressEvent(self, e):
        if e.key() == Qt.Key_Up:
            self.set_volume(self.volume + 5)
        elif e.key() == Qt.Key_Down:
            self.set_volume(self.volume - 5)
        elif e.key() in (Qt.Key_Return, Qt.Key_Enter):
            self.play()
        else:
            super().keyPressEvent(e)

    # ==================================================================
    # 再生操作
    # ==================================================================
    def play_row(self, row):
        path = self.playlist.path_at(row)
        if not path:
            return
        self.player.load(path)
        self._track_started(row, path)

    def _track_started(self, row, path):
        """曲が始まったとき（自分で選んだとき・自動で次に移ったとき）の共通の処理"""
        self.duration = 0
        self.playlist.set_current(row)
        self._set_marquee(row)
        self.kbps = self.khz = self.channels = 0
        self.stream_title = ""
        self._art_row = None
        self._update_art()
        self._update_lyrics()
        if self.library_window is not None:
            self.library_window.set_current_path(path)
        if hasattr(self, "mpris"):
            self.mpris.track_changed()
        if self.eq_auto and path in self.auto_presets:
            gains, pre = self.auto_presets[path]
            self.set_eq_gains(gains, remember=False)
            self.set_preamp(pre, remember=False)
        self._queue_next()

    def _queue_next(self):
        """次に流す曲を再生エンジンに先に教えておく（すき間なし・クロスフェード用）"""
        if self._current_is_stream() or self.player.state() == "stopped":
            self._queued_row = -1
            self.player.set_next(None)
            return
        row = self.playlist.next_row(self.shuffle, self.repeat)
        self._queued_row = row
        self.player.set_next(self.playlist.path_at(row) if row >= 0 else None)

    def _on_advanced(self, path):
        """すき間なし・クロスフェードで自動的に次の曲に移った"""
        row = self._queued_row
        if self.playlist.path_at(row) != path:
            row = next((i for i in range(self.playlist.count()) if self.playlist.path_at(i) == path), -1)
        if row >= 0:
            self._track_started(row, path)

    def set_crossfade(self, seconds):
        self.crossfade = seconds
        self.player.set_crossfade(seconds)

    def set_replaygain(self, on):
        self.replaygain = on
        self.player.set_replaygain(on)

    def _set_marquee(self, row):
        self.marquee_text = f"{row + 1}. {self.playlist.title_at(row)}"
        if self.duration > 0 and self.player.state() != "stopped":
            s = self.duration // 1000
            self.marquee_text += f" ({s // 60}:{s % 60:02d})"
        self.main.update()

    def play(self):
        state = self.player.state()
        if state == "paused":
            self.player.play()
        elif state == "playing":
            self.player.seek(0)
        else:
            row = self.playlist.selected_row()
            if row < 0:
                row = max(0, self.playlist.current_row())
            self.play_row(row)

    def pause(self):
        if self.player.state() == "playing":
            self.player.pause()
        elif self.player.state() == "paused":
            self.player.play()

    def stop(self):
        self.player.stop()

    def next_track(self):
        row = self.playlist.next_row(self.shuffle, True)
        if row >= 0:
            self.play_row(row)

    def prev_track(self):
        row = self.playlist.prev_row(self.shuffle)
        if row >= 0:
            self.play_row(row)

    def open_files(self):
        before = self.playlist.count()
        if self.playlist.open_files_dialog() and self.player.state() == "stopped":
            self.play_row(before)

    def jump_to_file(self):
        """J キー：曲名で探して、選んだ曲をすぐ再生する"""
        pl = self.playlist
        if pl.count() == 0:
            return
        entries = [(i, pl.title_at(i), pl.path_at(i)) for i in range(pl.count())]
        dlg = JumpDialog(self, entries, pl.current_row(), self.skin)
        if dlg.exec() and dlg.chosen >= 0:
            pl.view.clearSelection()
            pl.view.item(dlg.chosen).setSelected(True)
            self.play_row(dlg.chosen)

    # ==================================================================
    # タグの編集・アルバムアート
    # ==================================================================
    def edit_tags(self, rows=None):
        """選んだ曲（なければ今の曲）のタグを編集する"""
        pl = self.playlist
        if rows is None:
            rows = pl.selected_rows() or ([pl.current_row()] if pl.current_row() >= 0 else [])
        paths = [pl.path_at(r) for r in rows if pl.path_at(r)]
        paths = [p for p in dict.fromkeys(paths) if Path(p).exists()]
        if not paths:
            return
        from tagwindow import TagEditorDialog
        dlg = TagEditorDialog(self, paths)
        if not dlg.exec():
            return
        import tagedit
        if not dlg.changes and dlg.cover is tagedit.KEEP:
            return                       # 何も変えていない
        self._write_tags(paths, dlg.changes, dlg.cover)

    def _write_tags(self, paths, changes, cover):
        errors = self.write_tags_many({p: changes for p in paths}, cover)
        if errors:
            QMessageBox.warning(self, "タグの編集", "保存できなかった曲があります：\n\n" + "\n".join(errors))

    def write_tags_many(self, changes_by_path, cover=None):
        """{ファイル: {項目: 値}} をまとめて書き込む。保存できなかった曲の説明のリストを返す"""
        import tagedit
        if cover is None:
            cover = tagedit.KEEP
        errors = self.write_files_safely(list(changes_by_path),
                                         lambda path: tagedit.write_tags(path, changes_by_path[path], cover))
        # 一覧の表示を新しいタグに合わせる
        wanted = set(changes_by_path)
        pl = self.playlist
        for i in range(pl.count()):
            path = pl.path_at(i)
            if path in wanted:
                try:
                    pl.set_title(i, tagedit.display_title(tagedit.read_tags(path), path))
                except Exception:
                    pass
        cur = pl.current_row()
        if cur >= 0:
            self._set_marquee(cur)
        self._update_art()
        return errors

    def write_files_safely(self, paths, writer):
        """曲のファイルを書き換える。再生中の曲が含まれるときは、いったん止めて書いて、同じ位置から再開する。
        writer(ファイル) を順に呼び、うまくいかなかった曲の説明のリストを返す"""
        pl = self.playlist
        cur_row = pl.current_row()
        cur_path = pl.path_at(cur_row) if cur_row >= 0 else None
        resume = None
        if cur_path in set(paths) and self.player.state() != "stopped":
            resume = (self.player.position(), self.player.state())
            self.player.stop()
        errors = []
        for path in paths:
            try:
                writer(path)
            except Exception as ex:
                errors.append(f"{Path(path).name}：{ex}")
        self.scanner.request([p for p in paths if Path(p).exists()])
        self._library_changed(paths)
        if resume is not None:
            pos, state = resume
            self.play_row(cur_row)
            QTimer.singleShot(500, lambda: self.player.seek(pos))
            if state == "paused":
                QTimer.singleShot(700, self.player.pause)
        return errors

    def edit_tags_for_paths(self, paths):
        """ファイルを指定してタグ編集の画面を開く（一括編集の窓から使う）"""
        from tagwindow import TagEditorDialog
        import tagedit
        parent = self.tag_studio if self.tag_studio is not None else self
        dlg = TagEditorDialog(parent, paths)
        if dlg.exec() and (dlg.changes or dlg.cover is not tagedit.KEEP):
            self._write_tags(paths, dlg.changes, dlg.cover)

    def paths_renamed(self, mapping):
        """一括編集の窓でファイル名が変わったとき：プレイリストの場所も書き換える"""
        from playlist import PATH_ROLE
        pl = self.playlist
        for i in range(pl.count()):
            item = pl.view.item(i)
            old = item.data(PATH_ROLE)
            if old in mapping:
                item.setData(PATH_ROLE, mapping[old])
        for old, new in mapping.items():
            if old in self.auto_presets:
                self.auto_presets[new] = self.auto_presets.pop(old)
        self.scanner.request(list(mapping.values()))
        self._library_changed(renamed=mapping)

    def open_radio(self):
        from radio import RadioDialog
        if getattr(self, "_radio", None) is None:
            self._radio = RadioDialog(self)
        self._radio.show()
        self._radio.raise_()
        self._radio.activateWindow()

    def play_urls(self, entries, play=True):
        """ネットラジオ [(URL, 名前)] をプレイリストの最後に入れて、最初の局を再生する"""
        start = self.playlist.count()
        if self.playlist.add_urls(entries) and play:
            self.play_row(start)

    def _current_is_stream(self):
        from playlist import is_url
        return is_url(self.playlist.path_at(self.playlist.current_row()) or "")

    def play_paths(self, paths):
        """曲をプレイリストの最後に入れて、その最初の曲を再生する"""
        start = self.playlist.count()
        if self.playlist.add_paths(paths):
            self.play_row(start)

    tag_studio = None

    def open_tag_studio(self, paths=None):
        """タグの一括編集の窓（EasyTAG 風）を開く"""
        from tagstudio import TagStudio
        if self.tag_studio is None:
            self.tag_studio = TagStudio(self)
            self.tag_studio.closed.connect(lambda: setattr(self, "tag_studio", None))
        studio = self.tag_studio
        studio.show()
        studio.raise_()
        studio.activateWindow()
        if paths:
            studio.load_files(paths)
        elif not studio.rows:
            cur = self.playlist.path_at(self.playlist.current_row())
            if cur:
                studio.load_folder(str(Path(cur).parent))

    def toggle_album_art(self):
        if self.art_window is not None and self.art_window.isVisible():
            self.art_window.close()
        else:
            self.show_album_art()

    def show_album_art(self, row=None):
        from tagwindow import AlbumArtWindow
        if self.art_window is None:
            self.art_window = AlbumArtWindow()
            self.art_window.edit_requested.connect(lambda: self.edit_tags(
                [self._art_row] if self._art_row is not None and self._art_row >= 0 else None))
            self.art_window.closed.connect(self._art_closed)
        self._art_row = row
        self._update_art()
        self.art_window.show()
        self.art_window.raise_()

    def _art_closed(self):
        self.art_window = None

    _art_row = None

    def _update_art(self):
        """アルバムアートの窓が開いていれば、今の曲（または選んだ曲）の画像を出す"""
        if self.art_window is None:
            return
        row = self._art_row if self._art_row is not None else self.playlist.current_row()
        path = self.playlist.path_at(row) if row is not None and row >= 0 else None
        self.art_window.show_track(path, self.playlist.title_at(row) if path else "")

    # --- ライブラリ ---------------------------------------------------------
    @property
    def library(self):
        if self._library is None:
            from library import Library
            self._library = Library()
        return self._library

    def toggle_library(self):
        if self.library_window is not None and self.library_window.isVisible():
            self.library_window.close()
        else:
            self.show_library()

    def show_library(self):
        from library import LibraryWindow
        first = self.library_window is None
        if first:
            self.library_window = LibraryWindow(self, self.library, self.library_folders)
            self.library_window.closed.connect(self._library_closed)
        self.library_window.show()
        self.library_window.raise_()
        self.library_window.activateWindow()
        if first:
            self.library_window.rescan()             # 開くたびに変わったファイルだけ調べなおす

    def _library_closed(self):
        self.library_window = None

    def play_library(self, paths, start=0):
        """ライブラリから再生：プレイリストを作りなおして start 番目から"""
        self.playlist.clear()
        self.playlist.add_paths(paths)
        if 0 <= start < self.playlist.count():
            self.play_row(start)

    def _library_changed(self, paths=None, renamed=None):
        """アプリでタグを書いたり名前を変えたりしたら、ライブラリにも反映する"""
        from library import DB_FILE
        if self._library is None and not DB_FILE.exists():
            return
        try:
            changed = self.library.rename_paths(renamed) if renamed else self.library.update_paths(paths or [])
        except Exception:
            return
        if changed and self.library_window is not None:
            self.library_window.refresh_tree()

    # --- CD の取り込み ------------------------------------------------------
    def open_cdrip(self):
        from cdrip import CdRipWindow
        if self.cdrip_window is None:
            self.cdrip_window = CdRipWindow(self, self.cdrip_settings)
            self.cdrip_window.closed.connect(self._cdrip_closed)
            self.cdrip_window.show()
            self.cdrip_window.read_cd()             # 開いたらすぐ CD を読む
        self.cdrip_window.show()
        self.cdrip_window.raise_()
        self.cdrip_window.activateWindow()

    def _cdrip_closed(self):
        self.cdrip_window = None

    def cd_ripped(self, paths, add_to_playlist):
        """取り込みが終わった曲をライブラリ（とプレイリスト）に入れる"""
        try:
            self.library.add_paths(paths)
        except Exception:
            pass
        if self.library_window is not None:
            self.library_window.refresh_tree()
        if add_to_playlist:
            self.playlist.add_paths(add_to_playlist)
        self.scanner.request([p for p in paths if Path(p).suffix.lower() != ".wav"])

    # --- 歌詞 -------------------------------------------------------------
    def toggle_lyrics(self):
        if self.lyrics_window is not None and self.lyrics_window.isVisible():
            self.lyrics_window.close()
        else:
            self.show_lyrics()

    def show_lyrics(self):
        from lyrics import LyricsWindow
        if self.lyrics_window is None:
            self.lyrics_window = LyricsWindow()
            self.lyrics_window.seek_requested.connect(self.player.seek)
            self.lyrics_window.closed.connect(self._lyrics_closed)
        self._update_lyrics()
        self.lyrics_window.show()
        self.lyrics_window.raise_()

    def _lyrics_closed(self):
        self.lyrics_window = None

    def _update_lyrics(self):
        if self.lyrics_window is None:
            return
        row = self.playlist.current_row()
        path = self.playlist.path_at(row) if row >= 0 else None
        self.lyrics_window.show_track(path, self.playlist.title_at(row) if path else "")
        self.lyrics_window.set_position(self.player.position())

    def open_visualizer(self):
        """曲に合わせて動く模様の画面を開く（もう開いていれば前に出す）"""
        if self.vis_window is None:
            from visualizer import VisualizerWindow   # 使うときだけ読み込む
            self.vis_window = VisualizerWindow()
            self.player.spectrum_changed.connect(self.vis_window.feed)
            self.vis_window.closed.connect(self._visualizer_closed)
        self.vis_window.show()
        self.vis_window.raise_()
        self.vis_window.activateWindow()

    def _visualizer_closed(self):
        try:
            self.player.spectrum_changed.disconnect(self.vis_window.feed)
        except (RuntimeError, TypeError):
            pass
        self.vis_window = None

    def set_volume(self, v):
        self.volume = max(0, min(100, v))
        self.player.set_volume(self.volume)
        self.main.update()
        if hasattr(self, "mpris"):
            self.mpris.update()

    def set_balance(self, b):
        self.balance = max(-100, min(100, b))
        self.player.set_balance(self.balance)
        self.main.update()

    def toggle_shuffle(self):
        self.shuffle = not self.shuffle
        self.main.update()
        self.mpris.update()
        self._queue_next()

    def toggle_repeat(self):
        self.repeat = not self.repeat
        self.main.update()
        self.mpris.update()
        self._queue_next()

    def _toggle_remaining(self):
        self.show_remaining = not self.show_remaining
        self.main.update()

    def toggle_eq(self, show=None):
        self.show_eq = (not self.show_eq) if show is None else show
        self.fit_window()

    def toggle_pl(self, show=None):
        self.show_pl = (not self.show_pl) if show is None else show
        self.fit_window()

    def toggle_shade(self):
        """シェードモード（メイン画面を細長くする）の切り替え。Winamp と同じ Ctrl+W"""
        self.main.set_shade(not self.main.shade)
        self.fit_window()

    def toggle_compact(self):
        """EQ とプレイリストをまとめて隠す／元に戻す"""
        if self._compact_saved is None:
            self._compact_saved = (self.show_eq, self.show_pl)
            self.show_eq = self.show_pl = False
        else:
            self.show_eq, self.show_pl = self._compact_saved
            self._compact_saved = None
        self.fit_window()

    # --- イコライザー ---
    def toggle_eq_on(self):
        self.eq_on = not self.eq_on
        self.player.set_eq_enabled(self.eq_on)
        self.eq.update()

    def toggle_eq_auto(self):
        self.eq_auto = not self.eq_auto
        self.eq.update()

    def set_eq_band(self, i, db, remember=True):
        self.eq_gains[i] = db
        self.player.set_eq_band(i, db)
        self.eq.update()
        if remember:
            self._remember_auto()

    def set_eq_gains(self, gains, remember=True):
        for i, g in enumerate(gains):
            self.set_eq_band(i, g, remember=False)
        if remember:
            self._remember_auto()

    def set_all_eq(self, db):
        self.set_eq_gains([db] * 10)

    def set_preamp(self, db, remember=True):
        self.preamp = db
        self.player.set_preamp(db)
        self.eq.update()
        if remember:
            self._remember_auto()

    def _remember_auto(self):
        if self.eq_auto:
            path = self.playlist.path_at(self.playlist.current_row())
            if path:
                self.auto_presets[path] = (list(self.eq_gains), self.preamp)

    # ==================================================================
    # エンジンからのお知らせ
    # ==================================================================
    def _on_position(self, pos, dur):
        first = dur > 0 and self.duration != dur
        self.position, self.duration = pos, dur
        if self.lyrics_window is not None:
            self.lyrics_window.set_position(pos)
        if first:
            self._set_marquee(self.playlist.current_row())
            self.playlist.set_duration(self.playlist.current_row(), dur)
            self.mpris.update()
        self.main.update_logical(24, 26, 80, 14)    # 時間
        self.main.update_logical(16, 72, 248, 10)   # シークバー
        if self.show_pl:
            w, h = self.playlist.logical_size()
            self.playlist.update_logical(w - 150, h - 38, 150, 38)   # 合計時間と再生位置の両方

    def _on_title(self, title):
        row = self.playlist.current_row()
        if row >= 0 and self._current_is_stream():
            # ネットラジオ：局名はそのまま、今流れている曲名を横に出す
            self.stream_title = title
            self.marquee_text = f"{row + 1}. {self.playlist.title_at(row)} ― {title}"
            self.main.update()
            self.mpris.update()
            return
        if row >= 0:
            self.playlist.set_title(row, title)
            self._set_marquee(row)
            self.mpris.update()

    def _on_info(self, kbps, khz, channels):
        self.kbps, self.khz, self.channels = kbps, khz, channels
        self.main.update()

    def _on_finished(self):
        row = self.playlist.next_row(self.shuffle, self.repeat)
        if row >= 0:
            self.play_row(row)
        else:
            self.position = 0
            self.refresh()

    def _on_error(self, message):
        name = self.playlist.title_at(self.playlist.current_row())
        self.marquee_text = f"再生できません: {name} ({message})"
        self.main.update()
        if self._current_is_stream():
            return            # ネットラジオは次へ進まない（別の局を選んでもらう）
        QTimer.singleShot(1500, self._on_finished)

    # ==================================================================
    # ドラッグ＆ドロップ（メイン画面・EQに落とすと、一覧を入れ替えてすぐ再生）
    # ==================================================================
    def dragEnterEvent(self, e):
        if e.mimeData().hasUrls():
            e.acceptProposedAction()

    def dropEvent(self, e):
        paths = [u.toLocalFile() for u in e.mimeData().urls() if u.isLocalFile()]
        skins = [p for p in paths if p.lower().endswith(".wsz")]
        if skins:                                # スキンを落としたら、スキンとして追加
            SKIN_DIR.mkdir(parents=True, exist_ok=True)
            dest = SKIN_DIR / Path(skins[0]).name
            if Path(skins[0]).resolve() != dest.resolve():
                shutil.copy(skins[0], dest)
            self.apply_skin(dest)
            return
        self.player.stop()
        self.playlist.clear()
        if self.playlist.add_paths(paths):
            self.play_row(0)

    # ==================================================================
    # 設定の保存と読み込み
    # ==================================================================
    def _load_settings(self):
        s = {}
        try:
            s = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
        self.scale = s.get("scale", 2)
        skin_path = s.get("skin")
        if skin_path and Path(skin_path).exists():
            self.apply_skin(skin_path)
        else:
            self.apply_skin(None)
        self.set_volume(s.get("volume", 80))
        self.set_balance(s.get("balance", 0))
        self.shuffle = s.get("shuffle", False)
        self.repeat = s.get("repeat", True)
        self.show_remaining = s.get("remaining", False)
        gains = s.get("eq", [0] * 10)
        self.set_eq_gains(gains if len(gains) == 10 else [0] * 10, remember=False)
        self.set_preamp(s.get("preamp", 0), remember=False)
        self.eq_on = s.get("eq_on", True)
        self.player.set_eq_enabled(self.eq_on)
        self.eq_auto = s.get("eq_auto", False)
        self.set_crossfade(s.get("crossfade", 0))
        if s.get("shade", False):
            self.main.set_shade(True)
        self.set_replaygain(s.get("replaygain", False))
        from library import default_folders
        self.library_folders = s.get("library_folders") or default_folders()
        self.cdrip_settings = s.get("cdrip", {})
        self.auto_presets = {k: tuple(v) for k, v in s.get("auto_presets", {}).items()}
        self.show_eq = s.get("show_eq", False)
        self.show_pl = s.get("show_pl", True)
        self.playlist.rows = s.get("playlist_rows", 4)
        if PLAYLIST_FILE.exists():
            self.playlist.add_paths([str(PLAYLIST_FILE)])
            row = s.get("current", -1)
            if 0 <= row < self.playlist.count():
                self.playlist.set_current(row)
                self._set_marquee(row)
        if not self.marquee_text:
            self.marquee_text = "PYAMP - drop music here or press L"
        self.set_scale(self.scale)

    def _save_settings(self):
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        s = {
            "scale": self.scale, "skin": self.skin.path,
            "volume": self.volume, "balance": self.balance,
            "shuffle": self.shuffle, "repeat": self.repeat, "remaining": self.show_remaining,
            "eq": self.eq_gains, "preamp": self.preamp, "eq_on": self.eq_on,
            "eq_auto": self.eq_auto, "auto_presets": self.auto_presets,
            "crossfade": self.crossfade, "replaygain": self.replaygain, "shade": self.main.shade,
            "show_eq": self.show_eq, "show_pl": self.show_pl,
            "playlist_rows": self.playlist.rows,
            "library_folders": self.library_folders,
            "cdrip": self.cdrip_settings,
            "current": self.playlist.current_row(),
        }
        SETTINGS_FILE.write_text(json.dumps(s, ensure_ascii=False, indent=2), encoding="utf-8")
        self.playlist.save_m3u(PLAYLIST_FILE)
        self.scanner.save()

    def closeEvent(self, e):
        if self.tag_studio is not None and not self.tag_studio.close():
            e.ignore()                     # 一括編集に保存していない変更があってキャンセルされた
            return
        if self.vis_window is not None:
            self.vis_window.close()
        if self.art_window is not None:
            self.art_window.close()
        if self.lyrics_window is not None:
            self.lyrics_window.close()
        if self.library_window is not None:
            self.library_window.close()
        if self.cdrip_window is not None:
            self.cdrip_window.close()
        try:
            self._save_settings()
        finally:
            self.mpris.close()
            self.player.shutdown()
        super().closeEvent(e)
