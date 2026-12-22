#!/usr/bin/env python3
"""HASS Ambilights - mirror chosen parts of the screen onto Home Assistant lights.

Zones: the screen is split into a 3x3 grid, numbered in reading order

     1 2 3
     4 5 6
     7 8 9

Each light gets its own zone list (1 to all 9), e.g.

     LIGHT_MAP="light.left_lamp=1,4,7; light.right_lamp=3,6,9"
     LIGHT_MAP="light.desk=all"              # everything
     LIGHT_MAP="light.a=5; light.b=1-3"      # centre only / whole top row

Lights that resolve to identical colour+brightness are sent in ONE service call
with an entity_id list, so the Zigbee radio isn't asked to do the same work twice.

Colour accuracy: chromaticity (xy) is sent directly, computed from a LINEAR-light
average with the sRGB D65 matrix - on a physical lamp the round trip lands within
about du'v' 0.0001 (0.003 ~= one just-noticeable step). Sending rgb_color instead
lets HA apply its Hue-wide-gamut matrix and drift by up to du'v' 0.09.

Colour modes: COLOR_ALGO=mean mirrors the average radiance of the chosen zones;
COLOR_ALGO=dominant (default) mirrors their most prominent COLOURED cluster, with
neutral/white cells ignored. DOMINANT_MIX blends the two in u'v'.

Brightness: mapped from screen relative luminance across the light's full
1-255 range with no clamps and no dead band (0 = off in HA, so 1 is the floor).

Speed/smoothness: capture and send are decoupled. The capture thread samples at
CAPTURE_FPS into a one-slot mailbox; a sender thread always posts the NEWEST
colour and drops stale frames. Posting is paced to what the Zigbee radio can
take (a few commands per second on a typical mesh) and backs off on "queue BUSY";
the lamp transition auto-tracks the achieved interval so ramps chain smoothly.

Install and run (one file, one command):
    python hass_ambilights.py

The first run creates .venv beside this file and installs the dependencies, then
serves the settings UI on http://127.0.0.1:8000 and opens it, where the Home
Assistant URL, token and lights can be entered. Nothing else needs configuring,
and an environment that already has the packages is used as-is.

Check accuracy on your hardware (12 test colours, restores the light):
    python hass_ambilights.py --calibrate

Endpoints: GET /  GET /api/config  GET /health  GET /regions  GET /raw_grid
"""


import argparse
import collections
import json
import logging
import logging.handlers
import math
import socket
from typing import Any
import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeout
import time
from collections import defaultdict
from contextlib import asynccontextmanager
from pathlib import Path

# --------------------------------------------------------- dependencies -----
# Running this file is the whole install: if the packages below are missing,
# create .venv next to this script, install them, and re-execute. An existing
# environment with the packages present is used as-is, and installing by hand
# still works (nothing here runs in that case).
REQUIRED_MODULES = ("fastapi", "uvicorn", "mss", "PIL", "numpy", "requests")
BOOTSTRAP_PACKAGES = ("fastapi", "uvicorn", "mss", "pillow", "numpy", "requests")


def _missing_modules() -> list:
    import importlib.util

    return [name for name in REQUIRED_MODULES if importlib.util.find_spec(name) is None]


def _requirements() -> tuple:
    """requirements.txt next to the script, else the embedded list."""
    req = Path(__file__).resolve().with_name("requirements.txt")
    try:
        lines = [line.split("#")[0].strip() for line in req.read_text(encoding="utf-8").splitlines()]
    except OSError:
        lines = []
    lines = [line for line in lines if line]
    return tuple(lines) if lines else BOOTSTRAP_PACKAGES


def _deps_import(python) -> bool:
    """Does that interpreter actually import everything? Cheap enough per run."""
    import subprocess

    try:
        result = subprocess.run([str(python), "-c",
                                 "import " + ", ".join(REQUIRED_MODULES)],
                                capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def _bootstrap_venv():
    """Create .venv beside this file, install the dependencies, return its python."""
    import subprocess
    import venv

    root = Path(__file__).resolve().parent
    venv_dir = root / ".venv"
    python = venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    packages = _requirements()

    marker = venv_dir / ".deps-ok"
    wanted = " ".join(packages)
    if python.exists() and marker.exists() and marker.read_text(encoding="utf-8").strip() == wanted \
            and _deps_import(python):
        return python                     # provisioned and actually importable
    if venv_dir.exists():
        # the marker said ready but the packages are not: an interrupted install
        # or a copied/restored directory. Start the environment again.
        print("%s is incomplete - rebuilding it" % venv_dir, flush=True)
        import shutil

        try:
            shutil.rmtree(venv_dir)
        except OSError as exc:
            raise SystemExit("cannot rebuild %s (%s).\nDelete that directory by hand "
                             "and re-run." % (venv_dir, exc))
    print("first run: creating %s" % venv_dir, flush=True)
    try:
        venv.EnvBuilder(with_pip=True, clear=False).create(str(venv_dir))
    except OSError as exc:
        raise SystemExit("cannot create %s: %s\nRun this from a directory you can write "
                         "to, or install the dependencies yourself and re-run."
                         % (venv_dir, exc))
    print("installing %s (once)" % ", ".join(packages), flush=True)
    try:
        subprocess.check_call([str(python), "-m", "pip", "install", "--quiet",
                               "--disable-pip-version-check", *packages])
    except (OSError, subprocess.CalledProcessError):
        raise SystemExit(
            "could not install the dependencies (see the message above).\n"
            "Check your network and requirements.txt, then run this again.\n"
            "To install by hand:\n    %s -m pip install %s"
            % (python, " ".join(packages)))
    marker.write_text(wanted + "\n", encoding="utf-8")
    return python


def _ensure_dependencies() -> None:
    missing = _missing_modules()
    if not missing or os.getenv("S2L_BOOTSTRAPPED"):
        return
    python = _bootstrap_venv()
    try:
        # hand over to the environment that now has everything
        os.execve(str(python), [str(python), str(Path(__file__).resolve()), *sys.argv[1:]],
                  {**os.environ, "S2L_BOOTSTRAPPED": "1"})
    except OSError as exc:
        raise SystemExit("could not re-launch under %s: %s\nRun: %s %s" % (
            python, exc, python, Path(__file__).resolve()))


if __name__ != "__main__":      # importing the module (tests, tools) never installs
    pass
else:
    _ensure_dependencies()


import numpy as np
import ipaddress
import re
import urllib.parse

import requests
import uvicorn
from fastapi import Body, FastAPI
from fastapi.responses import HTMLResponse, JSONResponse, Response
try:                       # mss >= 10: mss.mss is deprecated in favour of MSS
    from mss import MSS as mss
except ImportError:        # older releases only ship mss.mss
    from mss import mss
from PIL import Image

# ----------------------------------------------------------------- version ---
# Semantic versioning (https://semver.org): MAJOR.MINOR.PATCH
#   MAJOR - a change that needs the user to do something (config/API break)
#   MINOR - a new capability, backwards compatible
#   PATCH - a bug fix
# Bump this before tagging a release; CI checks the format and the CHANGELOG.
__version__ = "2.17.1"


# ---------------------------------------------------------------- config ----
def _env(name: str, default: str) -> str:
    return os.getenv(name, default).strip()


HA_URL = _env("HA_URL", "http://homeassistant.local:8123").rstrip("/")
if HA_URL.endswith("/api"):  # tolerate the old "http://host/api" style
    HA_URL = HA_URL[: -len("/api")]
HA_TOKEN = _env("HA_TOKEN", "")

# Default light when LIGHT_MAP is empty: the whole screen onto this entity.
LIGHT_ENTITY_ID = _env("LIGHT_ENTITY_ID", "light.desk_lights")
LIGHT_MAP = _env("LIGHT_MAP", "")

CAPTURE_FPS = float(_env("CAPTURE_FPS", "12"))
# The Zigbee mesh is the bottleneck, not the network: a ZHA group takes
# roughly five commands/sec before ZHA starts answering 500 "Failed to enqueue
# message: BUSY". Pacing below whatever your mesh sustains is what keeps the ramps
# smooth.
POST_INTERVAL_FLOOR = float(_env("POST_INTERVAL_FLOOR", "0.15"))
POST_INTERVAL_CEILING = float(_env("POST_INTERVAL_CEILING", "0.6"))
FIXED_POST_INTERVAL = float(_env("POST_INTERVAL", "0"))
# Issue each cycle's lights at once instead of awaiting each device ack in turn.
SEND_CONCURRENCY = _env("SEND_CONCURRENCY", "1") == "1"
# Circuit breaker: after N consecutive failures stop sending for a while instead
# of burning a request timeout on every frame.
FAIL_THRESHOLD = int(_env("FAIL_THRESHOLD", "3"))
FAIL_COOLDOWN = float(_env("FAIL_COOLDOWN", "10"))
# Per-command HTTP timeout. A ZHA service call answers only after the Zigbee
# exchange, so this doubles as "how long to wait for the radio".
REQUEST_TIMEOUT = float(_env("REQUEST_TIMEOUT", "3"))
# How long to hold off after the Zigbee controller reports a stall (bellows NCP
# reset, "ApplicationController is not running", device did not respond).
RADIO_PAUSE = float(_env("RADIO_PAUSE", "2.0"))

# "the radio is unhappy" is not one condition:
#   queue busy  = ZHA's outbound queue is full, the frame was dropped -> pace backoff
#   controller  = the coordinator/NCP is restarting, commands hang -> pace + hold off
QUEUE_BUSY_MARKERS = ("failed to enqueue", "enqueue message", "sl_status.busy")
STALL_MARKERS = (
    "applicationcontroller is not running",
    "device did not respond",
    "no aps ack",
    "ncp",
    "ash",
    "controllererror",
)


def is_queue_busy(text: str) -> bool:
    low = (text or "").lower()
    return any(marker in low for marker in QUEUE_BUSY_MARKERS)


def is_radio_stall(text: str) -> bool:
    low = (text or "").lower()
    return any(marker in low for marker in STALL_MARKERS)


# "auto" = transition follows the measured post interval; a number pins it (s).
TRANSITION = _env("TRANSITION", "auto")
MIN_TRANSITION = float(_env("MIN_TRANSITION", "0.12"))
MAX_TRANSITION = float(_env("MAX_TRANSITION", "0.9"))

# 64x36 cells: fine enough that the gamma value inside a cell is nearly uniform
# (so the per-cell mean is honest) and that thirds land on real boundaries.
GRID_SIZE = (64, 36)                              # (width, height)
MONITOR_INDEX = int(_env("MONITOR_INDEX", "1"))   # mss: 0 = all, 1 = primary
MONITOR_PRIMARY = _env("MONITOR_PRIMARY", "0") == "1"   # follow the OS primary display
MONITOR_EPOCH = 0        # bumped when MONITOR_INDEX changes: capture re-picks in place

# Capture cost at 4K is dominated by converting the BGRA frame to RGB. Instead of
# mss's `shot.rgb` (a 24 MB strided copy, ~44 ms/frame measured) the buffer is
# read as a zero-copy BGRA view and every Nth pixel is used, then PIL decodes
# BGRA natively ('BGRX') - 6 ms/frame measured. 1 = every pixel (lossless,
# ~27 ms), 4 = 1/16 of the pixels: measured max zone-level colour error dE76 2.3
# on an edge-dense synthetic page, mean 1.45.
CAPTURE_STRIDE = max(1, int(_env("CAPTURE_STRIDE", "4")))
# When the sampled grid stops changing, sample slower instead of burning CPU on
# identical frames (the colour pipeline is skipped between checks).
IDLE_FPS = float(_env("IDLE_FPS", "4"))
IDLE_AFTER = int(_env("IDLE_AFTER", "3"))

# "xy" = send chromaticity directly (most precise). "rgb" = legacy rgb_color.
SEND_MODE = _env("SEND_MODE", "xy")

SEND_BRIGHTNESS = _env("SEND_BRIGHTNESS", "1") == "1"
# What "screen brightness" means, and therefore how much the colour moves it:
#   luminance = true light output (Y). Pure red is only 21% of white's Y and pure
#               blue 7%, so saturated frames come out much dimmer - physically
#               correct, but it reads as "brightness changes with colour".
#   lstar     = CIELAB L*, the perceptual lightness of that same light: white
#               100, red 53, blue 32. Much flatter across hues.
#   value     = brightest channel (HSV V). Colour has no effect at all; white,
#               red and blue at 255 all get full brightness.
# The bulb adds its own small effect: at equal HA brightness a deeply saturated
# colour emits less luminous flux, so `value` is the only mode that keeps
# apparent room brightness constant across hues.
BRIGHTNESS_FROM = _env("BRIGHTNESS_FROM", "lstar")   # luminance | lstar | value
# Brightness profile: the curve between each light's floor and ceiling. "perceptual" is the
# previous default response, so an untouched install behaves exactly as before.
BRIGHTNESS_PROFILE = _env("BRIGHTNESS_PROFILE", "perceptual")   # perceptual|linear|gamma|smooth
BRIGHTNESS_GAMMA = float(_env("BRIGHTNESS_GAMMA", "1.0"))          # used by the gamma profile
# auto: neutral frames ride the bulb's colour-temperature channel, colour stays xy.
# color_temp: neutral frames only. xy: never (the old behaviour, in every mode).
WHITE_MODE = _env("WHITE_MODE", "auto")

# What "the colour of the screen" means.
#   mean     = linear average of the whole region (faithful to radiance)
#   dominant = the most prominent COLOURED cluster, white/neutral cells ignored
COLOUR_BLEND = float(_env("COLOUR_BLEND", _env("DOMINANT_MIX", "0.5")))  # 0 = mean, 1 = dominant
BRIGHTNESS_FOLLOW_COLOUR = _env("BRIGHTNESS_FOLLOW_COLOUR", "1") == "1"
# Which brightness the light gets in dominant mode:
#   cluster = the dominant object's own luminance (a bright photo on a dark page
#             lights the room properly: measured 114 -> 191 on the same frame)
#   region  = the whole region's mean luminance (the old behaviour)
BRIGHTNESS_BLEND = float(_env("BRIGHTNESS_BLEND", "1" if _env("DOMINANT_LUMINANCE", "cluster") == "cluster" else "0"))
# legacy spellings, still accepted so old config files and scripts keep working
COLOR_ALGO = _env("COLOR_ALGO", "dominant")
DOMINANT_MIX = float(_env("DOMINANT_MIX", str(COLOUR_BLEND)))
DOMINANT_LUMINANCE = _env("DOMINANT_LUMINANCE", "cluster")
CHROMA_FLOOR = float(_env("CHROMA_FLOOR", "0.010"))  # du'v' below this = neutral
HUE_BINS = int(_env("HUE_BINS", "24"))

# A bright frame averages toward its white content, and a bright lamp looks
# washed out next to a bright screen, so chroma is pushed away from white as
# luminance rises: k = 1 + GAIN * lum^CURVE, capped at MAX, radially in CIE
# 1976 u'v' and binary-searched back into sRGB (no clipping, no hue shift).
SATURATION_BOOST = _env("SATURATION_BOOST", "0") == "1"   # off by default = measured colour, unboosted
SATURATION_GAIN = float(_env("SATURATION_GAIN", "0.8"))
SATURATION_CURVE = float(_env("SATURATION_CURVE", "0.6"))
SATURATION_MAX = float(_env("SATURATION_MAX", "2.2"))

# Perceptual dedupe: skip frames the eye cannot tell apart.
MIN_DELTA_E = float(_env("MIN_DELTA_E", "1.0"))
MIN_BRIGHTNESS_DELTA = int(_env("MIN_BRIGHTNESS_DELTA", "4"))
# A failed command is NOT retried: the next slot ships whatever is on screen
# then. This only re-sends if a light never confirmed the current colour for
# this long (a lost command behind a frozen screen).
RESEND_AFTER = float(_env("RESEND_AFTER", "3.0"))

DRY_RUN = _env("DRY_RUN", "0") == "1"   # log payloads, never touch the lights

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")


def redirect_std_streams() -> None:
    """A --windowed exe has sys.stdout/stderr set to None.

    Everything that writes to them (print, uvicorn's default log config, a
    traceback) then fails or goes nowhere, which is how a packaged app ends up
    "starting" and never serving with no usable log.
    """
    if sys.stdout is not None and sys.stderr is not None:
        return
    path = log_file_path()
    stream = None
    if path is not None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            stream = open(path, "a", encoding="utf-8", buffering=1)
        except OSError:
            stream = None
    if stream is None:
        stream = open(os.devnull, "a", encoding="utf-8")
    if sys.stdout is None:
        sys.stdout = stream
    if sys.stderr is None:
        sys.stderr = stream


def repoint_log_streams() -> None:
    """Re-aim the handlers logging.basicConfig created before the streams did.

    basicConfig() runs at import, so in a --windowed exe it captured
    sys.stderr is None; every record then logged a 9-line "Logging error"
    traceback instead of the message.
    """
    for handler in logging.getLogger().handlers:
        if type(handler) is logging.StreamHandler:
            handler.setStream(sys.stderr)


def setup_file_logging() -> None:
    """Packaged apps have no console: keep a rotating log we can ask for."""
    path = log_file_path()
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(path, maxBytes=1_000_000,
                                                       backupCount=3, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        logging.getLogger().addHandler(handler)
        log.info("logging to %s", path)
    except OSError as exc:
        log.warning("could not open %s: %s", path, exc)
log = logging.getLogger("spotlight-sync")

# D65 reference white
WN = (0.95047, 1.00000, 1.08883)
D65_XY = (0.3127, 0.3290)
CALIBRATION_FILE = "calibration.json"      # beside config.json, gitignored
# what the calibration asks the user to look at, in the order it is shown
# Three level patches and three primaries. Level patches set the brightness response;
# primaries set how hard each colour may be driven before it outshines the others.
CALIBRATION_FRAMES = {
    "black": (0, 0, 0),
    "grey": (128, 128, 128),
    "white": (255, 255, 255),
    "floor": (0, 0, 0),            # calibration step: the lowest brightness the light can show
    "ceiling": (255, 255, 255),    # calibration step: the highest it should be sent
    "red": (255, 0, 0),
    "green": (0, 255, 0),
    "blue": (0, 0, 255),
}
# linear luminance each level patch stands for: 0, 50% grey, full white. These are the
# x values of the three measured points.
CALIBRATION_LEVEL_LUMINANCE = {"black": 0.0, "grey": 0.2159, "white": 1.0}
# 50% grey expressed in each brightness channel, so the anchors sit where the patch is
CALIBRATION_GREY_ANCHOR = {"luminance": 0.2159, "lstar": 0.53, "value": 0.5}
# what an uncalibrated light uses: the identity curve. This replaced BRIGHTNESS_GAMMA.
CAL_DEFAULT_CURVE = {"black": 0.0, "grey": 128.0, "white": 255.0}
# where the brightness slider starts for each step; the user moves it until it matches
CALIBRATION_START_BRIGHTNESS = {"floor": 0, "ceiling": 255,
                                "black": 20, "grey": 150, "white": 240,
                                "red": 200, "green": 200, "blue": 200}

# --------------------------------------------------------------- targets ----
class Target:
    """One light: which zones feed it, plus its own dedupe/telemetry state."""

    __slots__ = ("entity_id", "zones", "last_attempted", "last_sent",
                 "last_success_mono", "last_attempt_mono", "posts", "busy", "errors",
                 "zone_label", "last_mode", "noise", "prev_rgb", "sends_at")

    def __init__(self, entity_id: str, zones: frozenset[int]):
        self.entity_id = entity_id
        self.zones = zones
        self.last_attempted = None
        self.last_sent = None
        self.last_mode = None
        self.last_success_mono = 0.0
        self.last_attempt_mono = 0.0
        self.posts = 0
        self.busy = 0
        self.noise = 0.0                 # mean frame-to-frame change, in 0-255 counts
        self.prev_rgb = None
        self.sends_at = []               # recent send timestamps, for the rate
        self.errors = 0
        self.zone_label = ",".join(str(z) for z in sorted(zones))

    def as_dict(self, colour=None) -> dict:
        return {
            "entity": self.entity_id,
            "zones": sorted(self.zones),
            "posts": self.posts,
            "busy": self.busy,
            "errors": self.errors,
            "last_sent": {"rgb": list(self.last_sent[0]), "brightness": self.last_sent[1]}
            if self.last_sent else None,
            "colour": colour,
        }


def parse_zones(text: str) -> frozenset[int]:
    text = (text or "").strip().lower()
    if text in ("", "all", "*") or text == f"1-{ZONE_COUNT}":
        return frozenset(range(1, ZONE_COUNT + 1))
    zones: set[int] = set()
    for part in text.replace(" ", "").split(","):
        if not part:
            continue
        if "-" in part:
            low, high = part.split("-", 1)
            zones.update(range(int(low), int(high) + 1))
        else:
            zones.add(int(part))
    bad = sorted(z for z in zones if not 1 <= z <= ZONE_COUNT)
    if bad:
        raise ValueError(f"zones out of range 1-{ZONE_COUNT}: {bad}")
    return frozenset(zones)


def parse_light_map(spec: str) -> list[Target]:
    spec = (spec or "").strip()
    if not spec:
        return [Target(LIGHT_ENTITY_ID, frozenset(range(1, ZONE_COUNT + 1)))]
    targets: list[Target] = []
    for chunk in spec.split(";"):
        chunk = chunk.strip()
        if not chunk:
            continue
        entity, _, zones = chunk.partition("=")
        entity = entity.strip()
        if not entity.startswith("light."):
            raise ValueError(f"LIGHT_MAP entry is not a light entity_id: {chunk!r}")
        targets.append(Target(entity, parse_zones(zones)))
    if not targets:
        raise ValueError("LIGHT_MAP is empty after parsing")
    return targets


ZONE_ROWS = int(_env("ZONE_ROWS", "3"))
ZONE_COLS = int(_env("ZONE_COLS", "3"))


def _build_zone_index(width: int, height: int, rows: int = 3, cols: int = 3):
    """(row_idx, col_idx) per zone, reading order, splits as even as possible."""
    row_blocks = np.array_split(np.arange(height), max(1, rows))
    col_blocks = np.array_split(np.arange(width), max(1, cols))
    return [(r, c) for r in row_blocks for c in col_blocks]


def rebuild_zone_index() -> int:
    """Re-split the grid for the configured rows/cols. Returns the zone count."""
    global ZONE_INDEX, ZONE_COUNT
    ZONE_INDEX = _build_zone_index(GRID_SIZE[0], GRID_SIZE[1], ZONE_ROWS, ZONE_COLS)
    ZONE_COUNT = len(ZONE_INDEX)
    return ZONE_COUNT


ZONE_INDEX: list = []
ZONE_COUNT = ZONE_ROWS * ZONE_COLS
rebuild_zone_index()


# --------------------------------------------------------------- settings ----
# Everything the web UI can change. `env` is only the fallback default; config.json
# (next to this file, or $CONFIG_FILE) wins, so the UI is authoritative once you
# save something.
FROZEN = bool(getattr(sys, "frozen", False))


def app_data_dir() -> Path:
    """Where a packaged app keeps its config; script mode stays beside the file.

    A one-file exe unpacks into a temporary directory, so writing next to
    __file__ would lose the settings on every launch.
    """
    if not FROZEN:
        return Path(__file__).resolve().parent
    if os.name == "nt":
        base = os.getenv("APPDATA") or str(Path.home() / "AppData/Roaming")
    else:
        base = os.getenv("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    folder = Path(base) / "HassAmbilights"
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return folder


def log_file_path() -> Path | None:
    """A log file when there is no terminal to read (packaged app)."""
    explicit = os.getenv("LOG_FILE")
    if explicit:
        return Path(explicit)
    if not FROZEN:
        # Beside the config, so a plain `python hass_ambilights.py` produces a log too - it is
        # the first thing anyone asks for when the lights misbehave.
        base = CONFIG_PATH.parent if "CONFIG_PATH" in globals() else Path.cwd()
        return base / "ambilights.log"
    if os.name == "nt":
        base = os.getenv("LOCALAPPDATA") or str(Path.home() / "AppData/Local")
    else:
        base = os.getenv("XDG_STATE_HOME") or str(Path.home() / ".local/state")
    return Path(base) / "HassAmbilights" / "logs" / "app.log"


CONFIG_PATH = Path(os.getenv("CONFIG_FILE") or app_data_dir() / "config.json")
# The settings page is embedded: this file is the whole application, so copying it
# somewhere and running it is a complete install. Edit here, not in a separate asset.
UI_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E%3Crect width='32' height='32' rx='7' fill='%230d1117'/%3E%3Ccircle cx='11' cy='11' r='6' fill='%23ff5c5c'/%3E%3Ccircle cx='21' cy='11' r='6' fill='%2344d17a'/%3E%3Ccircle cx='11' cy='21' r='6' fill='%234493f8'/%3E%3Ccircle cx='21' cy='21' r='6' fill='%23ffd226'/%3E%3C/svg%3E">
<title>HASS Ambilights</title>
<style>
  :root{
    --bg:#0d1117; --panel:#161b22; --panel2:#1c2129; --line:#2b333d;
    --text:#e6edf3; --muted:#8b949e; --accent:#4493f8; --ok:#3fb950; --warn:#d29922; --bad:#f85149;
    --radius:10px;
  }
  *{box-sizing:border-box}
  body{margin:0;background:var(--bg);color:var(--text);
    font:14px/1.45 ui-sans-serif,-apple-system,"Segoe UI",Roboto,sans-serif}
  a{color:var(--accent)}
  :focus-visible{outline:2px solid var(--accent);outline-offset:2px}
  header{position:sticky;top:0;z-index:10;display:flex;gap:14px;align-items:center;
    padding:12px 20px;background:rgba(13,17,23,.94);border-bottom:1px solid var(--line);
    backdrop-filter:blur(8px);flex-wrap:wrap}
  header h1{font-size:15px;margin:0;font-weight:600;letter-spacing:.2px}
  header .live{display:flex;gap:14px;align-items:center;margin-left:auto;font-size:12px;color:var(--muted)}
  .dot{width:8px;height:8px;border-radius:50%;background:var(--muted);display:inline-block}
  .dot.on{background:var(--ok);box-shadow:0 0 8px var(--ok)}
  .dot.bad{background:var(--bad)}
  main{display:grid;grid-template-columns:minmax(0,1fr) 330px;gap:20px;padding:20px;max-width:1200px;margin:0 auto}
  @media(max-width:940px){main{grid-template-columns:1fr}}
  .card{background:var(--panel);border:1px solid var(--line);border-radius:var(--radius);margin-bottom:18px}
  .card h2{margin:0;padding:12px 16px;font-size:12px;text-transform:uppercase;letter-spacing:.08em;
    color:var(--muted);border-bottom:1px solid var(--line);display:flex;gap:8px;align-items:center}
  .card .body{padding:14px 16px}
  .row{display:grid;grid-template-columns:210px 1fr;gap:16px;align-items:start;padding:10px 0;
    border-top:1px dashed rgba(255,255,255,.06)}
  .row:first-child{border-top:0}
  .adv{margin-top:10px;border-top:1px solid var(--line)}
  .adv>summary{cursor:pointer;padding:9px 0 0;font-size:12px;letter-spacing:.04em;
    text-transform:uppercase;color:var(--muted);list-style:none;user-select:none}
  .adv>summary::-webkit-details-marker{display:none}
  .adv>summary:before{content:"▸  ";font-size:11px}
  .adv[open]>summary:before{content:"▾  "}
  .adv>summary:hover{color:var(--text)}
  .adv .row:first-of-type{margin-top:8px}
  .row[hidden]{display:none}
  .row.restart-required .label:after{content:"restart";margin-left:8px;font-size:10px;letter-spacing:.06em;
    text-transform:uppercase;color:var(--warn);border:1px solid rgba(210,153,34,.5);border-radius:4px;
    padding:1px 4px;vertical-align:middle}
  .label{font-weight:500;display:block}
  .help{color:var(--muted);font-size:12px;margin-top:2px}
  .ctl{display:flex;gap:10px;align-items:center}
  input[type=range]{width:100%;accent-color:var(--accent);background:transparent}
  input[type=number],input[type=text],select{background:var(--panel2);color:var(--text);
    border:1px solid var(--line);border-radius:7px;padding:6px 8px;font:inherit}
  input[type=number]{width:84px}
  input[type=text]{width:100%;font-family:ui-monospace,monospace;font-size:12px}
  select{min-width:150px}
  .switch{position:relative;display:inline-block;width:44px;height:24px;flex:none}
  .switch input{opacity:0;width:0;height:0;position:absolute}
  .switch span{position:absolute;inset:0;background:#30363d;border-radius:99px;transition:.15s;cursor:pointer}
  .switch span:before{content:"";position:absolute;width:18px;height:18px;left:3px;top:3px;
    background:#e6edf3;border-radius:50%;transition:.15s}
  .switch input:checked + span{background:var(--accent)}
  .switch input:checked + span:before{transform:translateX(20px)}
  .light{display:grid;grid-template-columns:minmax(0,1fr) auto auto auto;gap:12px;align-items:center;
    padding:10px;border:1px solid var(--line);border-radius:9px;margin-bottom:10px;background:var(--panel2)}
  .light:hover{border-color:#3d4b5c}
  .chip{width:34px;height:34px;border-radius:8px;border:1px solid var(--line);flex:none}
  .zones{display:grid;gap:3px;grid-template-columns:repeat(var(--zone-cols,3),26px)}
  .zones button{background:#222932;border:1px solid var(--line);border-radius:5px;color:var(--muted);
    font-size:11px;cursor:pointer;padding:0}
  .zones button.on{background:var(--accent);border-color:var(--accent);color:#0d1117;font-weight:700}
  .zones button:hover{border-color:var(--accent)}
  .btn{background:var(--panel2);color:var(--text);border:1px solid var(--line);border-radius:7px;
    padding:7px 12px;font:inherit;cursor:pointer}
  .btn:hover:not(:disabled){border-color:var(--accent)}
  .btn:disabled{opacity:.45;cursor:not-allowed}
  .btn.primary{background:var(--accent);border-color:var(--accent);color:#0b1118;font-weight:600}
  .btn.danger:hover:not(:disabled){border-color:var(--bad);color:var(--bad)}
  .actions{display:flex;gap:10px;align-items:center;flex-wrap:wrap;padding:14px 0 26px}
  aside .card{position:sticky;top:70px}
  .swatch{height:82px;border-radius:9px;border:1px solid var(--line);background:#000;
    display:flex;align-items:flex-end;justify-content:space-between;padding:8px;font-size:11px;
    font-family:ui-monospace,monospace;text-shadow:0 1px 3px #000}
  .kvs{display:grid;gap:2px;margin-top:10px}
  .kv{display:flex;justify-content:space-between;gap:10px;padding:4px 0;font-size:12px;
    border-top:1px dashed rgba(255,255,255,.06)}
  .kv:first-child{border-top:0}
  .kv b{font-weight:500;color:var(--muted)}
  .kv span{font-variant-numeric:tabular-nums}
  .zonebits{display:grid;grid-template-columns:repeat(var(--zone-cols,3),1fr);gap:3px;margin:8px 0}
  .zonebits div{height:16px;border-radius:3px;background:#222932;position:relative}
  .zonebits div.used{box-shadow:inset 0 0 0 1px var(--accent)}
  .lightlive{padding:8px 0;border-top:1px dashed rgba(255,255,255,.06)}
  .lightlive:first-child{border-top:0;padding-top:0}
  .lightlive .name{font-size:12px;font-family:ui-monospace,monospace;color:var(--muted);
    white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
  .lightlive .bar{display:flex;align-items:center;gap:8px;margin-top:4px}
  .lightlive .mini{width:26px;height:26px;border-radius:6px;border:1px solid var(--line);flex:none}
  .lightlive .meta{font-size:11px;color:var(--muted);font-variant-numeric:tabular-nums}
  .badge{font-size:11px;padding:1px 6px;border-radius:999px;border:1px solid var(--line);color:var(--muted)}
  .badge.dirty{color:var(--warn);border-color:rgba(210,153,34,.5)}
  .banner{border:1px solid var(--bad);background:rgba(248,81,73,.08);color:#ffb4ae;
    border-radius:9px;padding:10px 14px;margin-bottom:16px;font-size:13px}
  #toast{position:fixed;bottom:20px;left:50%;transform:translateX(-50%) translateY(90px);
    background:var(--panel2);border:1px solid var(--line);border-radius:9px;padding:10px 16px;
    transition:.2s;max-width:min(90vw,620px);z-index:20;box-shadow:0 8px 24px rgba(0,0,0,.45)}
  #toast.show{transform:translateX(-50%) translateY(0)}
  #toast.err{border-color:var(--bad);color:#ffb4ae}
  small.mono{font-family:ui-monospace,monospace;color:var(--muted)}
  .ends{display:flex;justify-content:space-between;gap:8px;font-size:11px;
    color:var(--muted-foreground);margin-top:2px}
  .calresults{margin-bottom:12px}
  .calrow{display:flex;gap:10px;align-items:center;justify-content:space-between;
    padding:6px 0;border-bottom:1px solid var(--line);font-size:12px}
  .calrow .calvalues{color:var(--muted);margin-left:auto;margin-right:8px}
  .ends .here{color:var(--foreground);font-variant-numeric:tabular-nums}
  .visually-hidden{position:absolute;width:1px;height:1px;padding:0;margin:-1px;overflow:hidden;
    clip:rect(0 0 0 0);white-space:nowrap;border:0}
</style>
</head>
<body>
<header>
  <h1>HASS Ambilights</h1>
  <span class="badge" id="dirtybadge" hidden>unsaved changes</span>
  <span class="live">
    <span id="dot" class="dot"></span><span id="conn">connecting…</span>
    <span id="hapill" class="mono"></span>
  </span>
</header>

<main>
  <div>
    <div id="loaderror"></div>
    <div id="updatebanner" hidden></div>
    <div id="settings"></div>

    <div class="card">
      <h2>Lights</h2>
      <div class="body">
        <div id="lights"></div>
        <div class="actions" style="padding:6px 0 0">
          <button class="btn" id="addlight" type="button">+ Add light</button>
          <button class="btn" id="refreshlights" type="button"
                  title="Reload the light list from Home Assistant">↻ From Home Assistant</button>
          <small class="mono" id="lightsource">Zones are a 3×3 grid in reading order:
            1 2 3 / 4 5 6 / 7 8 9. Leave empty to use <code>LIGHT_ENTITY_ID</code>
            for the whole screen.</small>
        </div>
      </div>
    </div>

    <div class="actions">
      <button class="btn" id="pause" type="button"
        title="Stop sending colours to the lights; the screen is still measured">Pause lights</button>
      <button class="btn primary" id="save" type="button">Save &amp; apply</button>
      <button class="btn" id="revert" type="button">Revert</button>
      <button class="btn danger" id="reset" type="button">Reset to defaults</button>
      <button class="btn" id="diagnostics" type="button"
        title="Copy a report of send rates, noise and recent decisions - what to send when the lights misbehave">Diagnostics</button>
      <a class="btn" href="/welcome">Setup wizard</a>
      <small class="mono" id="version"></small>
      <small class="mono" id="cfgpath"></small>
    </div>
  </div>

  <aside>
    <div class="card">
      <h2>Live</h2>
      <div class="body">
        <div id="lightlive"></div>
        <div class="zonebits" id="zonebits" aria-hidden="true"></div>
        <div class="kvs">
          <div class="kv"><b>posts</b><span id="s-posts">–</span></div>
          <div class="kv"><b>per second</b><span id="s-rate">–</span></div>
          <div class="kv"><b>frame age</b><span id="s-age">–</span></div>
          <div class="kv"><b>prep</b><span id="s-prep">–</span></div>
          <div class="kv"><b>cycle</b><span id="s-cycle">–</span></div>
          <div class="kv"><b>pace / transition</b><span id="s-pace">–</span></div>
          <div class="kv"><b>busy · stalls · timeouts</b><span id="s-err" title="">–</span></div>
          <div class="kv"><b>idle</b><span id="s-idle">–</span></div>
          <div class="kv"><b>calibration</b><span id="s-cal">–</span></div>
        </div>
      </div>
    </div>
  </aside>
</main>

<div id="toast" role="status" aria-live="polite"></div>

<script>
let CAL_CURRENT = {};           // per-light calibration offsets, for the results list
let lightsTouched = false;      // the mapping is only rewritten when edited here
let ZONE_ROWS = 3, ZONE_COLS = 3, ZONE_COUNT = 9;
let META = [], CFG = {}, LIGHTS = [], dirty = false, lastPosts = null, lastPostT = null, rate = 0;
let LASTCONFIG = null;
let SAVED = {};               // what is on disk, for Revert and the badge
let liveTimer = null, liveSeq = 0;
const NOT_LIVE = ["HA_URL", "HA_TOKEN"];   // typing these must not reconnect mid-word
const ADV_OPEN = {};          // remembered "Advanced" disclosure state per card

const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) =>
  ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

const toast = (msg, err) => {
  const t = $("toast");
  t.textContent = msg;
  t.className = "show" + (err ? " err" : "");
  clearTimeout(t._t);
  t._t = setTimeout(() => { t.className = ""; }, err ? 7000 : 2600);
};

function setDirty(v, live) {
  dirty = v;
  if (v && live !== false) applyLive();
  refreshVisibility();
  $("dirtybadge").hidden = !v;
  $("save").disabled = !v;
  const diag = $("diagnostics");
  if (diag) diag.onclick = copyDiagnostics;
  const pause = $("pause");
  if (pause) pause.onclick = togglePause;
  $("revert").disabled = !v;
}

/* ---------------------------------------------------------------- lights -- */
function parseMap(text) {
  const out = [];
  (text || "").split(";").forEach((chunk) => {
    chunk = chunk.trim();
    if (!chunk) return;
    const [entity, zones] = chunk.split("=");
    const set = new Set();
    const spec = (zones ?? "all").trim().toLowerCase();
    if (spec === "all" || spec === "*" || spec === "") { for (let i = 1; i <= 9; i++) set.add(i); }
    else spec.replace(/\s/g, "").split(",").forEach((p) => {
      if (p.includes("-")) { const [a, b] = p.split("-"); for (let i = +a; i <= +b; i++) set.add(i); }
      else if (p) set.add(+p);
    });
    out.push({ entity: (entity || "").trim(), zones: set });
  });
  return out;
}

const serializeMap = (list) => list
  .filter((l) => l.entity.trim())
  .map((l) => {
    const z = [...l.zones].sort((a, b) => a - b);
    // clearing every zone used to fall through to "all", i.e. the exact opposite
    if (!z.length) return "";
    return l.entity.trim() + "=" + (z.length === ZONE_COUNT ? "all" : z.join(","));
  })
  .filter(Boolean)
  .join("; ");

function renderLights() {
  const box = $("lights");
  box.innerHTML = "";
  if (!LIGHTS.length) {
    box.innerHTML = '<small class="mono">No lights mapped — the whole screen will drive '
      + "<code>LIGHT_ENTITY_ID</code>. Add one to split the screen into zones.</small>";
  }
  LIGHTS.forEach((light, i) => {
    const row = document.createElement("div");
    row.className = "light";

    let name;
    if (ENTITIES && ENTITIES.ok && ENTITIES.lights.length) {
      name = document.createElement("select");
      name.id = `light-${i}`;
      name.setAttribute("aria-label", `Light ${i + 1} entity`);
      const options = ENTITIES.lights.slice();
      if (light.entity && !options.some((l) => l.entity_id === light.entity)) {
        options.unshift({ entity_id: light.entity, name: `${light.entity} (not reported by HA)`,
                          color_capable: true });
      }
      const blank = document.createElement("option");
      blank.value = ""; blank.textContent = "— pick a light —";
      name.appendChild(blank);
      const addOption = (parent, l) => {
        const o = document.createElement("option");
        o.value = l.entity_id;
        o.textContent = `${l.name} — ${l.entity_id}` + (l.color_capable ? "" : " (no colour)");
        if (l.entity_id === light.entity) o.selected = true;
        parent.appendChild(o);
      };
      // one group per area, in the order Home Assistant's registry implies (sorted),
      // then everything with no area, which is usually the leftovers
      const groups = new Map();
      options.forEach((l) => {
        const key = l.area || "";
        if (!groups.has(key)) groups.set(key, []);
        groups.get(key).push(l);
      });
      [...groups.keys()].sort((a, b) => (a === "") - (b === "") || a.localeCompare(b))
        .forEach((area) => {
          const members = groups.get(area);
          if (!area) {                       // unassigned: no heading, just the leftovers
            members.forEach((l) => addOption(name, l));
            return;
          }
          const group = document.createElement("optgroup");
          group.label = `${area} (${members.length})`;
          members.forEach((l) => addOption(group, l));
          name.appendChild(group);
        });
      if (!light.entity) name.value = "";
      name.onchange = () => {
        LIGHTS[i].entity = name.value; lightsTouched = true;
        setDirty(true, true); markUsedZones();
      };
    } else {
      name = document.createElement("input");
      name.type = "text";
      name.value = light.entity;
      name.placeholder = "light.left_lamp";
      name.id = `light-${i}`;
      name.setAttribute("aria-label", `Light ${i + 1} entity id`);
      name.oninput = () => { LIGHTS[i].entity = name.value; setDirty(true, true); };
    }

    const zones = document.createElement("div");
    zones.className = "zones";
    zones.style.setProperty("--zone-cols", ZONE_COLS);
    zones.setAttribute("role", "group");
    zones.setAttribute("aria-label", `Light ${i + 1} zones`);
    for (let z = 1; z <= ZONE_COUNT; z++) {
      const b = document.createElement("button");
      b.type = "button";
      b.textContent = z;
      b.className = light.zones.has(z) ? "on" : "";
      b.setAttribute("aria-pressed", light.zones.has(z) ? "true" : "false");
      b.title = `Zone ${z}`;
      b.onclick = () => {
        lightsTouched = true;
        light.zones.has(z) ? light.zones.delete(z) : light.zones.add(z);
        b.className = light.zones.has(z) ? "on" : "";
        b.setAttribute("aria-pressed", light.zones.has(z) ? "true" : "false");
        setDirty(true, true);
        markUsedZones();
      };
      zones.appendChild(b);
    }

    const chip = document.createElement("div");
    chip.className = "chip";
    chip.dataset.chip = light.entity || `light-${i}`;
    chip.title = "current colour";

    const del = document.createElement("button");
    del.type = "button";
    del.className = "btn danger";
    del.textContent = "✕";
    del.title = `Remove ${light.entity || "light"}`;
    del.setAttribute("aria-label", `Remove light ${light.entity || i + 1}`);
    del.onclick = () => { LIGHTS.splice(i, 1); setDirty(true, true); renderLights(); markUsedZones(); };

    row.append(name, zones, chip, del);
    box.appendChild(row);
  });
  markUsedZones();
}

function addLight() {
  LIGHTS.push({ entity: "", zones: new Set(Array.from({length: ZONE_COUNT}, (_, i) => i + 1)) });
  setDirty(true, true);
  renderLights();
}

function markUsedZones() {
  const used = new Set();
  LIGHTS.forEach((l) => l.zones.forEach((z) => used.add(z)));
  [...$("zonebits").children].forEach((cell, i) => {
    cell.classList.toggle("used", used.has(i + 1));
  });
}

/* -------------------------------------------------------------- settings -- */
function control(meta, value) {
  const wrap = document.createElement("div");
  wrap.className = "ctl";
  const id = `set-${meta.name}`;
  if (meta.monitors) {
    const sel = document.createElement("select");
    sel.id = id;
    sel.setAttribute("aria-label", meta.label);
    const options = (MONITORS && MONITORS.ok) ? MONITORS.monitors : [];
    if (!options.length) {
      const only = document.createElement("option");
      only.value = "", only.textContent = "monitor list unavailable - press Save to reload";
      sel.appendChild(only);
    }
    options.forEach((mon) => {
      const o = document.createElement("option");
      o.value = mon.index; o.textContent = mon.label;
      if (String(mon.index) === String(value)) o.selected = true;
      sel.appendChild(o);
    });
    sel.onchange = () => { CFG[meta.name] = Number(sel.value); setDirty(true, true); };
    return sel;
  }


  if (meta.type === "bool") {
    const label = document.createElement("label");
    label.className = "switch";
    const cb = document.createElement("input");
    cb.type = "checkbox"; cb.checked = !!value; cb.id = id;
    const sp = document.createElement("span");
    cb.onchange = () => { CFG[meta.name] = cb.checked; setDirty(true, true); };
    label.append(cb, sp);
    wrap.appendChild(label);
    return wrap;
  }
  if (meta.type === "enum") {
    const sel = document.createElement("select");
    sel.id = id;
    meta.values.forEach((v) => {
      const o = document.createElement("option");
      o.value = v; o.textContent = v;
      if (v === value) o.selected = true;
      sel.appendChild(o);
    });
    sel.onchange = () => { CFG[meta.name] = sel.value; setDirty(true, true); };
    wrap.appendChild(sel);
    return wrap;
  }
  if (meta.type === "float" || meta.type === "int") {
    if (meta.type === "int" && (meta.max ?? 100) - (meta.min ?? 0) > 2000) {
      // a 1..65535 slider is unusable (ports), so number-only
      const only = document.createElement("input");
      only.type = "number"; only.id = id;
      only.min = meta.min ?? 0; only.max = meta.max ?? 100; only.step = 1; only.value = value;
      only.setAttribute("aria-label", meta.label);
      only.onchange = () => {
        const v = Math.min(+only.max, Math.max(+only.min, Math.round(+only.value)));
        only.value = v; CFG[meta.name] = v; setDirty(true, true);
      };
      wrap.appendChild(only);
      return wrap;
    }
    const range = document.createElement("input");
    range.type = "range";
    range.min = meta.min ?? 0; range.max = meta.max ?? 100;
    range.step = meta.step ?? (meta.type === "int" ? 1 : 0.01);
    range.value = value; range.id = id;
    range.setAttribute("aria-label", meta.label);
    const num = document.createElement("input");
    num.type = "number";
    num.min = range.min; num.max = range.max; num.step = range.step; num.value = value;
    num.setAttribute("aria-label", `${meta.label} value`);
    const sync = (v) => {
      v = Math.min(+range.max, Math.max(+range.min, +v));
      CFG[meta.name] = v; range.value = v; num.value = v; setDirty(true, true);
    };
    let paintEnds = () => {};        // assigned below when the slider names its ends;
    range.oninput = () => { sync(range.value); paintEnds(); };   // a const declared inside
    num.onchange = () => { sync(num.value); paintEnds(); };      // that block would not be
                                                                 // in scope here
    wrap.append(range, num);
    if (meta.ends) {
      // 0 and 1 mean nothing on their own: label both ends and the current value
      const legend = document.createElement("div");
      legend.className = "ends";
      const left = document.createElement("span");
      left.textContent = `${meta.ends[0]} · ${range.min}`;
      const here = document.createElement("span");
      here.className = "here";
      const right = document.createElement("span");
      right.textContent = `${range.max} · ${meta.ends[1]}`;
      legend.append(left, here, right);
      paintEnds = () => {
        const v = Number(range.value);
        here.textContent = `${v.toFixed(2)} = ${(1 - v).toFixed(2)} ${meta.ends[0]}`
          + ` + ${v.toFixed(2)} ${meta.ends[1]}`;
      };
      paintEnds();
      wrap.appendChild(legend);
    }
    return wrap;
  }
  if (meta.type === "secret") {
    const secret = document.createElement("input");
    const isSet = value === "<set>";
    secret.type = "password";
    secret.id = id;
    secret.autocomplete = "new-password";
    secret.value = "";
    secret.placeholder = isSet ? "●●●● saved — type to replace" : "paste a long-lived token";
    secret.oninput = () => { CFG[meta.name] = secret.value; setDirty(true, true); };
    const clear = document.createElement("button");
    clear.type = "button";
    clear.className = "btn";
    clear.textContent = "Clear";
    clear.disabled = !isSet;
    clear.title = "Remove the saved token";
    clear.onclick = () => {
      CFG[meta.name] = "--clear--";
      secret.value = ""; secret.placeholder = "cleared on save"; clear.disabled = true;
      setDirty(true, true);
    };
    wrap.append(secret, clear);
    return wrap;
  }
  const text = document.createElement("input");
  text.type = "text"; text.value = value ?? ""; text.id = id;
  text.oninput = () => { CFG[meta.name] = text.value; setDirty(true, true); };
  wrap.appendChild(text);
  return wrap;
}

let lightsPaused = false;

function paintPause() {
  const btn = $("pause");
  if (!btn) return;
  btn.textContent = lightsPaused ? "Resume lights" : "Pause lights";
  btn.className = lightsPaused ? "btn danger" : "btn";
  btn.title = lightsPaused
    ? "The lights are not being updated - press to resume"
    : "Stop sending colours to the lights; the screen is still measured";
  document.body.classList.toggle("paused", lightsPaused);
}

async function togglePause() {
  const btn = $("pause");
  if (btn) btn.disabled = true;
  try {
    const response = await fetch("/api/pause", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ paused: !lightsPaused }),
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || ("HTTP " + response.status));
    lightsPaused = !!result.paused;
    paintPause();
    toast(lightsPaused ? "Lights paused - they stay as they are until you resume"
                       : "Lights resumed");
  } catch (err) {
    toast("Could not change the pause state: " + err, true);
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function copyDiagnostics() {
  try {
    const report = await fetch("/api/diagnostics").then((r) => r.json());
    const text = JSON.stringify(report, null, 1);
    try {
      await navigator.clipboard.writeText(text);
      toast("Diagnostics copied - paste them where the problem is being looked at");
    } catch (_) {
      // clipboard blocked (some webviews): show it instead of losing it
      const w = window.open("", "_blank");
      if (w) { w.document.write(`<pre>${esc(text)}</pre>`); w.document.close(); }
      else toast("Open /api/diagnostics in a browser", true);
    }
  } catch (err) {
    toast("Could not collect diagnostics: " + err, true);
  }
}

function calibrationResults() {
  const wrap = document.createElement("div");
  wrap.className = "calresults";
  const rows = Object.entries(CAL_CURRENT || {});
  const head = document.createElement("div");
  head.className = "label";
  head.textContent = rows.length
    ? `Current calibration (${rows.length} light${rows.length === 1 ? "" : "s"})`
    : "No lights calibrated yet";
  wrap.appendChild(head);
  const help = document.createElement("div");
  help.className = "help";
  help.textContent = rows.length
    ? "Level is each light's brightness floor and ceiling; colour is how far red/green/blue "
      + "may go relative to white."
    : "Calibrate… walks you through matching each light to a reference patch on screen.";
  wrap.appendChild(help);
  rows.sort(([a], [b]) => a.localeCompare(b)).forEach(([entity, cal]) => {
    const row = document.createElement("div");
    row.className = "calrow mono";
    const name = document.createElement("span");
    name.textContent = CSS.escape ? entity : entity;
    const values = document.createElement("span");
    values.className = "calvalues";
    const parts = [];
    if (cal.floor != null || cal.ceiling != null) {
      parts.push(`floor ${cal.floor ?? 0} / ceiling ${cal.ceiling ?? 255}`);
    }
    if (cal.white_scale != null && Math.abs(cal.white_scale - 1) > 0.001) {
      parts.push(`white ${Math.round(6504 * cal.white_scale)}K`);
    }
    if (cal.cap_red != null || cal.cap_green != null || cal.cap_blue != null) {
      const pct = (v) => (v == null ? "—" : Math.round(v * 100) + "%");
      parts.push(`colour ${pct(cal.cap_red)}/${pct(cal.cap_green)}/${pct(cal.cap_blue)}`);
    }
    values.textContent = parts.join(" · ") || "no points recorded";
    const clear = document.createElement("button");
    clear.type = "button"; clear.className = "btn"; clear.textContent = "Clear";
    clear.title = `Stop correcting ${entity}`;
    clear.onclick = async () => {
      await fetch("/api/calibration", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ action: "clear", entity }),
      });
      await reload();
    };
    row.append(name, values, clear);
    wrap.appendChild(row);
  });
  if (rows.length) {
    const clearAll = document.createElement("button");
    clearAll.type = "button"; clearAll.className = "btn"; clearAll.textContent = "Clear all";
    clearAll.style.marginTop = "8px";
    clearAll.onclick = async () => {
      await fetch("/api/calibration", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ action: "clear" }),
      });
      await reload();
    };
    wrap.appendChild(clearAll);
  }
  return wrap;
}

function settingRow(m) {
  const row = document.createElement("div");
  row.className = "row" + (m.restart ? " restart-required" : "");
  row.dataset.setting = m.name;
  if (m.show_if) row.dataset.showIf = JSON.stringify(m.show_if);
  const left = document.createElement("div");
  const lab = document.createElement("label");
  lab.className = "label";
  lab.htmlFor = `set-${m.name}`;
  lab.textContent = m.label;
  const help = document.createElement("div");
  help.className = "help";
  help.textContent = m.help || "";
  left.append(lab, help);
  row.append(left, control(m, CFG[m.name]));
  return row;
}

// a setting that the current mode doesn't use is hidden, not disabled:
// disabled controls look broken and still invite a click
function refreshVisibility() {
  document.querySelectorAll("#settings .row[data-show-if]").forEach((row) => {
    let rule;
    try { rule = JSON.parse(row.dataset.showIf); } catch (e) { return; }
    const visible = Object.entries(rule).every(([name, want]) => {
      const got = CFG[name];
      if (want && typeof want === "object") {          // {"$gt": 0}, {"$lt": 1}
        if ("$gt" in want) return Number(got) > want.$gt;
        if ("$lt" in want) return Number(got) < want.$lt;
        if ("$ne" in want) return String(got) !== String(want.$ne);
        return true;
      }
      if (Array.isArray(want)) return want.map(String).includes(String(got));
      return String(got) === String(want) || (typeof want === "boolean" && !!got === want);
    });
    row.hidden = !visible;
  });
  document.querySelectorAll("#settings details.adv").forEach((box) => {
    const shown = [...box.querySelectorAll(".row[data-setting]")].filter((r) => !r.hidden).length;
    const total = box.querySelectorAll(".row[data-setting]").length;
    box.querySelector("summary").textContent =
      "Advanced" + (shown === total ? ` (${total})` : ` (${shown} of ${total})`);
  });
}

// Controls are rebuilt on every refresh, so remember which field had focus by its
// row and position rather than by element (the number twin has no id of its own).
function captureFocus() {
  const el = document.activeElement;
  if (!el || !el.closest) return null;
  const row = el.closest("#settings .row[data-setting]");
  if (!row) return null;
  const fields = [...row.querySelectorAll("input, select, textarea")];
  const index = fields.indexOf(el);
  if (index < 0) return null;
  return { setting: row.dataset.setting, index, start: el.selectionStart, end: el.selectionEnd };
}

function restoreFocus(saved) {
  if (!saved) return;
  const row = document.querySelector(`#settings .row[data-setting="${saved.setting}"]`);
  if (!row) return;
  const el = [...row.querySelectorAll("input, select, textarea")][saved.index];
  if (!el || typeof el.focus !== "function") return;
  el.focus({ preventScroll: true });
  try { if (saved.start != null) el.setSelectionRange(saved.start, saved.end); } catch (e) {}
}

function renderSettings() {
  const groups = {};
  META.filter((m) => m.name !== "LIGHT_MAP" && !m.hidden)
    .forEach((m) => (groups[m.group] ||= []).push(m));
  const host = $("settings");
  host.innerHTML = "";
  Object.entries(groups).forEach(([group, items]) => {
    const card = document.createElement("div");
    card.className = "card";
    card.innerHTML = `<h2>${esc(group)}</h2>`;
    const body = document.createElement("div");
    body.className = "body";
    items.filter((m) => !m.advanced).forEach((m) => body.appendChild(settingRow(m)));
    if (group === "Calibration") {
      // the button belongs with the results it produces, not in the footer
      const actions = document.createElement("div");
      actions.className = "actions";
      actions.style.padding = "0 0 10px";
      const btn = document.createElement("button");
      btn.type = "button"; btn.className = "btn primary"; btn.id = "calibrate";
      btn.textContent = "Calibrate brightness…";
      btn.title = "The lowest and highest brightness for each light, and its white point";
      btn.onclick = () => openCalibration("level");
      const btn2 = document.createElement("button");
      btn2.type = "button"; btn2.className = "btn"; btn2.id = "calibrate-color";
      btn2.textContent = "Calibrate colour…";
      btn2.title = "How bright red, green and blue may go, measured against white";
      btn2.onclick = () => openCalibration("colour");
      const note = document.createElement("span");
      note.className = "mono";
      note.style.fontSize = "12px";
      note.textContent = "one light at a time · others are switched off meanwhile";
      actions.append(btn, btn2, note);
      body.appendChild(actions);
      body.appendChild(calibrationResults());
    }
    if (group === "Sending") {                 // the tuning button belongs at the top
      const tune = document.createElement("div");
      tune.className = "actions";
      tune.style.padding = "0 0 10px";
      const btn = document.createElement("button");
      btn.type = "button"; btn.className = "btn"; btn.id = "autotune";
      btn.textContent = "Auto tune…";
      btn.title = "Measure the fastest pacing these lights accept, using every light";
      const status = document.createElement("span");
      status.className = "mono"; status.id = "autotunestatus";
      status.style.fontSize = "12px";
      btn.onclick = autotuneNow;
      tune.append(btn, status);
      body.insertBefore(tune, body.firstChild);     // top of the card, above the knobs
    }
    const advanced = items.filter((m) => m.advanced);
    if (advanced.length) {
      const box = document.createElement("details");
      box.className = "adv";
      box.open = !!ADV_OPEN[group];
      box.ontoggle = () => { ADV_OPEN[group] = box.open; };
      const summary = document.createElement("summary");
      summary.textContent = "Advanced";
      const inner = document.createElement("div");
      inner.className = "advbody";
      advanced.forEach((m) => inner.appendChild(settingRow(m)));
      box.append(summary, inner);
      body.appendChild(box);
    }
    if (group === "Home Assistant") {
      // test the URL/token where they are edited, not in a separate strip
      const conn = document.createElement("div");
      conn.className = "actions";
      conn.style.padding = "10px 0 0";
      const btn = document.createElement("button");
      btn.type = "button"; btn.className = "btn"; btn.id = "testconn";
      btn.textContent = "Test connection";
      const status = document.createElement("span");
      status.className = "mono"; status.id = "connstatus";
      status.style.fontSize = "12px";
      btn.onclick = testConnection;
      conn.append(btn, status);
      body.appendChild(conn);
    }
    card.appendChild(body);
    host.appendChild(card);
  });
  refreshVisibility();
}

/* ------------------------------------------------------------------ data -- */
let ENTITIES = null;
let MONITORS = null;

async function loadMonitors() {
  try {
    MONITORS = await fetch("/api/monitors").then((r) => r.json());
  } catch (e) {
    MONITORS = { ok: false, monitors: [], detail: e.message };
  }
  return MONITORS;
}

async function loadEntities(force) {
  const note = $("lightsource");
  try {
    const r = await fetch("/api/lights" + (force ? "?refresh=1" : ""));
    ENTITIES = await r.json();
  } catch (e) {
    ENTITIES = { ok: false, lights: [], detail: e.message };
  }
  if (note) {
    if (ENTITIES.ok) {
      const areas = (ENTITIES.areas || []).length;
      note.textContent = `${ENTITIES.count} light(s) from Home Assistant`
        + (areas ? ` in ${areas} area${areas === 1 ? "" : "s"}` : "")
        + " — pick one per row.";
    } else {
      note.textContent = `Typing entity ids by hand: ${ENTITIES.detail}.`;
    }
  }
  return ENTITIES;
}

async function reload() {
  const focusBefore = captureFocus();
  let data;
  try {
    const r = await fetch("/api/config");
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    data = await r.json();
  } catch (e) {
    $("loaderror").innerHTML =
      `<div class="banner">Could not load settings from the server (${esc(e.message)}).
       The backend may still be starting — retry in a moment.</div>`;
    return;
  }
  LASTCONFIG = data;
  $("loaderror").innerHTML = "";
  try {                                   // what each light is currently compensated by
    CAL_CURRENT = await fetch("/api/calibration", { cache: "no-store" })
      .then((r) => r.json()).then((d) => d.lights || {});
  } catch (e) { CAL_CURRENT = {}; }
  META = data.meta;
  CFG = data.settings;
  if (Array.isArray(data.zone_grid)) {
    ZONE_ROWS = data.zone_grid[0];
    ZONE_COLS = data.zone_grid[1];
    ZONE_COUNT = data.zone_count || ZONE_ROWS * ZONE_COLS;
  }
  SAVED = data.saved_settings || {};
  LIGHTS = parseMap(CFG.LIGHT_MAP || "");
  if (ENTITIES === null) await loadEntities(false);   // first paint only
  if (MONITORS === null) await loadMonitors();
  $("version").textContent = data.version ? "v" + data.version : "";
  $("version").title = "HASS Ambilights " + (data.version || "");
  $("cfgpath").textContent = data.config_path;
  $("hapill").textContent = data.ha_url;
  renderSettings();
  renderLights();
  lightsTouched = false;          // rehydrated from the server: nothing edited here
  restoreFocus(focusBefore);      // a refresh must not yank the caret out of a field
  setDirty(!!data.unsaved, false); // live values that the file doesn't have yet
}

// settings a Save may include: the hidden legacy aliases must never be written back
const visibleNames = () => new Set(META.filter((m) => !m.hidden).map((m) => m.name));

function applyLive() {
  clearTimeout(liveTimer);
  liveTimer = setTimeout(async () => {
    const seq = ++liveSeq;
    if (lightsTouched) CFG.LIGHT_MAP = serializeMap(LIGHTS);   // lights/zones are live too
    const settings = {};
    const visible = visibleNames();
    Object.keys(CFG).forEach((k) => {
      if (!NOT_LIVE.includes(k) && visible.has(k)) settings[k] = CFG[k];
    });
    try {
      const r = await fetch("/api/config", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ settings, persist: false }),
      });
      if (seq !== liveSeq) return;                 // a newer edit won
      const data = await r.json();
      if (!data.ok) { toast("Ignored: " + data.errors.join(" · "), true); return; }
      LASTCONFIG = LASTCONFIG || {};
      LASTCONFIG.restart_required = data.restart_required || [];
      // the server normalises (HA_URL loses a trailing slash, numbers round): show
      // what was stored, or the field and the app disagree until the next reload
      if (data.settings) {
        Object.entries(data.settings).forEach(([key, value]) => {
          if (key in CFG && key !== "HA_TOKEN" && String(CFG[key]) !== String(value)) {
            CFG[key] = value;
            const el = document.getElementById(`set-${key}`);
            if (el && el !== document.activeElement && el.type !== "checkbox") el.value = value;
          }
        });
      }
    } catch (e) {
      toast("Live apply failed: " + e.message, true);
    }
  }, 350);
}

async function save() {
  // only re-serialise when the lights editor actually changed: doing it on every
  // save reformatted the file's own LIGHT_MAP (spacing, zone order) for no reason
  if (lightsTouched) CFG.LIGHT_MAP = serializeMap(LIGHTS);
  $("save").disabled = true;
  try {
    const r = await fetch("/api/config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ settings: Object.fromEntries(
        Object.entries(CFG).filter(([k]) => visibleNames().has(k))) }),
    });
    const data = await r.json();
    if (!data.ok) {
      toast("Rejected: " + data.errors.join(" · "), true);
      $("save").disabled = false;
      return;
    }
    let msg = data.persisted === false ? "Applied (not saved)" : "Saved & applied";
    if (data.restart_required.length) {
      if (data.restarting === false) {
        msg += " — restart to apply " + data.restart_required.join(", ");
      } else {
        const port = (data.settings || {}).BIND_PORT;
        const moved = ["BIND_HOST", "BIND_PORT"].some((n) => data.restart_required.includes(n));
        msg += " — restarting to apply " + data.restart_required.join(", ")
             + (moved && port ? ` (moving to port ${port})` : "");
        watchRestart(moved ? port : null);
      }
    }
    if (data.connection && data.connection.detail !== "unchanged") {
      msg += " · HA: " + data.connection.detail;
      if (!data.connection.ok) { toast(msg, true); await reload(); return; }
    }
    toast(msg);
    await reload();
  } catch (e) {
    toast("Save failed: " + e.message, true);
    $("save").disabled = false;
  }
}

async function revertToSaved() {
  if (SAVED && Object.keys(SAVED).length) {
    await fetch("/api/config", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ settings: SAVED, persist: false }),
    }).catch(() => {});
  }
  await reload();
  toast("Reverted to the saved file");
}

async function resetDefaults() {
  if (!confirm("Reset every setting to its default and rewrite config.json?")) return;
  try {
    const r = await fetch("/api/config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ reset: true }),
    });
    const data = await r.json();
    if (!data.ok) { toast("Rejected: " + data.errors.join(" · "), true); return; }
    toast("Defaults restored");
    await reload();
  } catch (e) {
    toast("Reset failed: " + e.message, true);
  }
}

async function watchRestart(port) {
  const moved = port && String(port) !== location.port;
  const target = moved ? `${location.protocol}//${location.hostname}:${port}/` : null;
  const started = Date.now();
  while (Date.now() - started < 40000) {
    await new Promise((res) => setTimeout(res, 700));
    try {
      if (target) {
        // a different port is a different origin: no-cors resolves when it answers
        await fetch(target, { mode: "no-cors", cache: "no-store" });
        location.href = target;
        return;
      }
      const r = await fetch("/health", { cache: "no-store" });
      if (r.ok) { location.reload(); return; }
    } catch (e) { /* still down */ }
  }
  toast(target ? `Look for it on ${target} — or start HASS Ambilights again`
                : "It did not come back on its own — start HASS Ambilights again", true);
}


/* ---------------------------------------------------------- calibration -- */
// Six steps per light, one slider at a time. Level comes from three measured points, white
// from its own kelvin, and each primary from how hard it can be pushed before it outshines
// the others - a bulb's maximum output varies by colour, sometimes by a factor of two.
// Hue and saturation are not calibrated: the screen already knows them, and nobody can
// eyeball "rotate red eight degrees".
const CAL_FLOWS = { level: ["floor", "ceiling"], colour: ["red", "green", "blue"] };
const CAL_STEPS = [];                       // filled per flow - never the same array as a flow
async function calCall(payload) {
  const r = await fetch("/api/calibration", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  return r.json();
}
const CAL_FRAMES = { floor: [0, 0, 0], ceiling: [255, 255, 255],
                     red: [255, 0, 0], green: [0, 255, 0], blue: [0, 0, 255] };
const CAL_START = { floor: 0, ceiling: 255, red: 255, green: 255, blue: 255 };
const CAL_HELP = {
  floor: "The black frame. Raise it until the lamp is as dim as it goes without flickering "
         + "or stepping unevenly - this is the lowest brightness it will be sent. 0 is fine "
         + "for a lamp that dims cleanly.",
  ceiling: "The white frame. Set the highest brightness you want this light to reach, then "
           + "nudge the colour temperature until the lamp's white matches the screen's.",
  red: "Make this as bright as green and blue will be - this is what stops one colour "
       + "outshining the others.",
  green: "Same apparent brightness as red. Green usually looks brightest at equal power.",
  blue: "Same apparent brightness again. Blue usually needs the most pushing.",
};

const CAL = {
  entity: null, index: 0, queue: [], qindex: 0, active: false, busy: false,
  values: {}, kelvin: null, white_scale: 1.0,
};

function calDefaults() {
  // every value, not just this flow's steps: the colour flow divides by white, which is not
  // one of its steps
  const values = {};
  Object.keys(CAL_START).forEach((frame) => { values[frame] = CAL_START[frame]; });
  return values;
}

function calStep() { return CAL_STEPS[CAL.index]; }

function calCaps() {
  // White is the reference the level curve already produces, so each colour is expressed as a
  // fraction of it - and a colour judged brighter than white is a value above 1. Dimming the
  // whole room to the strongest colour instead would mean nothing you set is what gets sent.
  const white = CAL.values.ceiling || 255;
  return { red: (CAL.values.red || 1) / white,
           green: (CAL.values.green || 1) / white,
           blue: (CAL.values.blue || 1) / white };
}

function calBody() {
  const step = calStep();
  const body = { action: "apply", entity: CAL.entity, frame: step,
                 brightness: CAL.values[step] };
  if (step === "ceiling" && CAL.kelvin) body.kelvin = CAL.kelvin;
  return body;
}

let CAL_TIMER = null, CAL_INFLIGHT = false, CAL_PENDING = false;
const CAL_DEBOUNCE_MS = 220;

function calApply(immediate) {
  if (immediate) {
    clearTimeout(CAL_TIMER); CAL_TIMER = null;
    return calSend();
  }
  clearTimeout(CAL_TIMER);
  CAL_TIMER = setTimeout(() => { CAL_TIMER = null; calSend(); }, CAL_DEBOUNCE_MS);
}

async function calSend() {
  if (!CAL.active) return;
  if (CAL_INFLIGHT) { CAL_PENDING = true; return; }
  CAL_INFLIGHT = true;
  let out;
  try {
    out = await calCall(calBody());
  } finally {
    CAL_INFLIGHT = false;
    if (CAL_PENDING) { CAL_PENDING = false; calApply(true); return; }
  }
  const sent = document.getElementById("cal-sent");
  if (sent) {
    sent.textContent = out.ok
      ? (out.mode === "color_temp"
          ? `sent ${out.kelvin}K at brightness ${out.brightness}`
          : `sent ${out.reference} at brightness ${out.brightness}`)
      : "send failed: " + (out.error || "unknown");
  }
}

async function openCalibration(flow) {
  const mapped = LIGHTS.map((l) => l.entity.trim()).filter(Boolean);
  if (!mapped.length) { toast("Pick a light first", true); return; }
  CAL.flow = flow === "colour" ? "colour" : "level";
  CAL_STEPS.length = 0;
  CAL_FLOWS[CAL.flow].forEach((s) => CAL_STEPS.push(s));
  CAL.queue = mapped;
  CAL.qindex = 0;
  CAL.active = false;
  if (!(await calEnter(CAL.queue[0]))) return;
  CAL.active = true;
  renderCalibration();
}

async function calEnter(entity) {
  CAL.entity = entity;
  CAL.index = 0;
  CAL.values = calDefaults();
  CAL.kelvin = null;
  // start from this light's own stored points, not the previous lamp's
  const known = (CAL_CURRENT || {})[entity] || {};
  Object.keys(CAL_START).forEach((frame) => {
    if (known[frame] != null) CAL.values[frame] = Math.round(Number(known[frame]));
  });
  CAL.white_scale = Number(known.white_scale || 1);
  if (known.cap_red != null && known.cap_green != null && known.cap_blue != null) {
    // keep the ratios, expressed on the 1-255 scale the sliders use
    const peak = Math.max(known.cap_red, known.cap_green, known.cap_blue) || 1;
    CAL.values.red = Math.round(255 * known.cap_red / peak);
    CAL.values.green = Math.round(255 * known.cap_green / peak);
    CAL.values.blue = Math.round(255 * known.cap_blue / peak);
  }
  const started = await calCall({ action: CAL.active ? "switch" : "start", entity });
  if (!started.ok) { toast("Calibration: " + started.error, true); return false; }
  return true;
}

async function closeCalibration() {
  CAL.active = false;
  const done = await calCall({ action: "end" });
  await reload();
  toast(`Calibration finished${done.restored ? ` · ${done.restored} light(s) restored` : ""}`);
}

function renderCalibration() {
  const step = calStep();
  const host = $("settings");
  const slider = (id, label, min, max, value) => `
    <div class="row"><div><div class="label">${label}</div></div>
      <div class="ctl"><input type="range" id="${id}" min="${min}" max="${max}"
        step="1" value="${value}"><input type="number" id="${id}-n"
        min="${min}" max="${max}" step="1" value="${value}"></div></div>`;
  const patch = `rgb(${CAL_FRAMES[step].join(",")})`;
  host.innerHTML = `
    <div class="card" id="calibration">
      <h2>Calibrate ${esc(CAL.entity)}</h2>
      <div class="body">
        <div class="banner" style="border-color:rgba(210,153,34,.5);background:rgba(210,153,34,.08);color:#e3b341">
          Turn off Windows Night Light and HDR first, and judge with the room lit the way
          you normally use it. The other lights are switched off while you work; they come
          back when you finish.
        </div>
        <div style="display:flex;gap:16px;align-items:center;margin:12px 0">
          <div style="flex:0 0 120px;height:120px;border-radius:10px;border:1px solid var(--line);
               background:${patch}" aria-label="reference colour"></div>
          <div>
            <div class="mono" style="font-size:12px;color:var(--muted)">
              light ${CAL.qindex + 1} of ${CAL.queue.length || 1} · step ${CAL.index + 1} of ${CAL_STEPS.length}
              · ${step}
            </div>
            <div style="margin-top:6px;max-width:46ch">${CAL_HELP[step] || ""}</div>
            <div class="mono" id="cal-sent" style="margin-top:8px;font-size:12px"></div>
          </div>
        </div>
        ${slider("cal-level", "Brightness", 0, 255, CAL.values[step])}
        ${step === "ceiling" ? `
          <div class="row"><div><div class="label">White temperature</div>
            <div class="help">Left is warmer, right is cooler. Leave it alone if the
            lamp's white already matches the screen.</div></div>
            <div class="ctl"><input type="range" id="cal-kelvin" min="2000" max="9009"
              step="50" value="${CAL.kelvin || 6500}"><input type="number" id="cal-kelvin-n"
              min="2000" max="9009" step="50" value="${CAL.kelvin || 6500}"></div></div>` : ""}
        <div class="actions" style="padding:10px 0 0">
          <button class="btn primary" id="cal-next" type="button">Looks right</button>
          <button class="btn" id="cal-skip" type="button">Skip</button>
          <button class="btn" id="cal-back" type="button">Back</button>
          <button class="btn" id="cal-end" type="button">Finish</button>
        </div>
      </div>
    </div>`;

  const wireSlider = (id, onChange) => {
    const range = $(id), num = $(`${id}-n`);
    if (!range) return;
    const set = (v) => {
      const n = Math.min(+range.max, Math.max(+range.min, Math.round(+v)));
      onChange(n); range.value = n; if (num) num.value = n; calApply();
    };
    range.oninput = () => set(range.value);
    if (num) num.onchange = () => set(num.value);
  };
  wireSlider("cal-level", (v) => { CAL.values[calStep()] = v; });
  wireSlider("cal-kelvin", (v) => { CAL.kelvin = v; });

  $("cal-next").onclick = async () => {
    const body = { action: "commit", entity: CAL.entity };
    if (CAL.flow === "level") {
      body.floor = CAL.values.floor;
      body.ceiling = CAL.values.ceiling;
      if (step === "ceiling" && CAL.kelvin) body.kelvin = CAL.kelvin;
    } else {
      body.caps = calCaps();
    }
    const out = await calCall(body);
    if (!out.ok) { toast("Could not save: " + out.error, true); return; }
    advance();
  };
  $("cal-skip").onclick = advance;
  $("cal-back").onclick = () => {
    if (CAL.index > 0) { CAL.index -= 1; renderCalibration(); calApply(true); }
  };
  $("cal-end").onclick = closeCalibration;
  CAL.busy = false;
  calApply(true);
}

async function advance() {
  if (CAL.index + 1 < CAL_STEPS.length) {
    CAL.index += 1;
    renderCalibration();
    return;
  }
  if (CAL.qindex + 1 < CAL.queue.length) {
    CAL.qindex += 1;
    const next = CAL.queue[CAL.qindex];
    toast(`Next light: ${next}`);
    calEnter(next).then((ok) => { if (ok) renderCalibration(); else closeCalibration(); });
    return;
  }
  closeCalibration();
}

/* ----------------------------------------------------------------- wiring -- */
// Bind defensively: a missing element used to throw here and kill the whole
// script before the first render, leaving a blank page instead of a hint.
function on(id, event, handler) {
  const el = $(id);
  if (el) el.addEventListener(event, handler);
  else console.error(`UI element #${id} is missing - not binding ${event}`);
  return el;
}
on("save", "click", save);
on("revert", "click", revertToSaved);
on("reset", "click", resetDefaults);
on("addlight", "click", addLight);
on("refreshlights", "click", async () => {
  await loadEntities(true);
  renderLights();
  toast((ENTITIES.ok ? `${ENTITIES.count} light(s) loaded` : "Could not load lights: " + ENTITIES.detail),
        !ENTITIES.ok);
});


/* ------------------------------------------------------------------ live -- */
function hexFromXy(x, y) {
  if (x == null || y == null || y <= 0) return null;
  const X = x / y, Y = 1, Z = (1 - x - y) / y;
  const lin = [
    3.2406 * X - 1.5372 * Y - 0.4986 * Z,
    -0.9689 * X + 1.8758 * Y + 0.0415 * Z,
    0.0557 * X - 0.2040 * Y + 1.0570 * Z,
  ];
  const enc = (v) => {
    v = Math.max(0, Math.min(1, v));
    return v <= 0.0031308 ? v * 12.92 : 1.055 * Math.pow(v, 1 / 2.4) - 0.055;
  };
  return "#" + lin.map((v) => Math.round(enc(v) * 255).toString(16).padStart(2, "0")).join("");
}

// Write only when the value actually differs: a value that is set to what it
// already was still costs a style recalculation, and on WebView2 a page that is
// rebuilt every second makes the mouse cursor flicker as hit-testing resets.
function setText(node, value) {
  const text = String(value);
  if (node.textContent !== text) node.textContent = text;
}

function setBackground(node, colour) {
  // compare what we last set: the browser normalises hex to rgb() when read back,
  // so reading style.backgroundColor never matches the value we passed in
  if (node.dataset.bg === colour) return;
  node.dataset.bg = colour;
  node.style.background = colour;
}

function setTitle(node, text) {
  if (node.title !== text) node.title = text;
}

const LIVE_ROWS = new Map();          // entity id -> the row built for it

function liveRow(entity) {
  let row = LIVE_ROWS.get(entity);
  if (row) return row;
  const block = document.createElement("div");
  block.className = "lightlive";
  block.dataset.entity = entity;
  const name = document.createElement("div");
  name.className = "name";
  const bar = document.createElement("div");
  bar.className = "bar";
  const mini = document.createElement("span");
  mini.className = "mini";
  const meta = document.createElement("span");
  meta.className = "meta";
  bar.append(mini, meta);
  const counters = document.createElement("div");
  counters.className = "meta";
  block.append(name, bar, counters);
  row = { block, name, mini, meta, counters };
  LIVE_ROWS.set(entity, row);
  return row;
}

function renderLightLive(health) {
  const host = $("lightlive");
  const lights = (health && health.lights) || [];
  if (!lights.length) {
    if (!host.querySelector(".lightlive.empty")) {
      host.innerHTML = '<div class="lightlive empty"><div class="name">no lights configured</div></div>';
    }
    return;
  }
  const placeholder = host.querySelector(".lightlive.empty");
  if (placeholder) placeholder.remove();

  const seen = new Set();
  lights.forEach((l, index) => {
    const colour = l.colour || null;
    const hex = colour && colour.preview ? colour.preview.hex
      : (colour && colour.xy ? hexFromXy(colour.xy[0], colour.xy[1]) : null);
    const sent = l.last_sent;
    const row = liveRow(l.entity);
    seen.add(l.entity);

    if (row.name.textContent !== l.entity) {
      row.name.textContent = l.entity;
    }
    setTitle(row.name, l.entity);
    setBackground(row.mini, hex || "#111");
    const brightness = colour && colour.preview ? colour.preview.brightness
      : (sent && sent.brightness != null ? sent.brightness : null);
    setText(row.meta, (hex || "no frame yet")
      + (brightness != null ? " · bri " + brightness : "")
      + " · " + ((l.zones || []).join(",") || "all"));
    setText(row.counters, `${l.posts} posts · ${l.busy} busy · ${l.errors} errors`);

    // keep order without moving nodes that are already in place
    if (host.children[index] !== row.block) host.insertBefore(row.block, host.children[index] || null);

    const chip = document.querySelector(`.chip[data-chip="${CSS.escape(l.entity)}"]`);
    if (chip && hex) setBackground(chip, hex);
  });

  [...LIVE_ROWS.keys()].forEach((entity) => {
    if (seen.has(entity)) return;
    LIVE_ROWS.get(entity).block.remove();
    LIVE_ROWS.delete(entity);
  });
}

async function tick() {
  try {
    const h = await fetch("/health").then((r) => r.json());
    $("dot").className = "dot on";
    $("conn").textContent = h.paused ? "paused" : "connected";
    if (typeof h.paused === "boolean" && h.paused !== lightsPaused) {
      lightsPaused = h.paused;
      paintPause();
    }
    const s = h.stats || {};
    if (lastPosts !== null && lastPostT !== null && s.posts >= lastPosts) {
      const dt = (performance.now() - lastPostT) / 1000;
      if (dt > 0.3) { rate = (s.posts - lastPosts) / dt; lastPosts = s.posts; lastPostT = performance.now(); }
    } else { lastPosts = s.posts ?? 0; lastPostT = performance.now(); }
    $("s-posts").textContent = s.posts ?? "–";
    $("s-rate").textContent = rate ? rate.toFixed(1) + " /s" : "–";
    $("s-age").textContent = s.age_ms != null ? s.age_ms.toFixed(0) + " ms" : "–";
    $("s-prep").textContent = s.prep_ms != null ? s.prep_ms.toFixed(1) + " ms" : "–";
    $("s-cycle").textContent = s.cycle_ms != null ? s.cycle_ms.toFixed(0) + " ms" : "–";
    $("s-pace").textContent = (s.pace_ms ?? "–") + " ms / " + (s.transition ?? "–") + " s";
    $("s-err").textContent = `${s.busy ?? 0} · ${s.radio_stalls ?? 0} · ${s.timeouts ?? 0}`
      + (s.frame_errors ? ` · ${s.frame_errors} frame errors` : "");
    $("s-err").title = s.last_frame_error ? "last frame error: " + s.last_frame_error : "";
    $("s-idle").textContent = s.idle ? "yes" : "no";
    if (s.calibrating) $("s-cal").textContent = "running…";
    else if (s.calibration) {
      $("s-cal").textContent = s.calibration.error
        ? "failed"
        : s.calibration.dry_run ? "dry run"
        : `du'v' ${s.calibration.worst_duv} · dE ${s.calibration.worst_de}`;
    } else $("s-cal").textContent = "–";

    renderLightLive(h);

    const zones = await fetch("/regions").then((r) => r.json()).catch(() => null);
    const zb = $("zonebits");
    zb.style.setProperty("--zone-cols", ZONE_COLS);
    if (zb.children.length !== ZONE_COUNT) {   // draw the grid before the first frame
      zb.innerHTML = "";
      for (let i = 1; i <= ZONE_COUNT; i++) {
        const d = document.createElement("div");
        d.title = `zone ${i}`;
        zb.appendChild(d);
      }
      markUsedZones();
    }
    if (zones && Array.isArray(zones.zones) && zones.zones.length === ZONE_COUNT) {
      zones.zones.forEach((z, i) => {
        const cell = zb.children[i];
        const p = z && z.preview;
        const hex = p ? p.hex : (z && z.xy ? hexFromXy(z.xy[0], z.xy[1]) : null);
        setBackground(cell, hex || "#222932");
        // the swatch is the payload colour at the brightness that gets sent
        setTitle(cell, `zone ${i + 1}` + (p
          ? ` · ${p.hex} · brightness ${p.brightness} · xy ${p.xy[0]}, ${p.xy[1]}`
          : " · no data"));
      });
      markUsedZones();
    }
  } catch (e) {
    $("dot").className = "dot bad";
    $("conn").textContent = "offline";
  }
}

async function autotuneNow() {
  const status = $("autotunestatus");
  const howMany = LIGHTS.filter((l) => l.entity.trim()).length || 1;
  if (!confirm(`Auto tune sends a short burst of commands to all ${howMany} light`
             + `${howMany === 1 ? "" : "s"}, brightening and dimming them for about `
             + "ten seconds, then picks the fastest pacing they accepted and matches "
             + "the capture rate to it.\n\nContinue?")) return;
  $("autotune").disabled = true;
  status.textContent = "measuring…";
  try {
    const r = await fetch("/api/autotune", { method: "POST" });
    const data = await r.json();
    if (!data.ok) { status.textContent = "✖ " + (data.error || "could not start"); return; }
    for (let i = 0; i < 120; i++) {
      await new Promise((res) => setTimeout(res, 500));
      const h = await fetch("/health").then((x) => x.json());
      const s = h.stats || {};
      if (s.autotuning) continue;
      const report = s.autotune || {};
      if (report.ok) {
        const lights = report.light_count || 0;
        const message = `✔ ${report.floor.toFixed(2)}–${report.ceiling.toFixed(2)} s`
          + (lights ? ` · ${lights} light${lights === 1 ? "" : "s"}` : "")
          + (report.fps ? ` · ${report.fps} fps` : "")
          + (report.busy_at_ms ? ` (rejected at ${report.busy_at_ms} ms)` : " (no rejections)")
          + ((LASTCONFIG && LASTCONFIG.version) ? ` · v${LASTCONFIG.version}` : "");
        await reload();                 // applied live; the badge asks you to save
        const fresh = $("autotunestatus");   // reload rebuilds the card
        if (fresh) { fresh.textContent = message; fresh.style.color = "var(--ok)"; }
      } else {
        status.textContent = "✖ " + (report.error || "no result");
        status.style.color = "var(--bad)";
      }
      return;
    }
    status.textContent = "✖ timed out";
  } catch (e) {
    status.textContent = "✖ " + e.message;
    status.style.color = "var(--bad)";
  } finally {
    $("autotune").disabled = false;
  }
}

async function testConnection() {
  const body = { HA_URL: CFG.HA_URL };
  const typed = (CFG.HA_TOKEN && CFG.HA_TOKEN !== "<set>" && CFG.HA_TOKEN !== "--clear--")
    ? CFG.HA_TOKEN : "";
  if (typed) body.HA_TOKEN = typed;
  $("connstatus").textContent = "testing…";
  try {
    const r = await fetch("/api/test-connection", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    }).then((x) => x.json());
    $("connstatus").textContent = (r.ok ? "✔ " : "✖ ") + r.detail;
    $("connstatus").style.color = r.ok ? "var(--ok)" : "var(--bad)";
  } catch (e) {
    $("connstatus").textContent = "✖ " + e.message;
    $("connstatus").style.color = "var(--bad)";
  }
}
let notifiedVersion = null;

async function pollUpdate() {
  let u;
  try {
    u = await fetch("/api/update?refresh=1").then((r) => r.json());
  } catch (e) {
    return;                                  // the banner is optional furniture
  }
  const box = $("updatebanner");
  if (!u.available) { box.hidden = true; return; }
  // The check runs on its own schedule (first pass 8s after boot), so the page cannot ask
  // once at load and assume the answer is final - that is why a release went unnoticed.
  if (u.latest && u.latest !== notifiedVersion) {
    notifiedVersion = u.latest;
    toast(`Version ${u.latest} is available (you have ${u.current})`);
    document.title = `(${u.latest}) HASS Ambilights`;
    const footer = $("version");
    if (footer && !footer.textContent.includes("update")) {
      footer.textContent = footer.textContent.replace(/\s*$/, "")
        + ` · update ${u.latest} available`;
    }
  }
  box.hidden = false;
  box.className = "banner";
  let what = `Version <b>${esc(u.latest)}</b> is available (you have ${esc(u.current)}).`;
  if (u.mode === "apply" && u.installable) {
    what += u.applying ? " Installing…" : " It installs itself; nothing to do.";
  } else if (u.downloaded && u.installable) {
    what += " Downloaded and verified - ready to install.";
  } else if (u.download_error) {
    what += " The download failed: " + esc(u.download_error);
  } else if (u.downloading) {
    what += " Downloading…";
  } else if (u.mode === "check") {
    what += " Automatic updates are set to check only - download it from the release page.";
  } else if (u.mode === "off") {
    what += " Automatic updates are off.";
  }
  box.innerHTML = what + " "
    + (u.installable && !(u.mode === "apply")
        ? '<button class="btn primary" id="doupdate" type="button">Install now</button> '
        : "")
    + `<a href="${esc(u.url)}" target="_blank" rel="noopener">release notes</a>`;
  const btn = $("doupdate");
  if (btn) btn.onclick = installUpdate;
}

async function installUpdate() {
  const btn = $("doupdate");
  if (btn) { btn.disabled = true; btn.textContent = "Installing…"; }
  try {
    const r = await fetch("/api/update", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action: "install" }),
    }).then((x) => x.json());
    if (!r.ok) throw new Error(r.detail || r.error || "the installer did not start");
  } catch (e) {
    const box = $("updatebanner");
    box.hidden = false;
    box.className = "banner";
    box.textContent = "Update failed: " + e.message;
  }
}

window.addEventListener("beforeunload", (e) => {
  if (dirty) { e.preventDefault(); e.returnValue = ""; }
});
pollUpdate();
// the server checks on its own clock (first pass 8s after boot, then UPDATE_INTERVAL), so the
// page has to keep asking rather than asking once
setInterval(pollUpdate, 30000);
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) pollUpdate();
});
setInterval(pollUpdate, 60000);
reload()
  .then(() => { tick(); setInterval(tick, 1000); })
  .catch((e) => {
    $("loaderror").innerHTML =
      `<div class="banner">The settings page failed to start (${esc(e.message)}).`
      + " Reload the page; if it stays empty, check the server log.</div>";
    console.error(e);
  });
</script>
</body>
</html>
"""
GEOMETRY_REV = 0            # bumped when the light/zone map changes at runtime



def _spec(name, kind, default, group, label, help_text="", **kw):
    return {"name": name, "type": kind, "default": default, "group": group,
            "label": label, "help": help_text, **kw}


SETTINGS = [
    _spec("HA_URL", "string", "http://homeassistant.local:8123", "Home Assistant", "URL",
          "Base URL of your Home Assistant, e.g. http://homeassistant.local:8123"),
    _spec("HA_TOKEN", "secret", "", "Home Assistant", "Long-lived token",
          "Create one in Home Assistant: profile -> Security -> Long-lived access tokens. "
          "Stored in secrets.json (chmod 600), never sent back to the browser."),
    _spec("COLOUR_BLEND", "float", 0.5, "Colour", "Colour model",
          "0 = the region's average colour, 1 = its most prominent coloured cluster, "
          "and anything between is a blend. 0.5 is the default.",
          min=0.0, max=1.0, step=0.05, scale=1.0, ends=("mean", "dominant")),
    _spec("SEND_BRIGHTNESS", "bool", True, "Colour", "Send brightness",
          "Turn brightness updates off to leave the lamp's level alone."),
    _spec("BRIGHTNESS_FOLLOW_COLOUR", "bool", True, "Colour", "Brightness follows colour",
          "On: brightness blends the same way the colour does. Off: set it separately."),
    _spec("BRIGHTNESS_BLEND", "float", 0.5, "Colour", "Brightness blend",
          "0 = the zone's average luminance, 1 = the dominant cluster's own luminance.",
          min=0.0, max=1.0, step=0.05, ends=("zone mean", "dominant"),
          show_if={"BRIGHTNESS_FOLLOW_COLOUR": False}),
    # accepted from old config files and scripts; folded into the two sliders above
    _spec("COLOR_ALGO", "enum", "dominant", "Colour", "Colour model (legacy)",
          "Deprecated: set Colour model instead.", values=["mean", "dominant"],
          hidden=True, advanced=True, legacy=True),
    _spec("DOMINANT_MIX", "float", 0.5, "Colour", "Dominant mix (legacy)",
          "Deprecated: set Colour model instead.", min=0.0, max=1.0, step=0.05, hidden=True,
          advanced=True, legacy=True),
    _spec("DOMINANT_LUMINANCE", "enum", "cluster", "Colour", "Dominant brightness (legacy)",
          "Deprecated: set Brightness blend instead.", values=["cluster", "region"],
          hidden=True, advanced=True, legacy=True),
    _spec("CHROMA_FLOOR", "float", 0.010, "Colour", "Neutral threshold",
          "du'v' below this counts as neutral when picking the dominant colour.",
          min=0.001, max=0.05, step=0.001, advanced=True, show_if={"COLOUR_BLEND": {"$gt": 0.001}}),
    _spec("HUE_BINS", "int", 24, "Colour", "Hue bins",
          "Dominant mode's hue resolution (24 = 15° buckets, averaged with their "
          "neighbours). Lower merges similar hues; higher separates them but can "
          "flicker.",
          min=6, max=72, advanced=True, show_if={"COLOUR_BLEND": {"$gt": 0.001}}),
    _spec("SATURATION_BOOST", "bool", False, "Calibration", "Saturation boost",
          "Push chroma away from white as the frame gets brighter. Off sends the "
          "measured colour untouched.", advanced=True),
    _spec("SATURATION_GAIN", "float", 0.8, "Colour", "Boost strength",
          "k = 1 + gain * luminance^curve, capped at max. Only used when boost is on.",
          min=0.0, max=2.0, step=0.05, advanced=True, show_if={"SATURATION_BOOST": True}),
    _spec("SATURATION_CURVE", "float", 0.6, "Colour", "Boost curve",
          "Lower = the boost kicks in at darker frames.", min=0.2, max=2.0, step=0.05, advanced=True, show_if={"SATURATION_BOOST": True}),
    _spec("SATURATION_MAX", "float", 2.2, "Colour", "Boost cap",
          "Upper bound for k. Gamut clamping applies on top.", min=1.0, max=4.0, step=0.1, advanced=True, show_if={"SATURATION_BOOST": True}),
    _spec("SEND_MODE", "enum", "xy", "Colour", "Payload colour space",
          "xy = chromaticity (precise, recommended). rgb = legacy rgb_color.",
          values=["xy", "rgb"], advanced=True),
    _spec("BRIGHTNESS_PROFILE", "enum", "perceptual", "Colour", "Brightness curve",
          "The curve from a frame's brightness to what is sent, between each light's floor "
          "and ceiling. perceptual = CIELAB L* response (default). linear = physical light. "
          "gamma = perceptual raised to the gamma below. smooth = S-curve, softer at both ends.",
          values=["perceptual", "linear", "gamma", "smooth"]),
    _spec("BRIGHTNESS_GAMMA", "float", 1.0, "Colour", "Brightness gamma",
          "Curve exponent for the gamma profile: above 1 dims the midtones, below 1 lifts "
          "them. 1.0 is the perceptual curve.", min=0.4, max=3.0, step=0.05,
          show_if={"BRIGHTNESS_PROFILE": "gamma"}),
    _spec("BRIGHTNESS_FROM", "enum", "lstar", "Calibration", "Brightness source",
          "luminance = physical light, lstar = perceptual CIELAB, value = brightest channel "
          "(hue has no effect).", values=["luminance", "lstar", "value"], advanced=True),

    _spec("ZONE_ROWS", "int", 3, "Capture", "Zone rows",
          "How many rows the screen is split into. Changing this re-splits every "
          "light's zones, so a mapping that uses zones beyond the new grid is rejected.",
          min=1, max=8),
    _spec("ZONE_COLS", "int", 3, "Capture", "Zone columns",
          "How many columns the screen is split into (3x3 by default, up to 8x8).",
          min=1, max=8),
    _spec("CAPTURE_FPS", "float", 12.0, "Capture", "Capture rate",
          "Screen samples per second. Sends are paced separately. Auto tune sets this "
          "from the pacing it measured.",
          min=1.0, max=60.0, step=0.1, advanced=True),
    _spec("CAPTURE_STRIDE", "int", 4, "Capture", "Pixel stride",
          "Use every Nth pixel: 1 = lossless and expensive, 4 = 1/16 of the pixels.",
          min=1, max=16, restart=False, advanced=True),
    _spec("IDLE_FPS", "float", 4.0, "Capture", "Idle rate",
          "Sampling rate while the screen is unchanged.", min=0.5, max=30.0, step=0.1, advanced=True),
    _spec("IDLE_AFTER", "int", 3, "Capture", "Idle after",
          "Identical frames before dropping to the idle rate.", min=0, max=60, advanced=True),
    _spec("MONITOR_PRIMARY", "bool", False, "Capture", "Always use the primary monitor",
          "Follow the display Windows marks as primary, whatever its position in the list. "
          "Overrides the Monitor choice."),
    _spec("MONITOR_INDEX", "int", 1, "Capture", "Monitor",
          "Which screen to follow: 0 combines every monitor onto one canvas, 1 is "
          "the primary, 2+ are the others in the order mss reports them. Applies at once.",
          min=0, max=8, monitors=True),

    _spec("TRANSITION", "string", "auto", "Sending", "Transition",
          "'auto' matches the ramp to the achieved post interval; a number (seconds) "
          "pins it; 0 snaps.", advanced=True),
    _spec("POST_INTERVAL_FLOOR", "float", 0.15, "Sending", "Fastest pacing",
          "Minimum time between commands. Raise it if the Zigbee controller keeps resetting.",
          min=0.02, max=1.0, step=0.001),
    _spec("WHITE_MODE", "enum", "auto", "Sending", "White frames",
          "Bulbs with a colour-temperature channel render white with dedicated warm/cool "
          "LEDs - more accurate than mixing RGB, and it cannot tint a coloured frame. "
          "auto = use it whenever the frame is neutral; color_temp = only for neutral "
          "frames; xy = never.", values=["auto", "color_temp", "xy"], advanced=True),
    _spec("POST_INTERVAL_CEILING", "float", 0.6, "Sending", "Backoff ceiling",
          "Pacing is allowed to grow to this when the radio reports BUSY.",
          min=0.1, max=3.0, step=0.01),
    _spec("SEND_CONCURRENCY", "bool", True, "Sending", "Concurrent sends",
          "Issue each cycle's lights at once instead of waiting for each device ack.", advanced=True),
    _spec("MIN_DELTA_E", "float", 1.0, "Sending", "Colour deadband",
          "Skip a frame unless the colour moves this far (CIELAB dE76). Higher = fewer commands.",
          min=0.0, max=10.0, step=0.1, advanced=True),
    _spec("MIN_BRIGHTNESS_DELTA", "int", 4, "Sending", "Brightness deadband",
          "Skip a frame unless brightness moves this much (0-255).", min=0, max=64, advanced=True),
    _spec("RESEND_AFTER", "float", 3.0, "Sending", "Rescue interval",
          "Re-send an unconfirmed colour after this many seconds if nothing landed.",
          min=0.0, max=60.0, step=0.5, advanced=True),
    _spec("REQUEST_TIMEOUT", "float", 3.0, "Sending", "HA request timeout",
          "Seconds to wait for a command. A ZHA call answers only after the Zigbee exchange.",
          min=0.5, max=30.0, step=0.5, advanced=True),
    _spec("RADIO_PAUSE", "float", 2.0, "Sending", "Radio stall hold-off",
          "How long to stop sending after the coordinator reports a stall.",
          min=0.0, max=30.0, step=0.5, advanced=True),
    _spec("FAIL_THRESHOLD", "int", 3, "Sending", "Breaker threshold",
          "Consecutive host-level failures before pausing sends.", min=1, max=20, advanced=True),
    _spec("FAIL_COOLDOWN", "float", 10.0, "Sending", "Breaker cooldown",
          "Seconds to pause when Home Assistant is unreachable.", min=1.0, max=300.0, step=1.0, advanced=True),
    _spec("DRY_RUN", "bool", False, "Sending", "Dry run",
          "Log payloads instead of sending them."),
    _spec("LIGHT_MAP", "string", "", "Lights", "Light map",
          "entity=zones; entity=zones - zones are 1-9 in reading order, or 'all'."),
]
SETTINGS.extend([
    _spec("BIND_HOST", "string", "127.0.0.1", "Server", "Listen address",
          "Interface for the settings UI. 127.0.0.1 = this machine only; 0.0.0.0 = anyone "
          "who can reach the port, and the UI has no login. Needs a restart.", restart=True),
    _spec("CLOSE_TO_TRAY", "bool", True, "Server", "Close to tray",
          "Closing the window hides it and keeps mirroring; use the tray icon to "
          "reopen it or quit. Turn off to quit when the window closes."),
    _spec("START_WITH_WINDOWS", "bool", False, "Server", "Start with Windows",
          "Adds a login entry that starts the app in the tray. Windows only; takes "
          "effect as soon as you save.",),
    _spec("UPDATE_MODE", "enum", "check", "Server", "Automatic updates",
          "What the app may do without asking. apply = check, download, install and "
          "restart; download = check and fetch the installer, then wait for a click; "
          "check = tell you a release exists; off = no checks at all. The installed "
          "Windows build is the only one that can install itself.",
          values=["apply", "download", "check", "off"]),
    _spec("BIND_PORT", "int", 8000, "Server", "Listen port",
          "TCP port for the settings UI. Needs a restart.", min=1, max=65535, restart=True),
])

SETTINGS_BY_NAME = {s["name"]: s for s in SETTINGS}
SECRETS_PATH = Path(os.getenv("SECRETS_FILE") or CONFIG_PATH.with_name("secrets.json"))
def bindable(host: str) -> bool:
    """Can this machine actually listen on that address?

    A saved-but-unbindable host used to kill the next start, leaving the settings
    page unreachable with the bad value already on disk.
    """
    try:
        infos = socket.getaddrinfo(host or "127.0.0.1", 0, type=socket.SOCK_STREAM)
    except OSError:
        return False
    for family, kind, proto, _canon, sockaddr in infos:
        try:
            with socket.socket(family, kind, proto) as probe:
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                probe.bind(sockaddr)
            return True
        except OSError:
            continue
    return False


def redact_url(text: str) -> str:
    """Drop user:password from anything we log or return."""
    return re.sub(r"(https?://)[^/@\s]+@", r"\1", text)


def host_for_url(host: str) -> str:
    """Bracket an IPv6 literal: http://::1:8000/ is not a URL."""
    return f"[{host}]" if ":" in host and not host.startswith("[") else host


def valid_bind_host(value: str) -> bool:
    """An address uvicorn can actually bind: wildcard, IP literal or hostname."""
    import ipaddress
    import re

    host = (value or "").strip()
    if not host or "://" in host or "/" in host or " " in host:
        return False
    if host in ("0.0.0.0", "::", "localhost"):
        return True
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        if re.fullmatch(r"[0-9.]+", host):
            return False        # looks like an IP but isn't one (999.999.999.999)
    return bool(re.fullmatch(r"(?!-)[A-Za-z0-9-]{1,63}(?<!-)(\.(?!-)[A-Za-z0-9-]{1,63}(?<!-))*",
                            host))


def _env_bind_host() -> str:
    raw = _env("BIND_HOST", "127.0.0.1")
    if valid_bind_host(raw):
        return raw
    print(f"BIND_HOST {raw!r} is not an address this machine can bind - using 127.0.0.1",
          file=sys.stderr)
    return "127.0.0.1"


def _env_bind_port() -> int:
    raw = _env("BIND_PORT", "8000")
    try:
        port = int(raw)
    except ValueError:
        port = 0
    if not 1 <= port <= 65535:
        print(f"BIND_PORT {raw!r} must be between 1 and 65535 - using 8000", file=sys.stderr)
        return 8000
    return port


CLOSE_TO_TRAY = _env("CLOSE_TO_TRAY", "1") == "1"
BIND_HOST = _env_bind_host()
BIND_PORT = _env_bind_port()
SECRET_SET = "<set>"
SECRET_UNSET = "<unset>"


TRUEISH = {"true", "1", "yes", "on"}
FALSEISH = {"false", "0", "no", "off"}


def _coerce(spec, value):
    """Type-check, range-check, then accept. Never guess at a bad value.

    A JSON null used to become False (so DRY_RUN could be switched off by a
    null), a bool became 1.0, and out-of-range numbers were clamped and reported
    as applied. Silent conversion is how a safety switch flips without anyone
    meaning it to.
    """
    kind = spec["type"]
    if kind == "enum":
        if value not in spec["values"]:
            raise ValueError("must be one of " + ", ".join(spec["values"]))
        return value
    if kind == "secret":
        return "" if value is None else str(value).strip()
    if kind == "bool":
        if isinstance(value, bool):
            return value
        if isinstance(value, str) and value.strip().lower() in TRUEISH | FALSEISH:
            return value.strip().lower() in TRUEISH
        raise ValueError("must be true or false")
    if kind in ("int", "float"):
        if isinstance(value, bool) or value is None:
            raise ValueError("must be a number")
        try:
            number = float(value)
        except (TypeError, ValueError):
            raise ValueError("must be a number") from None
        if not math.isfinite(number):
            raise ValueError("must be a finite number")
        if kind == "int" and not float(number).is_integer():
            raise ValueError("must be a whole number")
        out = int(number) if kind == "int" else number
        low, high = spec.get("min"), spec.get("max")
        if low is not None and out < low:
            raise ValueError(f"must be at least {low}")
        if high is not None and out > high:
            raise ValueError(f"must be at most {high}")
        return out
    if kind == "string":
        # a null HA_URL used to become '' and break every later call silently;
        # a number is a fair way to spell a numeric string ("TRANSITION": 0.4)
        if isinstance(value, bool) or value is None or isinstance(value, (list, dict)):
            raise ValueError("must be text")
        return value if isinstance(value, str) else str(value)
    return "" if value is None else str(value)


def settings_snapshot() -> dict:
    """Current settings. Secrets are reported as set/unset, never as values."""
    out = {}
    for spec in SETTINGS:
        value = globals().get(spec["name"], spec["default"])
        if spec["type"] == "secret":
            out[spec["name"]] = SECRET_SET if value else SECRET_UNSET
        else:
            out[spec["name"]] = value
    return out


def persist_secrets() -> bool:
    """Write the token to its own 0600 file so config.json stays shareable."""
    try:
        if HA_TOKEN:
            SECRETS_PATH.write_text(json.dumps({"HA_TOKEN": HA_TOKEN}) + "\n")
            try:
                os.chmod(SECRETS_PATH, 0o600)
            except OSError:                     # Windows / mounted fs
                pass
        elif SECRETS_PATH.exists():
            SECRETS_PATH.unlink()
        return True
    except OSError as exc:
        log.warning("could not write %s: %s", SECRETS_PATH, exc)
        return False


def load_secrets() -> None:
    global HA_TOKEN
    if not SECRETS_PATH.exists():
        return
    try:
        data = json.loads(SECRETS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        log.error("ignoring %s: %s", SECRETS_PATH, exc)
        return
    token = str(data.get("HA_TOKEN") or "").strip()
    if token:
        HA_TOKEN = token
        log.info("loaded the Home Assistant token from %s", SECRETS_PATH)


# Keys in the user's file that this build does not know. They are carried through every
# save rather than deleted: a downgrade, a config edited ahead of the code, or a key from an
# extension must not lose data. Nothing reads them; they are written back untouched.
CONFIG_EXTRAS: dict = {}


def persist_config(path: Path | None = None) -> bool:
    path = path or CONFIG_PATH
    snapshot = settings_snapshot()
    PERSISTED.clear()
    PERSISTED.update(snapshot)
    data = {name: value for name, value in snapshot.items()
            if SETTINGS_BY_NAME.get(name, {}).get("type") != "secret"
            and not SETTINGS_BY_NAME.get(name, {}).get("legacy")}   # migrated, not kept
    for name in sorted(CONFIG_EXTRAS):    # theirs last, so ours still reads first
        data.setdefault(name, CONFIG_EXTRAS[name])
    try:
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        return True
    except OSError as exc:
        log.warning("could not write %s: %s", path, exc)
        return False


def _translate_legacy_colour(settings: dict) -> dict:
    """Fold the old COLOR_ALGO / DOMINANT_MIX / DOMINANT_LUMINANCE into the sliders.

    Old config files and scripts keep working; the new keys win when both appear.
    """
    if not isinstance(settings, dict):
        return settings
    out = dict(settings)
    if "COLOUR_BLEND" not in out:
        if "DOMINANT_MIX" in out:
            out["COLOUR_BLEND"] = out["DOMINANT_MIX"]
        elif "COLOR_ALGO" in out:
            algo = str(out["COLOR_ALGO"]).strip().lower()
            out["COLOUR_BLEND"] = 0.0 if algo == "mean" else 1.0
    if "DOMINANT_LUMINANCE" in out and "BRIGHTNESS_BLEND" not in out:
        mode = str(out["DOMINANT_LUMINANCE"]).strip().lower()
        out["BRIGHTNESS_BLEND"] = 0.0 if mode == "region" else 1.0
    for legacy in ("COLOR_ALGO", "DOMINANT_MIX", "DOMINANT_LUMINANCE"):
        out.pop(legacy, None)
    return out


SETTINGS_LOCK = threading.RLock()      # re-entrant: the loader applies from startup too


def apply_settings(payload: dict, persist: bool = True) -> tuple[dict, list[str]]:
    """Validate, apply at runtime and (optionally) persist. Never partial-applies."""
    if not isinstance(payload, dict):
        return {}, ["payload must be an object"]
    # old COLOR_ALGO/DOMINANT_MIX/DOMINANT_LUMINANCE become the sliders here - the
    # helper existed since 2.7.0 but nothing ever called it
    payload = _translate_legacy_colour(payload)
    with SETTINGS_LOCK:                # two saves must not lose one setting
        return _apply_settings_locked(payload, persist)


def _apply_settings_locked(payload: dict, persist: bool = True) -> tuple[dict, list[str]]:
    global TARGETS, GEOMETRY_REV
    new: dict = {}
    errors: list[str] = []
    for name, raw in payload.items():
        spec = SETTINGS_BY_NAME.get(name)
        if spec is None:
            errors.append(f"{name}: not a setting")
            continue
        try:
            new[name] = _coerce(spec, raw)
        except (TypeError, ValueError) as exc:
            errors.append(f"{name}: {exc}")
    if {"ZONE_ROWS", "ZONE_COLS"} & set(new):
        rows = int(new.get("ZONE_ROWS", ZONE_ROWS))
        cols = int(new.get("ZONE_COLS", ZONE_COLS))
        limit = rows * cols
        overflow = sorted({z for t in TARGETS for z in t.zones if z > limit})
        if overflow:
            errors.append(f"ZONE_ROWS/ZONE_COLS: {limit} zones, but the light mapping "
                          f"uses zone {max(overflow)} - change the mapping first")
            new.pop("ZONE_ROWS", None)
            new.pop("ZONE_COLS", None)
    if "TRANSITION" in new:
        raw = str(new["TRANSITION"]).strip()
        if raw.lower() == "auto":
            new["TRANSITION"] = "auto"
        else:
            try:
                seconds = float(raw)
            except (TypeError, ValueError):
                errors.append('TRANSITION: must be "auto" or a number of seconds')
                new.pop("TRANSITION")
            else:
                if not 0.0 <= seconds <= 5.0:
                    errors.append("TRANSITION: must be between 0 and 5 seconds")
                    new.pop("TRANSITION")
                else:
                    new["TRANSITION"] = raw
    if "BIND_HOST" in new:
        host = str(new["BIND_HOST"]).strip()
        if not valid_bind_host(host):
            errors.append("BIND_HOST: an address such as 127.0.0.1, 0.0.0.0 or a hostname")
            new.pop("BIND_HOST")
        elif host != BIND_HOST and not bindable(host):
            # saving this would stop the app from starting at all
            errors.append(f"BIND_HOST: cannot listen on {host} from this machine")
            new.pop("BIND_HOST")
        else:
            new["BIND_HOST"] = host
    if "HA_URL" in new:
        try:
            parts = urllib.parse.urlsplit(str(new["HA_URL"]))
        except ValueError:
            parts = None
        if parts is not None and (parts.username or parts.password):
            errors.append("HA_URL: put credentials in the token, not the URL")
            new.pop("HA_URL")
    if "LIGHT_MAP" in new:
        try:
            parse_light_map(new["LIGHT_MAP"])
        except ValueError as exc:
            errors.append(f"LIGHT_MAP: {exc}")
            new.pop("LIGHT_MAP")
    if errors:
        return {}, errors

    token_changed = False
    if "HA_TOKEN" in new:
        supplied = new["HA_TOKEN"]
        if supplied in ("", SECRET_SET, SECRET_UNSET):
            new.pop("HA_TOKEN")                 # blank = leave the saved token alone
        elif supplied == "--clear--":
            new["HA_TOKEN"] = ""
            token_changed = True
        else:
            token_changed = True
    if "HA_URL" in new:
        new["HA_URL"] = str(new["HA_URL"]).rstrip("/")

    for name, value in new.items():
        globals()[name] = value
    if "START_WITH_WINDOWS" in new:
        ok, message = set_autostart(bool(new["START_WITH_WINDOWS"]))
        AUTOSTART_RESULT.clear()
        AUTOSTART_RESULT.update({"ok": ok, "detail": message})
        log.info("autostart: %s", message)
    if {"MONITOR_INDEX", "MONITOR_PRIMARY"} & set(new):
        # capture notices this on its next frame and re-picks, without a restart: the
        # restart path dropped the port and the config for anyone who did not start the
        # program with the same flags it re-execs with
        globals()["MONITOR_EPOCH"] = MONITOR_EPOCH + 1
        log.info("monitor changed to %s; capture switches on the next frame",
                 new["MONITOR_INDEX"])
    if {"ZONE_ROWS", "ZONE_COLS"} & set(new):
        rebuild_zone_index()
        if isinstance(LIGHT_MAP, str) and LIGHT_MAP:
            TARGETS = parse_light_map(LIGHT_MAP)
        GEOMETRY_REV += 1
    if token_changed:
        persist_secrets()
    if {"HA_URL", "HA_TOKEN"} & set(new):
        # the picker must not keep serving the previous instance's lights
        LIGHTS_CACHE.update({"at": 0.0, "data": None})
    if "LIGHT_MAP" in new:
        TARGETS = parse_light_map(new["LIGHT_MAP"])
        GEOMETRY_REV += 1
    if persist and persist_config() is False:
        errors.append("could not write the config file - nothing was saved")
    return new, []


CONFIG_LOADED = False


def load_config_file(path: Path | None = None) -> None:
    global CONFIG_LOADED
    path = path or CONFIG_PATH
    CONFIG_LOADED = True                  # one attempt, one log line
    if not path.exists():
        return
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        log.error("ignoring %s: %s", path, exc)
        return
    if not isinstance(data, dict):
        log.error("ignoring %s: the top level must be an object", path)
        CONFIG_LOADED = True
        return
    legacy = sorted(set(data) & {"COLOR_ALGO", "DOMINANT_MIX", "DOMINANT_LUMINANCE"})
    known = {k: v for k, v in data.items() if k in SETTINGS_BY_NAME}
    if legacy:
        # the translation has always happened in memory; say so once, and let the next save
        # write the new keys and retire the old ones so the file stops carrying both
        migrated = _translate_legacy_colour(dict(data))
        gained = {k: migrated[k] for k in ("COLOUR_BLEND", "BRIGHTNESS_BLEND")
                  if k in migrated and k not in known}
        known.update(gained)
        log.info("%s: migrated %s -> %s%s", path.name,
                 ", ".join(f"{k}={data[k]}" for k in legacy),
                 ", ".join(f"{k}={v}" for k, v in gained.items()) or "the current sliders",
                 " (retired on the next save)")
    unknown = sorted(set(data) - set(SETTINGS_BY_NAME) - set(legacy))
    if unknown:
        # one typo used to discard every other setting in the file; keeping them also
        # means a config written by a newer build survives a downgrade
        CONFIG_EXTRAS.clear()
        CONFIG_EXTRAS.update({k: data[k] for k in unknown})
        log.warning("keeping %d unrecognised key(s) in %s: %s",
                    len(unknown), path.name, ", ".join(unknown))
    applied, errors = apply_settings(known, persist=False)
    if errors:
        log.error("config problems in %s: %s", path, "; ".join(errors))
    CONFIG_LOADED = True
    PERSISTED.clear()
    PERSISTED.update(settings_snapshot())
    if applied:
        log.info("loaded %d setting(s) from %s", len(applied), path)
    else:
        log.warning("nothing usable in %s - running on defaults", path)



# ------------------------------------------------------------- shared state -
latest_data = {"raw_grid": [], "regions": {}, "lights": {}}
REGIONS_WANTED_UNTIL = 0.0
stop_event = threading.Event()
state_lock = threading.Lock()

TARGETS: list[Target] = []
stats = {"posts": 0, "frames": 0, "dropped": 0, "rtt_ms": None, "interval_ms": None,
         "transition": None, "errors": 0, "busy": 0, "pace_ms": None,
         "age_ms": None, "max_age_ms": None, "saturation_k": None,
         "prep_ms": None, "idle": False, "cycle_ms": None, "crop": None,
         "timeouts": 0, "radio_stalls": 0, "frame_errors": 0,
         "last_frame_error": None,
         "calibrating": False, "calibration": None,
         "autotuning": False, "autotune": None}
_last_error_log = 0.0

session = requests.Session()
session.headers.update({"Content-Type": "application/json"})


def auth_headers() -> dict:
    """Built per request: the token can change at runtime from the UI."""
    return {"Authorization": f"Bearer {HA_TOKEN}"} if HA_TOKEN else {}


# ------------------------------------------------------------- colour math --
def _srgb_to_linear(c: np.ndarray) -> np.ndarray:
    c = np.asarray(c, dtype=np.float32)
    return np.where(c <= 0.04045, c / 12.92, ((c + 0.055) / 1.055) ** 2.4)


def _linear_to_srgb(c: np.ndarray) -> np.ndarray:
    c = np.clip(np.asarray(c, dtype=np.float32), 0.0, 1.0)
    out = np.where(c <= 0.0031308, c * 12.92, 1.055 * np.power(c, 1 / 2.4) - 0.055)
    return np.clip(out, 0.0, 1.0)


def _linear_to_xyz(lin) -> tuple[float, float, float]:
    r, g, b = (float(v) for v in lin)
    x = 0.4124 * r + 0.3576 * g + 0.1805 * b
    y = 0.2126 * r + 0.7152 * g + 0.0722 * b
    z = 0.0193 * r + 0.1192 * g + 0.9505 * b
    return x, y, z


def xy_from_linear(lin) -> tuple[float, float]:
    """Linear sRGB -> CIE 1931 xy (sRGB D65 matrix, not HA's wide-gamut one)."""
    x, y, z = _linear_to_xyz(lin)
    total = x + y + z
    if total <= 1e-9:
        return D65_XY
    return x / total, y / total


def xy_from_rgb(rgb8) -> tuple[float, float]:
    return xy_from_linear(_srgb_to_linear(np.asarray(rgb8, dtype=np.float32) / 255.0))


def srgb_from_linear(lin) -> list[int]:
    return [int(round(v * 255)) for v in _linear_to_srgb(np.asarray(lin, dtype=np.float32))]


def _linear_rgb_from_xy(xy, level: float = 1.0) -> tuple[float, float, float]:
    x, y = xy
    if y <= 1e-6:
        return 0.0, 0.0, 0.0
    big_x = x * level / y
    big_y = level
    big_z = (1 - x - y) * level / y
    return (3.2406 * big_x - 1.5372 * big_y - 0.4986 * big_z,
            -0.9689 * big_x + 1.8758 * big_y + 0.0415 * big_z,
            0.0557 * big_x - 0.2040 * big_y + 1.0570 * big_z)


def srgb_from_xy(xy, level: float = 1.0) -> list[int]:
    """CIE xy -> sRGB 8-bit via the exact inverse of the sRGB matrix above."""
    return srgb_from_linear(_linear_rgb_from_xy(xy, level))


def _in_srgb_gamut(xy) -> bool:
    """True when xy can be shown by an sRGB display without a negative channel.

    The chromaticity has to exist first: y = 0 (and anything outside the xy triangle) is
    not a colour, and `_linear_rgb_from_xy` answers those with zeros, which used to read
    as "in gamut". Every caller also checks `valid_xy`, but the two must not disagree
    about what a colour is - the calibration sliders lean on both.
    """
    x, y = float(xy[0]), float(xy[1])
    if not (y > 1e-6 and x >= 0.0 and x + y <= 1.0):
        return False
    return min(_linear_rgb_from_xy((x, y))) >= -1e-4


def _xy_to_uv(xy) -> tuple[float, float]:
    x, y = xy
    d = -2 * x + 12 * y + 3
    return 4 * x / d, 9 * y / d


def _uv_to_xy(uv) -> tuple[float, float]:
    u, v = uv
    d = 6 * u - 16 * v + 12
    if abs(d) < 1e-9:
        return D65_XY
    return 9 * u / d, 4 * v / d


def _neo(xy_a, xy_b) -> float:
    """CIE 1976 u'v' distance - the standard measure of chromaticity error."""
    u1, v1 = _xy_to_uv(xy_a)
    u2, v2 = _xy_to_uv(xy_b)
    return float(np.hypot(u1 - u2, v1 - v2))


def _cells_uv(cells_lin: np.ndarray):
    """Linear RGB cells -> (u', v', chroma distance from white) in uniform space."""
    r, g, b = cells_lin[:, 0], cells_lin[:, 1], cells_lin[:, 2]
    big_x = 0.4124 * r + 0.3576 * g + 0.1805 * b
    big_y = 0.2126 * r + 0.7152 * g + 0.0722 * b
    big_z = 0.0193 * r + 0.1192 * g + 0.9505 * b
    total = big_x + big_y + big_z
    ok = total > 1e-6
    if not ok.any():
        return None
    x = big_x[ok] / total[ok]
    y = big_y[ok] / total[ok]
    d = -2 * x + 12 * y + 3
    u = 4 * x / d
    v = 9 * y / d
    wu, wv = _xy_to_uv(D65_XY)
    # `kept` is essential: the masks below are built on this filtered array, so
    # anything indexing the original cells must go through these indices. Getting
    # this wrong raised "boolean index did not match indexed array" the moment a
    # region contained fully black cells (letterboxing, a black window, dark video).
    return u, v, np.hypot(u - wu, v - wv), np.flatnonzero(ok)


def dominant_colour(cells_lin: np.ndarray, fallback) -> tuple[tuple[float, float], np.ndarray | None]:
    """Chroma-weighted peak-hue cluster: the screen's actual colour, not its wash.

    Returns the chromaticity and the cluster's own mean linear RGB, so brightness
    can follow the object rather than the whole region.
    """
    data = _cells_uv(cells_lin)
    if data is None:
        return fallback, None
    u, v, chroma, kept = data
    wu, wv = _xy_to_uv(D65_XY)
    coloured = chroma >= CHROMA_FLOOR
    if not coloured.any():
        return fallback, None
    u, v, chroma = u[coloured], v[coloured], chroma[coloured]

    hue = np.arctan2(v - wv, u - wu)
    bins = np.floor((hue + np.pi) / (2 * np.pi) * HUE_BINS).astype(int) % HUE_BINS
    scores = np.bincount(bins, weights=chroma, minlength=HUE_BINS)
    peak = int(np.argmax(scores))
    # include the neighbours so a hue straddling a bin edge is not split
    neighbours = [(peak - 1) % HUE_BINS, peak, (peak + 1) % HUE_BINS]
    sel = np.isin(bins, neighbours)
    weights = chroma[sel]
    if not sel.any() or weights.sum() <= 0:
        return fallback, None
    pu = float((u[sel] * weights).sum() / weights.sum())
    pv = float((v[sel] * weights).sum() / weights.sum())
    cluster = cells_lin[kept][coloured][sel].mean(axis=0)   # back through the indices
    return _uv_to_xy((pu, pv)), cluster


def saturation_factor(luminance: float) -> float:
    if not SATURATION_BOOST or SATURATION_GAIN <= 0:
        return 1.0
    lum = max(0.0, min(1.0, luminance))
    return min(SATURATION_MAX, 1.0 + SATURATION_GAIN * (lum ** SATURATION_CURVE))


def valid_xy(xy) -> bool:
    """Is this a chromaticity Home Assistant will accept?

    Boosting a saturated colour can step outside the CIE xy domain (y <= 0),
    which real HA rejects with 400 on every frame, and which converts to
    rgb 0,0,0 in rgb mode - a black light instead of a blue one.
    """
    try:
        x, y = float(xy[0]), float(xy[1])
    except (TypeError, ValueError, IndexError):
        return False
    return 0.0 <= x <= 1.0 and 0.0 < y <= 1.0 and (x + y) <= 1.0


def boost_saturation(xy, luminance: float) -> tuple[tuple[float, float], float]:
    """Push chromaticity away from D65 along its own hue, clipped to sRGB."""
    k = saturation_factor(luminance)
    if k <= 1.0:
        return xy, 1.0
    u, v = _xy_to_uv(xy)
    wu, wv = _xy_to_uv(D65_XY)
    du, dv = u - wu, v - wv
    # Below roughly one just-noticeable step of chroma the offset is numerical
    # noise (and amplifying it would tint a white screen at random).
    if _neo(xy, D65_XY) < 0.002:
        return xy, 1.0

    target = _uv_to_xy((wu + k * du, wv + k * dv))
    if _in_srgb_gamut(target) and valid_xy(target):
        return target, k
    lo, hi = 1.0, k
    best = xy
    for _ in range(14):
        mid = (lo + hi) / 2.0
        cand = _uv_to_xy((wu + mid * du, wv + mid * dv))
        if _in_srgb_gamut(cand) and valid_xy(cand):
            best, lo = cand, mid
        else:
            hi = mid
    return best, max(1.0, lo)


def lab_from_srgb(rgb8) -> tuple[float, float, float]:
    x, y, z = _linear_to_xyz(_srgb_to_linear(np.asarray(rgb8, dtype=np.float32) / 255.0))

    def f(t: float) -> float:
        return t ** (1 / 3) if t > (6 / 29) ** 3 else t / (3 * (6 / 29) ** 2) + 4 / 29

    fx, fy, fz = f(x / WN[0]), f(y / WN[1]), f(z / WN[2])
    return 116 * fy - 16, 500 * (fx - fy), 200 * (fy - fz)


def delta_e(rgb_a, rgb_b) -> float:
    la, aa, ba = lab_from_srgb(rgb_a)
    lb, ab, bb = lab_from_srgb(rgb_b)
    return float(np.sqrt((la - lb) ** 2 + (aa - ab) ** 2 + (ba - bb) ** 2))


def aggregate(cells_lin: np.ndarray) -> dict:
    """One region's (or one light's zones') colour, averaged in linear light."""
    mean_lin = cells_lin.reshape(-1, 3).mean(axis=0)
    x, y = xy_from_linear(mean_lin)
    out = {
        "rgb": srgb_from_linear(mean_lin),
        "xy": [round(x, 4), round(y, 4)],
        "luminance": round(float(_linear_to_xyz(mean_lin)[1]), 4),
    }
    colour_blend = min(1.0, max(0.0, COLOUR_BLEND))
    # Brightness can want the cluster even when the colour does not (mean colour,
    # dominant brightness), so the cluster is computed when EITHER asks for it -
    # tying it to the colour slider made that combination silently do nothing.
    luma_blend = (colour_blend if BRIGHTNESS_FOLLOW_COLOUR
                  else min(1.0, max(0.0, BRIGHTNESS_BLEND)))
    if colour_blend > 0 or luma_blend > 0:
        (dx, dy), cluster_lin = dominant_colour(cells_lin.reshape(-1, 3), (x, y))
        # The brightness/dedupe decision has to look at the colour we actually
        # send, not the region mean, or the two disagree (a vivid block on a dark
        # page kept the lamp dim, and hue changes could pass the dE test).
        level = out["luminance"]
        if cluster_lin is not None and luma_blend > 0:
            cluster_y = float(_linear_to_xyz(cluster_lin)[1])
            if luma_blend < 1.0:
                cluster_y = level + luma_blend * (cluster_y - level)
            out["dominant_luminance"] = round(cluster_y, 4)
            level = cluster_y
        if colour_blend > 0:
            if colour_blend < 1.0:
                mu, mv = _xy_to_uv((x, y))
                du, dv = _xy_to_uv((dx, dy))
                dx, dy = _uv_to_xy((mu + colour_blend * (du - mu),
                                    mv + colour_blend * (dv - mv)))
            out["dominant"] = [round(dx, 4), round(dy, 4)]
            # the cluster's chromaticity at the level we send, never clipped into another hue
            out["rgb_dominant"] = rgb_at_level((dx, dy), level)
    return out


def zones_cells(lin: np.ndarray) -> list[np.ndarray]:
    """Flat (N, 3) cells per zone.

    The 3x3 split is ragged - 64 columns become 22/21/21 and 36 rows become
    12/12/12 - so a zone spanning two column groups has a different width from
    its neighbour. Stitching those blocks together only works once each block is
    flattened to a list of cells.
    """
    return [lin[np.ix_(r, c)].reshape(-1, 3) for r, c in ZONE_INDEX]


def cells_for(target: Target, lin: np.ndarray, zone_cells: list[np.ndarray]) -> np.ndarray:
    if len(target.zones) == ZONE_COUNT:
        return lin.reshape(-1, 3)
    return np.concatenate([zone_cells[z - 1] for z in sorted(target.zones)], axis=0)


# ------------------------------------------------------------- white path ----
# Neutral frames go out as color_temp_kelvin when the bulb has a white channel: its
# warm/cool LEDs render a white that RGB mixing cannot match. Everything coloured stays
# xy. These thresholds are deliberately asymmetric (enter strict, leave loose) so a pale
# scene cannot toggle the radio between two colour modes every frame.
# how far a colour may be scaled relative to white; the final brightness is clamped to 255
CAL_CAP_LIMIT = 2.0
WHITE_DUV_LIMIT = 0.006        # furthest off the Planckian locus that still counts as
                               # white (D65 itself is +0.0033 - it is not on the locus)
WHITE_ENTER_FRAMES = 3         # consecutive neutral frames before switching to kelvin
WHITE_ENTER_DWELL = 0.5        # ... and at least this long since the last switch
WHITE_LEAVE_DWELL = 1.2        # once in kelvin mode, this long before leaving it again
WARMTH_KELVIN = 0.20           # +1 on the warm slider = 20% warmer (6500K -> ~5200K)

WHITE_STATE: dict[str, dict] = {}
LIGHT_CAPS: dict[str, dict] = {}


# The warm direction in u'v': 6500K is (0.198, 0.468), 3000K is (0.257, 0.521), so both
# components rise as the colour temperature falls. Scaled so a full slider is about
# 1300K of shift - the range that reads as "too warm / too cool" under a lamp.
WARMTH_UV = (0.024, 0.021)


def calibrate_xy(xy, hue_deg: float, chroma: float, warmth: float = 0.0):
    """Rotate the hue, scale the chroma, and slide along the Planckian locus.

    A bulb that renders blue as cyan cannot be fixed with saturation alone: the correction
    has to rotate the chromaticity, which is what this does in u'v'. A bulb that renders
    *white* too warm cannot be fixed by saturation either, because a neutral sits exactly
    on D65 and scaling a zero distance moves nothing - that is what warmth is for.

    The correction is applied *fully* when the result is still a colour an sRGB
    display can produce, and at the largest fraction of it that is when it is not.
    Returning the original colour on overflow looks identical to a dead control:
    a saturated red sits on the spectral edge, so every positive rotation leaves
    the gamut and +5 looked exactly as broken as +45.
    """
    if not hue_deg and chroma == 1.0 and not warmth:
        return tuple(xy)
    base = _xy_to_uv(D65_XY)
    u, v = _xy_to_uv(xy)
    du, dv = u - base[0], v - base[1]
    if hue_deg:
        angle = math.radians(hue_deg)
        du, dv = du * math.cos(angle) - dv * math.sin(angle), du * math.sin(angle) + dv * math.cos(angle)
    du, dv = du * chroma, dv * chroma
    if warmth:
        du += WARMTH_UV[0] * warmth
        dv += WARMTH_UV[1] * warmth
    target = (base[0] + du, base[1] + dv)
    if valid_xy(target) and _in_srgb_gamut(target):
        return _uv_to_xy(target)

    # Out of gamut: keep the requested HUE and take the most colour that hue can hold.
    # Walking back toward white would turn "a redder red" into pink; shortening the
    # rotation would freeze a saturated primary, which has no room at all inside the
    # chart and would read as a dead slider.
    angle = math.atan2(dv, du)
    low, high = 0.0, math.hypot(du, dv)
    for _ in range(24):
        mid = (low + high) / 2
        candidate = _uv_to_xy((base[0] + mid * math.cos(angle),
                               base[1] + mid * math.sin(angle)))
        if valid_xy(candidate) and _in_srgb_gamut(candidate):
            low = mid
        else:
            high = mid
    edge = _uv_to_xy((base[0] + low * math.cos(angle), base[1] + low * math.sin(angle)))
    return edge if (valid_xy(edge) and low > 0.004) else tuple(xy)


# ---------------------------------------------------------------- neutral ----
def _planck_uv(kelvin: float) -> tuple[float, float]:
    """CIE 1960 (u, v) of the Planckian locus, good from 1000K to 15000K."""
    t = max(1000.0, min(15000.0, float(kelvin)))
    u = ((0.860117757 + 1.54118254e-4 * t + 1.28641212e-7 * t * t)
         / (1 + 8.42420235e-4 * t + 7.08145163e-7 * t * t))
    v = ((0.317398726 + 4.22806245e-5 * t + 4.20481691e-8 * t * t)
         / (1 - 2.89741816e-5 * t + 1.61456053e-7 * t * t))
    return u, v


def uv1960_from_xy(xy) -> tuple[float, float]:
    x, y = xy
    d = -2.0 * x + 12.0 * y + 3.0
    if abs(d) < 1e-9:
        return 0.0, 0.0
    return 4.0 * x / d, 6.0 * y / d


def cct_from_xy(xy) -> tuple[float, float]:
    """(kelvin, duv) - the nearest point on the Planckian locus and the distance to it.

    duv is signed: positive is above the locus (greener), negative below (pinker). It is
    the number that matters for deciding whether "white" can be expressed as a colour
    temperature at all - a lamp asked for a 4200K with duv 0.02 will answer accurately
    about the kelvin and not at all about the tint.
    """
    u, v = uv1960_from_xy(xy)
    best = None
    for kelvin in range(1500, 10001, 20):
        pu, pv = _planck_uv(kelvin)
        d2 = (u - pu) ** 2 + (v - pv) ** 2
        if best is None or d2 < best[0]:
            best = (d2, kelvin, pu, pv)
    d2, kelvin, pu, pv = best
    duv = math.copysign(math.sqrt(d2), v - pv)
    # step once more either side so a point between two samples lands on the nearer
    for neighbour in (kelvin - 20, kelvin + 20):
        nu, nv = _planck_uv(neighbour)
        if (u - nu) ** 2 + (v - nv) ** 2 < d2:
            d2, kelvin, pu, pv = (u - nu) ** 2 + (v - nv) ** 2, neighbour, nu, nv
            duv = math.copysign(math.sqrt(d2), v - pv)
    return float(kelvin), duv


def is_white(colour: dict) -> bool:
    """Neutral enough that a colour temperature describes it faithfully."""
    xy = tuple(colour.get("xy") or (0.3127, 0.3290))
    # Distance from D65 is NOT the test: a 2700K white is nowhere near D65 in chroma and
    # is still exactly what the kelvin channel exists for. Tint (duv) is the test.
    _, duv = cct_from_xy(xy)
    return abs(duv) <= WHITE_DUV_LIMIT


def plan_white_mode(entity: str, colour: dict, now: float) -> tuple[bool, float]:
    """Decide xy vs colour temperature for this frame, with hysteresis.

    Entering needs a few consecutive neutral frames (one near-white frame is how a film's
    credits start); leaving needs a clearly coloured frame or a short dwell, so a pale
    scene cannot toggle the radio between two colour modes every frame.

    The decision is *always* gated on this frame being white and in the bulb's range: a
    red frame must never be expressible as a colour temperature, hysteresis or not.
    """
    caps = LIGHT_CAPS.get(entity or "", {})
    state = WHITE_STATE.setdefault(entity or "", {"cct": False, "since": now, "run": 0})
    kelvin, duv = cct_from_xy(tuple(colour.get("xy") or D65_XY))
    in_range = bool(caps.get("cct")) and caps["min_k"] <= kelvin <= caps["max_k"]

    if WHITE_MODE == "xy" or not caps.get("cct") or SEND_MODE == "rgb":
        state.update(cct=False, run=0)
        return False, kelvin

    neutral = is_white(colour) and in_range
    # wider than the entry threshold: leaving early is worse than staying a frame too long
    clearly_coloured = (not neutral) and (abs(duv) > WHITE_DUV_LIMIT * 2.5
                                          or not in_range)

    if neutral:
        state["run"] += 1
    else:
        state["run"] = 0

    if not state["cct"]:
        if state["run"] >= WHITE_ENTER_FRAMES and now - state["since"] >= WHITE_ENTER_DWELL:
            state.update(cct=True, since=now, run=0)
    elif clearly_coloured:
        state.update(cct=False, since=now, run=0)
    elif not neutral and now - state["since"] >= WHITE_LEAVE_DWELL:
        state.update(cct=False, since=now, run=0)

    return (bool(state["cct"]) and neutral), kelvin


def calibrated_brightness(luminance: float, cal: dict) -> int | None:
    """Brightness from the three measured points, or None when they are not all set.

    Interpolated in luminance^(1/3), close to how level is perceived, so a lamp that is
    non-linear between black and 50% grey does not get a kink at the middle.
    """
    grey_x = CALIBRATION_GREY_ANCHOR.get(BRIGHTNESS_FROM, 0.2159)
    points = [(CALIBRATION_LEVEL_LUMINANCE["black"], cal.get("black")),
              (grey_x, cal.get("grey")),
              (CALIBRATION_LEVEL_LUMINANCE["white"], cal.get("white"))]
    if any(value is None for _y, value in points):
        return None
    anchors = [(max(0.0, y) ** (1 / 3), float(b)) for y, b in points]
    x = max(0.0, min(1.0, float(luminance))) ** (1 / 3)
    previous = anchors[0]
    for anchor in anchors[1:]:
        x0, y0 = previous
        x1, y1 = anchor
        if x <= x1:
            if x1 - x0 < 1e-9:
                return int(round(max(1.0, min(255.0, y1))))
            t = (x - x0) / (x1 - x0)
            return int(round(max(1.0, min(255.0, y0 + t * (y1 - y0)))))
        previous = anchor
    return int(round(max(1.0, min(255.0, anchors[-1][1]))))


def colour_cap(colour_xy, cal: dict) -> float:
    """Scale for this frame so it does not outshine the other colours.

    Each primary carries a measured factor; a frame between two primaries blends them by its
    own RGB content, so the correction is continuous across the hue circle instead of
    stepping at red, green and blue.
    """
    factors = [cal.get(key) for key in ("cap_red", "cap_green", "cap_blue")]
    if any(value is None for value in factors):
        return 1.0
    channels = [max(0.0, float(c)) for c in render_rgb(colour_xy, 1.0)]
    total = sum(channels)
    if total < 1e-6:
        return max(0.0, min(CAL_CAP_LIMIT, float(min(factors))))
    blend = sum(c * float(f) for c, f in zip(channels, factors)) / total
    # above 1.0 is legitimate: a colour judged brighter than white is a brighter command.
    # The hardware limit is applied to the final brightness, not to the ratio.
    return max(0.0, min(CAL_CAP_LIMIT, blend))


def apply_calibration(colour: dict, cal: dict) -> dict:
    """Apply one light's calibration to its colour, in place."""
    if not cal:
        return colour
    # Hue and saturation are taken from the screen: what a light needs correcting on is
    # level, white point, and how bright each colour can go.
    floor, ceiling = light_bounds(cal)
    colour["brightness_floor"] = floor
    colour["brightness_ceiling"] = ceiling
    # The neutral path IS the reference: the curve already lands on the white the user chose,
    # so there is nothing to scale. Colours are expressed relative to that white.
    if not colour.get("white"):
        cap = colour_cap(tuple(colour["xy"]), cal)
        if cap != 1.0:
            colour["calibration_cap"] = cap
    scale = float(cal.get("white_scale", 1.0))
    if colour.get("white") and scale != 1.0:
        colour["kelvin_scale"] = scale
    colour["rgb"] = rgb_at_level(tuple(colour["xy"]), colour.get("luminance") or 0.0)
    if "dominant" in colour:
        colour["dominant"] = colour["xy"]
    return colour


def calibration_for(entity: str) -> dict | None:
    return CALIBRATION.get(entity)


def brightness_for_luminance(lum: float) -> int:
    """Relative luminance 0..1 -> 1-255 brightness (0 = off in HA, so floor at 1)."""
    # the response comes from the calibration curve now (or its default points); there is
    # no separate exponent to disagree with it
    return calibrated_brightness(max(0.0, min(1.0, lum)), CAL_DEFAULT_CURVE)


def lstar_from_luminance(y: float) -> float:
    """Relative luminance -> CIELAB L* (0-100): perceptual, not photometric."""
    t = max(0.0, min(1.0, y))
    f = t ** (1 / 3) if t > (6 / 29) ** 3 else t / (3 * (6 / 29) ** 2) + 4 / 29
    return 116.0 * f - 16.0


BRIGHTNESS_PROFILES = ("perceptual", "linear", "gamma", "smooth")


def brightness_curve(channel: float, luminance: float) -> float:
    """The profile's curve: a 0..1 level in, a 0..1 fraction of the light's range out.

    perceptual: the default response - the same piecewise curve through black / 50% grey /
    white that the program applied before profiles existed (see brightness_for_luminance).
    linear: physical luminance, regardless of the source channel.
    gamma: the source channel raised to BRIGHTNESS_GAMMA.
    smooth: an S-curve (smoothstep) - a gentler toe and shoulder.
    """
    name = str(BRIGHTNESS_PROFILE)
    x = max(0.0, min(1.0, float(channel)))
    if name == "linear":
        return max(0.0, min(1.0, float(luminance)))
    if name == "gamma":
        return x ** max(0.05, float(BRIGHTNESS_GAMMA))
    if name == "smooth":
        return x * x * (3.0 - 2.0 * x)
    return max(0.0, min(1.0, brightness_for_luminance(x) / 255.0))


def light_bounds(cal: dict | None) -> tuple[float, float]:
    """(floor, ceiling) brightness for one light; the full range when it has none.

    A calibration written before 2.17 stored a three-point curve instead - black and white
    are its floor and ceiling.
    """
    if not cal:
        return 0.0, 255.0
    floor = cal.get("floor")
    ceiling = cal.get("ceiling")
    if floor is None:
        floor = cal.get("black", 0.0)
    if ceiling is None:
        ceiling = cal.get("white", 255.0)
    floor = max(0.0, min(255.0, float(floor)))
    ceiling = max(0.0, min(255.0, float(ceiling)))
    if ceiling < floor:
        floor, ceiling = ceiling, floor
    return floor, ceiling


def brightness_channel(colour: dict) -> float:
    """The 0..1 quantity the curve is applied to."""
    if BRIGHTNESS_FROM == "value":
        return max(colour["rgb"]) / 255.0
    if BRIGHTNESS_FROM == "lstar":
        return lstar_from_luminance(colour["luminance"]) / 100.0
    return colour["luminance"]


def brightness_for_colour(colour: dict) -> int:
    measured = colour.get("calibration_brightness")
    if measured is not None:                 # a calibration step is being shown as-is
        return int(round(max(1.0, min(255.0, float(measured)))))
    floor = colour.get("brightness_floor")
    ceiling = colour.get("brightness_ceiling")
    floor = 0.0 if floor is None else float(floor)
    ceiling = 255.0 if ceiling is None else float(ceiling)
    fraction = brightness_curve(brightness_channel(colour), colour.get("luminance") or 0.0)
    cap = float(colour.get("calibration_cap", 1.0))
    if cap != 1.0:                           # no colour outshines another
        fraction *= max(0.0, min(CAL_CAP_LIMIT, cap))
    fraction = max(0.0, min(1.0, fraction))
    level = floor + (ceiling - floor) * fraction
    return int(round(max(1.0, min(255.0, level))))


# Every send decision, newest last: enough to see a pattern, small enough to paste.
SEND_LOG: "collections.deque" = collections.deque(maxlen=300)


def note_decision(target: Target, colour: dict, brightness: int, sent: bool,
                  reason: str, now: float) -> None:
    """Record what happened to this frame for this light, and keep the noise estimate."""
    rgb = list(colour.get("rgb") or (0, 0, 0))
    if target.prev_rgb is not None:
        step = sum(abs(a - b) for a, b in zip(rgb, target.prev_rgb)) / 3.0
        target.noise += 0.02 * (step - target.noise)      # slow average
    target.prev_rgb = rgb
    if sent:
        target.sends_at.append(now)
        del target.sends_at[:-40]
    last = target.last_attempted
    SEND_LOG.append({
        "t": round(now, 2), "light": target.entity_id, "sent": sent, "why": reason,
        "mode": colour.get("white_mode"), "rgb": rgb,
        "xy": colour.get("xy"), "brightness": brightness,
        "kelvin": int(round(float(colour["kelvin"]))) if colour.get("kelvin") else None,
        "d_e": round(delta_e(rgb, list(last[0])), 2) if last else None,
        "noise": round(target.noise, 2),
    })


def send_reason(target: Target, colour: dict, brightness: int) -> str | None:
    """Why this frame would be sent, or None if it would not."""
    last = target.last_attempted
    if last is None:
        return "first"
    wanted_mode = colour.get("white_mode")
    if wanted_mode and target.last_mode and wanted_mode != target.last_mode:
        return "mode"
    d_e = delta_e(colour["rgb"], last[0])
    if d_e >= MIN_DELTA_E:
        return f"colour ({d_e:.1f})"
    if last[1] is not None and abs(brightness - last[1]) >= MIN_BRIGHTNESS_DELTA:
        return f"brightness ({abs(brightness - last[1])})"
    if target.last_sent == last:
        return None
    if time.perf_counter() - target.last_attempt_mono >= RESEND_AFTER:
        return "resend"
    return None


def should_send(target: Target, colour: dict, brightness: int) -> bool:
    """Decide from the screen, never from a retry queue."""
    last = target.last_attempted
    if last is None:
        return True
    # switching xy <-> colour temperature changes what the lamp is told even when the
    # chromaticity is identical, so it counts as a change
    wanted_mode = colour.get("white_mode")
    if wanted_mode and target.last_mode and wanted_mode != target.last_mode:
        return True
    d_e = delta_e(colour["rgb"], last[0])
    if d_e >= MIN_DELTA_E:
        return True
    # With SEND_BRIGHTNESS off the payload carries no brightness, so the last
    # attempt recorded None: comparing against it raised TypeError on every
    # frame. Nothing to compare means there is nothing brightness could change.
    if last[1] is not None and abs(brightness - last[1]) >= MIN_BRIGHTNESS_DELTA:
        return True
    # Same colour as the last attempt. Re-send only when that attempt is still
    # unconfirmed, and never sooner than RESEND_AFTER after the attempt itself:
    # timing from last_success_mono re-queued every frame while the very first
    # POST was still in flight (a static screen then posted twice).
    if target.last_sent == last:
        return False
    return time.perf_counter() - target.last_attempt_mono >= RESEND_AFTER


def current_transition() -> float:
    if TRANSITION != "auto":
        try:
            return max(0.0, float(TRANSITION))
        except (TypeError, ValueError):
            # a bad value used to raise here, inside the sender thread, which
            # then died for good and stopped driving the lights
            log.error("TRANSITION %r is not a number - using auto", TRANSITION)
    interval = stats["interval_ms"]
    if interval is None:
        return MIN_TRANSITION
    return max(MIN_TRANSITION, min(MAX_TRANSITION, interval / 1000.0 * 1.15))


def _apply_dominant(colour: dict) -> dict:
    """Swap in the blended/dominant colour and level, the way the sender does."""
    if "dominant" in colour:
        colour["xy"] = colour["dominant"]
        colour["rgb"] = colour.pop("rgb_dominant", colour["rgb"])
    colour["luminance"] = colour.pop("dominant_luminance", colour["luminance"])
    return colour


def render_rgb(xy, level: float) -> list[int]:
    """The chromaticity at full chrome, scaled to ``level`` in linear light.

    Solving the chromaticity *at* the level clips any saturated colour: an orange
    needs red = 1.86 at level 1, so the red clamps and the chip goes pale. Render
    the hue unscaled and scale afterwards and the chip matches the bulb.
    """
    lin = np.array(_linear_rgb_from_xy(xy, 1.0), dtype=np.float32)
    peak = float(max(lin.max(), 1e-6))
    lin = np.clip(lin / peak * max(level, 1e-4), 0.0, 1.0)
    return srgb_from_linear(lin)


def rgb_at_level(xy, level: float) -> list[int]:
    """This chromaticity at this luminance - as bright as the hue can actually go.

    A saturated red asked for the region's mean luminance (0.96) needs red = 4.2, so
    solving at that level clamps the channel and the answer is pink, not red. Clamp the
    *level* to what the chromaticity can emit at full chrome and the hue is preserved
    exactly; below the ceiling this is the ordinary reconstruction.
    """
    lin = np.array(_linear_rgb_from_xy(xy, 1.0), dtype=np.float32)
    peak = float(max(lin.max(), 1e-6))
    # Y at full chrome, not at Y = 1: the level argument sets Y, so lin already has Y = 1
    ceiling = float(_linear_to_xyz(lin / peak)[1])
    return srgb_from_linear(_linear_rgb_from_xy(xy, min(max(float(level), 1e-6), max(ceiling, 1e-6))))


def preview_colour(colour: dict) -> dict:
    """What the bulb will actually show: the same transform the payload uses.

    The UI draws the 3x3 grid and the per-light chips from this, so what you see
    is the post-boost, post-clamp colour at the brightness that gets sent - not
    the raw average of the screen.
    """
    base = tuple(colour["xy"])
    xy, k = boost_saturation(base, colour["luminance"])
    if not valid_xy(xy):
        xy, k = (base if valid_xy(base) else D65_XY), 1.0
    brightness = brightness_for_colour(colour) if SEND_BRIGHTNESS else 255
    # The swatch shows the colour, not the dimming: rendering it at the sent level made
    # a saturated red read #e00000 at brightness 40 and #ff0000 at 255, which looks like
    # the wrong colour when it is the right colour at a lower level. Brightness is its own
    # number next to the swatch, and that is the one that dims.
    rgb = render_rgb(xy, 1.0)
    return {
        "xy": [round(xy[0], 4), round(xy[1], 4)],
        "brightness": brightness,
        "rgb": list(rgb),
        "hex": "#%02x%02x%02x" % tuple(rgb),
        "saturation_k": round(k, 2),
    }


def build_payload(colour: dict, entity: str = "", now: float | None = None) -> dict:
    """Service data for one light (no entity_id, so identical ones can merge)."""
    payload: dict = {}
    preview = preview_colour(colour)
    xy = tuple(preview["xy"])
    stats["saturation_k"] = preview["saturation_k"]
    if colour.get("white_mode"):
        use_cct = colour["white_mode"] == "color_temp"
        kelvin = colour.get("kelvin")
        if kelvin is None:                   # nothing measured: ask the chromaticity
            kelvin = cct_from_xy(xy)[0]
    else:                                   # direct callers (calibration, tests)
        use_cct, kelvin = plan_white_mode(
            entity, {"xy": xy, "luminance": colour.get("luminance")},
            time.perf_counter() if now is None else now)
    if use_cct:
        # the bulb's own white LEDs: warmer/cooler exactly, and no RGB mixing
        kelvin *= float(colour.get("kelvin_scale") or 1.0)   # the measured white point
        caps = LIGHT_CAPS.get(entity or "", {})
        if not caps.get("cct"):              # range vanished under us: xy can do it
            use_cct = False
        else:
            kelvin = max(caps["min_k"], min(caps["max_k"], kelvin))
        payload["color_temp_kelvin"] = int(round(kelvin))
        stats["cct_posts"] = stats.get("cct_posts", 0) + 1
    elif SEND_MODE == "rgb":
        # peak-normalised so HA reads the right chromaticity; the level is carried
        # by brightness. Deriving it from the mean luminance while the colour came
        # from the cluster is what made rgb mode send pink instead of red.
        if float(colour.get("luminance") or 0.0) <= 1e-6:
            payload["rgb_color"] = [1, 1, 1]      # a black frame, not a white one
        else:
            rgb = render_rgb(xy, 1.0)
            peak = max(max(rgb), 1)
            payload["rgb_color"] = [int(round(c * 255.0 / peak)) for c in rgb]
    else:
        payload["xy_color"] = [round(xy[0], 4), round(xy[1], 4)]
    if SEND_BRIGHTNESS:
        payload["brightness"] = preview["brightness"]
    transition = current_transition()
    if transition > 0:
        payload["transition"] = round(transition, 2)
    return payload


# ------------------------------------------------------------- send thread --
class Mailbox:
    """Single slot, newest wins: the sender never processes a stale frame."""

    def __init__(self) -> None:
        self._cv = threading.Condition()
        self._item = None
        self._closed = False

    def put(self, item) -> bool:
        with self._cv:
            if self._closed:
                return False
            dropped = self._item is not None
            self._item = item
            self._cv.notify()
            return dropped

    def get(self, timeout: float = 0.5):
        with self._cv:
            if self._item is None:
                self._cv.wait(timeout)
            item, self._item = self._item, None
            return item

    def close(self) -> None:
        with self._cv:
            self._closed = True
            self._cv.notify_all()


mailbox = Mailbox()


_local = threading.local()


def _session_local() -> requests.Session:
    """One keep-alive session per thread: requests.Session is not thread-safe."""
    sess = getattr(_local, "session", None)
    if sess is None:
        sess = requests.Session()
        sess.headers.update({"Content-Type": "application/json"})
        _local.session = sess
    return sess


def _post(body: dict, timeout: float | None = None) -> requests.Response:
    return _session_local().post(f"{HA_URL}/api/services/light/turn_on", json=body,
                                 headers=auth_headers(),
                                 timeout=REQUEST_TIMEOUT if timeout is None else timeout)


def _safe_post(body: dict) -> tuple[str, object]:
    try:
        return "ok", _post(body)
    except requests.RequestException as exc:
        return "exc", exc


def post_concurrently(bodies: list[dict]) -> list[tuple[str, object]]:
    """Issue every light's command at once instead of waiting for each device ack.

    ZHA answers the HTTP call only after the Zigbee device replies (~114 ms for a
    single spotlight vs ~30 ms for the group), so a serial loop made each cycle
    the SUM of the lights' acks. On a ZHA mesh with three lights, 351 ms -> 214 ms
    per cycle.
    """
    results: list = [None] * len(bodies)

    def run(index: int, body: dict) -> None:
        try:
            results[index] = _safe_post(body)
        except Exception as exc:              # a worker must never die silently
            results[index] = ("exc", exc)

    # Threads used to be created per call, so the thread-local requests.Session
    # died with them and every POST paid a fresh TCP handshake. A persistent pool
    # keeps its workers - and their keep-alive connections - between cycles.
    global SEND_POOL
    if SEND_POOL is None:
        SEND_POOL = ThreadPoolExecutor(max_workers=8, thread_name_prefix="send")
    futures = [SEND_POOL.submit(run, i, body) for i, body in enumerate(bodies)]
    for future in futures:
        try:
            future.result(timeout=REQUEST_TIMEOUT + 2)
        except FuturesTimeout:
            stats["send_timeouts"] = stats.get("send_timeouts", 0) + 1
        except Exception as exc:
            stats["send_errors"] = stats.get("send_errors", 0) + 1
            log.debug("post worker failed: %s", exc)
    return [r if r is not None else ("exc", requests.RequestException("send timeout"))
            for r in results]




def group_payloads(payloads: dict[str, dict]) -> list[tuple[dict, list[str]]]:
    """Lights with identical service data share one API call."""
    groups: dict[tuple, list[str]] = defaultdict(list)
    for entity, payload in payloads.items():
        key = (tuple(payload.get("xy_color") or ()), tuple(payload.get("rgb_color") or ()),
               payload.get("brightness"), payload.get("transition"))
        groups[key].append(entity)
    out = []
    for _key, entities in groups.items():
        body = dict(payloads[entities[0]])          # identical by construction
        body["entity_id"] = entities[0] if len(entities) == 1 else list(entities)
        out.append((body, entities))
    return out


def sender_loop() -> None:
    """Post the newest colours at the rate the Zigbee radio can actually take."""
    while not stop_event.is_set():
        try:
            _sender_loop()
        except Exception:                 # never lose the sender for good
            log.exception("sender loop stopped unexpectedly; restarting")
            stats["send_errors"] = stats.get("send_errors", 0) + 1
            stats["sender_restarts"] = stats.get("sender_restarts", 0) + 1
            stop_event.wait(0.5)          # do not spin on a persistent fault


def _sender_loop() -> None:
    """Where the work happens; wrapped above so the thread cannot die."""
    global _last_error_log

    pace = FIXED_POST_INTERVAL if FIXED_POST_INTERVAL > 0 else max(
        POST_INTERVAL_FLOOR, 1.0 / CAPTURE_FPS)
    next_slot = 0.0
    hold_until = 0.0
    streak = 0
    fail_streak = 0
    blocked_until = 0.0
    last_probe = 0.0

    def note_failure() -> None:
        """Host-level breaker: HA refused the connection or is truly down."""
        nonlocal fail_streak, blocked_until
        fail_streak += 1
        if fail_streak >= FAIL_THRESHOLD and blocked_until <= time.perf_counter():
            blocked_until = time.perf_counter() + FAIL_COOLDOWN
            log.warning("Home Assistant unreachable (%d failures), pausing sends for %.0f s",
                        fail_streak, FAIL_COOLDOWN)

    def note_radio_stall(reason: str) -> None:
        """Zigbee-side stall: the host is fine, the coordinator is not.

        A read timeout on a light command means ZHA never finished the Zigbee
        exchange (bellows NCP reset, "ApplicationController is not running",
        "device did not respond"). HA itself is healthy - the GET probe right
        afterwards succeeds - so this must NOT trip the host breaker; back off
        and let the controller come back instead of hammering it.
        """
        global _last_error_log
        nonlocal pace, hold_until
        stats["radio_stalls"] += 1
        pace = min(POST_INTERVAL_CEILING, max(pace * 1.3, POST_INTERVAL_FLOOR))
        hold_until = time.perf_counter() + RADIO_PAUSE
        now = time.time()
        if now - _last_error_log > 30:
            _last_error_log = now
            log.warning("Zigbee controller stall (%s) - holding off %.1fs",
                        reason or "no detail", RADIO_PAUSE)

    while not stop_event.is_set():
        # --- host breaker: hold off, probe cheaply, resume when it answers ---
        if blocked_until > time.perf_counter():
            stop_event.wait(min(0.5, blocked_until - time.perf_counter()))
            if time.perf_counter() - last_probe > 2.0:
                last_probe = time.perf_counter()
                try:
                    recovered = session.get(f"{HA_URL}/api/", headers=auth_headers(), timeout=2).ok
                except requests.RequestException:
                    recovered = False
                if recovered:
                    blocked_until = 0.0
                    fail_streak = 0
                    next_slot = 0.0
                    log.info("Home Assistant reachable again, resuming")
            continue

        delay = next_slot - time.perf_counter()
        if delay > 0:
            stop_event.wait(delay)
        item = mailbox.get(0.2)
        if item is None:
            continue

        payloads: dict[str, dict] = {}
        ages = []
        for entity, colour in item.items():
            ages.append((time.perf_counter() - colour.get("measured_at", time.perf_counter())) * 1000.0)
            try:
                payloads[entity] = build_payload(colour, entity)
            except Exception as exc:          # one bad colour must not kill the thread
                stats["send_errors"] = stats.get("send_errors", 0) + 1
                log.error("Could not build a payload for %s: %s", entity, exc)
        age_ms = min(ages) if ages else 0.0
        stats["age_ms"] = round(age_ms, 1) if stats["age_ms"] is None else round(
            0.8 * stats["age_ms"] + 0.2 * age_ms, 1)
        stats["max_age_ms"] = round(max(stats["max_age_ms"] or 0.0, age_ms), 1)

        by_entity = {t.entity_id: t for t in TARGETS}
        groups = group_payloads(payloads)
        for body, entities in groups:                 # stamp attempts before sending
            for entity in entities:
                target = by_entity.get(entity)
                if target is not None:
                    target.last_attempted = (tuple(item[entity]["rgb"]), body.get("brightness"))
                    target.last_mode = item[entity].get("white_mode")

        if DRY_RUN:
            for body, entities in groups:
                log.info("DRY_RUN %s -> %s (age %.0f ms)", entities, body, age_ms)
                for entity in entities:
                    target = by_entity.get(entity)
                    if target is not None:
                        target.last_sent = target.last_attempted
                        target.last_success_mono = time.perf_counter()
            continue

        started = time.perf_counter()
        # snapshot what each entity was stamped with: capture may re-stamp
        # last_attempted while the POST is in flight, and re-reading it afterwards
        # marks a frame as delivered that never left
        posted = {entity: by_entity[entity].last_attempted
                  for _body, entities in groups for entity in entities
                  if entity in by_entity}
        if SEND_CONCURRENCY and len(groups) > 1:
            results = post_concurrently([body for body, _ in groups])
        else:
            results = [_safe_post(body) for body, _ in groups]
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        stats["cycle_ms"] = round(elapsed_ms, 1)
        stats["rtt_ms"] = round(elapsed_ms / max(1, len(groups)), 1)

        for (body, entities), (kind, outcome) in zip(groups, results):
            if kind == "exc":
                if isinstance(outcome, (requests.ConnectTimeout, requests.ConnectionError)):
                    stats["errors"] += 1
                    streak = 0
                    for entity in entities:
                        target = by_entity.get(entity)
                        if target is not None:
                            target.errors += 1
                    note_failure()
                    now = time.time()
                    if now - _last_error_log > 30:
                        _last_error_log = now
                        log.error("Home Assistant not reachable at %s: %s", HA_URL, outcome)
                else:
                    # ReadTimeout & friends: HA answered other requests, so this
                    # is the radio, not the host.
                    stats["timeouts"] += 1
                    streak = 0
                    for entity in entities:
                        target = by_entity.get(entity)
                        if target is not None:
                            target.errors += 1
                    note_radio_stall("read timeout after %.0f ms" % (REQUEST_TIMEOUT * 1000))
                continue

            response = outcome
            if response.ok:
                stats["posts"] += 1
                streak += 1
                fail_streak = 0
                stats["transition"] = body.get("transition")
                now_mono = time.perf_counter()
                for entity in entities:
                    target = by_entity.get(entity)
                    if target is None:
                        continue
                    # Track the refresh interval PER LIGHT: with several lights
                    # in one cycle each one updates every (cycle) seconds, so a
                    # post-to-post average would make the ramps too short.
                    if target.last_success_mono > 0:
                        per_light_ms = (now_mono - target.last_success_mono) * 1000.0
                        if per_light_ms < 10000:
                            prev = stats["interval_ms"]
                            stats["interval_ms"] = round(
                                per_light_ms if prev is None else 0.7 * prev + 0.3 * per_light_ms, 1)
                    target.posts += 1
                    target.last_sent = posted.get(entity, target.last_attempted)
                    target.last_success_mono = now_mono
                if streak >= 3 and FIXED_POST_INTERVAL <= 0:
                    pace = max(max(POST_INTERVAL_FLOOR, 1.0 / CAPTURE_FPS), pace * 0.95)
            elif is_queue_busy(response.text):
                # Queue full: the frame was dropped, never re-queued. Pace back
                # off, but no hold-off - the radio is working, just saturated.
                stats["busy"] += 1
                streak = 0
                for entity in entities:
                    target = by_entity.get(entity)
                    if target is not None:
                        target.busy += 1
                        # definitely not applied: let the next frame retry at once
                        target.last_attempted = None
                pace = min(POST_INTERVAL_CEILING, pace * 1.3)
                now = time.time()
                if now - _last_error_log > 30:
                    _last_error_log = now
                    log.warning("Zigbee queue busy (%.0f ms pace), backing off", pace * 1000)
            elif is_radio_stall(response.text):
                # Coordinator restarting/unreachable: hold off rather than push.
                streak = 0
                for entity in entities:
                    target = by_entity.get(entity)
                    if target is not None:
                        target.busy += 1
                stats["busy"] += 1
                note_radio_stall(response.text.strip()[:120])
            else:
                stats["errors"] += 1
                streak = 0
                for entity in entities:
                    target = by_entity.get(entity)
                    if target is not None:
                        target.errors += 1
                        target.last_attempted = None    # refused: retry freely
                # Only reachability opens the host breaker. A 400/404/422 is one
                # misconfigured entity; counting it paused every light for 10 s,
                # over and over, while the probe answered 200 each time.
                if response.status_code >= 500:
                    note_failure()
                else:
                    stats["refused"] = stats.get("refused", 0) + 1
                    if time.time() - _last_error_log > 30:
                        _last_error_log = time.time()
                        log.error("HA refused %s: %s", response.status_code,
                                  response.text[:200])
                now = time.time()
                if now - _last_error_log > 30:
                    _last_error_log = now
                    log.error("HA API %s: %s", response.status_code, response.text[:300])

        stats["pace_ms"] = round(pace * 1000.0, 1)
        # Pace start-to-start (a slow round-trip eats the slot) and honour any
        # hold-off a radio stall asked for.
        next_slot = max(started + pace, hold_until)


def send_to_ha(batch: dict[str, dict]) -> None:
    """Hand a batch of {entity: colour} to the sender."""
    if mailbox.put(batch):
        stats["dropped"] += 1


def restore_light(restore: dict, attempts: int = 3) -> bool:
    """Put a light back the way we found it, retrying a dropped Zigbee command."""
    if len(restore) <= 1:
        return True
    restore = {**restore, "transition": 0}   # a ramp makes the group drop mode changes
    for _ in range(attempts):
        try:
            _post(restore)
        except requests.RequestException as exc:
            # one unreachable light must not abort the rest of the restore loop
            log.warning("restore of %s failed: %s", restore.get("entity_id"), exc)
            time.sleep(0.2)
            continue
        time.sleep(0.6)
        try:
            attrs = session.get(f"{HA_URL}/api/states/{restore['entity_id']}", headers=auth_headers(), timeout=5).json().get("attributes", {})
        except requests.RequestException:
            continue
        # accept the mode that matches what we asked for: an rgb restore reports
        # "rgb", not "xy", and used to look like a failure and be retried 3x
        if "xy_color" in restore:
            expected = {"xy"}
        elif "rgb_color" in restore:
            expected = {"rgb", "rgbw", "rgbww", "rgbx", "hs", "xy"}
        elif "color_temp_kelvin" in restore or "kelvin" in restore:
            expected = {"color_temp"}
        else:
            expected = None                      # brightness-only: nothing to compare
        mode = attrs.get("color_mode")
        if expected is None or mode in expected:
            return True
    log.warning("Light may not have been fully restored to %s", restore)
    return False


def check_ha() -> bool:
    if not HA_TOKEN:
        log.error("HA_TOKEN is empty - create one in HA: profile -> Security -> Long-lived access tokens")
        return False
    try:
        response = session.get(f"{HA_URL}/api/", headers=auth_headers(), timeout=5)
    except requests.RequestException as exc:
        log.error("Could not reach Home Assistant at %s: %s", HA_URL, exc)
        return False
    if response.status_code != 200:
        log.error("HA auth failed (%s) - token invalid or expired", response.status_code)
        return False
    log.info("Connected to Home Assistant at %s", HA_URL)
    return True


# --------------------------------------------------------------- calibrate --
CALIBRATION_SET = [
    [255, 0, 0], [0, 255, 0], [0, 0, 255], [255, 255, 0], [0, 255, 255], [255, 0, 255],
    [255, 128, 0], [200, 60, 40], [120, 140, 200], [64, 96, 64], [255, 255, 255], [90, 90, 110],
]


CALIBRATION_LOCK = threading.Lock()


AUTOTUNE_LOCK = threading.Lock()
POST_INTERVAL_FLOOR_MIN = 0.02      # a sanity clamp, not a design limit: the radio
POST_INTERVAL_CEILING_MAX = 2.00                                    # decides the real one
AUTOTUNE_STEPS = (0.45, 0.35, 0.26, 0.20, 0.15, 0.12, 0.09, 0.07, 0.05, 0.035, 0.025)
TUNING = threading.Event()          # set while auto tune owns the radio
AUTOTUNE_MIN_FPS = 4.0              # never set a capture rate the tuner cannot support
AUTOTUNE_MAX_FPS = 30.0             # capture, colour work and the UI all share one core


SEND_POOL: ThreadPoolExecutor | None = None     # keep-alive lives with its threads
AUTOTUNE_COLOURS = ([255, 190, 110], [120, 180, 255], [255, 120, 150],
                     [150, 255, 150], [230, 230, 230])


def _autotune_attrs(targets) -> list[dict]:
    """What each light is showing now, so it can be put back."""
    restores = []
    for target in targets:
        try:
            attrs = session.get(f"{HA_URL}/api/states/{target.entity_id}",
                                headers=auth_headers(), timeout=5).json().get("attributes", {})
        except (requests.RequestException, ValueError, AttributeError):
            attrs = {}
        restores.append({
            "entity_id": target.entity_id,
            "rgb_color": attrs.get("rgb_color") or [255, 200, 120],
            "brightness": attrs.get("brightness") or 140,
            "transition": 0,
        })
    return restores


def autotune(verbose: bool = True, per_step: int = 4) -> dict:
    """Stress **every** configured light and pick a pacing the radio accepts.

    The bottleneck is the radio, and it has to carry one command per light per
    frame - so a single-light probe flatters the result. Each round sends a
    command to every target (concurrently, like the sender does), and a round
    only counts as clean if all of them came back. Every light is restored
    afterwards.
    """
    targets = list(TARGETS) or [Target(LIGHT_ENTITY_ID, frozenset(range(1, ZONE_COUNT + 1)))]
    report = {
        "entity": targets[0].entity_id,
        "lights": [t.entity_id for t in targets],
        "light_count": len(targets),
        "dry_run": DRY_RUN,
        "steps": [],
        "floor": None,
        "ceiling": None,
        "best_ms": None,
        "busy_at_ms": None,
        "worst_rtt_ms": None,
        "applied": {},
        "restored": 0,
        "ok": False,
        "error": None,
    }
    say = print if verbose else (lambda *a, **k: None)

    if DRY_RUN:
        report["error"] = "dry run is on: nothing is sent, so there is nothing to measure"
        return report
    if not check_ha():
        report["error"] = "Home Assistant is unreachable or the token was rejected"
        return report

    restores = _autotune_attrs(targets)
    TUNING.set()                 # our own frames would compete with the probe
    time.sleep(max(0.2, POST_INTERVAL_FLOOR * 2))

    def round_bodies(round_no: int) -> list[dict]:
        return [{"entity_id": t.entity_id,
                 "rgb_color": list(AUTOTUNE_COLOURS[i % len(AUTOTUNE_COLOURS)]),
                 "brightness": 120 if round_no % 2 else 200,
                 "transition": 0}
                for i, t in enumerate(targets)]

    def fire(round_no: int) -> tuple[int, int, float, str | None]:
        """One command to every light. Returns (ok, busy, worst_rtt_ms, error)."""
        bodies = round_bodies(round_no)
        started = time.perf_counter()

        def post_one(body):
            began = time.perf_counter()
            try:
                response = _post(body, timeout=REQUEST_TIMEOUT)
            except requests.RequestException as exc:
                return False, (time.perf_counter() - began) * 1000.0, str(exc)[:80]
            return response.ok, (time.perf_counter() - began) * 1000.0, response.text

        if SEND_CONCURRENCY and len(bodies) > 1:
            with ThreadPoolExecutor(max_workers=len(bodies)) as pool:
                results = list(pool.map(post_one, bodies))
        else:
            results = [post_one(b) for b in bodies]
        ok = sum(1 for good, _ms, _txt in results if good)
        busy = len(results) - ok
        worst = max(ms for _good, ms, _txt in results) if results else 0.0
        problems = [txt for good, _ms, txt in results if not good and txt]
        wall = (time.perf_counter() - started) * 1000.0
        return ok, busy, max(worst, wall), (problems[0][:80] if problems else None)

    accepted = []
    try:
        for interval in AUTOTUNE_STEPS:
            clean = 0
            rejected = 0
            rtts = []
            error = None
            for n in range(per_step):
                ok, busy, rtt, problem = fire(n)
                rtts.append(rtt)
                if busy == 0 and ok == len(targets):
                    clean += 1
                else:
                    rejected += 1
                    error = error or problem
                time.sleep(interval)
            step = {"interval_ms": round(interval * 1000), "ok": clean,
                    "busy": rejected,
                    "rtt_ms": round(sorted(rtts)[len(rtts) // 2], 1) if rtts else None}
            if error:
                step["error"] = error
            report["steps"].append(step)
            say(f"  {step['interval_ms']:>4} ms for {len(targets)} light(s): "
                f"{clean} clean, {rejected} rejected, rtt {step['rtt_ms']} ms")
            if rejected:
                report["busy_at_ms"] = step["interval_ms"]
                break
            accepted.append(interval)
            report["worst_rtt_ms"] = step["rtt_ms"]
    finally:
        # the burst just filled the radio's queue, so wait at least as long as the
        # fastest interval we were willing to accept before putting the lights back
        TUNING.clear()           # let normal sprinting resume before the restore
        gap = max(0.25, (accepted[-1] * 1.2) if accepted else 0.5)
        for _attempt in range(3):
            time.sleep(gap)
            restored = sum(1 for restore in restores if restore_light(restore, attempts=2))
            if restored == len(restores):
                break
        report["restored"] = restored

    if not accepted:
        report["error"] = ("even the slowest probe was rejected - the radio is busy or "
                          "the coordinator is down")
        return report

    floor = accepted[-1] * 1.15                       # a margin, not the cliff edge
    ceiling = min(max(floor * 4.0, 0.30), 2.0)
    floor = round(max(POST_INTERVAL_FLOOR_MIN, min(floor, POST_INTERVAL_CEILING_MAX)), 3)
    ceiling = round(max(ceiling, floor), 3)

    # One frame is one command per light, so the radio's pacing is a frame rate:
    # capture faster than it can be sent and the extra frames are thrown away, so
    # the capture rate follows the measurement rather than the other way round.
    frames_per_second = 1.0 / floor
    fps = round(max(AUTOTUNE_MIN_FPS, min(frames_per_second, AUTOTUNE_MAX_FPS)), 1)
    idle = round(min(IDLE_FPS, max(0.5, fps / 3.0)), 1)
    report.update({"floor": floor, "ceiling": ceiling, "fps": fps, "idle_fps": idle,
                   "best_ms": round(floor * 1000),
                   "fps_capped": frames_per_second > AUTOTUNE_MAX_FPS})

    applied, errors = apply_settings({"POST_INTERVAL_FLOOR": floor,
                                      "POST_INTERVAL_CEILING": ceiling,
                                      "CAPTURE_FPS": fps,
                                      "IDLE_FPS": idle}, persist=False)
    report["applied"] = applied
    if errors:
        report["error"] = "; ".join(errors)
        return report
    report["ok"] = True
    say(f"  -> {floor:.2f}-{ceiling:.2f} s between commands for {len(targets)} light(s) "
        + (f"(rejected at {report['busy_at_ms']} ms)" if report["busy_at_ms"]
           else "(no rejection seen)"))
    say(f"  -> capturing at {fps} fps (idle {idle} fps)"
        + (" - capped by this program, not the radio" if report["fps_capped"] else ""))
    return report


def calibrate(verbose: bool = True) -> dict:
    """Push test colours to one light and measure the chromaticity it reports back.

    Returns a report dict so the CLI and the web UI can show the same numbers.
    """
    entity = TARGETS[0].entity_id if TARGETS else LIGHT_ENTITY_ID
    report = {
        "entity": entity,
        "zones": TARGETS[0].zone_label if TARGETS else "1-9",
        "dry_run": DRY_RUN,
        "samples": [],
        "worst_duv": None,
        "worst_de": None,
        "restored": False,
        "ok": False,
        "error": None,
    }
    say = print if verbose else (lambda *a, **k: None)

    if not DRY_RUN and not check_ha():
        report["error"] = "Home Assistant is unreachable or the token was rejected"
        return report
    if DRY_RUN:
        attrs = {}                                  # no HA needed to dry-run
    else:
        try:
            attrs = session.get(f"{HA_URL}/api/states/{entity}", headers=auth_headers(), timeout=5).json().get("attributes", {})
        except requests.RequestException as exc:
            report["error"] = f"could not read the light's current state: {exc}"
            return report

    restore = {"entity_id": entity}
    if attrs.get("color_mode") == "xy" and attrs.get("xy_color"):
        restore["xy_color"] = attrs["xy_color"]
    elif attrs.get("color_temp_kelvin"):
        restore["color_temp_kelvin"] = attrs["color_temp_kelvin"]
    if attrs.get("brightness"):
        restore["brightness"] = attrs["brightness"]

    worst_uv = worst_e = 0.0
    say(f"calibrating {entity} (zones {report['zones']})")
    try:
        for target_rgb in CALIBRATION_SET:
            xy = xy_from_rgb(target_rgb)
            body = {"entity_id": entity, "xy_color": [round(xy[0], 4), round(xy[1], 4)],
                    "brightness": 128, "transition": 0}
            if DRY_RUN:
                say(f"DRY_RUN would send {target_rgb} -> xy {body['xy_color']}")
                continue
            _post(body)
            time.sleep(0.5)
            got = session.get(f"{HA_URL}/api/states/{entity}", headers=auth_headers(), timeout=5).json().get("attributes", {})
            got_xy = got.get("xy_color") or []
            if len(got_xy) != 2:
                say(f"{target_rgb}: no xy reported (mode={got.get('color_mode')})")
                continue
            d_uv = _neo(xy, got_xy)
            # Equal-lightness comparison: HA's rgb_color attribute is its own
            # wide-gamut, clipping reconstruction, not what the lamp emits.
            y_target = float(_linear_to_xyz(_srgb_to_linear(
                np.asarray(target_rgb, dtype=np.float32) / 255.0))[1])
            comparable = srgb_from_xy(got_xy, max(y_target, 1e-4))
            d_e = delta_e(target_rgb, comparable)
            worst_uv, worst_e = max(worst_uv, d_uv), max(worst_e, d_e)
            report["samples"].append({"target": target_rgb,
                                      "xy": [round(v, 4) for v in got_xy],
                                      "duv": round(d_uv, 4), "de": round(d_e, 1)})
            say(f"target {str(target_rgb):>18} -> xy {[round(v, 3) for v in got_xy]}  "
                f"d_uv'={d_uv:.4f}  dE76={d_e:5.1f}")
    finally:
        if not DRY_RUN:
            report["restored"] = restore_light(restore)
            if report["restored"]:
                log.info("Light restored to %s", {k: v for k, v in restore.items() if k != "entity_id"})

    if report["samples"]:
        report["worst_duv"] = round(worst_uv, 4)
        report["worst_de"] = round(worst_e, 1)
    report["ok"] = bool(report["samples"]) or DRY_RUN
    if report["samples"]:
        say(f"\nworst chromaticity error: du'v'={worst_uv:.4f} "
            f"({'visible' if worst_uv > 0.003 else 'imperceptible'}, 0.003 ~= 1 step)")
        say(f"worst colour error at equal lightness: dE76={worst_e:.1f} "
            f"({'visible' if worst_e > 2 else 'imperceptible'})")
    return report



# ---------------------------------------------------------------- capture ---
def primary_monitor_index(monitors: list) -> int:
    """The monitor Windows calls primary: the one whose rectangle contains the desktop origin.

    monitors[0] is the synthetic all-screens canvas and also covers the origin, so it is skipped.
    A monitor to the left has right edge 0 and one above has bottom edge 0, so neither matches.
    """
    for i, monitor in enumerate(monitors[1:], start=1):
        left, top = monitor.get("left", 0), monitor.get("top", 0)
        if left <= 0 < left + monitor.get("width", 0) and top <= 0 < top + monitor.get("height", 0):
            return i
    return 1 if len(monitors) > 1 else 0


def pick_monitor(monitors: list, wanted: int, primary: bool = False) -> tuple[int, str | None]:
    """Choose a monitor that exists, and say so when the configured one doesn't.

    monitors[0] is mss's synthetic "all screens" canvas, so a machine with two
    screens reports three entries and only 1..2 are real.
    """
    if primary and len(monitors) > 1:
        return primary_monitor_index(monitors), None
    screens = max(0, len(monitors) - 1)
    if 0 <= wanted < len(monitors):
        return wanted, None
    used = 1 if screens >= 1 else 0
    return used, (f"MONITOR_INDEX {wanted} does not exist: this machine reports "
                  f"{screens} monitor(s) (0 = all combined), so monitor {used} "
                  f"is being captured instead")


def capture_geometry(monitor: dict, targets: list["Target"]) -> tuple[dict, tuple[int, int, int, int], tuple[int, int]]:
    """Grab only the rectangle the lights actually read.

    Frame cost scales with captured pixels (measured 5.5 ms for 4K, 1.9 ms for a
    third of it), so if every light sits on part of the screen we stop grabbing
    the rest. Returns (grab rect, (row0,row1,col0,col1) grid window, cell size).
    """
    used = sorted({z for t in targets for z in t.zones})
    if len(used) == 9:
        rect = {"left": monitor["left"], "top": monitor["top"],
                "width": monitor["width"], "height": monitor["height"]}
        return rect, (0, GRID_SIZE[1] - 1, 0, GRID_SIZE[0] - 1), GRID_SIZE

    rows = np.unique(np.concatenate([ZONE_INDEX[z - 1][0] for z in used]))
    cols = np.unique(np.concatenate([ZONE_INDEX[z - 1][1] for z in used]))
    r0, r1 = int(rows[0]), int(rows[-1])
    c0, c1 = int(cols[0]), int(cols[-1])

    cell_w = monitor["width"] / GRID_SIZE[0]
    cell_h = monitor["height"] / GRID_SIZE[1]
    x0, x1 = int(c0 * cell_w), int(round((c1 + 1) * cell_w))
    y0, y1 = int(r0 * cell_h), int(round((r1 + 1) * cell_h))
    rect = {"left": monitor["left"] + x0, "top": monitor["top"] + y0,
            "width": max(1, x1 - x0), "height": max(1, y1 - y0)}
    return rect, (r0, r1, c0, c1), (c1 - c0 + 1, r1 - r0 + 1)


def effective_stride(width: int, height: int) -> int:
    """Cap the stride so every cell still gets several samples per axis.

    Without this, a small screen (or a window-sized capture) would end up with
    one point sample per cell, which is not a mean at all.
    """
    cell_x = width // GRID_SIZE[0]
    cell_y = height // GRID_SIZE[1]
    samples_per_axis = max(1, min(cell_x, cell_y) // 2)
    return max(1, min(CAPTURE_STRIDE, cell_x, cell_y, samples_per_axis))


def grid_from_shot(shot, size: tuple[int, int] | None = None) -> np.ndarray:
    """Screen capture -> sample grid (default 64x36), as cheaply as possible."""
    width, height = shot.size
    size = size or GRID_SIZE
    step = effective_stride(width, height)
    if step > 1:
        try:
            frame = np.asarray(shot)                      # zero-copy BGRA view
            sub = np.ascontiguousarray(frame[::step, ::step])
            small = Image.frombuffer("RGB", (sub.shape[1], sub.shape[0]), sub, "raw", "BGRX", 0, 1)
            return np.asarray(small.resize(size, Image.Resampling.BOX), dtype=np.uint8)
        except Exception:                                 # fall back to the safe path
            pass
    raw = getattr(shot, "raw", None)
    if raw is not None:
        img = Image.frombuffer("RGB", (width, height), raw, "raw", "BGRX", 0, 1)
    else:
        img = Image.frombytes("RGB", (width, height), shot.rgb)   # non-mss fakes
    # BOX = exact area mean per cell (LANCZOS samples a kernel and rings).
    return np.asarray(img.resize(size, Image.Resampling.BOX), dtype=np.uint8)


def disable_captureblt(gdi_module=None) -> bool:
    """Drop CAPTUREBLT from mss's BitBlt on Windows.

    mss always asks for layered windows (`SRCCOPY | CAPTUREBLT`). At capture
    rates that flag makes the hardware cursor flicker and jump on many Windows
    setups - the pointer blinks to the top-left corner in step with the capture
    loop (python-mss issue #179). The flag is a module-level constant that
    grab() reads on every call, so zeroing it is enough and needs no fork.

    Returns True when the constant was changed.
    """
    if gdi_module is None:
        if os.name != "nt":
            return False
        try:
            from mss.windows import gdi as gdi_module
        except Exception:                     # older mss: one windows module
            try:
                import mss.windows as gdi_module
            except Exception as exc:
                log.debug("could not reach the Windows capture backend: %s", exc)
                return False
    if not getattr(gdi_module, "CAPTUREBLT", 0):
        return False
    gdi_module.CAPTUREBLT = 0
    log.info("capturing without CAPTUREBLT (stops the Windows cursor flicker)")
    return True


def capture_loop() -> None:
    interval = 1.0 / CAPTURE_FPS if CAPTURE_FPS > 0 else 0.5
    disable_captureblt()
    try:
        grabber = mss()
    except Exception as exc:                     # no display / permissions
        log.error("Screen capture unavailable (%s). Run this on the machine with the monitor.", exc)
        return

    try:
        monitors = grabber.monitors
        index, warning = pick_monitor(monitors, MONITOR_INDEX, MONITOR_PRIMARY)
        if warning:
            log.error(warning)
        monitor = monitors[index]
    except Exception as exc:
        # the prologue used to be unguarded: a monitor list that did not match
        # MONITOR_INDEX killed capture while /health still answered 200
        stats["capture_errors"] = stats.get("capture_errors", 0) + 1
        log.error("could not select a monitor (%s) - capture stopped", exc)
        try:
            grabber.close()
        except Exception:
            pass
        return
    seen_rev = -1                                 # geometry is built on the first pass
    grab_rect = grid_zeros = cell_size = None
    log.info("Capturing monitor %s (%sx%s) as %s grid; %d light(s): %s",
             index, monitor["width"], monitor["height"], GRID_SIZE, len(TARGETS),
             ", ".join(f"{t.entity_id}[{t.zone_label}]" for t in TARGETS))
    # (both are re-read each iteration below so the UI can retune the rate live)
    prev_grid = None
    identical = 0
    last_eval = 0.0
    seen_epoch = MONITOR_EPOCH
    next_summary = time.perf_counter() + 5.0

    while not stop_event.is_set():
        if time.perf_counter() >= next_summary:
            next_summary += 5.0
            _now = time.perf_counter()
            for _target in TARGETS:
                _recent = [t for t in _target.sends_at if _now - t <= 5.0]
                _modes = sorted({e["mode"] for e in SEND_LOG
                                 if e["light"] == _target.entity_id
                                 and _now - e["t"] <= 5.0 and e["mode"]})
                if _recent or _target.noise > 0.5:
                    log.info("diagnostics %s: %d send(s)/5s, noise %.1f counts, modes %s",
                             _target.entity_id, len(_recent), _target.noise,
                             ",".join(_modes) or "none")
        if MONITOR_EPOCH != seen_epoch:
            # MONITOR_INDEX changed in the UI: re-resolve instead of restarting the
            # program (a restart dropped the port and the config for anyone who did not
            # start it with the same flags).
            seen_epoch = MONITOR_EPOCH
            try:
                index, warning = pick_monitor(grabber.monitors, MONITOR_INDEX, MONITOR_PRIMARY)
                if warning:
                    log.error(warning)
                monitor = grabber.monitors[index]
                seen_rev = -1                  # force the geometry to rebuild
                stats["monitor_index"] = index
                log.info("now capturing monitor %s (%sx%s)", index,
                         monitor["width"], monitor["height"])
            except Exception as exc:
                log.error("could not switch to monitor %s: %s", MONITOR_INDEX, exc)
        started = time.perf_counter()
        interval = 1.0 / CAPTURE_FPS if CAPTURE_FPS > 0 else 0.5
        idle_interval = 1.0 / IDLE_FPS if IDLE_FPS > 0 else interval
        try:
            if seen_rev != GEOMETRY_REV:          # first pass, or the zone map changed
                grab_rect, (row0, row1, col0, col1), cell_size = capture_geometry(monitor, TARGETS)
                grid_zeros = None
                if (row0, row1, col0, col1) != (0, GRID_SIZE[1] - 1, 0, GRID_SIZE[0] - 1):
                    grid_zeros = np.zeros((GRID_SIZE[1], GRID_SIZE[0], 3), dtype=np.uint8)
                seen_rev = GEOMETRY_REV
                stats["crop"] = [grab_rect["width"], grab_rect["height"]]
                if grid_zeros is None:
                    log.info("capture window: full monitor, %d light(s)", len(TARGETS))
                else:
                    log.info("capture window: %sx%s at (%s,%s) for %d light(s)",
                             grab_rect["width"], grab_rect["height"], grab_rect["left"],
                             grab_rect["top"], len(TARGETS))
            shot = grabber.grab(grab_rect)
            if grid_zeros is None:
                grid = grid_from_shot(shot)
            else:                       # paste the used window into a full grid
                grid = grid_zeros.copy()
                grid[row0:row1 + 1, col0:col1 + 1] = grid_from_shot(shot, size=cell_size)
            prep_ms = (time.perf_counter() - started) * 1000.0
            stats["prep_ms"] = round(prep_ms, 2) if stats["prep_ms"] is None else round(
                0.8 * stats["prep_ms"] + 0.2 * prep_ms, 2)

            # A frozen screen cannot change any light colour, so stop paying for
            # the colour work; sample slower, but keep evaluating at 2 Hz so the
            # RESEND_AFTER rescue still fires when a command was lost.
            unchanged = prev_grid is not None and np.array_equal(grid, prev_grid)
            prev_grid = grid
            identical = identical + 1 if unchanged else 0
            stats["idle"] = identical >= IDLE_AFTER

            if stats["idle"] and time.perf_counter() - last_eval < 0.5:
                stop_event.wait(max(0.0, idle_interval - (time.perf_counter() - started)))
                continue

            lin = _srgb_to_linear(grid.astype(np.float32) / 255.0)
            measured_at = time.perf_counter()
            full = aggregate(lin)          # once per frame, reused by every full-grid light
            # The 3x3 panel exists for the UI only: nobody polling /regions means
            # nine aggregates per frame are pure waste (4 ms of a 6 ms colour stage).
            need_zones = any(len(t.zones) != ZONE_COUNT for t in TARGETS)
            want_panel = time.time() < REGIONS_WANTED_UNTIL
            zone_cells = zones_cells(lin) if (need_zones or want_panel) else None

            zone_colours = [aggregate(c) for c in zone_cells] if zone_cells else []
            for zone_colour in zone_colours:      # the grid must preview what is sent
                _apply_dominant(zone_colour)
            shown = dict(full)
            _apply_dominant(shown)
            regions = {
                "zones": [dict(c, preview=preview_colour(c)) for c in zone_colours],
                "full": dict(shown, preview=preview_colour(shown)),
            } if zone_colours else latest_data.get("regions") or {}
            # While the tuner owns the radio nothing here is sent, so nothing here
            # may be stamped either: a stamped-but-dropped frame suppresses the
            # same colour for RESEND_AFTER once the tune ends.
            tuning = TUNING.is_set()
            batch: dict[str, dict] = {}
            light_report: dict[str, dict] = {}
            for target in TARGETS:
                if len(target.zones) == ZONE_COUNT:
                    colour = dict(full)     # identical by construction, already computed
                else:
                    colour = aggregate(cells_for(target, lin, zone_cells))
                # Colour and level in one step, so everything below - calibration, the
                # white-mode decision, dedupe - reads a colour whose xy and luminance came
                # from the same blend. Splitting them made a calibrated light rebuild its
                # rgb at the region's mean level while holding the cluster's chromaticity:
                # the reconstruction clips to pink and value-mode brightness pins at 255.
                _apply_dominant(colour)
                # decided on the measured colour, before any calibration moves it
                colour["white"] = is_white(colour)
                cal = calibration_for(target.entity_id)
                if cal:
                    apply_calibration(colour, cal)
                # The mode is decided from measured frames, not from sends: a static
                # white screen must still be able to settle onto the kelvin channel, and
                # dedupe would otherwise mean the state never advances at all.
                use_cct, kelvin = plan_white_mode(target.entity_id, colour, measured_at)
                colour["white_mode"] = "color_temp" if use_cct else "xy"
                colour["kelvin"] = kelvin
                colour["measured_at"] = measured_at
                colour["preview"] = preview_colour(colour)
                light_report[target.entity_id] = colour
                brightness = brightness_for_colour(colour)
                reason = None if tuning else send_reason(target, colour, brightness)
                note_decision(target, colour, brightness, bool(reason),
                              reason or ("calibrating" if tuning else "unchanged"), measured_at)
                if PAUSED:
                    pass                          # measured, shown, not sent
                elif not tuning and should_send(target, colour, brightness):
                    batch[target.entity_id] = colour
                    # record it now: the sender may not post for a few ms, and
                    # dedupe has to hold for that window too
                    target.last_attempted = (tuple(colour["rgb"]), brightness)
                    target.last_mode = colour.get("white_mode")
                    target.last_attempt_mono = time.perf_counter()

            with state_lock:
                latest_data["raw_grid"] = grid        # serialised on request only
                latest_data["regions"] = regions
                latest_data["lights"] = light_report

            last_eval = time.perf_counter()
            stats["frames"] += 1
            stats["capture_beat"] = time.time()
            if batch:                            # auto tune is measuring: stay off the radio
                send_to_ha(batch)
        except Exception as exc:                 # never let one bad frame kill the thread
            stats["frame_errors"] += 1
            stats["last_frame_error"] = f"{type(exc).__name__}: {exc}"
            log.error("Frame error: %s", exc)

        stop_event.wait(max(0.0, (idle_interval if stats["idle"] else interval)
                            - (time.perf_counter() - started)))

    grabber.close()
    log.info("Capture loop stopped")


# --------------------------------------------------------------- windows ----
AUTOSTART_RESULT: dict = {}
AUTOSTART_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
AUTOSTART_NAME = "HassAmbilights"


def autostart_command() -> str:
    """The command Windows should run at login (frozen exe, else pythonw)."""
    if FROZEN:
        return f'"{Path(sys.executable).resolve()}" --tray'
    script = Path(__file__).resolve()
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    runner = pythonw if pythonw.exists() else Path(sys.executable)
    return f'"{runner}" "{script}" --tray'


def autostart_enabled() -> bool:
    if os.name != "nt":
        return False
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_KEY) as key:
            value, _ = winreg.QueryValueEx(key, AUTOSTART_NAME)
        return bool(value)
    except OSError:
        return False


def set_autostart(enabled: bool) -> tuple[bool, str]:
    """Register or remove the login entry. Returns (ok, message)."""
    if os.name != "nt":
        # harmless elsewhere: the setting is simply inert
        return False, "start with Windows is only available on Windows"
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_KEY, 0,
                            winreg.KEY_SET_VALUE) as key:
            if enabled:
                winreg.SetValueEx(key, AUTOSTART_NAME, 0, winreg.REG_SZ, autostart_command())
            else:
                try:
                    winreg.DeleteValue(key, AUTOSTART_NAME)
                except FileNotFoundError:
                    pass
        return True, "autostart " + ("enabled" if enabled else "disabled")
    except OSError as exc:
        return False, f"could not change autostart: {exc}"


def make_dpi_aware() -> None:
    """Per-monitor DPI awareness: without it mss reports scaled coordinates.

    On a mixed-DPI multi-monitor desk the captured rectangle lands on the wrong
    pixels (or the wrong monitor) unless the process declares awareness before
    any window or capture exists.
    """
    if os.name != "nt":
        return
    try:
        import ctypes

        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)      # per-monitor v2
        except (AttributeError, OSError):
            ctypes.windll.user32.SetProcessDPIAware()
    except Exception as exc:                                    # never fatal
        log.debug("could not set DPI awareness: %s", exc)


def port_is_ours(host: str, port: int, timeout: float = 1.0) -> bool:
    """Is something already serving this app on that port?"""
    try:
        response = requests.get(f"http://{host}:{port}/health", timeout=timeout)
        body = response.json()
    except (requests.RequestException, ValueError):
        return False
    return isinstance(body, dict) and "version" in body and "lights" in body


INSTANCE_LOCK = None            # the held lock (mutex handle or open file); never closed
INSTANCE_MUTEX = "Local\\HASSAmbilights-single-instance"


def instance_lock_file() -> Path:
    """Where the POSIX lock lives: per-user temp directory, wiped by the OS over time."""
    import tempfile

    return Path(tempfile.gettempdir()) / "hass-ambilights.lock"


def acquire_instance_lock() -> bool:
    """Take the single-instance lock; False when another copy already owns it.

    Windows: a named mutex (kernel releases it with the process). Elsewhere: flock on a
    file in the temp directory. If the OS refuses, fail open - never stop the app from
    starting because a lock could not be created.
    """
    global INSTANCE_LOCK
    if INSTANCE_LOCK is not None:
        return True
    try:
        if os.name == "nt":
            import ctypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CreateMutexW.restype = ctypes.c_void_p
            kernel32.CreateMutexW.argtypes = (ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p)
            kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)
            handle = kernel32.CreateMutexW(None, True, INSTANCE_MUTEX)
            if not handle:
                log.warning("single-instance mutex unavailable (error %s) - continuing",
                            ctypes.get_last_error())
                INSTANCE_LOCK = True
                return True
            if ctypes.get_last_error() == 183:          # ERROR_ALREADY_EXISTS
                kernel32.CloseHandle(handle)
                return False
            INSTANCE_LOCK = handle
            return True
        import fcntl

        handle = open(instance_lock_file(), "a+")
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            return False
        handle.seek(0)
        handle.truncate()
        handle.write(f"{os.getpid()}\n")
        handle.flush()
        INSTANCE_LOCK = handle
        return True
    except Exception as exc:                    # noqa: BLE001 - a missing lock must not brick it
        log.warning("single-instance lock unavailable (%s) - continuing without it", exc)
        INSTANCE_LOCK = True
        return True


def find_instance(host: str, first: int, limit: int = 12) -> int | None:
    """Port of an instance that is already running, if any."""
    probe_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    for port in range(first, first + limit):
        if port_is_ours(probe_host, port):
            return port
    return None


def first_free_port(host: str, first: int, limit: int = 12) -> int:
    """The preferred port, or the next free one so a stale run cannot block us."""
    import socket as _socket

    probe_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    for port in range(first, first + limit):
        with _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM) as sock:
            sock.setsockopt(_socket.SOL_SOCKET, _socket.SO_REUSEADDR, 1)
            try:
                sock.bind((probe_host, port))
            except OSError:
                continue
            return port
    return first


# ------------------------------------------------------------ first run ----
def setup_needed() -> bool:
    """True until Home Assistant is reachable and at least one light is mapped.

    A token with no light map (or the reverse) is a half-finished install, so the
    wizard is the landing page until both are there.
    """
    return not HA_TOKEN or not str(LIGHT_MAP or "").strip()


def landing_url(url: str) -> str:
    """The wizard until the install is complete, then the settings page."""
    return url + "welcome" if setup_needed() else url


# The wizard is deliberately a page of its own rather than a mode inside the
# settings page: a first run has nothing to save yet, and every control the big
# page needs (blend sliders, zones, calibration) is noise before a token works.
WIZARD_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E%3Crect width='32' height='32' rx='7' fill='%230d1117'/%3E%3Ccircle cx='11' cy='11' r='6' fill='%23ff5c5c'/%3E%3Ccircle cx='21' cy='11' r='6' fill='%2344d17a'/%3E%3Ccircle cx='11' cy='21' r='6' fill='%234493f8'/%3E%3Ccircle cx='21' cy='21' r='6' fill='%23ffd226'/%3E%3C/svg%3E">
<title>Set up HASS Ambilights</title>
<style>
  :root{
    --bg:#0d1117; --panel:#161b22; --line:#2b333d; --text:#e6edf3; --muted:#8b949e;
    --accent:#4493f8; --ok:#3fb950; --bad:#f85149; --radius:10px;
  }
  *{box-sizing:border-box}
  body{margin:0;background:var(--bg);color:var(--text);min-height:100vh;
    font:14px/1.45 ui-sans-serif,-apple-system,"Segoe UI",Roboto,sans-serif}
  a{color:var(--accent)}
  :focus-visible{outline:2px solid var(--accent);outline-offset:2px}
  .wrap{max-width:680px;margin:0 auto;padding:32px 20px 60px}
  h1{font-size:20px;margin:0 0 6px;font-weight:600}
  .sub{color:var(--muted);margin:0 0 22px}
  .steps{display:flex;gap:8px;margin:0 0 20px;font-size:12px;color:var(--muted)}
  .steps span{padding:5px 10px;border:1px solid var(--line);border-radius:999px}
  .steps span.on{color:var(--text);border-color:var(--accent)}
  .card{background:var(--panel);border:1px solid var(--line);border-radius:var(--radius);padding:18px}
  label{display:block;font-size:12px;letter-spacing:.04em;text-transform:uppercase;
    color:var(--muted);margin:14px 0 6px}
  label:first-child{margin-top:0}
  input[type=text],input[type=password],select{
    width:100%;padding:9px 11px;background:#0d1117;border:1px solid var(--line);
    border-radius:8px;color:var(--text);font:inherit}
  .hint{color:var(--muted);font-size:12px;margin-top:6px}
  .actions{display:flex;gap:10px;align-items:center;margin-top:20px;flex-wrap:wrap}
  .btn{padding:9px 16px;border-radius:8px;border:1px solid var(--line);background:#1f2630;
    color:var(--text);font:inherit;cursor:pointer}
  .btn.primary{background:var(--accent);border-color:var(--accent);color:#fff;font-weight:600}
  .btn:disabled{opacity:.5;cursor:default}
  .status{font-size:13px;min-height:18px}
  .ok{color:var(--ok)} .bad{color:var(--bad)}
  .lights{max-height:340px;overflow:auto;border:1px solid var(--line);border-radius:8px;margin-top:6px}
  .light{display:flex;gap:10px;align-items:center;padding:9px 11px;border-top:1px solid var(--line)}
  .light:first-child{border-top:0}
  .light .name{flex:1;min-width:0}
  .light .name small{display:block;color:var(--muted)}
  .light select{width:150px;flex:none}
  .badge{font-size:11px;padding:2px 7px;border-radius:999px;border:1px solid var(--line);color:var(--muted)}
  .badge.warn{border-color:#8a6d1f;color:#d29922}
  .done{font-size:15px}
  [hidden]{display:none}
  .skip{margin-left:auto;color:var(--muted);font-size:12px}
  code{background:#0d1117;border:1px solid var(--line);border-radius:5px;padding:1px 5px}
</style>
</head>
<body>
<div class="wrap">
  <h1>Set up HASS Ambilights</h1>
  <p class="sub">Three steps: connect to Home Assistant, pick the lights, done.
    Everything here is saved to your user profile, not into the program folder.</p>
  <div class="steps">
    <span id="tab1" class="on">1 · Connect</span>
    <span id="tab2">2 · Lights</span>
    <span id="tab3">3 · Finish</span>
  </div>

  <div class="card" id="step1">
    <label for="url">Home Assistant address</label>
    <input type="text" id="url" placeholder="http://homeassistant.local:8123" spellcheck="false">
    <div class="hint">Include the port. <code>https://</code> is fine if your instance has a
      certificate your PC trusts.</div>

    <label for="token">Long-lived access token</label>
    <input type="password" id="token" placeholder="paste the token" spellcheck="false">
    <div class="hint">In Home Assistant: your profile → Security → Long-lived access tokens →
      Create token. It is stored in <code>secrets.json</code> next to your settings and never
      shown again.</div>

    <div class="actions">
      <button class="btn" id="test" type="button">Test connection</button>
      <button class="btn primary" id="next1" type="button" disabled>Continue</button>
      <span class="status" id="status1"></span>
      <a class="skip" href="/">Skip</a>
    </div>
  </div>

  <div class="card" id="step2" hidden>
    <label>Lights to drive</label>
    <div class="hint" id="lightnote">Reading the light list from Home Assistant…</div>
    <div class="lights" id="lights"></div>
    <div class="actions">
      <button class="btn primary" id="next2" type="button">Continue</button>
      <button class="btn" id="back1" type="button">Back</button>
      <span class="status" id="status2"></span>
    </div>
  </div>

  <div class="card" id="step3" hidden>
    <p class="done" id="summary">Ready.</p>
    <label style="text-transform:none;letter-spacing:0;font-size:13px;color:var(--text)">
      <input type="checkbox" id="autostart" style="width:auto;margin-right:8px">
      Start HASS Ambilights when I sign in to Windows
    </label>
    <div class="actions">
      <button class="btn primary" id="finish" type="button">Finish</button>
      <button class="btn" id="back2" type="button">Back</button>
      <span class="status" id="status3"></span>
    </div>
  </div>
</div>
<script>
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s).replace(/[&<>"']/g, (c) =>
  ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

const ZONE_NAMES = ["top left", "top", "top right", "left", "centre", "right",
                    "bottom left", "bottom", "bottom right"];
let ZONE_COUNT = 9;
let LIGHTS = [];
const PICKED = new Map();          // entity_id -> zone spec ("1-9", "5", ...)

function showStep(n) {
  for (const i of [1, 2, 3]) {
    $("step" + i).hidden = i !== n;
    $("tab" + i).classList.toggle("on", i <= n);
  }
}

async function api(path, body) {
  const opts = body === undefined ? {} : {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  };
  const r = await fetch(path, opts);
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error((data.errors || [data.error || data.detail || r.statusText]).join("; "));
  return data;
}

function zoneOptions() {
  const whole = `<option value="1-${ZONE_COUNT}">whole screen</option>`;
  const named = ZONE_COUNT === 9 && ZONE_NAMES.length === 9;
  let out = whole;
  for (let z = 1; z <= ZONE_COUNT; z++) {
    out += `<option value="${z}">${named ? ZONE_NAMES[z - 1] : "zone " + z}</option>`;
  }
  return out;
}

async function loadConfig() {
  const cfg = await api("/api/config");
  if (cfg.zone_count) ZONE_COUNT = cfg.zone_count;
  $("url").value = cfg.ha_url || "http://homeassistant.local:8123";
  if (cfg.ha_token_set) {
    $("token").placeholder = "saved - leave empty to keep it";
    $("next1").disabled = false;
    // an existing install can go straight to re-picking lights
    $("status1").textContent = "already set up - re-run any step you need";
    $("status1").className = "status";
  }
  const map = (cfg.settings && cfg.settings.LIGHT_MAP) || "";
  for (const chunk of map.split(";")) {
    const [entity, zones] = chunk.split("=");
    if (entity && entity.trim().startsWith("light.")) PICKED.set(entity.trim(), (zones || "").trim());
  }
}

async function testConnection() {
  $("status1").textContent = "testing…";
  $("status1").className = "status";
  $("next1").disabled = true;
  try {
    const body = { HA_URL: $("url").value.trim() };
    if ($("token").value.trim()) body.HA_TOKEN = $("token").value.trim();
    const r = await api("/api/test-connection", body);
    $("status1").textContent = (r.ok ? "✔ " : "✖ ") + r.detail;
    $("status1").className = "status " + (r.ok ? "ok" : "bad");
    $("next1").disabled = !r.ok;
  } catch (e) {
    $("status1").textContent = "✖ " + e.message;
    $("status1").className = "status bad";
  }
}

async function saveConnection() {
  const body = { HA_URL: $("url").value.trim() };
  const typed = $("token").value.trim();
  if (typed) body.HA_TOKEN = typed;
  const r = await api("/api/config", body);
  if (r.connection && r.connection.ok === false) {
    throw new Error("saved, but Home Assistant still says: " + r.connection.detail);
  }
  $("token").value = "";
  $("token").placeholder = "saved - leave empty to keep it";
  return r;
}

function renderLights() {
  const box = $("lights");
  if (!LIGHTS.length) {
    box.innerHTML = `<div class="light"><span class="name">No lights found. Add lights in
      Home Assistant first, then reload this page.</span></div>`;
    return;
  }
  let html = "";
  let area = null;
  for (const l of LIGHTS) {
    if (l.area !== area) {
      area = l.area;
      html += `<div class="light" style="color:var(--muted);text-transform:uppercase;
        font-size:11px;letter-spacing:.06em">${esc(area || "no area")}</div>`;
    }
    const on = PICKED.has(l.entity_id);
    html += `<div class="light">
      <input type="checkbox" data-entity="${esc(l.entity_id)}" ${on ? "checked" : ""}>
      <span class="name">${esc(l.name)}
        <small>${esc(l.entity_id)}${on ? " · " + esc(PICKED.get(l.entity_id)) : ""}</small></span>
      ${l.color_capable ? "" : '<span class="badge warn" title="no colour channel: it will only dim">no colour</span>'}
      <select data-entity="${esc(l.entity_id)}" ${on ? "" : "disabled"}>
        ${zoneOptions()}
      </select>
    </div>`;
  }
  box.innerHTML = html;
  for (const sel of box.querySelectorAll("select")) {
    const entity = sel.dataset.entity;
    const want = PICKED.get(entity);
    if (want) {
      // a saved spec may be "4,5" or a range; the select shows the simple forms
      const match = [...sel.options].find((o) => o.value === want);
      if (match) {
        sel.value = want;
      } else {
        const custom = document.createElement("option");
        custom.value = want;
        custom.textContent = "zones " + want;
        sel.appendChild(custom);
        sel.value = want;
      }
    }
  }
  box.onchange = (ev) => {
    const t = ev.target;
    const entity = t.dataset.entity;
    if (!entity) return;
    if (t.tagName === "SELECT") {
      if (PICKED.has(entity)) PICKED.set(entity, t.value);
      return;
    }
    if (t.checked) {
      PICKED.set(entity, `1-${ZONE_COUNT}`);
      const sel = box.querySelector(`select[data-entity="${entity}"]`);
      if (sel) sel.disabled = false;
    } else {
      PICKED.delete(entity);
      const sel = box.querySelector(`select[data-entity="${entity}"]`);
      if (sel) sel.disabled = true;
    }
    renderLights();
  };
}

async function fetchLights() {
  $("lightnote").textContent = "Reading the light list from Home Assistant…";
  try {
    const r = await api("/api/lights?refresh=true");
    if (!r.ok) throw new Error(r.detail || "Home Assistant did not answer");
    LIGHTS = r.lights || [];
    $("lightnote").textContent = LIGHTS.length
      ? `${LIGHTS.length} light(s) - tick the ones this screen should drive.`
      : "No lights found.";
    renderLights();
  } catch (e) {
    $("lightnote").textContent = "Could not read the lights: " + e.message;
    $("lightnote").className = "hint bad";
  }
}

function mapSpec() {
  // one entry per light, in reading order: light.x=1-9;light.y=5
  return [...PICKED.entries()].map(([entity, zones]) => `${entity}=${zones || `1-${ZONE_COUNT}`}`)
    .join(";");
}

$("test").onclick = testConnection;
$("next1").onclick = async () => {
  try {
    await saveConnection();
  } catch (e) {
    $("status1").textContent = "✖ " + e.message;
    $("status1").className = "status bad";
    return;
  }
  showStep(2);
  fetchLights();
};
$("back1").onclick = () => showStep(1);
$("next2").onclick = () => {
  if (!PICKED.size) {
    $("status2").textContent = "pick at least one light";
    $("status2").className = "status bad";
    return;
  }
  $("status2").textContent = "";
  $("summary").textContent =
    `${PICKED.size} light(s) will follow the screen. You can change zones and everything `
    + "else later in the settings page.";
  showStep(3);
};
$("back2").onclick = () => showStep(2);
$("finish").onclick = async () => {
  $("status3").textContent = "saving…";
  $("status3").className = "status";
  try {
    await api("/api/config", {
      LIGHT_MAP: mapSpec(),
      START_WITH_WINDOWS: $("autostart").checked,
    });
    $("status3").textContent = "✔ saved - starting";
    $("status3").className = "status ok";
    setTimeout(() => { location.href = "/"; }, 700);
  } catch (e) {
    $("status3").textContent = "✖ " + e.message;
    $("status3").className = "status bad";
  }
};

loadConfig().catch((e) => {
  $("status1").textContent = "could not read the current settings: " + e.message;
  $("status1").className = "status bad";
});
</script>
</body>
</html>
"""


# --------------------------------------------------------------- updates ----
# One updater, driven by GitHub releases: the same release the Windows workflow
# publishes carries the installer, so the app never needs its own server.
UPDATE_API = _env("UPDATE_API", "https://api.github.com").rstrip("/")
UPDATE_REPO = _env("UPDATE_REPO", "Mozburg/HASS_Ambilights")
UPDATE_MODES = ("apply", "download", "check", "off")
# What the app may do on its own, in order of how much it takes on:
#   apply    = check, download, install and restart - fully automatic
#   download = check and fetch the installer, then wait for one click
#   check    = tell the user a release exists, nothing else
#   off      = no checks at all; the endpoint can still be asked by hand
UPDATE_MODE = (_env("UPDATE_MODE", "").strip().lower()
               or ("check" if _env("UPDATE_CHECK", "1") != "0" else "off"))
if UPDATE_MODE not in UPDATE_MODES:
    UPDATE_MODE = "check"
UPDATE_INTERVAL = max(1.0, float(_env("UPDATE_INTERVAL_HOURS", "6"))) * 3600.0
# how stale the last answer may be before opening the page triggers a fresh check
REFRESH_PERIOD = 300.0
# extra passes right after boot (after the first one at 8s), then UPDATE_INTERVAL
UPDATE_BOOT_BURST = (120.0, 900.0)
RELEASES_URL = f"https://github.com/{UPDATE_REPO}/releases"
UPDATE_STATE = {
    "current": __version__, "latest": "", "available": False, "installable": False,
    "url": RELEASES_URL, "asset": "", "sums": "", "assets": {}, "notes": "",
    "error": None, "checked_at": 0.0, "checking": False, "applying": False,
    "mode": UPDATE_MODE, "downloaded": False, "downloaded_for": "",
    "downloaded_path": "", "download_error": None, "downloading": False,
}
_update_lock = threading.Lock()


def update_policy() -> str:
    """The mode in force now, normalised: apply | download | check | off.

    Read at call time, not captured, so a save from the settings page takes effect
    on the next check without a restart.
    """
    mode = str(globals().get("UPDATE_MODE") or "").strip().lower()
    if mode in ("auto", "automatic", "install"):
        return "apply"
    return mode if mode in UPDATE_MODES else "check"


def update_attempt_path() -> Path:
    return CONFIG_PATH.with_name(".update_attempt")


def already_attempted(version: str, within: float = 86400.0) -> bool:
    """Has this exact version been auto-installed recently?

    An installer that fails leaves the old build running, which would otherwise
    find the same update and try again on every check.
    """
    try:
        recorded, stamp = update_attempt_path().read_text(encoding="utf-8").split()[:2]
        return recorded == version and time.time() - float(stamp) < within
    except (OSError, ValueError):
        return False


def record_attempt(version: str) -> None:
    try:
        update_attempt_path().write_text(f"{version} {time.time():.0f}", encoding="utf-8")
    except OSError as exc:
        log.debug("could not record the update attempt: %s", exc)


def version_key(text: str) -> tuple[int, ...] | None:
    """'v2.15.0' -> (2, 15, 0); None for anything that is not a release version."""
    match = re.fullmatch(r"v?(\d+(?:\.\d+)*)", str(text or "").strip())
    return tuple(int(part) for part in match.group(1).split(".")) if match else None


def newer_version(latest: str, current: str) -> bool:
    """Is `latest` a later release than `current`? Missing parts count as zero."""
    a, b = version_key(latest), version_key(current)
    if not a or not b:
        return False
    width = max(len(a), len(b))
    return a + (0,) * (width - len(a)) > b + (0,) * (width - len(b))


def release_assets(payload: dict) -> dict[str, str]:
    """name -> download URL, for the assets of one release payload."""
    assets = {}
    for asset in payload.get("assets") or []:
        name = str(asset.get("name") or "")
        url = str(asset.get("browser_download_url") or "")
        if name and url:
            assets[name] = url
    return assets


def installer_asset(assets) -> str | None:
    """The Setup exe in a release, if there is one."""
    for name in sorted(assets):
        lowered = name.lower()
        if lowered.startswith("hassambilights-setup") and lowered.endswith(".exe"):
            return name
    return None


def sums_asset(assets) -> str | None:
    for name in sorted(assets):
        if name.lower() in ("sha256sums.txt", "sha256sums", "checksums.txt"):
            return name
    return None


def parse_sums(text: str) -> dict[str, str]:
    """'<hash>  name' (or 'name: hash') -> {name: hash}, lower-case hashes."""
    out = {}
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if ":" in line and " " not in line.split(":", 1)[0]:
            name, _, digest = line.partition(":")
            name, digest = name.strip(), digest.strip()
        else:
            parts = line.replace("*", " ").split()
            if len(parts) < 2:
                continue
            digest, name = parts[0], " ".join(parts[1:])
        if re.fullmatch(r"[0-9a-fA-F]{64}", digest):
            out[name.split("/")[-1]] = digest.lower()
    return out


def update_snapshot() -> dict:
    with _update_lock:
        state = dict(UPDATE_STATE)
    state["mode"] = update_policy()
    state["downloaded"] = bool(state.get("downloaded_for")) and \
        state.get("downloaded_for") == state.get("latest")
    return state


def _update_set(**fields) -> None:
    with _update_lock:
        UPDATE_STATE.update(fields)


def check_update(force: bool = False) -> dict:
    """Ask GitHub for the latest release and remember the answer.

    Never raises: an offline box, a rate limit or a repo with no releases is
    reported through `error` and the app carries on unwatched.
    """
    state = update_snapshot()
    if state["checking"]:
        return state
    if not force and time.time() - state["checked_at"] < UPDATE_INTERVAL:
        return state
    _update_set(checking=True)
    try:
        response = requests.get(
            f"{UPDATE_API}/repos/{UPDATE_REPO}/releases/latest",
            headers={"Accept": "application/vnd.github+json",
                     "User-Agent": f"hass-ambilights/{__version__}"},
            timeout=REQUEST_TIMEOUT + 4)
        if response.status_code == 404:
            raise RuntimeError("no published release yet")
        if response.status_code == 403:
            raise RuntimeError("GitHub rate limit - try again later")
        if response.status_code != 200:
            raise RuntimeError(f"GitHub answered HTTP {response.status_code}")
        payload = response.json()
        if not isinstance(payload, dict):
            raise RuntimeError("GitHub returned nonsense")
        assets = release_assets(payload)
        latest = str(payload.get("tag_name") or payload.get("name") or "").strip()
        setup = installer_asset(assets)
        fields = {
            "latest": latest.lstrip("vV"),
            "available": newer_version(latest, __version__),
            "installable": bool(setup) and os.name == "nt" and FROZEN,
            "url": str(payload.get("html_url") or RELEASES_URL),
            "asset": setup or "",
            "sums": sums_asset(assets) or "",
            "assets": assets,
            "notes": str(payload.get("body") or "")[:4000],
            "error": None,
            "checked_at": time.time(),
        }
        if fields["available"]:
            log.info("update available: %s (this is %s, UPDATE_MODE=%s)",
                     fields["latest"], __version__, update_policy())
    except Exception as exc:                    # offline, DNS, timeout, bad JSON
        log.debug("update check failed: %s", exc)
        # clear the offer: a stale "update available" that cannot be downloaded
        # is worse than no banner, and the next check runs on its own
        fields = {"error": str(exc), "checked_at": time.time(), "available": False,
                  "installable": False, "asset": "", "sums": "", "assets": {}}
    _update_set(checking=False, **fields)
    return update_snapshot()


def download_update(directory: Path | None = None) -> tuple[Path | None, str]:
    """Fetch the release installer into a temp folder and prove its checksum.

    Returns (path, "") or (None, why). The hash is compared against the
    SHA256SUMS.txt asset when the release carries one; without a hash the
    download is refused, because an unverified exe is worse than no update.
    """
    import hashlib
    import tempfile

    state = update_snapshot()
    name = state.get("asset") or ""
    if not name:
        return None, "this release has no installer to download"
    assets = state.get("assets") or {}
    url = assets.get(name)
    if not url:
        return None, "the release listing changed - check again"
    # the checksum list first: no point pulling 60 MB we cannot verify
    sums_name = state.get("sums") or ""
    if not sums_name:
        return None, "the release has no SHA256SUMS.txt, so the download cannot be verified"
    sums_url = assets.get(sums_name)
    if not sums_url:
        return None, "the release has no SHA256SUMS.txt, so the download cannot be verified"
    try:
        listing = requests.get(sums_url, timeout=REQUEST_TIMEOUT + 10)
    except requests.RequestException as exc:
        return None, f"could not read the checksum file: {exc}"
    wanted = parse_sums(getattr(listing, "text", "") or "").get(name)
    if not wanted:
        return None, f"SHA256SUMS.txt has no line for {name}"

    target_dir = Path(directory or tempfile.mkdtemp(prefix="hass-ambilights-update-"))
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return None, f"could not create {target_dir}: {exc}"
    target = target_dir / name
    digest = hashlib.sha256()
    try:
        with requests.get(url, stream=True, timeout=REQUEST_TIMEOUT + 30) as response:
            if response.status_code != 200:
                return None, f"download failed: HTTP {response.status_code}"
            with open(target, "wb") as handle:
                for chunk in response.iter_content(chunk_size=1 << 16):
                    if chunk:
                        digest.update(chunk)
                        handle.write(chunk)
                        if handle.tell() > 200 << 20:
                            return None, "the download is unexpectedly large - refusing it"
    except (requests.RequestException, OSError) as exc:
        return None, f"download failed: {exc}"

    actual = digest.hexdigest()
    if actual != wanted:
        try:
            target.unlink()
        except OSError:
            pass
        return None, f"checksum mismatch - refusing to run the download ({actual[:12]}…)"
    return target, ""


def plausible_installer(path: Path | None) -> bool:
    """A file we are willing to hand to Windows.

    Guards the shell against a blank or truncated name: launching "" or "\\" is how the
    "Windows cannot find '\\'" dialog appears instead of an error we can report.
    """
    if path is None:
        return False
    text = str(path).strip()
    if len(text) < 5 or text.rstrip("\\/") in ("", "C:"):
        return False
    if not text.lower().endswith(".exe"):
        return False
    return path.is_file()


def installer_command(path: Path) -> list[str]:
    """The installer's own argv: silent, no restart, and it may close the running app.

    No shell: CreateProcess quotes each argument, so a path with spaces survives intact. The
    app is started again by the installer's [Run] entry rather than by a `start` command -
    chaining one after `cmd /c` is what produced an unquoted tail and a "cannot find" dialog.
    """
    return [str(Path(path)), "/SILENT", "/SUPPRESSMSGBOXES", "/NORESTART",
            "/CLOSEAPPLICATIONS",
            "/UPDATED=1"]      # tells the installer to start the app again afterwards


def exit_for_update(delay: float = 1.2) -> None:
    """Leave the room so the installer can replace the exe that is running."""
    def go() -> None:
        for handler in logging.getLogger().handlers:
            try:
                handler.flush()
            except Exception:
                pass
        os._exit(0)

    timer = threading.Timer(delay, go)
    timer.daemon = True
    timer.start()


def apply_update() -> tuple[bool, str]:
    """Download, verify, hand over to the installer, then exit. Windows only."""
    import subprocess

    if os.name != "nt" or not FROZEN:
        return False, "installing from here only works in the installed Windows build"
    state = update_snapshot()
    if state["applying"]:
        return False, "an update is already being installed"
    if not state["available"]:
        return False, "no newer release is known - check for updates first"
    _update_set(applying=True)
    path = None
    prefetched = Path(str(state.get("downloaded_path") or ""))
    # a file this process already hashed is used as-is; anything else is fetched
    if state.get("downloaded_for") == state.get("latest") and prefetched.is_file():
        path = prefetched
    if path is None:
        path, error = download_update()
        if error:
            _update_set(applying=False, error=error)
            return False, error
    if not plausible_installer(path):
        error = f"the downloaded installer is not a usable file: {str(path)!r}"
        _update_set(applying=False, error=error)
        return False, error
    argv = installer_command(path)
    log.info("starting installer: %s", argv)
    try:
        subprocess.Popen(argv, close_fds=True,
                         creationflags=getattr(subprocess, "DETACHED_PROCESS", 0))
    except OSError as exc:
        _update_set(applying=False, error=str(exc))
        return False, f"could not start the installer: {exc}"
    log.info("installing %s from %s", state.get("latest"), path)
    exit_for_update()
    return True, "installing"


def prefetch_update() -> dict:
    """Download and verify now, so an install is one click and no wait."""
    state = update_snapshot()
    if not state.get("available") or not state.get("asset"):
        return state
    if state.get("downloaded_for") == state.get("latest") and \
            Path(str(state.get("downloaded_path") or "")).is_file():
        return state
    _update_set(downloading=True)
    path, error = download_update()
    if error:
        log.debug("update prefetch failed: %s", error)
        _update_set(downloading=False, download_error=error)
        return update_snapshot()
    _update_set(downloading=False, download_error=None,
                downloaded_for=state["latest"], downloaded_path=str(path))
    return update_snapshot()


NOTIFIED_VERSION: dict = {"version": ""}


def notify_update(state: dict) -> None:
    """Tell the user an update exists, once per version, outside the settings page too.

    The app normally runs with its window hidden, so a banner in a page nobody has open is not
    a notification. The tray icon gets a balloon and the tooltip names the version.
    """
    latest = str(state.get("latest") or "")
    if not state.get("available") or not latest or NOTIFIED_VERSION["version"] == latest:
        return
    NOTIFIED_VERSION["version"] = latest
    message = f"Version {latest} is available (this is {__version__})"
    log.info("%s - UPDATE_MODE=%s", message, update_policy())
    icon = TRAY_ICON.get("icon")
    if icon is not None:
        try:
            icon.notify(message, "HASS Ambilights")
            if hasattr(icon, "title"):
                icon.title = f"HASS Ambilights {__version__} - {latest} available"
        except Exception as exc:                 # no tray backend, or no notify support
            log.debug("tray notification failed: %s", exc)


def maybe_autoupdate() -> dict:
    """One pass of whatever the current mode allows. Never raises."""
    mode = update_policy()
    if mode == "off":
        return update_snapshot()
    state = check_update()
    if not state.get("available"):
        return state
    notify_update(state)
    if mode in ("download", "apply"):
        state = prefetch_update()
    if mode == "apply" and state.get("available") and state.get("installable"):
        if already_attempted(str(state.get("latest") or "")):
            log.info("not retrying %s: the last attempt did not take", state.get("latest"))
            return state
        record_attempt(str(state.get("latest") or ""))
        ok, detail = apply_update()
        if not ok:
            log.warning("automatic update to %s failed: %s", state.get("latest"), detail)
    return update_snapshot()


def start_update_watch() -> None:
    """One pass at boot, then every UPDATE_INTERVAL - as far as the mode allows."""
    if update_policy() == "off":
        log.info("automatic updates are off (UPDATE_MODE=off)")
        return

    def loop() -> None:
        # never compete with the first frames: the capture thread has the GPU
        if stop_event.wait(8.0):
            return
        # Three passes early on (8s, +2min, +15min) so a release published while the app was
        # already running is noticed the same day rather than after a full UPDATE_INTERVAL.
        waits = list(UPDATE_BOOT_BURST)
        while not stop_event.is_set():
            try:
                maybe_autoupdate()
            except Exception as exc:            # polling must never kill the thread
                log.debug("update watch: %s", exc)
            gap = waits.pop(0) if waits else UPDATE_INTERVAL
            if stop_event.wait(gap):
                return

    threading.Thread(target=loop, name="update-watch", daemon=True).start()


# ------------------------------------------------------------------- web ----
@asynccontextmanager
async def lifespan(_app: FastAPI):
    global TARGETS
    if not CONFIG_LOADED:
        load_secrets()
        load_config_file()
    if not PERSISTED:                          # no config.json yet: revert to boot values
        PERSISTED.update(settings_snapshot())
    TARGETS = parse_light_map(LIGHT_MAP if isinstance(LIGHT_MAP, str) else "")
    stats["monitor_index"] = MONITOR_INDEX
    check_ha()
    refresh_light_caps()          # which lights have a white channel, and its range
    stop_event.clear()
    worker = threading.Thread(target=capture_loop, name="capture", daemon=True)
    poster = threading.Thread(target=sender_loop, name="sender", daemon=True)
    worker.start()
    poster.start()
    start_update_watch()
    try:
        yield
    finally:
        stop_event.set()
        mailbox.close()
        worker.join(timeout=3)
        poster.join(timeout=3)


app = FastAPI(title="HASS Ambilights", lifespan=lifespan)


@app.get("/raw_grid")
def get_raw_grid():
    with state_lock:
        grid = latest_data["raw_grid"]
    cells = grid.tolist() if hasattr(grid, "tolist") else grid
    return {"grid": cells, "size": list(GRID_SIZE)}


@app.get("/regions")
def get_regions():
    global REGIONS_WANTED_UNTIL
    REGIONS_WANTED_UNTIL = time.time() + 5.0      # build the panel for 5 s after a look
    with state_lock:
        return {"zones": latest_data["regions"].get("zones", []),
                "full": latest_data["regions"].get("full")}


def _log_tail(lines: int = 150) -> list[str]:
    path = log_file_path()
    if path is None or not path.exists():
        return []
    try:
        text = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    return text[-lines:]


def _recent_rate(target: Target, now: float, window: float = 10.0) -> dict:
    recent = [t for t in target.sends_at if now - t <= window]
    gaps = [round(b - a, 3) for a, b in zip(recent, recent[1:])]
    modes = [e["mode"] for e in SEND_LOG
             if e["light"] == target.entity_id and now - e["t"] <= window]
    changes = sum(1 for a, b in zip(modes, modes[1:]) if a != b)
    last = target.last_attempted
    sent_entries = [e for e in SEND_LOG
                    if e["light"] == target.entity_id and e["sent"]]
    latest = sent_entries[-1] if sent_entries else None
    return {
        "sends": len(recent),
        "per_second": round(len(recent) / window, 2),
        "median_gap_s": sorted(gaps)[len(gaps) // 2] if gaps else None,
        "mode_changes": changes,
        "noise_counts": round(target.noise, 2),
        "last_payload": {
            "mode": target.last_mode,
            "kelvin": (latest.get("kelvin")
                       if latest and latest.get("mode") == "color_temp" else None),
            "rgb": list(last[0]) if last else None,
            "brightness": last[1] if last else None,
        },
    }


@app.get("/api/pause")
def get_pause():
    return {"ok": True, "paused": PAUSED,
            "since": PAUSED_SINCE,
            "seconds": (round(time.time() - PAUSED_SINCE, 1)
                        if PAUSED and PAUSED_SINCE else 0.0)}


@app.post("/api/pause")
def post_pause(payload: Any = Body(...)):
    global PAUSED, PAUSED_SINCE
    if not isinstance(payload, dict) or "paused" not in payload:
        return JSONResponse({"ok": False, "error": "send {\"paused\": true|false}"},
                            status_code=400)
    wanted = payload["paused"]
    if not isinstance(wanted, bool):
        return JSONResponse({"ok": False, "error": "paused must be true or false"},
                            status_code=400)
    if wanted == PAUSED:
        return {"ok": True, "paused": PAUSED, "changed": False}
    PAUSED = wanted
    PAUSED_SINCE = time.time() if wanted else None
    if not wanted:
        # forget what each light was last told, so the next frame is sent rather than
        # suppressed as unchanged - resuming must not leave the lamps on a stale colour
        for target in TARGETS:
            target.last_attempted = None
            target.last_sent = None
            target.last_mode = None
    log.info("lights %s via the API", "paused" if wanted else "resumed")
    return {"ok": True, "paused": PAUSED, "changed": True}


@app.get("/api/diagnostics")
def api_diagnostics():
    """Everything needed to explain flicker without guessing: rates, noise, decisions, log."""
    now = time.perf_counter()
    log_path = log_file_path()
    return {
        "ok": True,
        "version": __version__,
        "settings": {name: value for name, value in settings_snapshot().items()
                     if SETTINGS_BY_NAME.get(name, {}).get("type") != "secret"},
        "stats": dict(stats),
        "lights": {t.entity_id: _recent_rate(t, now) for t in TARGETS},
        "decisions": list(SEND_LOG)[-120:],
        "paused": PAUSED,
        "log_file": str(log_path) if log_path else None,
        "log_tail": _log_tail(),
    }


@app.get("/health")
def health():
    return {
        "version": __version__,
        "gui": gui_status(),
        "zone_grid": [ZONE_ROWS, ZONE_COLS],
        "zone_count": ZONE_COUNT,
        "ha_url": HA_URL,
        "fps": CAPTURE_FPS,
        "capture_stride": CAPTURE_STRIDE,
        "capture_rect": stats["crop"],
        "send_concurrency": SEND_CONCURRENCY,
        "brightness_blend": (COLOUR_BLEND if BRIGHTNESS_FOLLOW_COLOUR else BRIGHTNESS_BLEND),
        "brightness_follows_colour": BRIGHTNESS_FOLLOW_COLOUR,
        "idle_fps": IDLE_FPS,
        "colour_blend": COLOUR_BLEND,
        "brightness_from": BRIGHTNESS_FROM,
        "saturation_boost": SATURATION_BOOST,
        "send_mode": SEND_MODE,
        "dry_run": DRY_RUN,
        # raw_grid is a numpy array (serialised lazily); bool(array) raises
        "tuning": TUNING.is_set(),
        # liveness: a dead capture or sender thread used to look healthy
        "capture_beat": stats.get("capture_beat"),
        "sender_beat": stats.get("sender_beat"),
        "pipeline_ok": bool(
            stats.get("capture_beat") is not None
            and time.time() - (stats.get("capture_beat") or 0) < 5
            and stats.get("sender_beat") is not None
            and time.time() - (stats.get("sender_beat") or 0) < 5),
        "restart_failed": RESTART_FAILED,
        "restarting": stats.get("restarting", False),
        "paused": PAUSED,
        "has_frame": bool(len(latest_data["raw_grid"])) if latest_data["raw_grid"] is not None else False,
        "lights": [t.as_dict(latest_data["lights"].get(t.entity_id)) for t in TARGETS],
        "stats": dict(stats),
    }


@app.get("/")
def index_page():
    # no-store: a UI edit must not need a hard refresh to appear
    return HTMLResponse(UI_HTML, headers={"Cache-Control": "no-store"})


@app.get("/welcome")
def welcome_page():
    """First-run wizard. Also the place to re-map lights without the big page."""
    return HTMLResponse(WIZARD_HTML, headers={"Cache-Control": "no-store"})


@app.get("/api/update")
def get_update(refresh: int = 0):
    """Current update state; `?refresh=1` re-asks GitHub if the last answer is stale."""
    if refresh and (time.time() - update_snapshot().get("checked_at", 0) > REFRESH_PERIOD):
        try:
            return check_update(force=True)
        except Exception as exc:                 # check_update does not raise, but be sure
            log.debug("forced update check failed: %s", exc)
    return update_snapshot()


@app.post("/api/update")
def post_update(payload: dict = Body(default={})):
    """check: ask GitHub now. install: download, verify, run the installer."""
    action = str((payload or {}).get("action") or "check").strip().lower()
    if action == "check":
        return check_update(force=True)
    if action == "install":
        ok, detail = apply_update()
        if not ok:
            return JSONResponse({**update_snapshot(), "ok": False, "detail": detail},
                                status_code=409)
        return {**update_snapshot(), "ok": True, "detail": detail}
    return JSONResponse({"ok": False, "detail": f"unknown action {action!r}"}, status_code=400)


# what is on disk, so the UI can tell "changed" from "saved"
PERSISTED = {}
LIGHTS_CACHE = {"at": 0.0, "data": None}
LIGHTS_CACHE_TTL = 30.0


@app.get("/api/monitors")
def get_monitors():
    """Monitors this machine can capture, for the picker (0 = all combined)."""
    try:
        with mss() as sct:
            monitors = list(sct.monitors)
    except Exception as exc:                       # headless, no permission
        return {"ok": False, "monitors": [], "detail": str(exc)}
    out = []
    for index, mon in enumerate(monitors):
        if index == 0:
            out.append({"index": 0, "label": "All monitors combined (%dx%d)"
                        % (mon.get("width", 0), mon.get("height", 0))})
            continue
        out.append({"index": index, "label": "Monitor %d (%dx%d at %d,%d)%s" % (
            index, mon.get("width", 0), mon.get("height", 0),
            mon.get("left", 0), mon.get("top", 0),
            " - primary" if index == 1 else "")})
    # count is monitors, not choices: index 0 is a synthetic combined canvas
    return {"ok": True, "count": len(out) - 1, "choices": len(out), "monitors": out}


# The REST API has no area registry; the template API can name one per entity and
# resolves device areas too, so one render is enough for the whole list.
AREA_TEMPLATE = ("{% for s in states.light %}{{ s.entity_id }}={{ area_name(s.entity_id) or '' }}\n"
                 "{% endfor %}")


def refresh_light_caps(states: list | None = None) -> int:
    """Remember which lights have a colour-temperature channel, and its range.

    Best effort: a light we could not read simply stays on xy, which is what every light
    used before this existed.
    """
    if states is None:
        try:
            response = requests.get(f"{HA_URL}/api/states", headers=auth_headers(),
                                    timeout=REQUEST_TIMEOUT)
            if response.status_code != 200:
                return 0
            states = response.json()
        except (requests.RequestException, ValueError) as exc:
            log.debug("could not read light capabilities: %s", exc)
            return 0
    counted = 0
    for state in states if isinstance(states, list) else []:
        entity = str(state.get("entity_id") or "")
        if not entity.startswith("light."):
            continue
        attrs = state.get("attributes") or {}
        modes = [str(m) for m in (attrs.get("supported_color_modes") or [])]
        # The range comes from the light, never from a guess: a 2200-4000K bulb told that
        # it spans 2000-6500K would be asked for whites it cannot make. Legacy attributes
        # are mireds (1e6 / K); if the light reports neither, it does not get the kelvin
        # path at all and stays on xy, which every light supports.
        min_k = attrs.get("min_color_temp_kelvin")
        max_k = attrs.get("max_color_temp_kelvin")
        if (min_k is None or max_k is None) and attrs.get("min_mireds") and attrs.get("max_mireds"):
            # mireds run the other way round: min_mireds is the coolest (highest kelvin)
            min_k = 1e6 / float(attrs["max_mireds"])
            max_k = 1e6 / float(attrs["min_mireds"])
        has_range = bool(min_k) and bool(max_k)
        if "color_temp" in modes and not has_range:
            log.debug("%s advertises color_temp but no kelvin range; staying on xy", entity)
        LIGHT_CAPS[entity] = {
            "cct": "color_temp" in modes and has_range,
            "min_k": float(min_k) if has_range else 0.0,
            "max_k": float(max_k) if has_range else 0.0,
            "modes": modes,
        }
        counted += 1
    stats["lights_with_white_channel"] = sum(1 for c in LIGHT_CAPS.values() if c["cct"])
    return counted


def fetch_areas() -> dict[str, str]:
    """entity_id -> area name. Empty dict when the template API is unavailable."""
    try:
        response = session.post(f"{HA_URL}/api/template", headers=auth_headers(),
                                json={"template": AREA_TEMPLATE},
                                timeout=REQUEST_TIMEOUT)
    except requests.RequestException as exc:
        log.debug("could not read areas from Home Assistant: %s", exc)
        return {}
    if response.status_code != 200:
        log.debug("area lookup returned HTTP %s", response.status_code)
        return {}
    areas: dict[str, str] = {}
    for line in response.text.splitlines():
        entity, _, area = line.strip().partition("=")
        area = area.strip()
        if entity.startswith("light.") and area:
            areas[entity] = area
    return areas


CALIBRATION: dict = {}


def calibration_path() -> Path:
    return CONFIG_PATH.parent / CALIBRATION_FILE


def load_calibration() -> None:
    path = calibration_path()
    CALIBRATION.clear()
    if not path.exists():
        return
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        log.error("ignoring %s: %s", path, exc)
        return
    for entity, entry in (data or {}).items():
        if isinstance(entry, dict) and entity.startswith("light."):
            record = {}
            for key in ("floor", "ceiling", "cap_red", "cap_green", "cap_blue"):
                if entry.get(key) is not None:
                    record[key] = float(entry[key])
            # pre-2.17 stored a three-point level curve; its ends are the floor and ceiling
            if "floor" not in record and entry.get("black") is not None:
                record["floor"] = float(entry["black"])
            if "ceiling" not in record and entry.get("white") is not None:
                record["ceiling"] = float(entry["white"])
            # 2.13.1 stored factors normalised to the peak of all four, so white carried a
            # factor below 1 and every colour was divided by it. Re-express them relative to
            # white, which is the reference the curve already produces.
            old_white = entry.get("cap_white")
            if old_white is not None and float(old_white or 1.0) not in (0.0, 1.0):
                scale = float(old_white)
                for key in ("cap_red", "cap_green", "cap_blue"):
                    if record.get(key) is not None:
                        record[key] = min(CAL_CAP_LIMIT, record[key] / scale)
            # 2.12 and earlier measured a warmth slider (-1..1); carry it across as the
            # white-point scale it always meant, so an existing calibration still works
            if entry.get("white_scale") is not None:
                record["white_scale"] = float(entry["white_scale"]) or 1.0
            elif entry.get("warmth") is not None:
                record["white_scale"] = 1.0 - WARMTH_KELVIN * float(entry["warmth"] or 0.0)
            CALIBRATION[entity] = record


def save_calibration() -> bool:
    path = calibration_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(CALIBRATION, indent=2, sort_keys=True) + "\n",
                        encoding="utf-8")
        return True
    except OSError as exc:
        log.error("could not write %s: %s", path, exc)
        return False


CALIBRATION_SESSION: dict = {}          # what to put back when the user finishes
# Set from the UI (or POST /api/pause): the capture loop keeps measuring so the preview stays
# live, but nothing is sent to Home Assistant while this is true.
PAUSED = False
PAUSED_SINCE: float | None = None


def _frame_colour(frame: str, level: str = "white") -> list[int]:
    """The frame at a fraction of full scale, for the CLI accuracy sweep."""
    rgb = CALIBRATION_FRAMES[frame]
    scale = {"dark": 0.25, "mid": 0.5, "light": 0.82}.get(level, 1.0)
    return [int(round(channel * scale)) for channel in rgb]


def _send_now(entity: str, xy, brightness: int, kelvin: float | None = None) -> bool:
    body = {"entity_id": entity}
    if kelvin is not None:
        body["color_temp_kelvin"] = int(round(kelvin))
    else:
        body["xy_color"] = [round(xy[0], 4), round(xy[1], 4)]
    if SEND_BRIGHTNESS:
        body["brightness"] = max(1, int(brightness))     # 0 would switch the lamp off
    body["transition"] = 0
    try:
        response = _post(body, timeout=REQUEST_TIMEOUT)
    except requests.RequestException as exc:
        log.warning("calibration send to %s failed: %s", entity, exc)
        return False
    return response.ok


@app.get("/api/calibration")
def get_calibration():
    return {"ok": True, "lights": CALIBRATION,
            "frames": {name: list(rgb) for name, rgb in CALIBRATION_FRAMES.items()},
            "flows": {"level": ["floor", "ceiling"],
                      "colour": ["red", "green", "blue"]},
            "start_brightness": CALIBRATION_START_BRIGHTNESS,
            "defaults": {"floor": 0.0, "ceiling": 255.0, "curve": CAL_DEFAULT_CURVE}}


@app.post("/api/calibration")
def post_calibration(payload: Any = Body(...)):
    """start | apply | commit | clear | end — one endpoint, explicit actions."""
    if not isinstance(payload, dict):
        return JSONResponse({"ok": False, "error": "payload must be an object"}, status_code=400)
    action = str(payload.get("action") or "")
    entity = str(payload.get("entity") or "")

    if action == "start":
        if not entity.startswith("light."):
            return JSONResponse({"ok": False, "error": "entity must be a light"}, status_code=400)
        if DRY_RUN:
            return JSONResponse({"ok": False, "error": "dry run is on"}, status_code=400)
        if not check_ha():
            return JSONResponse({"ok": False, "error": "Home Assistant is unreachable"},
                                status_code=400)
        # silence the pipeline and remember what EVERY light was showing, before any of
        # them is switched off - capturing on each switch recorded "off" and then restored
        # the room to off when the session ended
        TUNING.set()
        CALIBRATION_SESSION.clear()
        for target in TARGETS:
            CALIBRATION_SESSION[target.entity_id] = _autotune_attrs([target])[0]
        for target in TARGETS:
            if target.entity_id == entity:
                continue
            try:
                requests.post(f"{HA_URL}/api/services/light/turn_off",
                              headers=auth_headers(),
                              json={"entity_id": target.entity_id}, timeout=REQUEST_TIMEOUT)
            except requests.RequestException as exc:
                # keep going: a light that will not switch off is worth reporting,
                # not worth abandoning the session over
                log.warning("could not switch %s off for calibration: %s",
                            target.entity_id, exc)
                stats.setdefault("calibration_errors", 0)
                stats["calibration_errors"] += 1
        return {"ok": True, "solo": entity, "soloed": sorted(CALIBRATION_SESSION),
                "frames": list(CALIBRATION_FRAMES),
                "start_brightness": CALIBRATION_START_BRIGHTNESS}

    if action == "switch":
        # move to the next light without re-capturing: the states saved at start are the
        # room's real state, and re-reading them now would save "off"
        if not entity.startswith("light."):
            return JSONResponse({"ok": False, "error": "entity must be a light"}, status_code=400)
        if not CALIBRATION_SESSION:
            return JSONResponse({"ok": False, "error": "no calibration session"},
                                status_code=400)
        for target in TARGETS:
            if target.entity_id == entity:
                continue
            try:
                requests.post(f"{HA_URL}/api/services/light/turn_off",
                              headers=auth_headers(), json={"entity_id": target.entity_id},
                              timeout=REQUEST_TIMEOUT)
            except requests.RequestException as exc:
                log.warning("could not switch %s off: %s", target.entity_id, exc)
        return {"ok": True, "solo": entity, "soloed": sorted(
            t.entity_id for t in TARGETS if t.entity_id != entity)}

    if action == "apply":
        frame = str(payload.get("frame") or "white")
        if frame not in CALIBRATION_FRAMES:
            return JSONResponse({"ok": False, "error": f"unknown frame {frame}"}, status_code=400)
        try:
            brightness = int(payload.get("brightness")
                             or CALIBRATION_START_BRIGHTNESS.get(frame, 200))
        except (TypeError, ValueError):
            return JSONResponse({"ok": False, "error": "brightness must be a number"},
                                status_code=400)
        # 0 is a legitimate answer for the black point ("off at black"); the send clamps to
        # 1 because HA treats brightness 0 as "turn the light off"
        brightness = max(0, min(255, brightness))
        rgb = CALIBRATION_FRAMES[frame]
        neutral = frame in ("black", "grey", "white", "floor", "ceiling")
        # a neutral patch is shown and sent as the same chromaticity; the level is the
        # brightness. A primary is sent at full chroma and its own brightness ceiling.
        xy = tuple(D65_XY) if neutral else xy_from_rgb(rgb)
        colour = {"rgb": list(rgb), "xy": [round(v, 4) for v in xy],
                  "luminance": 1.0, "calibration_brightness": brightness}
        kelvin = None
        mode = "xy"
        caps = LIGHT_CAPS.get(entity, {})
        if neutral and caps.get("cct") and WHITE_MODE != "xy":
            wanted = payload.get("kelvin")
            kelvin = float(wanted) if wanted else cct_from_xy(xy)[0]
            kelvin = max(caps["min_k"], min(caps["max_k"], kelvin))
            mode = "color_temp"
        sent = _send_now(entity, colour["xy"], brightness, kelvin)
        return {"ok": True, "sent": sent, "frame": frame, "reference": "#%02x%02x%02x" % tuple(rgb),
                "brightness": brightness, "mode": mode,
                "kelvin": int(round(kelvin)) if kelvin else None,
                "xy": colour["xy"]}

    if action == "commit":
        if not entity.startswith("light."):
            return JSONResponse({"ok": False, "error": "entity must be a light"}, status_code=400)
        record = dict(CALIBRATION.get(entity) or {})
        # floor/ceiling are the light's usable range: 0 is a valid floor (the send floors at 1)
        for key in ("floor", "ceiling"):
            if payload.get(key) is not None:
                record[key] = max(0.0, min(255.0, float(payload[key])))
        # old names still accepted, so a cached page or a script keeps working
        if payload.get("black") is not None:
            record["floor"] = max(0.0, min(255.0, float(payload["black"])))
        if payload.get("white") is not None:
            record["ceiling"] = max(0.0, min(255.0, float(payload["white"])))
        for key in ("black", "grey", "white"):
            record.pop(key, None)
        if payload.get("white_scale") is not None:
            record["white_scale"] = max(0.5, min(1.6, float(payload["white_scale"])))
        if payload.get("kelvin") is not None:
            # stored as a ratio against D65, so a warmer screen frame stays proportionally
            # warmer: the light's own white point is a scale, not one fixed temperature
            record["white_scale"] = max(0.5, min(1.6, float(payload["kelvin"]) / 6504.0))
        caps = payload.get("caps") or {}
        if isinstance(caps, dict):
            for colour_name, key in (("red", "cap_red"), ("green", "cap_green"),
                                     ("blue", "cap_blue")):
                if caps.get(colour_name) is not None:
                    # already a ratio against white: 1.0 means "as bright as white"
                    record[key] = max(0.05, min(CAL_CAP_LIMIT, float(caps[colour_name])))
        if not record:
            return JSONResponse({"ok": False, "error": "nothing to record"},
                                status_code=400)
        CALIBRATION[entity] = record
        saved = save_calibration()
        return {"ok": True, "saved": saved, "calibration": record, "lights": CALIBRATION}

    if action == "clear":
        if entity:
            CALIBRATION.pop(entity, None)
        else:
            CALIBRATION.clear()
        return {"ok": True, "saved": save_calibration(), "lights": CALIBRATION}

    if action == "end":
        TUNING.clear()
        restored, failed = 0, []
        for other, state in list(CALIBRATION_SESSION.items()):
            if restore_light(state, attempts=3):
                restored += 1
            else:
                failed.append(other)
        CALIBRATION_SESSION.clear()
        if failed:
            log.warning("calibration could not restore %s", ", ".join(failed))
        return {"ok": True, "restored": restored, "failed": failed}

    return JSONResponse({"ok": False, "error": f"unknown action {action!r}"}, status_code=400)


@app.get("/api/lights")
def get_lights(refresh: bool = False):
    """Light entities from Home Assistant, for the picker."""
    now = time.time()
    cached = LIGHTS_CACHE["data"]
    if not refresh and cached is not None and now - LIGHTS_CACHE["at"] < LIGHTS_CACHE_TTL:
        return cached
    if not HA_TOKEN:
        return {"ok": False, "lights": [],
                "detail": "no token yet - fill in the Home Assistant card above and save"}
    try:
        response = session.get(f"{HA_URL}/api/states", headers=auth_headers(),
                               timeout=REQUEST_TIMEOUT)
    except requests.RequestException as exc:
        return {"ok": False, "lights": [], "detail": str(exc)}
    if response.status_code != 200:
        detail = ("token rejected (401)" if response.status_code == 401
                  else f"HTTP {response.status_code}")
        return {"ok": False, "lights": [], "detail": detail}
    try:
        states = response.json()
    except ValueError:
        return {"ok": False, "lights": [], "detail": "Home Assistant returned non-JSON"}

    refresh_light_caps(states)          # same payload: no extra request
    areas = fetch_areas()
    found = []
    for state in states if isinstance(states, list) else []:
        entity = str(state.get("entity_id") or "")
        if not entity.startswith("light."):
            continue
        attrs = state.get("attributes") or {}
        modes = [str(m) for m in (attrs.get("supported_color_modes") or [])]
        found.append({
            "entity_id": entity,
            "name": str(attrs.get("friendly_name") or entity.split(".", 1)[-1].replace("_", " ")),
            "state": state.get("state"),
            "color_modes": modes,
            # only these modes can express an arbitrary hue
            "color_capable": any(m in ("xy", "rgb", "rgbw", "rgbww", "hs", "rgbxy") for m in modes),
            "area": areas.get(entity, ""),
            "white_channel": bool(LIGHT_CAPS.get(entity, {}).get("cct")),
        })
    # grouped by area in the UI, so sort that way: named areas first, unassigned last
    found.sort(key=lambda l: (l["area"] == "", l["area"].lower(), not l["color_capable"],
                              l["name"].lower()))
    payload = {"ok": True, "count": len(found), "lights": found,
               "areas": sorted({l["area"] for l in found if l["area"]}, key=str.lower),
               "unassigned": sum(1 for l in found if not l["area"])}
    LIGHTS_CACHE.update({"at": now, "data": payload})
    return payload


@app.get("/favicon.ico")
def favicon():
    """Browsers ask for this regardless; the page carries the icon inline."""
    return Response(status_code=204)


@app.get("/api/config")
def get_config():
    return {
        "version": __version__,
        "settings": settings_snapshot(),
        "meta": SETTINGS,
        "config_path": str(CONFIG_PATH),
        "ha_url": HA_URL,
        "dry_run": DRY_RUN,
        "lights": [t.as_dict(latest_data["lights"].get(t.entity_id)) for t in TARGETS],
        "restart_required": [s["name"] for s in SETTINGS if s.get("restart")],
        "config_exists": CONFIG_PATH.exists(),
        "ha_token_set": bool(HA_TOKEN),
        # what a Save would write: lets Revert restore the file, and lets a
        # page load say "these values are live but unsaved"
        "zone_grid": [ZONE_ROWS, ZONE_COLS],
        "zone_count": ZONE_COUNT,
        "saved_settings": dict(PERSISTED) if PERSISTED else settings_snapshot(),
        "unsaved": bool(PERSISTED) and PERSISTED != settings_snapshot(),
        "secrets_path": str(SECRETS_PATH),
        "secrets_exist": SECRETS_PATH.exists(),
    }


def _private_target(host: str) -> bool:
    """Only LAN/loopback/link-local: this endpoint must not be a LAN port scanner."""
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False
    for info in infos:
        address = info[4][0]
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            return False
        if not (ip.is_private or ip.is_loopback or ip.is_link_local):
            return False
    return bool(infos)


def _probe_allowed(url: str) -> tuple[bool, str]:
    """Allowed if it points inside the network, or at the configured HA host."""
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return False, "not a URL"
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return False, "only http(s) URLs with a host"
    try:
        configured = urllib.parse.urlsplit(HA_URL).hostname
    except ValueError:
        configured = None
    if parts.hostname == configured:
        return True, ""
    if _private_target(parts.hostname):
        return True, ""
    return False, (f"refusing to probe {parts.hostname}: it is not on this network. "
                   "Save the URL and it will be tested on the next request.")


@app.post("/api/test-connection")
def post_test_connection(payload: dict = Body(default={})):
    """Probe Home Assistant with the saved (or just-supplied) URL and token."""
    global HA_URL, HA_TOKEN
    url = str(payload.get("HA_URL") or HA_URL).rstrip("/")
    token = str(payload.get("HA_TOKEN") or "").strip() or HA_TOKEN
    if not token:
        return {"ok": False, "detail": "no token set"}
    allowed, why_not = _probe_allowed(url)
    if not allowed:
        return {"ok": False, "detail": why_not}
    try:
        response = requests.get(f"{url}/api/", headers={"Authorization": f"Bearer {token}"},
                                timeout=5)
    except requests.RequestException as exc:
        # requests puts the whole URL, userinfo included, into its error text
        return {"ok": False, "detail": redact_url(str(exc))}
    if response.status_code == 200:
        return {"ok": True, "detail": "connected", "ha_url": url}
    if response.status_code == 401:
        return {"ok": False, "detail": "token rejected (401)"}
    return {"ok": False, "detail": f"HTTP {response.status_code}"}


def _control_flag(payload: dict, key: str) -> tuple[bool, str | None]:
    """Only literal booleans (or "true"/"false" strings) count as true.

    `bool("false")` is True, which used to mean a client sending the string
    "false" reset every setting or wrote config.json when it asked not to.
    """
    if key not in payload or payload[key] is None:
        return False, None
    value = payload[key]
    if isinstance(value, bool):
        return value, None
    if isinstance(value, str) and value.strip().lower() in TRUEISH | FALSEISH:
        return value.strip().lower() in TRUEISH, None
    return False, f"{key}: must be true or false"


@app.post("/api/config")
def post_config(payload: Any = Body(...)):
    """Save settings. Validated as a whole: nothing is applied on any error."""
    if not isinstance(payload, dict):
        return JSONResponse({"ok": False, "errors": ["payload must be an object"]},
                            status_code=400)
    before = settings_snapshot()
    before_token = HA_TOKEN
    persist = True
    reset = False
    for flag in ("reset", "persist"):
        if flag not in payload:
            continue
        value, problem = _control_flag(payload, flag)
        if problem:
            return JSONResponse({"ok": False, "errors": [problem]}, status_code=400)
        # one loop variable for both flags made {"persist": true} wipe every
        # setting, light map included
        if flag == "reset":
            reset = value
        else:
            persist = value
    # a flat body is fine, but its control keys are ours, not settings
    settings = payload.get("settings", {k: v for k, v in payload.items()
                                        if k not in ("reset", "persist", "settings")})
    if not isinstance(settings, dict):
        return JSONResponse({"ok": False, "errors": ["settings must be an object"]},
                            status_code=400)
    if reset:
        applied, errors = apply_settings({s["name"]: s["default"] for s in SETTINGS},
                                         persist=persist)
    else:
        applied, errors = apply_settings(settings, persist=persist)
    if errors:
        return JSONResponse({"ok": False, "errors": errors}, status_code=400)
    # the UI posts every setting, so report what actually changed rather than
    # telling the user to restart for knobs they never touched
    after = settings_snapshot()
    changed_names = [name for name in applied if str(before.get(name)) != str(after.get(name))]
    if HA_TOKEN != before_token:
        changed_names.append("HA_TOKEN")     # masked below, but it is a change
        applied["HA_TOKEN"] = HA_TOKEN
    applied = {name: applied[name] for name in changed_names}
    # `applied` is already reduced to real changes (a rotated token included,
    # which the masked snapshot cannot show), so the probe keys off it directly
    changed = set(applied)
    probe = {"ok": True, "detail": "unchanged"}
    if {"HA_URL", "HA_TOKEN"} & changed:
        probe = post_test_connection({})
    # never hand a secret back, even the one that was just supplied
    safe_applied = {
        name: (SECRET_SET if value else SECRET_UNSET)
        if SETTINGS_BY_NAME.get(name, {}).get("type") == "secret" else value
        for name, value in applied.items()
    }
    restart_required = sorted(n for n in changed
                              if SETTINGS_BY_NAME.get(n, {}).get("restart"))
    restarted = False
    if restart_required and persist:
        # the setting is saved; say so before the process replaces itself
        restarted = restart_self(", ".join(restart_required))
    return {"ok": True, "applied": safe_applied, "settings": settings_snapshot(),
            "persisted": persist, "connection": probe, "autostart": dict(AUTOSTART_RESULT),
            "restart_required": restart_required, "restarting": restarted}


RESTART_FAILED: str | None = None       # why the last restart did not happen
AUTO_RESTART = (_env("AUTO_RESTART", "1") != "0"
                and not os.environ.get("HASS_AMBILIGHTS_NO_RESTART"))
RESTART_MARKER = ("restart_guard", )
stats["restarting"] = False


def restart_argv() -> list[str]:
    """The command that starts this program again, as it was started."""
    if getattr(sys, "frozen", False):
        return [sys.executable] + sys.argv[1:]
    return [sys.executable, os.path.abspath(__file__)] + sys.argv[1:]


def _restart_guard_path() -> Path:
    base = CONFIG_PATH.parent if "CONFIG_PATH" in globals() else Path.cwd()
    return base / ".restart_guard"


def restart_self(reason: str = "", delay: float = 0.8) -> bool:
    """Re-exec with the same arguments - the only honest way to apply BIND_*.

    Refuses to fire twice in a row without a quiet start in between: a setting that
    stops the program from starting at all must not turn into a restart loop the
    user has to kill from Task Manager.
    """
    guard = _restart_guard_path()
    now = time.time()
    try:
        last = float(guard.read_text(encoding="utf-8").strip() or 0)
    except (OSError, ValueError):
        last = 0.0
    if AUTO_RESTART and now - last < 30:
        log.warning("refusing to restart twice within 30 s - fix the last change by hand "
                    "(the guard file %s records it)", guard)
        return False
    if not AUTO_RESTART:
        log.info("auto restart is off; restart to apply %s", reason)
        return False
    try:
        guard.parent.mkdir(parents=True, exist_ok=True)
        guard.write_text(f"{now}", encoding="utf-8")
    except OSError:
        pass

    argv = restart_argv()
    stats["restarting"] = True

    def go() -> None:
        log.info("restarting to apply %s: %s", reason or "settings", " ".join(argv))
        for handler in logging.getLogger().handlers:
            try:
                handler.flush()
            except Exception:
                pass
        try:
            os.execv(argv[0], argv)
        except Exception as exc:
            global RESTART_FAILED
            RESTART_FAILED = str(exc)
            log.error("could not restart (%s) - start the app again to apply %s", exc, reason)
            stats["restarting"] = False
            try:
                _restart_guard_path().unlink()      # do not block the next attempt
            except OSError:
                pass

    threading.Timer(delay, go).start()
    return True


@app.post("/api/autotune")
def post_autotune():
    """Measure the fastest pacing the radio accepts (flashes the first light)."""
    if DRY_RUN:
        return JSONResponse({"ok": False, "error": "dry run is on - nothing to measure"},
                            status_code=400)
    if not HA_TOKEN:
        return JSONResponse({"ok": False, "error": "HA_TOKEN is not set"}, status_code=400)
    if not AUTOTUNE_LOCK.acquire(blocking=False):
        return JSONResponse({"ok": False, "error": "an auto tune is already running"},
                            status_code=409)
    stats["autotuning"] = True
    stats["autotune"] = None

    def run() -> None:
        try:
            stats["autotune"] = autotune(verbose=False)
        except Exception as exc:                      # keep the flag usable
            stats["autotune"] = {"ok": False, "error": str(exc)}
        finally:
            stats["autotuning"] = False
            AUTOTUNE_LOCK.release()

    threading.Thread(target=run, name="autotune", daemon=True).start()
    return {"ok": True, "started": True}


@app.post("/api/calibrate")
def post_calibrate():
    """Measure the first light's real colour accuracy (flashes it for ~7 s)."""
    if not HA_TOKEN:
        return JSONResponse({"ok": False, "error": "HA_TOKEN is not set"}, status_code=400)
    if not CALIBRATION_LOCK.acquire(blocking=False):
        return JSONResponse({"ok": False, "error": "a calibration is already running"},
                            status_code=409)
    entity = TARGETS[0].entity_id if TARGETS else LIGHT_ENTITY_ID
    stats["calibrating"] = True
    stats["calibration"] = None

    def run() -> None:
        try:
            stats["calibration"] = calibrate(verbose=False)
        except Exception as exc:                      # keep the flag usable
            stats["calibration"] = {"ok": False, "error": str(exc)}
        finally:
            stats["calibrating"] = False
            CALIBRATION_LOCK.release()

    threading.Thread(target=run, name="calibrate", daemon=True).start()
    return {"ok": True, "started": True, "entity": entity}


def gui_status() -> dict:
    """Whether this build can open a native window, and why not when it cannot."""
    import importlib.util

    if importlib.util.find_spec("webview") is None:
        return {"available": False,
                "reason": "pywebview is not bundled in this build (or not installed)"}
    try:
        import webview  # noqa: F401
    except Exception as exc:                 # a missing native dependency costs more than ImportError
        return {"available": False, "reason": f"pywebview will not import: {exc}"}
    return {"available": True, "reason": ""}


def gui_available() -> bool:
    """Is there a native window to open (pywebview and a backend)? Says why in the log."""
    status = gui_status()
    if not status["available"]:
        log.warning("%s - the settings page will open in the default browser instead",
                    status["reason"])
    return status["available"]


def tray_icon_image():
    """Four dots on dark, matching the page icon. Pure PIL, so it is testable."""
    from PIL import Image, ImageDraw

    size = 64
    img = Image.new("RGBA", (size, size), (13, 17, 23, 255))
    draw = ImageDraw.Draw(img)
    colours = [(255, 92, 92), (68, 209, 122), (68, 147, 248), (255, 210, 38)]
    for i, colour in enumerate(colours):
        x = 10 + (i % 2) * 30
        y = 10 + (i // 2) * 30
        draw.ellipse((x, y, x + 18, y + 18), fill=colour + (255,))
    return img


def start_server(host: str, port: int):
    """Run uvicorn in a thread so a window can own the main loop."""
    config = uvicorn.Config(app, host=host, port=port, log_level="warning", log_config=None)
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None      # not the main thread
    ACTIVE_SERVER["server"] = server
    thread = threading.Thread(target=server.run, name="uvicorn", daemon=True)
    thread.start()
    return thread, server


def wait_for_server(url: str, timeout: float = 15.0) -> bool:
    """Poll until the port answers - it is closed for the first few hundred ms."""
    deadline = time.perf_counter() + timeout
    while time.perf_counter() < deadline:
        try:
            if requests.get(url + "health", timeout=1.0).ok:
                return True
        except requests.RequestException:
            pass
        time.sleep(0.15)
    return False


TRAY_ICON: dict = {}
ACTIVE_SERVER: dict = {}
QUITTING = threading.Event()


def request_shutdown() -> None:
    """Ask the embedded server and the capture/send threads to stop."""
    QUITTING.set()
    stop_event.set()
    server = ACTIVE_SERVER.get("server")
    if server is not None:
        try:
            server.should_exit = True
        except Exception:                     # a half-built server is not fatal
            log.debug("could not stop the server", exc_info=True)


def force_exit_soon(delay: float = 2.0) -> None:
    """Leave the process even if a GUI backend refuses to unwind its loop.

    WebView2 and the pystray message loop can keep non-daemon threads alive after
    the window is gone, which leaves HassAmbilights.exe in Task Manager with no
    window and no tray icon. The graceful stop runs first; this is the backstop.
    """

    def _die() -> None:
        os._exit(0)

    timer = threading.Timer(delay, _die)
    timer.daemon = True
    timer.start()


def _hide_instead_of_close(window) -> bool:
    """Cancel the close and hide. Returning False is how pywebview vetoes it.

    While quitting the veto must not apply: pywebview's destroy() closes the
    window through the same FormClosing event, so vetoing it left the process
    (and its hidden window) running after tray -> Quit.
    """
    if QUITTING.is_set():
        return True                           # do not cancel: this close is the quit
    try:
        window.hide()
    except Exception as exc:                  # no window backend: let it close
        log.debug("could not hide the window: %s", exc)
        return True
    log.info("window hidden - still running in the tray")
    return False


def build_tray(on_show, on_quit, label: str = "HASS Ambilights"):
    """Create the tray icon without starting it, or None if pystray is missing."""
    try:
        import pystray
    except ImportError:
        log.warning("pystray is not installed - no tray icon")
        return None
    icon = pystray.Icon(
        "hass_ambilights", tray_icon_image(), label,
        menu=pystray.Menu(pystray.MenuItem("Open settings", on_show, default=True),
                          pystray.MenuItem("Quit", on_quit)))
    TRAY_ICON["icon"] = icon
    return icon


def run_tray_detached(icon) -> None:
    """Run a tray icon without owning the main thread (Windows message loop)."""
    if hasattr(icon, "run_detached"):
        try:
            icon.run_detached()
            return
        except Exception as exc:
            log.debug("run_detached failed (%s), using a thread", exc)
    threading.Thread(target=icon.run, name="tray", daemon=True).start()


def start_tray_for_window(window, url: str) -> None:
    """A tray icon that can bring the hidden window back, or quit for real."""
    import webbrowser

    def show_settings(_icon=None, _item=None):
        try:
            window.show()
        except Exception:
            webbrowser.open(url)

    def quit_app(_icon=None, _item=None):
        request_shutdown()
        icon = TRAY_ICON.get("icon")
        if icon is not None:
            try:
                icon.stop()
            except Exception:
                log.debug("could not stop the tray icon", exc_info=True)
        try:
            window.destroy()
        except Exception:
            log.debug("could not destroy the window", exc_info=True)
        force_exit_soon()

    icon = build_tray(show_settings, quit_app)
    if icon is not None:
        run_tray_detached(icon)


def run_window(url: str, close_to_tray: bool | None = None) -> int:
    """The UI in a native window; with CLOSE_TO_TRAY, closing hides it."""
    if close_to_tray is None:
        close_to_tray = CLOSE_TO_TRAY
    def _browser_fallback(reason: str) -> int:
        log.error("could not open the native window (%s) - falling back to your browser; "
                  "the full traceback is above", reason)
        import webbrowser

        webbrowser.open(url)
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            return 0

    try:
        import webview
    except Exception as exc:                 # ImportError, or a missing native dependency
        log.exception("pywebview will not import")
        return _browser_fallback(f"pywebview will not import: {exc}")
    try:
        window = webview.create_window("HASS Ambilights", url, width=1180, height=840,
                                       min_size=(900, 600))
        if close_to_tray:
            start_tray_for_window(window, url)
            window.events.closing += lambda: _hide_instead_of_close(window)
        webview.start()
    except Exception as exc:                 # e.g. WebView2 runtime missing, pythonnet absent
        log.exception("pywebview could not start a window")
        return _browser_fallback(f"window backend failed: {exc}")
    return 0


def run_tray(url: str) -> int:
    """A tray icon only: open the settings, or quit. Used for autostart."""
    try:
        import pystray
    except ImportError:
        log.warning("pystray is not installed - serving without a tray icon")
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            return 0

    import webbrowser

    def open_settings(_icon=None, _item=None):
        webbrowser.open(url)

    def quit_app(_icon=None, _item=None):
        request_shutdown()
        icon = TRAY_ICON.get("icon")
        if icon is not None:
            try:
                icon.stop()
            except Exception:
                log.debug("could not stop the tray icon", exc_info=True)
        force_exit_soon()

    icon = build_tray(open_settings, quit_app)
    if icon is None:
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            return 0
    icon.run()
    return 0


def splash_text(message: str) -> None:
    """Update the boot splash. Silent when this build has no splash."""
    try:
        import pyi_splash
    except ImportError:
        return
    try:
        pyi_splash.update_text(message)
    except Exception:                        # a splash without a text area
        pass


def close_splash() -> None:
    """Dismiss the boot splash. Safe to call anywhere, any number of times."""
    try:
        import pyi_splash
    except ImportError:                      # not a frozen --splash build
        return
    try:
        pyi_splash.close()
    except Exception:
        pass


def main() -> None:
    try:
        _run()
    finally:
        close_splash()               # never outlive a failed start


def _run() -> None:
    parser = argparse.ArgumentParser(description="HASS Ambilights - screen colour -> Home Assistant lights")
    parser.add_argument("--version", action="version",
                        version=f"hass_ambilights {__version__}")
    parser.add_argument("--autotune", action="store_true",
                        help="stress the lights and pick the fastest pacing they accept")
    parser.add_argument("--calibrate", action="store_true",
                        help="measure this light's colour accuracy, then restore its state")
    parser.add_argument("--no-browser", action="store_true",
                        help="do not open the settings page on a run with no token")
    parser.add_argument("--window", action="store_true",
                        help="open the settings in a native window (pywebview) and quit "
                             "when it closes")
    parser.add_argument("--tray", action="store_true",
                        help="run in the system tray with Open settings / Quit")
    parser.add_argument("--server", action="store_true",
                        help="serve only, no window or tray (services, CI)")
    args = parser.parse_args()
    if args.autotune:
        load_config_file()
        TARGETS.extend(parse_light_map(LIGHT_MAP if isinstance(LIGHT_MAP, str) else ""))
        report = autotune()
        if report["error"]:
            print("auto tune failed: " + report["error"], file=sys.stderr)
        raise SystemExit(0 if report["ok"] else 1)
    if args.calibrate:
        load_config_file()
        TARGETS.extend(parse_light_map(LIGHT_MAP if isinstance(LIGHT_MAP, str) else ""))
        report = calibrate()
        if report["error"]:
            print("calibration failed: " + report["error"], file=sys.stderr)
        raise SystemExit(0 if report["ok"] else 1)
    if args.server:
        mode = "server"
    elif args.tray:
        mode = "tray"
    elif args.window or FROZEN:          # a double-clicked exe opens its window
        mode = "window"
    else:
        mode = "server"

    redirect_std_streams()
    setup_file_logging()
    repoint_log_streams()
    make_dpi_aware()                     # before any window or capture exists
    log.info("HASS Ambilights %s starting (mode=%s, frozen=%s)", __version__, mode, FROZEN)
    # The guard records the last auto restart. A process that lives past the window
    # proves it is not looping, so only then is the guard cleared - deleting it at
    # startup would make a crash loop look like a fresh launch every time.
    def _expire_restart_guard() -> None:
        try:
            guard = _restart_guard_path()
            if guard.exists() and time.time() - float(guard.read_text(encoding="utf-8").strip() or 0) > 30:
                guard.unlink()
        except (OSError, ValueError):
            pass

    _expire_restart_guard()
    guard_timer = threading.Timer(31, _expire_restart_guard)
    guard_timer.daemon = True          # a non-daemon timer kept the app alive 31 s
    guard_timer.start()
    splash_text("loading settings")

    load_secrets()
    load_config_file()                   # BIND_* may come from config.json
    load_calibration()
    splash_text("starting the settings server")

    host = "127.0.0.1" if BIND_HOST in ("0.0.0.0", "::") else BIND_HOST

    # The OS lock is the authority: a port probe alone raced when two copies started
    # together, and the second one just took the next free port and ran beside the first.
    got_lock = acquire_instance_lock()
    existing = find_instance(host, BIND_PORT)
    if not got_lock and existing is None:
        # the owner is still starting up and has not bound its port yet - wait for it
        deadline = time.monotonic() + 15.0
        while existing is None and time.monotonic() < deadline:
            time.sleep(0.25)
            existing = find_instance(host, BIND_PORT)
        if existing is None:
            log.error("another copy is already running and not answering on %s..%s - "
                      "exiting instead of starting a second one", BIND_PORT, BIND_PORT + 11)
            close_splash()
            raise SystemExit(3 if mode == "server" else 0)
    elif got_lock and existing is not None:
        log.warning("port %s is already served by another copy of the app - using that one",
                    existing)
    if existing is not None:
        url = f"http://{host}:{existing}/"
        log.info("HASS Ambilights is already running at %s", url)
        close_splash()
        if mode == "server":
            # under systemd a 0 exit means "started fine", so the unit would sit
            # inactive while nothing new is served: say so with a failure code
            log.error("another instance is already serving %s - exiting", url)
            raise SystemExit(3)
        if mode == "tray":
            raise SystemExit(0)             # the tray is already up: nothing to open
        if mode == "window" and gui_available():
            run_window(landing_url(url))
        else:
            import webbrowser

            webbrowser.open(landing_url(url))
        return

    if mode == "server":
        port = BIND_PORT
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            probe.bind((BIND_HOST if BIND_HOST != "::" else "0.0.0.0", port))
        except OSError as exc:
            raise SystemExit(
                f"cannot listen on {BIND_HOST}:{port} ({exc.strerror or exc}).\n"
                f"Something else is using that port - stop it, or set BIND_PORT "
                f"(Server card, or BIND_PORT=8001 in the environment).")
        finally:
            probe.close()
    else:
        port = first_free_port(BIND_HOST, BIND_PORT)
        if port != BIND_PORT:
            log.warning("port %s is taken; using %s", BIND_PORT, port)

    if BIND_HOST not in ("127.0.0.1", "localhost", "::1"):
        log.warning("settings UI on http://%s:%s — it has no authentication, so anyone "
                    "who can reach that port can change settings", BIND_HOST, port)

    url = f"http://{host_for_url(host)}:{port}/"
    if mode == "server":
        if setup_needed() and not args.no_browser:
            # nothing to mirror yet: hand the user the setup wizard
            import webbrowser

            threading.Timer(1.0, webbrowser.open, (landing_url(url),)).start()
        log.info("serving on http://%s:%s", BIND_HOST, port)
        close_splash()
        uvicorn.run(app, host=BIND_HOST, port=port, log_config=None)
        return

    log.info("starting the embedded server on %s", url)
    thread, server = start_server(BIND_HOST, port)
    if not wait_for_server(url):
        server.should_exit = True
        thread.join(timeout=5)
        raise SystemExit(f"the settings server did not start on {url} - check the log")
    log.info("serving %s in %s mode", url, mode)
    close_splash()                       # the window is about to appear
    try:                                 # we got this far: not a crash loop
        _restart_guard_path().unlink(missing_ok=True)
    except OSError:
        pass
    try:
        code = run_window(landing_url(url)) if mode == "window" else run_tray(url)
    finally:
        request_shutdown()
        thread.join(timeout=5)
    # A GUI close can leave WebView2 / pystray threads holding the interpreter
    # open after every window is gone; leave the process deterministically.
    for _handler in logging.getLogger().handlers:
        try:
            _handler.flush()
        except Exception:
            pass
    os._exit(code)


if __name__ == "__main__":
    main()
