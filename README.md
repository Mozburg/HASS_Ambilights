# HASS Ambilights

**Version 2.17.1** · [changelog](CHANGELOG.md) · [semantic versioning](https://semver.org)

Mirror what's on your screen onto Home Assistant lights — Ambilight style — with a
web UI for every knob, and a colour pipeline that actually matches the panel.

![settings UI](docs/ui.png)

- **Any grid of zones** — 3×3 by default, up to 8×8: give each light any subset of the
  screen regions (`1,4,7` = left column, `5` = centre only, `all` = the whole screen).
- **Picks your lights for you** — the entity list comes from Home Assistant and is grouped
  by area, so a room's lights sit together.
- **Colour that matches** — chromaticity is computed in linear light and sent as
  `xy_color`, so the lamp reproduces it to within du'v' 0.0001 of what you measured.
- **Average or dominant** — mirror the whole region, the most prominent *coloured*
  cluster, or a blend of the two.
- **Right-size brightness** — true luminance, perceptual CIELAB L*, or the brightest
  channel; with a gamma curve and no hard clamps.
- **Cheap** — 6.6 ms/frame at 4K (~8 % of one core), and it idles down to 4 fps when
  the screen is static.
- **Fast** — new frames go out immediately, stale ones are dropped, and each cycle's
  lights are dispatched concurrently.
- **Radio-aware sending** — pacing, BUSY backoff, coordinator-stall hold-off, and a
  host-down circuit breaker. **Auto tune** measures your mesh — every light at once, the
  way a frame actually goes out — picks the pacing instead of you guessing it, and sets
  the capture rate to match what the radio accepted.

## Install

### Windows

Download `HassAmbilights-Setup-2.15.0.exe` from the [latest release](../../releases/latest)
and run it. It installs for the current user only — no admin prompt — into
`%LOCALAPPDATA%\Programs\HASS Ambilights`, adds a Start menu shortcut (and a desktop one if
you tick the box), and starts the app. It is unsigned, so Windows SmartScreen shows
"unknown publisher" the first time — *More info → Run anyway*.

The portable `HassAmbilights.exe` from the same release still works if you would rather not
install anything: same program, no shortcut, no uninstaller.

**First run is a wizard**, not the settings page: it asks for your Home Assistant address
and a long-lived access token, tests the connection, lists your lights, and writes the light
map from what you tick. It is also at <http://127.0.0.1:8000/welcome> afterwards, via
*Setup wizard* on the settings page.

**Updates.** The installed build watches GitHub releases — at startup and every six hours —
and what it does about a newer one is yours to decide (*Automatic updates* in the Server card,
or `UPDATE_MODE`):

| `UPDATE_MODE` | without asking you, the app… |
| --- | --- |
| `apply` | checks, downloads, verifies the SHA-256, installs and restarts |
| `download` | checks, downloads and verifies; waits for one click to install |
| `check` (default) | tells you in a banner; one click downloads and installs |
| `off` | does nothing at all — no checks, no banner |

Every mode uses the same rule for the bytes: the release's `SHA256SUMS.txt` must contain a
line for the file and the hash must match, or nothing is run. A failed check clears the
banner instead of leaving an update on offer that cannot be fetched, and an auto-install of
the same version is not retried for a day, so a broken installer cannot loop. Portable
copies and script checkouts are never updated in place — they get the release link.
`UPDATE_CHECK=0` from an older setup still means `off`.

- Settings live in `%APPDATA%\HassAmbilights`, logs in `%LOCALAPPDATA%\HassAmbilights\logs`.
- **Uninstalling is a clean reset.** It removes the program, both of those folders — the Home
  Assistant address and token, calibration, zones, light map, every setting, the logs — and the
  Start-with-Windows entry. The uninstaller asks before doing it, and says exactly which paths
  go. Silent uninstalls (`/VERYSILENT`) skip the prompt and delete anyway.
- **Start with Windows** (Server card, or the wizard's last step) adds a login entry that
  launches it in the tray; the tray has *Open settings* and *Quit*.
- Only one copy runs at a time — launching again focuses the running one, and a busy port
  picks the next free one.
- Closing the window hides it to the tray and mirroring carries on; turn off *Close to tray*
  in the Server card if you would rather closing quit the app.
- Build both yourself with `powershell -ExecutionPolicy Bypass -File packaging\build.ps1`
  (needs [Inno Setup 6.3+](https://jrsoftware.org/isdl.php)); `dist\` ends up with the exe, the
  installer and `SHA256SUMS.txt`.

### Script

One file, one command. Download `hass_ambilights.py` and run it:

```bash
python hass_ambilights.py
```

The first run creates `.venv` beside the script, installs what it needs (fastapi,
uvicorn, mss, pillow, numpy, requests), and starts. It then opens
<http://127.0.0.1:8000/> so you can paste your Home Assistant URL and a
**long-lived access token** (profile → *Security* → *Long-lived access tokens*) into the
**Home Assistant** card — no environment variables, no config file, nothing else to
install. An environment that already has those packages is used as-is, so a venv you
manage yourself works too.

The settings page is embedded in the script, so a single copied file is a complete
install. Nothing needs a network round trip except the packages on first run.

Subsequent runs start in about a second — the install is skipped once `.venv` is
populated.

Settings saved in the UI go to `config.json` next to the script and are applied live.
That file outranks the environment — quietly, which is worth knowing if you set a value
in both places. The token is kept out of it, in `secrets.json` (0600).

Prefer environment variables? They still work, and `config.json` beats them:

```bash
export HA_URL=http://192.168.1.10:8123
export HA_TOKEN=eyJ...
export LIGHT_MAP="light.left_lamp=1,4,7; light.right_lamp=3,6,9"
python hass_ambilights.py
```

```powershell
# PowerShell
$env:HA_URL="http://192.168.1.10:8123"; $env:HA_TOKEN="..."; python hass_ambilights.py
```

Run it on the machine whose screen you want to mirror — `mss` needs a display, so a
headless NAS can't capture. It logs a clear message and keeps serving the UI if it
can't see one.

Command line: `--window` (native window), `--tray` (tray icon only), `--server` (serve
only, no window or tray — services and CI), `--calibrate`, `--no-browser`, `--version`.

## The settings UI

`GET /` serves the UI that is embedded in `hass_ambilights.py` — no build step, no
separate asset, no dependencies beyond the app itself.

- **Settings**, grouped (Colour · Brightness · Capture · Sending), each with a slider or
  select and a one-line explanation. Fields that need a restart are tagged `restart`.
- **Lights**: a row per light, picked from your Home Assistant's own light entities
  (`GET /api/lights`) rather than typed — friendly name, entity id, and `(no colour)`
  marked on the ones that can't do hue. **↻ From Home Assistant** reloads the list;
  typing by hand is still possible when the instance can't be reached. Each row has its
  own 3×3 zone picker, and zones are serialised back into `LIGHT_MAP`.
- **Edits are live, saving is explicit.** Every change is applied to the running
  process about a third of a second later (`POST /api/config` with `persist: false`),
  so you tune against real light output; nothing reaches `config.json` until
  **Save & apply**. The header badge means "running differs from the file", and it
  survives a page reload — reopen the page with unsaved changes and the badge is
  still there. **Revert** puts the file's values back into the process, **Reset to
  defaults** rewrites `config.json`. The Home Assistant URL and token are the
  exception: they apply on Save, so typing them can't reconnect mid-keystroke.
- **Advanced sections.** Each card keeps its everyday knobs out and collapses the
  rest behind **Advanced** (payload colour space, hue bins, pacing, breaker tuning…),
  remembering whether you had it open. Settings a mode doesn't use are hidden rather
  than disabled: the saturation controls appear only when boost is on, and the
  dominant-mode knobs only in dominant mode.
- **Live panel**: a row per light showing its current colour chip, hex, brightness and
  counters; a nine-cell strip of the zone colours (outlined cells are the ones in use).
  Both are the *payload* colour, not the raw screen average — the same transform that
  builds the service call, dimmed to the brightness being sent, so what you see is what
  the bulb gets;
  and posts/sec, frame age, prep time, cycle time, pace/transition, busy · stalls ·
  timeouts, idle state, and the last calibration result.
- **Calibrate…** runs the twelve-colour accuracy check against the first light from the
  browser, flashes it for ~7 s, restores it, and reports worst du'v' and dE76.

## Lights and zones

The screen is split into nine zones, numbered in reading order:

```
1 2 3
4 5 6
7 8 9
```

Set them in the UI, or in `config.json` / env:

```
LIGHT_MAP="light.left_lamp=1,4,7; light.center_lamp=2,5,8; light.right_lamp=3,6,9"
```

Lights that end up with identical colour and brightness are sent in a single service
call, so the Zigbee radio isn't asked to do the same work twice. Only the rectangle
covered by the zones in use is captured at all.

**Monitor** (Capture card, restart to apply) is a list of what the machine actually
has: `0` combines every monitor onto one canvas, `1` is the primary, `2+` are the rest,
each labelled with its resolution and position. Multi-monitor setups no longer have to
guess which index is the screen they're looking at.

## White frames use the bulb's own white

Most bulbs have a dedicated warm/cool LED pair for white, and a separate RGB set for
colour. Asking for *white* in `xy` often engages the RGB mixing, which is dimmer and less
accurate than the white channel the bulb was built around. So neutral frames are sent as
`color_temp_kelvin` instead, and coloured frames stay on `xy`:

- **Neutral** means within duv 0.006 of the Planckian locus — a green or pink tint is not
  a colour temperature and stays on `xy`. Warm whites (2700 K) qualify just as much as
  daylight ones: distance from D65 is *not* the test, tint is.
- The kelvin is clamped to the bulb's own `min/max_color_temp_kelvin`; out of range means
  `xy`, which can render the extremes a colour temperature cannot.
- **Hysteresis**: three consecutive neutral frames and 0.5 s before switching to kelvin;
  a clearly coloured frame leaves it immediately. Otherwise a pale scene toggles the radio
  between two colour modes every frame.
- The calibration **warmth** slider applies here, as a kelvin shift — and *only* here. It
  never tints a coloured frame, which is what you want: white is corrected on the white
  channel, colour is corrected in xy.
- `WHITE_MODE` (Advanced → Sending) is `auto` (default), `color_temp` (neutral frames
  only) or `xy` (never, the old behaviour).

`GET /api/lights` reports `white_channel` per light, and `/health` counts `cct_posts` so
you can see the split for yourself. Nothing here assumes a particular bulb: if a light
reports `color_temp` and its kelvin bounds, it gets the kelvin path; if it reports neither,
it stays on `xy`, which every light supports.

## Calibrating to your own eyes

Calibration corrects the three things that actually limit a lamp in an ambilight, and skips
the one people cannot judge. **Hue and saturation are never calibrated** — the screen already
says what colour the frame is, and "rotate this red by eight degrees" is not something a
person can eyeball.

Press **Calibrate…** and you get six steps per light, one slider at a time:

| step | what you match | what it sets |
|---|---|---|
| black | as dim as the lamp goes without switching off | the floor of the level curve |
| grey | a mid-grey page — neither glowing nor muddy | the middle of the curve |
| white | a white page, then the white **temperature** | the top of the curve, and the lamp's white point |
| red | brightness only, to look as bright as green and blue will | how hard red may be driven |
| green | same apparent brightness | ... green's ceiling |
| blue | same apparent brightness | ... blue's ceiling |

Why those three: a bulb's **level response** is not the gamma curve of a monitor, its
**white** often leans warm or cool, and its **maximum output varies by colour** — red at full
power can be half the apparent brightness of green at full power.

**The three primaries are compared to white**, not to the patch, because "as bright as the
white page" is the judgement a person can actually make. The curve already lands on the white
you chose, so that white value is the reference and each colour is stored as a fraction of it
— `red 200` against `white 240` is stored as `0.83`, and a colour you judged *brighter* than
white is stored above `1.0` and simply clamps at the lamp's maximum. Nothing is scaled to the
strongest colour: what you set is what gets sent, at every level.

**It runs per light**, because two lamps of the same model are not the same lamp: press
Calibrate once and the panel walks every mapped light (`light 2 of 3`), soloing each one —
the rest are switched off while you match, and everything is restored when you finish. Each
light keeps its own points; **Clear** on the Calibration card forgets one.

**Two flows, because they are different judgements:** *Calibrate brightness…* walks black,
grey and white (plus the white temperature); *Calibrate colour…* walks red, green and blue.
Neither makes you redo the other.

Anything uncalibrated uses the **identity curve** — black `0`, mid grey `128`, white `255` —
so the program works before you calibrate anything. There is no brightness gamma any more:
three measured points say more than one exponent, and the defaults are already a sane
response.

`SATURATION_BOOST` and `BRIGHTNESS_FROM` sit under **Advanced** in the same card. `--calibrate` on the command line still runs the old twelve-colour accuracy sweep.

## The colour knobs

| setting | what it does |
|---|---|
| `COLOUR_BLEND` | one slider: **0 = mean**, **1 = dominant**, anything between is a blend of the two (default 0.5). Blended in u'v', which is why the midpoint stays a real colour rather than a muddy average |
| `BRIGHTNESS_FOLLOW_COLOUR` | on (default): brightness blends exactly the way the colour does. Off: use `BRIGHTNESS_BLEND` |
| `BRIGHTNESS_BLEND` | 0 = the zone's average luminance, 1 = the dominant cluster's own brightness |
| `CHROMA_FLOOR` | how colourful a cell must be to vote at all — this is what makes white pages and grey UI stop washing the colour out (default du'v' 0.010) |
| `HUE_BINS` | dominant mode's hue resolution: 24 = 15° buckets, and the winner is averaged with its two neighbours. Lower merges two similar hues into one steady colour; higher separates them but can flicker between neighbours (default 24) |
| `SEND_BRIGHTNESS` | off leaves the lamp's level alone; sits directly above the follow flag |
| `WHITE_MODE` | `auto` sends neutral frames as colour temperature (the bulb's white LEDs), `xy` keeps everything on chromaticity |
| `SATURATION_BOOST` | (Calibration card) off by default: sends the measured chromaticity untouched. On, it pushes chroma away from white as the frame brightens, capped and gamut-clamped |
| `BRIGHTNESS_FROM` | (Calibration card) `luminance` (physical), `lstar` (perceptual, default), `value` (brightest channel — hue has no effect) |
| `BRIGHTNESS_FROM` | which quantity feeds the brightness curve |
| `SEND_MODE` | `xy` (default, precise) or legacy `rgb` |
| `ZONE_ROWS`, `ZONE_COLS` | how many zones the screen is split into (default 3 × 3). Up to 8 × 8, so a wide desk can be 5 × 3 and a wall of spotlights 4 × 4. Zones are numbered in reading order; shrinking the grid is refused while a light's mapping still uses a zone that no longer exists |

Rule of thumb: a white page holding one vivid photo is a pale wash at `COLOUR_BLEND` 0
and the photo's colour at 1; 0.5 keeps some of the page in the mix. Leave
`BRIGHTNESS_FOLLOW_COLOUR` on unless you want a bright object on a dark page to light the
room without also pulling the colour toward mean — that is what turning it off is for.

`COLOR_ALGO`, `DOMINANT_MIX` and `DOMINANT_LUMINANCE` still work if you have them in an
old config or a script: they are folded into the sliders on load (`mean` → 0, `dominant`
→ 1) and hidden from the page.

## "Failed to load Python DLL"

The **portable** single-file exe unpacks its runtime (`python312.dll` and friends) to
`%TEMP%\_MEIxxxxxx` on every start. If something interferes with that — antivirus quarantine,
an over-zealous endpoint agent, Controlled Folder Access, a full or non-writable temp folder —
Python never starts and Windows reports:

```
Failed to load Python DLL ... python312.dll
LoadLibrary: The specified module could not be found.
```

The program cannot catch this: it happens in the bootloader, before any of its code runs.

The **installed** app does not do this. Since 2.15.4 the installer ships a one-folder build, so
the runtime sits next to the exe in `%LOCALAPPDATA%\Programs\HASS Ambilights\_internal\` and
nothing is extracted. If you see this error, install with the setup exe rather than running the
portable exe; if you need the portable one, add an exclusion for `%TEMP%` in your antivirus.

## Update notifications

`UPDATE_MODE` decides what happens when a newer release exists: `check` (default) tells you and
leaves the download to you, `download` fetches and verifies the installer, `apply` installs it
by itself, `off` says nothing. In `check` and `download` the notification appears in three
places — a tray balloon (once per version), a banner and toast in the settings page, and an
`update available: …` line in the log — because the app normally runs with its window hidden.

The check runs eight seconds after start-up, again two and fifteen minutes later, then every
`UPDATE_INTERVAL_HOURS` (6 by default); opening the settings page refreshes an answer older
than five minutes. `GET /api/update` returns the state and `GET /api/update?refresh=1` forces a
fresh look.

## Brightness profiles

Brightness has two halves. **Per light**, calibration stores a **floor** and a **ceiling** —
the brightness range that light is allowed to use, the full range (0 and 255) by default. Each
light is then kept inside its own range, so a lamp that buzzes at the bottom or blows out at the
top is bounded without touching any other light.

**Globally**, `BRIGHTNESS_PROFILE` sets the curve from a frame's brightness to how much of that
range is used:

| profile | curve |
|---|---|
| `perceptual` (default) | CIELAB L* response — the same curve the program always used |
| `linear` | physical luminance |
| `gamma` | the source channel raised to `BRIGHTNESS_GAMMA` |
| `smooth` | an S-curve (smoothstep), a gentler toe and shoulder |

`BRIGHTNESS_GAMMA` is the slider for the `gamma` profile: 1.0 is the identity, above 1 dims the
midtones, below 1 lifts them. The curve is applied *before* the per-light range:

```
brightness = floor + (ceiling - floor) * profile_curve(frame) * colour_cap
```

with `BRIGHTNESS_FROM` (lstar, luminance or value) still choosing the input channel. Calibrations
saved before 2.17 stored three points (black, grey, white); on load, black becomes the floor and
white becomes the ceiling.

## Primary monitor

`MONITOR_PRIMARY` captures the display Windows marks as primary regardless of its index in
the monitor list — the one whose rectangle contains the desktop origin. Turn it on when
displays are reordered, hot-plugged or mirrored and the capture keeps landing on the wrong
screen. It overrides the Monitor picker and applies as soon as it is saved.

## Pausing

**Pause lights** in the settings header stops everything being sent to Home Assistant. The
screen is still measured, so the preview and the panel keep updating and you can see what the
program *would* send; nothing reaches the bulbs. **Resume lights** puts it back, and the first
frame after resuming is always sent — resuming clears each light's dedupe state, so a lamp
cannot be left on a stale colour because the picture had not changed.

The same control is `POST /api/pause` with `{"paused": true}` or `{"paused": false}`;
`GET /api/pause` reports the state and how long it has been paused, and `GET /health` carries
`paused`.

## Diagnostics

`GET /api/diagnostics` — or the **Diagnostics** button on the settings page, which copies it —
returns one report: per light the sends in the last ten seconds, the send rate, the median gap
between sends, how many times the colour mode changed, and an estimated **noise level** (the
mean frame-to-frame change of the measurement, in 0/255 counts). A small noise figure with a
high send rate means a still picture is being churned; a large one means the picture really is
moving and the lamp is following it. The report also carries the last 120 send decisions with
the reason for each, the settings without secrets, the health counters, and the tail of the log.

The log itself is `ambilights.log` beside your `config.json` (written by a script run as well
as the packaged app, rotating at 1 MB with three backups), and every five seconds each light
logs one line: `N send(s)/5s, noise X counts, modes …`.

## Credentials and exposure

`HA_URL` and `HA_TOKEN` are ordinary settings: editable in the UI, and the token is the
only value that never comes back over the wire. It is stored in `secrets.json`
(`chmod 600`, gitignored) rather than `config.json`, reported to the browser only as
`<set>`/`<unset>`, and masked out of save responses. Leave the field blank to keep the
saved token, or press **Clear** to remove it.

The UI itself has no authentication, so it listens on **`127.0.0.1:8000` by default** —
this machine only. `BIND_HOST` and `BIND_PORT` (Server card) change that, and saving either
restarts the app so the change actually takes effect — the page follows it to the new port.
Set `BIND_HOST=0.0.0.0` to reach the UI from another device, and only on a
network you trust, since anyone who can reach that port can change settings, read the
light mapping, and trigger a calibration flash. The bundled systemd unit sets
`BIND_HOST=0.0.0.0` explicitly — comment that line out to keep it local. Put it behind
your reverse proxy's auth if it needs to be reachable from outside.

`config.json` outranks the environment, `BIND_*` included — once the file has a value,
the environment variable for that setting is ignored.

## Endpoints

| path | purpose |
|---|---|
| `GET /` | settings UI |
| `GET /api/config` | current settings + metadata + light list |
| `POST /api/config` | validate and apply (`{"settings":{...}}`, or `{"reset":true}`); `"persist": false` applies without writing `config.json`. Values are type- and range-checked: a null, a bool where a number belongs, `inf`, an unknown enum or an out-of-range number is a `400` naming the setting, and nothing is applied |
| `GET /api/lights` | light entities from HA for the picker (30 s cache, `?refresh=1` to bypass) |
| `GET /api/monitors` | monitors mss can capture, for the Monitor picker (0 = all combined) |
| `POST /api/test-connection` | probe HA with the saved or just-typed URL + token |
| `GET /api/calibration` | every light's stored points (black/grey/white, white temperature, colour factors), plus both flows and their defaults |
| `POST /api/calibration` | `start` (solo a light), `apply` (send one frame with live offsets), `commit`, `clear`, `end` (restore the others) |
| `POST /api/calibrate` | run the accuracy check in the background (`409` if one is already running) |
| `GET /api/pause` | whether sending is paused, and for how long |
| `POST /api/pause` | `{"paused": true}` stops sending to HA without stopping capture; `false` resumes and forces the next frame out |
| `GET /api/diagnostics` | send rates, mode changes, per-light noise estimate, the last 120 send decisions, settings without secrets, and the log tail |
| `GET /health` | `version` plus live stats: posts, frame age, cycle time, pace, busy/stalls/timeouts, per-light counters, calibration state, `paused` |
| `GET /regions` | the nine zone colours for the current frame |
| `GET /raw_grid` | the 64×36 sample grid |

`python hass_ambilights.py --calibrate` pushes twelve test colours to one light,
measures the chromaticity it reports back (expect du'v' ≈ 0.0001 on a healthy
installation), and restores the previous state.

## Notes from real hardware

These cost the most time, so they're documented up front:

- **Send `xy_color`.** HA converts `rgb_color` with the Philips-Hue wide-gamut matrix
  and clips — measured drift up to du'v' 0.09, where 0.003 is one just-noticeable step.
- **Average in linear light**, not on gamma-encoded bytes: half white + half black is
  188, not 128.
- **Never call `mss`'s `shot.rgb`** — it's a 24 MB strided copy (44 ms/frame at 4K).
  Read the BGRA buffer as a numpy view and let PIL decode `BGRX`.
- **Clear `CAPTUREBLT` before grabbing.** mss always sets it, and at capture rates the
  flag makes the hardware cursor flicker and jump to the top-left corner in step with
  the loop on many Windows drivers ([python-mss #179](https://github.com/BoboTiG/python-mss/issues/179)).
  `disable_captureblt()` zeroes the constant before the first grab; layered overlays
  may then be missing from the mirrored image.
- **The device ack, not HTTP, is the latency.** Transport is ~4 ms; a single Zigbee
  spotlight takes ~121 ms per command while a group takes ~37 ms on a test ZHA mesh.
  Dispatch a cycle
  concurrently, and don't wait on each backoff.
- **A read timeout is not "HA down".** If the coordinator's serial link resets
  (`bellows … ERROR_EXCEEDED_MAXIMUM_ACK_TIMEOUT_COUNT` → `ControllerError:
  ApplicationController is not running`), commands hang while HA is perfectly
  healthy. The script treats that as a radio stall (drop the frame, back off,
  hold two seconds), not as an outage.
- **A `color_temp` change sent with `transition > 0` can be silently dropped** by a ZHA
  group, so restores are sent with `transition: 0` and verified.

## Versioning

`__version__` in `hass_ambilights.py` is the single source: it is printed by
`python hass_ambilights.py --version`, shown in the UI footer, and returned by
`GET /health` and `GET /api/config`, so you can tell which build is actually running.

MAJOR for changes that need you to do something (config or API), MINOR for new
capability, PATCH for fixes. Releases are git tags `vX.Y.Z` with a matching
`CHANGELOG.md` entry — the test suite fails if the changelog has no section for the
current version.

## Development

```bash
python tests/test_hass_ambilights.py      # 17 phases, fake screen + mock HA, no display needed
```

The suite also covers the installer and updater contract: the version comparison, the
release asset the updater picks, checksum parsing and refusal, the first-run predicate, and
that `packaging/hass-ambilights.iss`, the workflow and the updater still agree on names.
The Windows CI job goes further — it builds the installer, installs it silently, runs the
installed exe, uninstalls it and checks the user's settings survived.

The test suite covers the colour maths (white point, sRGB primaries, linear averaging),
zone splitting, per-light dedupe and rescue, stale-frame dropping, BUSY handling,
concurrent dispatch, the circuit breaker, capture cropping, dominant mode on letterboxed
frames, the settings API (credentials never echoed, secrets kept out of `config.json`,
loopback bind default), and that the embedded page is self-contained.

The UI is a string in `hass_ambilights.py` (`UI_HTML`), not a separate asset — keep it
that way, otherwise a copied file is no longer a working install.

`tools/live_probe.py` sends a synthetic frame through the real sender and prints post
rate, cycle time and per-light counters — useful when tuning against actual hardware.

## Licence

MIT.
