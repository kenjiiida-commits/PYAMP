"""2台の再生エンジンを交代で使う係（クロスフェードのため）。

画面からは今までの Player と同じように使えます（load / play / pause / stop / seek …）。
  ・クロスフェード 0 秒：1台だけで「すき間なし再生」（曲の終わりの直前に次の曲を渡す）
  ・クロスフェード N 秒：曲の終わりの N 秒前に、もう1台で次の曲を音量0から始め、
    今の曲を小さく・次の曲を大きくして入れ替える
"""
import math

from PySide6.QtCore import QObject, QTimer, Signal

from player import Player


class PlayerPair(QObject):
    position_changed = Signal(int, int)
    state_changed = Signal(str)
    spectrum_changed = Signal(list)
    title_changed = Signal(str)
    finished = Signal()
    error = Signal(str)
    info_changed = Signal(int, int, int)
    advanced = Signal(str)          # 次の曲に自動で切り替わった（すき間なし・クロスフェード）

    FADE_STEP_MS = 40

    def __init__(self, parent=None):
        super().__init__(parent)
        self.players = [Player(self), Player(self)]
        self.cur = 0
        self.crossfade_ms = 0
        self._next_path = None
        self._fading = None             # クロスフェード中なら (消えていく方の番号, 始めた時刻)
        self._fade_timer = QTimer(self)
        self._fade_timer.timeout.connect(self._fade_step)
        self._fade_elapsed = 0
        for i, p in enumerate(self.players):
            for name in ("state_changed", "spectrum_changed", "title_changed", "error", "info_changed"):
                getattr(p, name).connect(lambda *a, i=i, name=name: self._relay(i, name, *a))
            p.position_changed.connect(lambda pos, dur, i=i: self._on_position(i, pos, dur))
            p.finished.connect(lambda i=i: self._on_finished(i))
            p.advanced.connect(lambda path, i=i: self._on_gapless(i, path))

    # --- 今の再生エンジン ---
    @property
    def active(self):
        return self.players[self.cur]

    @property
    def _playbin(self):                 # テスト用（今までの Player と同じ名前）
        return self.active._playbin

    def _relay(self, i, name, *args):
        if i == self.cur:
            getattr(self, name).emit(*args)

    # ------------------------------------------------------------------
    # 画面から呼ぶ操作（今までの Player と同じ）
    # ------------------------------------------------------------------
    def load(self, path):
        self._finish_fade()
        self.players[1 - self.cur].stop()
        self.active.set_fade(1.0)
        self.active.load(path)
        self._sync_next()

    def play(self):
        self.active.play()

    def pause(self):
        self._finish_fade()
        self.active.pause()

    def stop(self):
        self._finish_fade()
        for p in self.players:
            p.stop()

    def seek(self, ms):
        self._finish_fade()
        self.active.seek(ms)

    def position(self):
        return self.active.position()

    def state(self):
        return self.active.state()

    def shutdown(self):
        self._fade_timer.stop()
        for p in self.players:
            p.shutdown()

    # 設定は2台ともに
    def set_volume(self, v):
        for p in self.players:
            p.set_volume(v)

    def set_balance(self, b):
        for p in self.players:
            p.set_balance(b)

    def set_preamp(self, db):
        for p in self.players:
            p.set_preamp(db)

    def set_eq_band(self, i, db):
        for p in self.players:
            p.set_eq_band(i, db)

    def set_eq_enabled(self, on):
        for p in self.players:
            p.set_eq_enabled(on)

    def set_replaygain(self, on):
        for p in self.players:
            p.set_replaygain(on)

    # ------------------------------------------------------------------
    # 次の曲・クロスフェード
    # ------------------------------------------------------------------
    def set_crossfade(self, seconds):
        self.crossfade_ms = int(seconds * 1000)
        self._sync_next()

    def set_next(self, path):
        """次に流す曲を教えてもらう（None なら次はなし）"""
        self._next_path = path
        self._sync_next()

    def _sync_next(self):
        # クロスフェードしないときは、エンジン自身のすき間なし再生に任せる
        for i, p in enumerate(self.players):
            p.set_next(self._next_path if (i == self.cur and self.crossfade_ms == 0) else None)

    def _on_gapless(self, i, path):
        if i == self.cur:
            self._next_path = None
            self.advanced.emit(path)

    def _on_position(self, i, pos, dur):
        if i != self.cur:
            return
        self.position_changed.emit(pos, dur)
        # 曲の終わりが近づいたら、もう1台で次の曲を始めて入れ替える
        if (self.crossfade_ms > 0 and self._next_path and self._fading is None
                and self.active.state() == "playing" and dur > self.crossfade_ms * 2
                and dur - pos <= self.crossfade_ms):
            self._start_crossfade()

    def _start_crossfade(self):
        old, new = self.cur, 1 - self.cur
        path, self._next_path = self._next_path, None
        incoming = self.players[new]
        incoming.set_fade(0.0)
        incoming.load(path)
        self.cur = new                                  # 画面には新しい曲を見せる
        self._fading = old
        self._fade_elapsed = 0
        self._fade_timer.start(self.FADE_STEP_MS)
        self._sync_next()
        self.advanced.emit(path)

    def _fade_step(self):
        self._fade_elapsed += self.FADE_STEP_MS
        t = min(1.0, self._fade_elapsed / max(1, self.crossfade_ms))
        # 音の大きさの合計が保たれるように、cos と sin で入れ替える
        self.players[self._fading].set_fade(math.cos(t * math.pi / 2))
        self.active.set_fade(math.sin(t * math.pi / 2))
        if t >= 1.0:
            self._finish_fade()

    def _finish_fade(self):
        if self._fading is None:
            return
        self._fade_timer.stop()
        self.players[self._fading].stop()
        self.players[self._fading].set_fade(1.0)
        self.active.set_fade(1.0)
        self._fading = None

    def _on_finished(self, i):
        if i == self.cur:
            self.finished.emit()
        # 消えていく方が先に終わった場合は、何もしない（フェードの後片付けで止める）
