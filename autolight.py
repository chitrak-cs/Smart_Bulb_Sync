"""autolight - the engine: learns every song you play, and replays it ahead of time on the bulb.

Two independent jobs share the same audio stream:
  learning  - runs in EVERY mode (even Colour / White / Off): each audio frame is stored in
              the song library (library.py), indexed by song position.
  lighting  - only in Auto and Live. In Auto, known parts are read *ahead of the playhead*,
              so the bulb gets each command early enough to cancel the Wi-Fi delay.

The Engine is controlled by config.Config (mode, preset, tweaks...) and is normally run
by service.py, which also serves the UI.
"""
import collections
import json
import os
import select
import subprocess
import threading
import time
from urllib.parse import unquote

import numpy as np

import bulb
import library
from config import Config, clean_settings
from library import FRAME_S, Track, slug
from music import BANDS, BLOCK, RATE, SEND_HZ, map_audio_to_color

CAPTURE_LAG = -0.054                   # measured with a synthetic beat: aligns saved frames to song time
MIN_SONG_S = 30                        # ignore shorter clips (ads, notification sounds)
MAX_SONG_S = 3 * 3600                  # ignore endless streams
SILENCE = 2e-4                         # quieter than this = muted / not really audible: don't learn it
MUSIC_MODES = ("auto", "live")         # modes in which the bulb follows the music


# ----------------------------------------------------------------- media player (MPRIS)
def _busctl(*args):
    try:
        r = subprocess.run(["busctl", "--user", "--json=short", *args],
                           capture_output=True, text=True, timeout=3)
        return json.loads(r.stdout)["data"] if r.returncode == 0 and r.stdout.strip() else None
    except Exception:
        return None


_MPRIS = ("/org/mpris/MediaPlayer2", "org.mpris.MediaPlayer2.Player")


def prop(name, p):
    return _busctl("get-property", name, *_MPRIS, p)


def find_playing(only=None):
    """Bus name of a player that is currently Playing (Spotify preferred)."""
    try:
        out = subprocess.run(["busctl", "--user", "list", "--no-legend"],
                             capture_output=True, text=True, timeout=3).stdout
    except Exception:
        return None
    best = None
    for line in out.splitlines():
        n = line.split(" ")[0]
        if not n.startswith("org.mpris.MediaPlayer2.") or (only and only not in n.lower()):
            continue
        if prop(n, "PlaybackStatus") == "Playing":
            if "spotify" in n.lower():
                return n
            best = best or n
    return best


def song_info(md):
    """(title, [artists], length_seconds) from MPRIS metadata; falls back to the file name."""
    md = md or {}
    get = lambda k: (md.get(k) or {}).get("data")
    title = get("xesam:title")
    if not title and get("xesam:url"):                   # untagged local file: use its name
        title = unquote(str(get("xesam:url")).rsplit("/", 1)[-1].rsplit(".", 1)[0])
    return title, get("xesam:artist") or [], (get("mpris:length") or 0) / 1e6


# ----------------------------------------------------------------- audio capture
class Capture:
    """One pw-record process.

    source=None: records the speaker monitor, i.e. everything the laptop plays.
    source="spotify": records only that app's own output ports, so a video or a
    notification playing at the same time can't get into the song being learned.
    """

    def __init__(self, source=None):
        self.source, self.linked = source, set()
        self.name = f"wipro-lights-{os.getpid()}"
        props = ("{ stream.capture.sink=true }" if not source
                 else "{ node.autoconnect=false node.name=%s }" % self.name)     # we wire it ourselves
        self.proc = subprocess.Popen(["pw-record", "-P", props, "--format", "s16", "--rate", str(RATE),
                                      "--channels", "2", "-"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

    def link(self):
        """Connect the app's output ports to our recorder. Called often: apps reopen their streams."""
        if not self.source:
            return
        try:
            listing = subprocess.run(["pw-link", "-o", "-I"], capture_output=True, text=True, timeout=3).stdout
            ports = {}
            for line in listing.splitlines():
                pid, _, full = line.strip().partition(" ")
                node, _, port = full.strip().rpartition(":")
                if self.source in node.lower() and port.startswith("output_"):
                    ports[pid] = port
            self.linked &= ports.keys()                          # forget streams that have gone
            for pid, port in ports.items():
                if pid in self.linked:
                    continue
                side = port.rsplit("_", 1)[-1]
                results = [subprocess.run(["pw-link", pid, f"{self.name}:input_{ch}"], capture_output=True,
                                          text=True, timeout=3)
                           for ch in ([side] if side in ("FL", "FR") else ["FL", "FR"])]   # mono feeds both
                if all(r.returncode == 0 or "exists" in r.stderr for r in results):
                    self.linked.add(pid)
        except Exception:
            pass                                                  # try again next second

    def close(self):
        self.proc.terminate()


# ----------------------------------------------------------------- the engine
class Clock:
    """Song position (s): MPRIS gives it ~1x/s, we interpolate with a monotonic clock."""
    def __init__(self):
        self.pos, self.t, self.playing = 0.0, time.monotonic(), False

    def now(self):
        return self.pos + (time.monotonic() - self.t) if self.playing else self.pos

    def update(self, pos):
        est = self.now()
        hard = not self.playing or abs(pos - est) >= 0.25   # seek / first sync
        self.pos = pos if hard else est + 0.3 * (pos - est)  # else: gentle drift correction
        self.t, self.playing = time.monotonic(), True
        return hard


class Engine:
    def __init__(self, conf=None):
        self.conf = conf or Config()
        self.events = collections.deque(maxlen=80)           # recent log lines, shown in the UI
        self.link = bulb.BackgroundLink(log=self.say)
        self.track, self.cur_key, self.active = None, "<none yet>", False
        self.mode, self.seen, self.master, self.src, self.ip = None, -1, 1.0, None, bulb.bulb_ip()
        self.learn = True                                    # record songs into the library
        library.init()
        self.player, self.now_playing = None, None
        self.clock, self.state = Clock(), {}
        self.col, self.vis = None, (0.0, 0.0, 0.0)           # last colour / band levels sent (for the UI)
        self.peak, self.hold = np.full(3, 1e-6), np.zeros(3)
        self.last_sent_i, self.last_save = None, time.monotonic()
        self.window = np.hanning(BLOCK)
        freqs = np.fft.rfftfreq(BLOCK, 1 / RATE)
        self.bands = [(freqs >= lo) & (freqs < hi) for lo, hi in BANDS.values()]

    def say(self, msg):
        line = time.strftime("%H:%M:%S") + " " + str(msg)
        print(line, flush=True)
        self.events.append(line)

    # -- reacting to settings changes ---------------------------------------
    def apply_config(self):
        """Called every loop; does work only when the config actually changed."""
        if self.conf.version == self.seen:
            return
        self.seen = self.conf.version
        c = self.conf.snapshot()
        self.master, self.src, self.learn = c["master"], (c["source"] or None), c["learn"]
        if c["bulb_ip"] != self.ip:
            self.ip = c["bulb_ip"]
            self.link.reconnect("bulb address changed")
        prev, self.mode = self.mode, c["mode"]
        # Changing mode only changes the lighting. The song being learned carries on.
        if self.mode in MUSIC_MODES:
            if prev is not None and prev not in MUSIC_MODES:
                self.idle(c)                                  # settle the bulb; music will wake it again
        else:
            self.active = False
            self.show_manual(c)

    def show_manual(self, c):
        m, mode = c["master"], c["mode"]
        if mode == "off":
            ok = self.link.off()
        elif mode == "white":
            ok = self.link.white(c["white"]["bright"] * m, c["white"]["temp"])
        else:
            st = c["static"]
            ok = self.link.colour_on()
            self.col = (st["h"], st["s"], max(10, int(st["v"] * m)))
            self.link.hsv(*self.col)
        self.say(f"mode: {mode}" + ("" if ok else " (bulb did not confirm!)"))

    def idle(self, c=None):
        c = c or self.conf.snapshot()
        if c["idle"] == "white":
            ok = self.link.white(c["white"]["bright"] * c["master"], c["white"]["temp"])
        elif c["idle"] == "off":
            ok = self.link.off()
        else:
            return
        self.say(f"nothing playing -> {c['idle']}" + ("" if ok else " (bulb did not confirm!)"))

    # -- player state -------------------------------------------------------
    def poll(self):
        """Once a second: what is playing? Keeps the current song up to date in every mode."""
        lighting = self.mode in MUSIC_MODES
        p = find_playing(self.src)
        if p is None:
            self.player, self.now_playing = None, None
            self.stop_song()
            if self.active:
                self.active = False
                self.idle()
            return
        title, artists, length = song_info(prop(p, "Metadata"))
        pos = (prop(p, "Position") or 0) / 1e6
        self.player = p.split("MediaPlayer2.", 1)[-1].split(".")[0].capitalize()
        self.now_playing = {"title": title, "artist": ", ".join(artists)}
        usable = bool(title) and MIN_SONG_S <= length <= MAX_SONG_S and title.lower() != "advertisement"
        key = (title, tuple(artists), round(length)) if usable else None

        if lighting and not self.active:
            self.activate()
        if key != self.cur_key:                      # a different song started
            self.stop_song()
            self.cur_key = key
            self.last_sent_i = None
            self.state = {}
            if usable:
                self.track = Track(title, ", ".join(artists) or "unknown", length)
                self.say(f"♪ {self.track.artist} - {title}: {self.describe(self.track)}")
            elif lighting:
                self.say("♪ live sync only (no song info)")
        if self.clock.update(pos) and self.track:
            self.track.last_i = None                 # position jumped: don't fill across it
        if self.track and self.track.refresh_settings():
            self.say("song settings updated")

    def describe(self, t):
        c = t.coverage
        if c >= 0.9:
            return f"replaying saved lights ({c:.0%} learned)" if self.mode == "auto" else "already learned"
        if not self.learn:
            return f"learning is off ({c:.0%} known)"
        where = "" if self.mode in MUSIC_MODES else " in the background"
        return f"learning{where} ({c:.0%} known so far)" if c > 0 else f"new song, learning it{where}"

    def activate(self):
        self.active = True
        ok = self.link.colour_on()
        self.say("music detected -> lights on" + ("" if ok else " (bulb not answering yet, retrying)"))

    def stop_song(self):
        """The song ended, changed or was paused: save what was learned."""
        if self.track is not None:
            gained = self.track.dirty
            if self.track.save(finished=True) and gained:
                self.say(f"saved '{self.track.title}' ({self.track.coverage:.0%} learned)")
            self.track = None
        self.cur_key = "<none yet>"
        self.clock.playing = False

    @property
    def recording(self):
        return self.learn and self.track is not None and self.clock.playing

    # -- per audio frame ------------------------------------------------------
    def process(self, raw, pos):
        x = np.frombuffer(raw, dtype=np.int16).reshape(-1, 2).mean(axis=1).astype(np.float32) / 32768.0   # stereo -> mono
        spec = np.abs(np.fft.rfft(x * self.window))
        e = np.array([spec[m].mean() for m in self.bands], dtype=np.float32)
        self.peak = np.maximum(e, self.peak * 0.995)             # live auto-gain
        self.hold = np.maximum(self.hold, np.minimum(1.0, e / self.peak))
        if self.recording and np.abs(x).max() > SILENCE:         # a muted laptop must not teach silence
            self.track.write(int(round(pos / FRAME_S)), e)       # learn (first write wins)

    # -- send one colour to the bulb -------------------------------------------
    def send(self):
        cfg = self.conf.effective(self.track.settings if self.track else None)
        self.state["cfg"] = cfg
        lv = None
        if self.track is not None and self.mode == "auto":        # Live mode never uses saved data
            ahead = self.clock.now() + (cfg["lead_ms"] + cfg["offset_ms"]) / 1000
            i1 = int(ahead / FRAME_S)
            lo = self.last_sent_i + 1 if self.last_sent_i is not None and 0 < i1 - self.last_sent_i < 20 else i1
            lv = self.track.levels(lo, i1)
            self.last_sent_i = i1
        if lv is None:
            lv = self.hold                                        # unknown part: use live audio
        self.hold = np.zeros(3)
        h, s, v = map_audio_to_color(float(lv[0]), float(lv[1]), float(lv[2]), self.state)
        v = max(10, int(v * self.master))
        self.col, self.vis = (h, s, v), (float(lv[0]), float(lv[1]), float(lv[2]))
        self.link.hsv(h, s, v)

    # -- what the UI shows ---------------------------------------------------------
    def status(self):
        t = self.track
        track = None
        if t is not None:
            track = {"key": t.key, "title": t.title, "artist": t.artist, "length": t.length,
                     "coverage": round(t.coverage, 3), "known": t.coverage >= 0.9, "recording": self.learn,
                     "pos": round(self.clock.now(), 1) if self.clock.playing else None}
        return {"mode": self.mode, "active": self.active, "player": self.player, "playing": self.now_playing,
                "track": track, "colour": self.col, "levels": self.vis,
                "bulb": {"ok": self.link.healthy(), "ip": self.ip}, "events": list(self.events)[-14:]}

    def shutdown(self):
        self.stop_song()
        if self.active:
            self.active = False
            self.idle()


# ----------------------------------------------------------------- the main loop
def run(eng=None, stop=None):
    eng = eng or Engine()
    stop = stop or threading.Event()
    FR = BLOCK * 4                                            # one frame: BLOCK samples x 2 channels x 2 bytes
    rec, buf, retry_at, warned = None, b"", 0.0, False
    last_poll = last_send = 0.0
    eng.say("engine started")
    try:
        while not stop.is_set():
            now = time.monotonic()
            if rec is not None and rec.source != eng.src:         # "Music source" was changed
                rec.close()
                rec, retry_at = None, now
            if rec is None and now >= retry_at:                   # (re)start the audio capture
                rec = Capture(eng.src)
                buf = b""
            if rec is not None:
                fd = rec.proc.stdout.fileno()
                if select.select([fd], [], [], 0.1)[0]:
                    chunk = os.read(fd, 8192)
                    if chunk:
                        buf += chunk
                        warned = False
                    else:                                         # PipeWire not ready / restarted
                        if not warned:
                            eng.say("audio capture stopped, retrying every 3 s")
                            warned = True
                        rec.close()
                        rec, retry_at = None, now + 3
            else:
                time.sleep(0.1)
            now = time.monotonic()
            eng.apply_config()
            if now - last_poll >= 1.0:
                last_poll = now
                if rec is not None:
                    rec.link()
                eng.poll()
            while len(buf) >= FR:
                raw, buf = buf[:FR], buf[FR:]
                if eng.active or eng.recording:                   # lighting, learning, or both
                    behind = len(buf) // FR                       # frames still queued after this one
                    eng.process(raw, eng.clock.now() - CAPTURE_LAG - behind * FRAME_S)
            if eng.active and now - last_send >= 1 / SEND_HZ:
                last_send = now
                eng.send()
            if eng.track is not None and eng.track.dirty and now - eng.last_save > 20:
                eng.track.save()                                  # periodic, in case of a crash
                eng.last_save = now
            if len(buf) > FR * 200:                               # never let a backlog build up
                buf = buf[-FR * 4:]
    except KeyboardInterrupt:
        pass
    finally:
        if rec is not None:
            rec.close()
        eng.shutdown()
        eng.link.close()
        eng.say("engine stopped")


# ----------------------------------------------------------------- command-line helpers (`lights tracks | set | forget | now`)
def _one(fragment):
    f = fragment.casefold()
    hits = [t["key"] for t in library.list_songs()
            if slug(fragment) in t["key"] and slug(fragment) != "x" or f in f"{t['artist']} {t['title']}".casefold()]
    if len(hits) != 1:
        raise SystemExit(f"'{fragment}' matches {len(hits)} songs" + (": " + ", ".join(hits) if hits else ""))
    return hits[0]


def list_tracks():
    ts = library.list_songs()
    if not ts:
        print("No songs learned yet. Play something while the service is running.")
        return
    for t in ts:
        s = " ".join(f"{k}={v}" for k, v in t["settings"].items())
        print(f"{t['artist']} - {t['title']}  [{int(t['length'])//60}:{int(t['length'])%60:02d}, "
              f"{t['learned']:.0%} learned, {t['plays']} plays]  {s}")
    print(f"\n{len(ts)} songs, {sum(t['learned'] >= 0.9 for t in ts)} fully learned")


def set_settings(fragment, pairs):
    key, upd, preset = _one(fragment), {}, None
    for pair in pairs:
        if pair == "reset":
            upd = "reset"
            continue
        k, _, v = pair.partition("=")
        if k == "preset":
            preset = v
        elif k in clean_settings({k: 0}):
            if upd != "reset":
                upd[k] = float(v)
        else:
            raise SystemExit(f"unknown setting '{k}'")
    print(library.update_song(key, upd, preset) or "defaults")


def forget(fragment):
    print(f"forgot {library.forget(_one(fragment))} (it will be re-learned next play)")


def now():
    p = find_playing()
    if not p:
        print("nothing is playing")
        return
    title, artists, length = song_info(prop(p, "Metadata"))
    print(f"{p}: {', '.join(artists)} - {title} ({length:.0f}s)")
    if title and length >= MIN_SONG_S:
        t = Track(title, ", ".join(artists) or "unknown", length)
        print(f"learned {t.coverage:.0%}, settings {t.settings or 'defaults'}")
