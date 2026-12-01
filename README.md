# Bazzite Sensor Panel

A full-screen hardware monitor for a small secondary display (a 1280×400 HDMI "sensor panel") on Bazzite / KDE Plasma 6 (Wayland).

![The gauges theme: RAM, CPU and GPU dials between two columns of tiles](docs/screenshots/gauges.png)

It shows:

- **CPU**: average clock speed (with peak core) and Tctl temperature (`k10temp`)
- **GPU**: shader clock speed (with load %) and edge temperature (with junction hotspot). It picks the discrete amdgpu card over the iGPU automatically.
- **RAM**: used / total and percentage
- **Now playing**: album art, title, artist, album and progress for anything publishing MPRIS (YouTube Music in Chrome/Firefox, AudioTube, etc.). It appears automatically while music plays.

The layout adapts to landscape or portrait. When music plays, the sensors shrink into a compact column.

## How it works

| Piece | Path in repo | Installed to |
|---|---|---|
| Sensor + MPRIS server (Python stdlib only, `127.0.0.1:8765`) | `panel/server.py` | `~/.local/share/sensor-panel/` |
| Panel page (polls `/api` every second) | `panel/panel.html` | `~/.local/share/sensor-panel/` |
| Theme stylesheets (`synthwave`, `gauges`, `cyber`, `classic`) and bundled fonts | `panel/themes/` | `~/.local/share/sensor-panel/themes/` |
| Launcher (starts server, opens a dedicated Chrome app window) | `panel/launch.sh` | `~/.local/share/sensor-panel/` |
| KWin window rule (pins the window over the panel, never takes focus) | `kwin/sensorpanel.kwinrule` | `~/.config/kwinrulesrc` |
| KWin script: make the main monitor active at login and move stray windows off the panel for 2 min | `kwin/primary-screen-at-login/` | `~/.local/share/kwin/scripts/` |
| Game Mode: prefer DP outputs so gamescope never switches to the panel | `gamescope/gamescope-session-plus.conf` | `~/.config/environment.d/` |

`install.sh` also adds a **Sensor Panel** entry to the app menu and to autostart.

Notes:

- **Album art from Flatpak browsers:** these report art as `file:///tmp/...` inside their sandbox. The server resolves it via `/run/user/<uid>/.flatpak/<app>/tmp/`.
- **Window matching:** Flatpak Chrome gives every window the class `com.google.Chrome`, so the KWin rule and script recognise the panel by its title `SensorPanel` (the `<title>` in `panel.html`). Keep the two in sync.
- **Watchdog:** if the panel page stops polling for 60 s (e.g. Chrome's renderer died) while the panel window is still open, the server restarts it.
- **Health check:** `curl -s http://127.0.0.1:8765/health` reports how long ago the panel last polled.
- **Claude column (gauges theme):** while Claude is working, the right-hand tiles show the model and project, your 5-hour and weekly plan limits with reset times, and output tokens today. It switches back two minutes after activity stops.
  - *Activity on this PC* comes from Claude Code's session logs in `~/.claude/projects/` (the CLI and the desktop app's Code tab both write them).
  - *Limits* come from `https://api.anthropic.com/api/oauth/usage`, the endpoint Claude Code's `/usage` reads. It is not a public API and may change. The server reads the login token from `~/.claude/.credentials.json` on each poll (every 1–3 minutes), never refreshes it and never sends it to the page. If you haven't used Claude Code for a few hours the token expires and the limits stay at their last values until you next use it.
  - *Other devices* on the same account count towards the same limits. When the 5-hour limit rises with nothing running here, the column shows "Remote". That only reacts once a whole percent has been used, so it lags.
- **Game Mode:** gamescope only drives one output, so the panel is blank there. It works in Desktop Mode.

## Requirements

- Bazzite (or another KDE Plasma 6 Wayland desktop) with `python3`, `curl`, `busctl`, `kwriteconfig6`
- Google Chrome Flatpak (`com.google.Chrome`)
- AMD CPU/GPU sensors (`k10temp`, `amdgpu`); `coretemp` is used as a CPU fallback

## Install

```bash
./install.sh
~/.local/share/sensor-panel/launch.sh
```

## Themes

The panel ships with four looks, which share the same page and script:

- **`synthwave`** (default): "Nightdrive", a sleek neon purple and blue dashboard on an 80s horizon grid. See [DESIGN-synthwave.md](DESIGN-synthwave.md). Its fonts (Oxanium, Michroma; SIL OFL) are bundled in `panel/themes/fonts/`.
- **`gauges`**: an instrument cluster in blue, violet and magenta. Three dials (RAM, CPU, GPU) sit between two columns of tiles. The CPU and GPU dials are rev counters: the needle and lit ring follow the clock speed, the inner ring and bottom readout show load, and the centre shows temperature. The tiles show SSD temperature, CPU and GPU power, peak core clock, GPU hotspot and voltage (with a minute of history), the time and network speed. Readings the machine doesn't expose show "–". While Claude is working, a Claude column replaces the right-hand tiles (see below).
- **`cyber`**: the "Cyberpunk Bazzite" design in [DESIGN.md](DESIGN.md).
- **`classic`**: the original blue/red/purple cards. `panel/themes/classic.css` is the original stylesheet, unchanged.

To switch, write the theme name to `~/.config/sensor-panel/theme`, close the panel window, and start it again:

```bash
mkdir -p ~/.config/sensor-panel && echo cyber > ~/.config/sensor-panel/theme
~/.local/share/sensor-panel/launch.sh
```

Delete that file (or write `synthwave`) to go back to the default. `SENSOR_PANEL_THEME=classic` works too for a one-off launch. The git tag `classic-design` marks the last commit before themes existed.

### Screenshots

These were taken at the panel's real size (1280×400) with sample readings, not a live machine.

**`gauges`**, idle, then with the Claude column (Claude working on this PC):

![gauges theme, idle](docs/screenshots/gauges.png)
![gauges theme with the Claude column: model, project, 5-hour and weekly limits, output tokens](docs/screenshots/gauges-claude.png)

**`gauges`** under load, with Claude running on another device and the 5-hour limit at 92%. Readings in the red zone turn the dial rings magenta and hot values red:

![gauges theme under load with the Claude column in its remote state](docs/screenshots/gauges-claude-remote.png)

**`gauges`** while music plays (now playing takes the left column):

![gauges theme with now playing in the left column](docs/screenshots/gauges-music.png)

**`gauges`** in portrait (800×1200), with music and Claude:

<img src="docs/screenshots/gauges-portrait.png" alt="gauges theme in portrait" width="400">

**`synthwave`**, idle and with music:

![synthwave theme, idle](docs/screenshots/synthwave.png)
![synthwave theme with now playing](docs/screenshots/synthwave-music.png)

**`cyber`**, idle and with music:

![cyber theme, idle](docs/screenshots/cyber.png)
![cyber theme with now playing](docs/screenshots/cyber-music.png)

**`classic`**, idle and with music:

![classic theme, idle](docs/screenshots/classic.png)
![classic theme with now playing](docs/screenshots/classic-music.png)

## Adapting to your setup

These values are specific to the original machine (3440×1440 main monitor on `DP-2`, panel on `HDMI-A-1` rotated to 1280×400 and placed to its right):

- `kwin/sensorpanel.kwinrule`: `position` / `size` must match the panel's place in System Settings → Display & Monitor
- `kwin/primary-screen-at-login/contents/code/main.js`: `PRIMARY` connector name
- `gamescope/gamescope-session-plus.conf`: output preference order

Find connector names with:

```bash
for p in /sys/class/drm/card*-*; do echo "$(basename $p) $(cat $p/status)"; done
```

## Uninstall

```bash
rm -rf ~/.local/share/sensor-panel ~/.local/share/kwin/scripts/primary-screen-at-login
rm ~/.local/share/applications/sensor-panel.desktop ~/.config/autostart/sensor-panel.desktop ~/.config/environment.d/gamescope-session-plus.conf
```

Then remove the "Sensor Panel on secondary display" rule in System Settings → Window Management → Window Rules.
