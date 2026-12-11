"""The song library: everything learned about every song, in one SQLite file (library.db).

    songs    one row per song: who/what it is, how much is learned, your settings, play history
    frames   one row per song: the learned loudness data, compressed

The two are split so that listing or searching thousands of songs never has to read the
(much bigger) loudness data.

A song is identified by artist + title, with a small tolerance on duration, so the same song
reported as 3:07 by one player and 3:08 by another is one entry, while a 3:07 single and a
9:15 live version stay separate.

Loudness data: for every 32 ms of the song, three bytes (bass, mid, treble) plus one bit
saying "this moment has been heard". About 5 KB per minute of music. No audio is stored.
"""
import base64
import contextlib
import json
import os
import re
import sqlite3
import threading
import time
import zlib

import numpy as np

import bulb
from config import clean_settings
from music import BLOCK, RATE
from presets import PRESETS

DB = bulb.HERE / "library.db"
OLD_TRACKS = bulb.HERE / "tracks"      # the earlier one-file-per-song format, imported once
FRAME_S = BLOCK / RATE                 # 0.032 s of audio per stored frame
DB_MIN, DB_SPAN = -60.0, 110.0         # loudness is stored as 0-255 over this dB range
LENGTH_TOLERANCE = 2.0                 # seconds: same artist+title this close = same song
MIN_SAVE_S = 10                        # don't create an entry until this much has been heard
PLAY_COUNTS_AFTER_S = 30               # hearing this much counts as one "play"

SCHEMA = """
CREATE TABLE IF NOT EXISTS songs (
    id          INTEGER PRIMARY KEY,
    key         TEXT    NOT NULL UNIQUE,      -- readable id used by the UI and CLI
    match       TEXT    NOT NULL,             -- normalised artist + title, for lookup
    artist      TEXT    NOT NULL,
    title       TEXT    NOT NULL,
    length      REAL    NOT NULL,             -- seconds
    learned     REAL    NOT NULL DEFAULT 0,   -- fraction 0-1
    settings    TEXT    NOT NULL DEFAULT '{}',-- your per-song preset / tweaks (JSON)
    plays       INTEGER NOT NULL DEFAULT 0,
    first_heard REAL    NOT NULL,
    last_heard  REAL    NOT NULL
);
CREATE INDEX IF NOT EXISTS songs_by_match ON songs (match, length);
CREATE INDEX IF NOT EXISTS songs_by_recent ON songs (last_heard DESC);

CREATE TABLE IF NOT EXISTS frames (
    song_id INTEGER PRIMARY KEY REFERENCES songs (id) ON DELETE CASCADE,
    levels  BLOB NOT NULL,                    -- zlib(uint8 [n, 3]): bass, mid, treble
    mask    BLOB NOT NULL                     -- zlib(bitfield [n]): which frames are known
);

CREATE TABLE IF NOT EXISTS meta (name TEXT PRIMARY KEY, value TEXT);
"""

_ready, _lock = set(), threading.Lock()


@contextlib.contextmanager
def _db():
    """A short-lived connection per operation: safe across the engine, web and CLI threads."""
    c = sqlite3.connect(DB, timeout=10)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys = ON")
    try:
        with c:                       # commits, or rolls back on error
            yield c
    finally:
        c.close()


def init():
    """Create the database if needed and import the old tracks/ folder once."""
    with _lock:
        if str(DB) in _ready:
            return
        with _db() as c:
            c.execute("PRAGMA journal_mode = WAL")      # readers don't block the writer
            c.executescript(SCHEMA)
        _import_old_tracks()
        _ready.add(str(DB))


# ----------------------------------------------------------------- encoding
def slug(s):
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:60] or "x"


def match_of(artist, title):
    """Case- and spacing-insensitive identity. Keeps non-Latin scripts intact."""
    return " ".join(artist.casefold().split()) + "\x1f" + " ".join(title.casefold().split())


def encode(energy):
    """Linear band energy -> one byte per band on a decibel scale."""
    return np.clip((20 * np.log10(np.asarray(energy) + 1e-9) - DB_MIN) / DB_SPAN * 255, 0, 255).astype(np.uint8)


def decode(code):
    return 10 ** ((np.asarray(code, dtype=np.float32) / 255 * DB_SPAN + DB_MIN) / 20)


def _pack(code, mask):
    return zlib.compress(code.tobytes()), zlib.compress(np.packbits(mask).tobytes())


def _unpack(levels, mask):
    code = np.frombuffer(zlib.decompress(levels), np.uint8).reshape(-1, 3).copy()
    bits = np.unpackbits(np.frombuffer(zlib.decompress(mask), np.uint8))[:len(code)].astype(bool)
    return code, bits


def _find(c, match, length):
    return c.execute("SELECT * FROM songs WHERE match = ? AND ABS(length - ?) <= ? ORDER BY ABS(length - ?) LIMIT 1",
                     (match, length, LENGTH_TOLERANCE, length)).fetchone()


def _new_key(c, artist, title, length):
    key = f"{slug(artist)}--{slug(title)}--{int(round(length))}"
    n, candidate = 1, key
    while c.execute("SELECT 1 FROM songs WHERE key = ?", (candidate,)).fetchone():
        n += 1                       # e.g. two Hindi titles that both slug to "x"
        candidate = f"{key}-{n}"
    return candidate


# ----------------------------------------------------------------- one song being played
class Track:
    """A song loaded in memory while it plays: fill in what's unknown, replay what's known."""

    def __init__(self, title, artist, length):
        init()
        self.title, self.artist, self.length = title, artist, float(length)
        self.match = match_of(artist, title)
        self.id, self.key, self.settings, self.plays = None, None, {}, 0
        self.dirty, self.forgotten, self.counted = False, False, False
        self.heard, self.last_i = 0, None
        frames = None
        with _db() as c:
            row = _find(c, self.match, self.length)
            if row:
                self.id, self.key, self.length, self.plays = row["id"], row["key"], row["length"], row["plays"]
                self.settings = json.loads(row["settings"])
                frames = c.execute("SELECT levels, mask FROM frames WHERE song_id = ?", (self.id,)).fetchone()
            else:
                self.key = _new_key(c, artist, title, self.length)
        if frames:
            self.code, self.mask = _unpack(frames["levels"], frames["mask"])
        else:
            n = int(self.length / FRAME_S) + 2
            self.code, self.mask = np.zeros((n, 3), np.uint8), np.zeros(n, bool)
        self.lin = decode(self.code)
        self.norm = np.ones(3, np.float32)
        self._renorm()

    @property
    def coverage(self):
        return float(self.mask.mean())

    def _renorm(self):
        if self.mask.sum() > 50:
            self.norm = np.maximum(np.percentile(self.lin[self.mask], 98, axis=0), 1e-4)

    def write(self, i, e):
        """Record one frame's band energies at frame index i (first write wins)."""
        if not 0 <= i < len(self.mask):
            return
        self.heard += 1
        if self.mask[i]:
            return
        self.code[i] = encode(e)
        self.lin[i] = decode(self.code[i])
        self.mask[i] = True
        self.dirty = True
        j = self.last_i                      # fill 1-3 frame holes caused by timing jitter
        if j is not None and 1 < i - j <= 4:
            for k in range(j + 1, i):
                if not self.mask[k]:
                    self.code[k], self.lin[k], self.mask[k] = self.code[i], self.lin[i], True
        self.last_i = i

    def levels(self, i0, i1):
        """Peak band levels (0-1) over stored frames i0..i1, or None if none are learned."""
        a, b = max(0, i0), min(len(self.mask), i1 + 1)
        if b <= a or not self.mask[a:b].any():
            return None
        seg = self.lin[a:b][self.mask[a:b]]
        return np.minimum(1.0, seg / self.norm).max(axis=0)

    def refresh_settings(self):
        """Pick up edits made from the UI / CLI while the song is playing."""
        if self.id is None:
            return False
        with _db() as c:
            row = c.execute("SELECT settings FROM songs WHERE id = ?", (self.id,)).fetchone()
        if row is None:                      # "Forget song" was pressed while it was playing
            self.forgotten = True
            return False
        new = json.loads(row["settings"])
        changed, self.settings = new != self.settings, new
        return changed

    def save(self, finished=False):
        """Write to the library. finished=True also records the play. True if anything was stored."""
        count = finished and not self.counted and self.heard * FRAME_S >= PLAY_COUNTS_AFTER_S
        if self.forgotten or not (self.dirty or count):
            return False
        if self.id is None and self.mask.sum() * FRAME_S < MIN_SAVE_S:
            return False                     # skipped songs and player glitches leave no entry
        self._renorm()
        now = time.time()
        with _db() as c:
            if self.id is None:
                self.id = c.execute(
                    "INSERT INTO songs (key, match, artist, title, length, first_heard, last_heard) VALUES (?,?,?,?,?,?,?)",
                    (self.key, self.match, self.artist, self.title, self.length, now, now)).lastrowid
            done = c.execute("UPDATE songs SET learned = ?, last_heard = ?, plays = plays + ? WHERE id = ?",
                             (round(self.coverage, 4), now, int(count), self.id)).rowcount
            if not done:
                self.forgotten = True
                return False
            c.execute("INSERT OR REPLACE INTO frames (song_id, levels, mask) VALUES (?,?,?)",
                      (self.id, *_pack(self.code, self.mask)))
        if count:
            self.counted, self.plays = True, self.plays + 1
        self.dirty = False
        return True


# ----------------------------------------------------------------- browsing and editing (UI + CLI)
def list_songs():
    """Every song, most recently heard first. Does not touch the loudness data."""
    init()
    with _db() as c:
        rows = c.execute("SELECT key, artist, title, length, learned, settings, plays, last_heard "
                         "FROM songs ORDER BY last_heard DESC").fetchall()
    return [{**dict(r), "settings": json.loads(r["settings"])} for r in rows]


def update_song(key, settings=None, preset=None):
    """Change one song's look. settings: {knob: value | None(=remove)} or "reset". preset: name, '' removes."""
    init()
    with _db() as c:
        row = c.execute("SELECT settings FROM songs WHERE key = ?", (key,)).fetchone()
        if row is None:
            raise KeyError(key)
        st = json.loads(row["settings"])
        if settings == "reset":
            st.clear()
        for k, v in clean_settings(settings if isinstance(settings, dict) else {}).items():
            if v is None:
                st.pop(k, None)
            else:
                st[k] = v
        if preset is not None:
            if preset in PRESETS:
                st["preset"] = preset
            else:
                st.pop("preset", None)
        c.execute("UPDATE songs SET settings = ? WHERE key = ?", (json.dumps(st), key))
    return st


def forget(key):
    init()
    with _db() as c:
        row = c.execute("SELECT artist, title FROM songs WHERE key = ?", (key,)).fetchone()
        if row is None:
            raise KeyError(key)
        c.execute("DELETE FROM songs WHERE key = ?", (key,))      # frames go with it (cascade)
    return f"{row['artist']} - {row['title']}"


# ----------------------------------------------------------------- one-time import of tracks/*.json
def _read_old(path):
    j = json.loads(path.read_text())
    code = np.frombuffer(base64.b64decode(j["data"]), np.uint8).reshape(-1, 3).copy()
    mask = np.unpackbits(np.frombuffer(base64.b64decode(j["mask"]), np.uint8))[:len(code)].astype(bool)
    return j, code, mask


def _import_old_tracks():
    """Copy the old files into the database. The files are left where they are, as a backup."""
    with _db() as c:
        if c.execute("SELECT 1 FROM meta WHERE name = 'imported_tracks'").fetchone():
            return
        added = merged = skipped = 0
        songs = []
        for p in sorted(OLD_TRACKS.glob("*.json")) if OLD_TRACKS.exists() else []:
            try:
                songs.append((p, *_read_old(p)))
            except Exception as e:
                print(f"[library] could not read {p.name}: {type(e).__name__}", flush=True)
        songs.sort(key=lambda s: -s[3].sum())                     # best-learned copy goes in first
        for p, j, code, mask in songs:
            settings = j.get("settings", {})
            if mask.sum() * FRAME_S < MIN_SAVE_S and not settings:
                skipped += 1
                continue
            match, when = match_of(j["artist"], j["title"]), os.path.getmtime(p)
            row = _find(c, match, j["length"])
            if row:                                               # same song twice: fill the gaps
                old = c.execute("SELECT levels, mask FROM frames WHERE song_id = ?", (row["id"],)).fetchone()
                base, known = _unpack(old["levels"], old["mask"])
                n = min(len(base), len(code))
                fill = mask[:n] & ~known[:n]
                base[:n][fill], known[:n][fill] = code[:n][fill], True
                c.execute("UPDATE songs SET learned = ?, settings = ? WHERE id = ?",
                          (round(float(known.mean()), 4), json.dumps({**settings, **json.loads(row["settings"])}), row["id"]))
                c.execute("UPDATE frames SET levels = ?, mask = ? WHERE song_id = ?", (*_pack(base, known), row["id"]))
                merged += 1
                continue
            sid = c.execute(
                "INSERT INTO songs (key, match, artist, title, length, learned, settings, plays, first_heard, last_heard) "
                "VALUES (?,?,?,?,?,?,?,1,?,?)",
                (_new_key(c, j["artist"], j["title"], j["length"]), match, j["artist"], j["title"], j["length"],
                 round(float(mask.mean()), 4), json.dumps(settings), when, when)).lastrowid
            c.execute("INSERT INTO frames (song_id, levels, mask) VALUES (?,?,?)", (sid, *_pack(code, mask)))
            added += 1
        c.execute("INSERT INTO meta VALUES ('imported_tracks', ?)", (str(time.time()),))
    if songs:
        print(f"[library] imported {added} songs ({merged} duplicates merged, {skipped} empty ones skipped)", flush=True)
