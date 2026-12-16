# 💡 Wipro Lights

**Sync a Wipro / Tuya Wi-Fi smart bulb to the music playing on your Linux laptop, with a real app, not a script.**

It listens to whatever your computer is playing (Spotify, VLC, a browser tab, anything), turns the sound into colour, and sends it to your bulb over your **local network**. No cloud, no phone, no microphone.

<p align="center">
  <img src="docs/screenshots/dashboard.png" alt="Wipro Lights dashboard while learning a new song" width="900">
</p>

## ✨ What makes it different

| | |
|---|---|
| 🧠 **Learns everything you play** | In **every mode**, even with the bulb off, the first time a song plays its loudness pattern (bass / mid / treble, every 32 ms) is saved. From then on the lights are driven from the saved data, **read ahead of the playhead**, so they land on the beat with no Wi-Fi lag. |
| 🎛 **A proper UI** | A dark dashboard with a live orb that mirrors the real bulb, now-playing, learning progress and live bass/mid/treble meters. |
| 🎨 **10 genre & mood presets + yours** | Balanced, Party, Club, Rock, Chill, Romantic, Neon, Fire, Ocean, Forest, plus a **Yours** slot you define in `presets.py`. One click, applies instantly. |
| 🎚 **13 tuning knobs** | Colour range, speed, richness, beat sensitivity, attack/release, brightness floor, sync timing and more. Tune globally or **per song**. |
| 🚀 **Runs in the background** | A systemd user service that starts at login and restarts itself if it ever crashes. Open the app from your app menu like any other program. |
| 🔒 **Private by design** | Everything stays on your machine. Only band-loudness numbers are saved, never the audio. |

## 📸 Tour

### Your song library
<img src="docs/screenshots/songs.png" alt="Songs tab with per-song preset and sliders" width="900">

Every learned song shows how much of it is known and how often you've played it. Search, sort by recent / most played / best learned, give any song its own preset or tweaks, or forget it to learn it again.

### Tune everything
<img src="docs/screenshots/tune.png" alt="Tune tab" width="900">

Each slider shows the value in effect and a **reset** link appears once you've changed it. "Reset to preset" clears all your tweaks.

### Manual colours and white light
<img src="docs/screenshots/manual.png" alt="Manual tab" width="900">

### Settings and activity log
<img src="docs/screenshots/settings.png" alt="Settings tab" width="900">

Choose what the bulb does when the music stops (white / off / stay as it is), restrict to one player such as Spotify, and set the bulb's IP.

## 🧰 Requirements

- **Linux with PipeWire** (the default on Ubuntu 22.10+). Audio is captured from the speaker output with `pw-record`.
- A **media player that supports MPRIS** (Spotify, VLC, Firefox, Chrome and most others do). It tells the app which song is playing and where you are in it.
- **Python 3.10+**
- A **Tuya-based Wi-Fi bulb** (Wipro, Syska, Havells Smart, Philips-white-label...) that speaks the Tuya **v3.5** local protocol, paired with the **Smart Life** app.
- The app opens in its own window using GTK and WebKit (`sudo apt install python3-gi gir1.2-webkit2-4.1`, usually already present). Without them it opens in Chrome/Chromium app mode, or your default browser.

> Tested with a Wipro 9 W B22 Wi-Fi LED bulb. Other Tuya bulbs usually work, but datapoint numbers can differ (see *Other bulbs*).

## 🚀 Setup

### 1. Get the code and install dependencies

```bash
git clone <your-repo-url> wipro-lights
cd wipro-lights
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

### 2. Get your bulb's local key (one time)

Tuya devices are controlled locally with a per-device key. You get it once from the free Tuya developer portal:

1. Pair the bulb in the **Smart Life** app.
2. Create a free project at [iot.tuya.com](https://iot.tuya.com) (Cloud → Development), link your Smart Life account to it by scanning the QR code, and copy the project's **Access ID** and **Access Secret**.
3. Run TinyTuya's wizard, which writes `devices.json` for you:

   ```bash
   .venv/bin/python -m tinytuya wizard
   ```

4. Find the bulb's IP address on your network:

   ```bash
   .venv/bin/python -m tinytuya scan
   ```

   Give the bulb a **fixed IP in your router** (DHCP reservation) so it never changes.

See [`devices.example.json`](devices.example.json) for the shape of the file.

> ⚠️ `devices.json` contains your bulb's secret key. It is in `.gitignore`. **Never commit it.**

### 3. Install the app

```bash
./lights install
```

This sets up a background service that starts at login, adds **Wipro Lights** to your app menu with its own icon, and starts everything now. Then open the app from the menu, or:

```bash
./lights ui
```

In **Settings → Bulb address**, enter your bulb's IP and press *Save*.

Optional: put the launcher on your PATH so `lights` works anywhere:

```bash
ln -s "$PWD/lights" ~/.local/bin/lights
```

## 🎵 Using it

1. Just play music. It is learned in the background whatever the bulb is doing (switch this off under *Settings → Background learning*).
2. Set the mode to **Auto** when you want a light show. On a new song the tag says **Learning** and the bulb follows the music live.
3. Play a song it already knows, and the tag says **Replaying saved lights**. The lights are now perfectly timed.
4. Pause, and the bulb goes back to white (or off, your choice).

### Modes

| Mode | What it does |
|---|---|
| **Auto** | Syncs to the music, using the saved data for songs it knows so they're perfectly timed. |
| **Live** | Reacts to the sound as it happens, ignoring saved data. |
| **Colour** | One steady colour you pick in the *Manual* tab. |
| **White** | Plain white light with your warm/cool and brightness setting. |
| **Off** | Bulb off. |

### How the layers combine

```
built-in defaults  <  global preset  <  your global tweaks  <  a song's preset  <  a song's tweaks
```

Pick *Party* for everything, then give one slow song *Chill*. Set a favourite's *Sync nudge* if the lights feel a hair early or late.

## ⌨️ Command line (optional)

Everything is in the UI, but there are shortcuts:

```text
lights ui                  open the app window
lights install | uninstall set up / remove the background service and menu icon
lights start | stop | restart | status | logs
lights on | off | white    quick control
lights color <name>        red green blue purple pink orange yellow cyan
lights preset <name>       party club rock chill romantic neon fire ocean forest balanced
lights mode <name>         auto live static white off
lights learn on | off      background learning
lights now                 what's playing and how much of it is learned
lights tracks              list learned songs
lights set <song> hue_min=0 hue_max=60 preset=fire    tweak one song  (reset = clear)
lights forget <song>       delete a song's data so it is learned again
lights run                 run the service in the foreground (debugging)
```

## 🔬 How it works

```
 audio playing ──► PipeWire monitor ──► 32 ms FFT frames ──► bass / mid / treble levels
                                                                  │
 Spotify / VLC ──► MPRIS (title, position) ──► song identity ─────┤
                                                                  ▼
            first play: record levels by song position ◄── learn ─┤
            later plays: read levels AHEAD of the playhead ◄─ replay
                                                                  ▼
                              colour mapping (preset + tweaks) ──► Tuya local protocol ──► 💡
```

- **Why replay is better than live:** a live analyser can only react to sound that already happened, and Wi-Fi adds more delay on top. A saved song can be read slightly *into the future*, so commands arrive when the beat does.
- **Self-healing connection:** Tuya bulbs answer every command; if those replies pile up unread the connection jams. The app drains replies, sends keep-alives, and reconnects automatically if the bulb goes quiet.
- **One owner for the bulb:** the bulb allows a single local connection, so the background service owns it and the UI and CLI talk to the service.

### The song library

All songs live in one SQLite file, `library.db`:

| Table | One row per song, holding |
|---|---|
| `songs` | artist, title, length, how much is learned, your per-song settings, play count, first and last heard |
| `frames` | the compressed loudness data: 3 bytes (bass, mid, treble) per 32 ms, plus a "heard this part" bit |

- A song is matched by artist + title with a 2-second tolerance on length, so slightly different reports of one song don't create duplicates.
- An entry is only created after 10 seconds have been heard, so skips and player glitches leave nothing behind.
- Near-silence is never learned, so a muted laptop can't overwrite a song with nothing.
- With *Music source* set to one player (e.g. Spotify), only that app's audio is recorded, so videos and notifications can't get mixed into a song. With *Any player*, the whole speaker output is recorded.
- A typical 4-minute song takes about 20 KB: a thousand songs is around 20 MB.
- Older `tracks/*.json` files are imported automatically the first time, and left in place as a backup.

### Project layout

```text
service.py     background process: engine + web UI + local API (127.0.0.1:8765)
autolight.py   the engine: MPRIS, audio capture, learn / replay
library.py     the song library (SQLite)
music.py       audio -> colour mapping and the default knob values
presets.py     the genre presets and the list of tuning knobs (the UI is generated from this)
config.py      persistent settings and the layering of presets / tweaks
bulb.py        Tuya connection with self-healing and keep-alive
window.py      the app's own window (GTK + WebKit)
lights.py      command line + installer       lights   launcher script
ui/            index.html (the whole front end) and icon.svg
library.db     your learned songs (created at runtime, git-ignored)
```

## 🔐 Security notes

- The UI and API listen on **127.0.0.1 only**. Changes need a custom header and a matching `Host`, so other websites you visit can't control your bulb.
- `devices.json` (the bulb key), `config.json` and `library.db` are git-ignored. If you ever published your Tuya **Access Secret**, regenerate it in the Tuya console.

## 🧩 Other bulbs

The colour datapoint (`24`, a 12-character hex string `HHHHSSSSVVVV`), mode (`21`), power (`20`), brightness (`22`) and temperature (`23`) are for the Wipro B22 firmware. A different bulb may use other numbers or the older `colour_data` (dp 5). Check yours with `.venv/bin/python -m tinytuya wizard` output (`mapping` in `devices.json`) and adjust `bulb.py`.

## 🛠 Troubleshooting

| Problem | Try |
|---|---|
| UI says **Bulb not answering** | Routers can give the bulb a new address: find it with `.venv/bin/python -m tinytuya scan` and enter it in *Settings*. Otherwise make sure the bulb is on Wi-Fi, and close the Smart Life app (some bulbs allow only one connection). Then `lights logs`. |
| Lights don't react | Play something. The tag should say *Live sync* or *Learning*. Check `pw-record --help` works and the volume isn't muted. |
| Lights feel late / early | Tune → *Sync nudge* (raise if late). Per song: Songs → open the song. |
| It follows the wrong player | Settings → *Music source*. |
| Start over for one song | Songs → *Forget song*. |
| See what the service is doing | `lights logs` or the *Settings → Activity* panel. |

## Uninstall

```bash
./lights uninstall
```

Removes the service and menu icon. Your songs and settings stay in the folder until you delete it.
