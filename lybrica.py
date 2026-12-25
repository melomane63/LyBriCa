# Lybrica V2.9
# Copyright (c) 2026 Domenico GUERRA
#
# Portions of this file (circular Tone control logic) are adapted from Beocreate 2:
# https://github.com/bang-olufsen/create
#
# Copyright (c) 2018 Bang & Olufsen a/s
# Licensed under the MIT License (https://opensource.org/licenses/MIT):
#
# LyBriCa is not affiliated with, endorsed by or sponsored by Bang & Olufsen.
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.

import asyncio
import functools
import glob
import json
import logging
import math
import os
import re
import signal
import socket
import subprocess
import sys
import time
import unicodedata
from urllib.parse import quote, unquote

import yaml as _yaml # PERF PATCH PyYAML
if hasattr(_yaml, "CSafeLoader"):
    _yaml.SafeLoader = _yaml.CSafeLoader

from camilladsp import CamillaClient

# PERF: lower priority than CamillaDSP (disabled: volume key test)
# try:
#     os.nice(10)
# except Exception:
#     pass


# =====================================================================
#  FEATURES - EDITABLE
#  Each block can be switched off. A disabled block is never started,
#  and the hardware libraries it needs are neither imported nor required.
# =====================================================================

ENABLE_LMS_SYNC       = True   # LMS <-> CamillaDSP volume bridge (asyncio task).
                               # Only the bridge: the LMS CLI is used anyway by the LMS keys
                               # (play / pause / seek) and by the auto switch monitor.
ENABLE_WEB            = True   # Web interface (tone circle): HTTP server running inside
                               # Lybrica's asyncio loop, port WEB_PORT.
                               # Tone changes go through the same path as the arrow keys.
ENABLE_REMOTE         = True   # Remote control (all keys: volume, mute, LMS, BACK,
                               # HOMEPAGE, POWER). If False, no key works at all.
ENABLE_DISPLAY        = True   # TM1637 display + ambient light sensor
                               # (the tone / loudness keys need it).
                               # When the display would normally go blank (silence,
                               # relay off, no key press), it shows the time instead
                               # (HH-MM, or binary HH SS MM: OK on the clock switches).
                               # Any other key press returns to the volume screen.
                               # The system time zone must be set (on piCorePlayer:
                               # pCP web interface).
ENABLE_AUTO_SWITCH    = True   # Automatic switching between the streamer (group A) and an
                               # external input (group B): any ALSA capture input, not only TOSLINK.
                               # True : automatism ON  -> BACK cycles within the active
                               #                          group (any "_X-");
                               #                          HOMEPAGE short press = nothing.
                               #        automatism OFF -> BACK cycles within the active group;
                               #                          HOMEPAGE short press = cycle groups.
                               #        HOMEPAGE long press (1 s) enables / disables
                               #        the automatism (any state).
                               # False: BACK cycles within the active group,
                               #        HOMEPAGE cycles groups.
                               # The automatism itself only knows groups A and B.
                               # If either has no config file, the automatism cannot run:
                               # the keys then behave as with False.
ENABLE_AUTO_POWEROFF  = True   # Power relay: off after silence, on with sound,
                               # halt after HALT_DELAY, relay toggle on POWER long press
ENABLE_EXT_RELAY      = True   # Relay on EXT_RELAY_GPIO: active (input pulled to ground) as long
                               # as a "_B-*" config is active, inactive (high impedance)
                               # otherwise. Independent of the POWER relay.
                               # Typical use: a relay that follows the external input (group B).

# At least one feature must be enabled, otherwise the script has nothing to do
if not (ENABLE_DISPLAY or ENABLE_REMOTE or ENABLE_AUTO_POWEROFF
        or ENABLE_AUTO_SWITCH or ENABLE_LMS_SYNC or ENABLE_EXT_RELAY or ENABLE_WEB):
    raise ValueError("No feature enabled: turn on at least one option in the FEATURES block")

TONE_ACTIVE = ENABLE_REMOTE or ENABLE_AUTO_SWITCH or ENABLE_WEB   # tone is saved / restored per config
USE_GPIO    = ENABLE_AUTO_POWEROFF or ENABLE_EXT_RELAY  # external input detection needs no GPIO


# ---------------------------------------------------------------------
#  CONDITIONAL IMPORTS - DO NOT EDIT
# ---------------------------------------------------------------------

if ENABLE_REMOTE:
    import evdev
if ENABLE_DISPLAY:
    import serial
    from tm1637_lgpio import TM1637
if USE_GPIO:
    import lgpio
if ENABLE_AUTO_SWITCH:
    import alsaaudio
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")   # DeprecationWarning on Python 3.11 / 3.12
        import audioop                    # Python >= 3.13: install audioop-lts


# ---------------------------------------------------------------------
#  LOGGING & ENVIRONMENT
# ---------------------------------------------------------------------

logging.basicConfig(level=logging.INFO, format="%(message)s")
log = logging.getLogger("remote")

# PiCorePlayer persistent partition: also tells us whether we run on pCP
PCP_DIR = "/mnt/mmcblk0p2/tce"


# =====================================================================
#  SETTINGS - EDITABLE
# =====================================================================

# ---------------------- CamillaDSP ----------------------
CAMILLA_ADDR = ("127.0.0.1", 1234)  # CamillaDSP on this Pi (must stay local: loopback audio)


# ---------------------- Logitech Media Server ----------------------
# LMS CLI, same Pi, port 9090 (not the web UI 9000, not SLIM 3483).
# Used by the volume bridge and by send_lms_command().
LMS_ADDR = ("127.0.0.1", 9090)

# LMS player used by the volume bridge AND by every LMS command. "" = auto
# (MAC of the Pi's default network interface, as Squeezelite announces it).
# Set manually if auto-detect picks the wrong interface or LMS uses a
# different MAC. Format: raw lowercase MAC.
LMS_PLAYER_MANUAL = ""


# ---------------------- Web interface ----------------------
WEB_PORT = 5010             # HTTP port of the page (port 5005 is the CamillaDSP web interface)


# ---------------------- Power ----------------------

POWER_GPIO = 4              # GPIO controlling the power relay
POWER_OFF_DELAY = 2         # Minutes without sound AND without key press before the power relay is switched off
                            # (needs ENABLE_AUTO_POWEROFF); also the delay before the display is blanked
                            # (needs ENABLE_DISPLAY). A key press restarts the countdown.
HALT_DELAY = 48             # Hours of continuous silence before the Raspberry Pi shuts down

EXT_RELAY_GPIO = 12         # Optocoupler board input of the "_B-" group relay
                            # LOW (ground) = relay active, high impedance = inactive.
                            # To avoid a pulse while the Pi boots, add "gpio=<EXT_RELAY_GPIO>=ip,np"
                            # to config.txt.


# ---------------------- Audio analysis ----------------------
# is_silent() feeds `silent_now`, used by the power relay (auto power-off and
# HALT_DELAY), by the display blanking and by the external input -> loopback return.
# It declares silence when the RMS level is below SILENCE_RMS_DB, or when the
# signal is a steady noise floor (crest below CREST_MIN_DB).
# CREST_MIN_DB is also used by the input probes (external input and loopback), which
# have their own level threshold (SIGNAL_ON_DB).

SILENCE_RMS_DB = -72.0   # RMS below this -> silence
CREST_MIN_DB   = 2.0     # peak - rms below this -> steady noise, not audio


# ---------------------- Automatic source switching ----------------------
# Automatic switch between group A (streamer, files matching "_A-*") and
# group B (external input, files matching "_B-*"), based on what is actually playing.
# While the automatism is ON, only these two groups can be active: a manual
# group ("_C-*", "_D-*", ...) is immediately replaced by A or B (see the
# block comment 'Only two groups are recognised...' in the AUTO SWITCH section).
#
#   group A active:
#       external input audio detected -> switch to B
#   group B active:
#       external input silent + loopback signal (LMS or Bluetooth) -> switch back to A
#       loopback signal while the external input plays                  -> pause LMS + BT
#
# The automatism can be disabled / enabled at run time with a long press
# on HOMEPAGE. Enabled at every start.
#
# The external input device is read from the first "_B-*" file (its name depends on
# the hardware and cannot be hardcoded). The loopback is always
# plughw:Loopback,1,0. Both probes ask for S16_LE / 48000 / 2 channels; plughw
# adapts if the device is in something else, so the exact format/rate in the
# config files does not matter for the probes.

SIGNAL_ON_DB = -60.0    # above which audio is considered present on a probed input
                        # (external input in group A, loopback in group B), dBFS RMS.
                        # Keep it ABOVE SILENCE_RMS_DB, otherwise a signal could be detected
                        # and then count as silence.
                        # To calibrate it, set PROBE_DEBUG = True in the
                        # INTERNAL section: every probe measurement is logged.


# ---------------------- Display ----------------------

CLK, DIO = 23, 24           # TM1637 display pins

VOLUME_DIGITS = 4           # Volume screen: 4 = "-45" (whole dB) / "-45.5" (half dB)
                            #                    (label of 2 characters)
                            #                3 = "-45" / "-45." (label of 3 characters; the
                            #                    decimal point after the units marks the half dB)
if VOLUME_DIGITS not in (3, 4):
    raise ValueError("VOLUME_DIGITS must be 3 or 4")

TONE_STYLE = "bars"      # Tone screen: "bars"    = sign shown as a bar (low / middle / top)
                            #              "classic" = "B-6 3T": minus sign before a negative
                            #                          value, nothing before zero or positive
if TONE_STYLE not in ("bars", "classic"):
    raise ValueError('TONE_STYLE must be "bars" or "classic"')

SCREEN_RETURN_DELAY = 15    # Seconds without key press before the tone / presets / loudness screen returns to the volume screen
WAKE_DISPLAY_DELAY = 30     # Seconds the display stays on after a key press that woke it while the relay is
                            # already off. Independent of POWER_OFF_DELAY.


# ---------------------- Remote control ----------------------

# Name of the remote on Debian. Rewritten by the installer or set manually.
REMOTE_NAME = "HID Remote01 Keyboard"

# (auto-selection below - do not edit)
# On PiCorePlayer the name is fixed; the Debian value above
# is ignored on that platform.
#REMOTE_NAME_PCP = "pCP BLE HID Keyboard"
#if os.path.isdir(PCP_DIR):
#    REMOTE_NAME = REMOTE_NAME_PCP

KEY_BINDINGS = {
    'VOLUMEDOWN':    'KEY_VOLUMEDOWN',
    'VOLUMEUP':      'KEY_VOLUMEUP',
    'MUTE':          'KEY_MUTE',
    'PLAYPAUSE':     'KEY_PLAYPAUSE',    # Pause (short) / stop (long) - LMS
    'PREVIOUSSONG':  'KEY_PREVIOUSSONG', # Previous (short) / rewind (long) - LMS
    'NEXTSONG':      'KEY_NEXTSONG',     # Next (short) / fast-forward (long) - LMS
    'UP':            'KEY_UP',           # Tone: Bass +0.5 dB. Loudness: +. Presets: next preset
    'DOWN':          'KEY_DOWN',         # Tone: Bass -0.5 dB. Loudness: -. Presets: previous preset
    'LEFT':          'KEY_LEFT',         # Tone: Treble -0.5 dB. Loudness: compensation -10 %. Presets: nothing
    'RIGHT':         'KEY_RIGHT',        # Tone: Treble +0.5 dB. Loudness: compensation +10 %. Presets: nothing
    'POWER':         'KEY_POWER',        # Long: toggle relay (needs ENABLE_AUTO_POWEROFF)
                                         # Very long: shutdown (always)
    'ENTER':         'KEY_ENTER',        # Short: volume screen -> last chosen tone / presets screen
                                         # (like the arrows); tone screen: reset/restore;
                                         # presets screen: FLAT <-> previous preset;
                                         # loudness screen: loudness enable / disable.
                                         # Long: volume -> Loudness, loudness -> volume,
                                         # tone <-> presets (the choice is remembered).
    'BACK':          'KEY_BACK',         # Cycle within the active group, whatever the auto switch mode
    'HOMEPAGE':      'KEY_HOMEPAGE',     # AUTO SWITCH ON : long = automatism on/off
                                         #                  short, auto ON : nothing
                                         #                  short, auto OFF: cycle groups
                                         # AUTO SWITCH OFF: cycle groups
}


# ---------------------- Tone DSP profile ----------------------
# The user enters Bass and Treble directly (arrow keys or web circle). The DSP
# parameters (frequencies, Q per filter, compensation) are derived from those
# two gains by blending between two anchors:
#
#   Tilt anchor (t=0): on the N/S axis (bass = -treble), the two filters form
#     a see-saw with Q = TILT_Q and a geometric pivot at 620 Hz.
#   Tone anchor (t=1): 45° or more away from N/S (diagonals, E/W), classical
#     shelves with the frequencies and Q of the selected profile.
#
# t is the angular distance to N/S, normalised. Frequencies and Q are
# interpolated logarithmically between the two anchors.
#
# TONE_PROFILE selects the profile. It can only be changed here, in the script
# (restart Lybrica afterwards).
#   "def" : 110 Hz / 3500 Hz, Q 0.7 / 0.7  (only Q morphs along the path)
#   "alt" :  85 Hz / 6500 Hz, Q 0.9 / 0.7  (frequencies and Q both morph)

TONE_PROFILE = "def"

TILT_BASS_FREQ   = 110.0
TILT_TREBLE_FREQ = 3500.0
TILT_Q           = 0.35     # Q on both filters at t=0

TONE_PROFILES = {
    "def": {"bass_freq": 110.0, "treble_freq": 3500.0, "bass_q": 0.7, "treble_q": 0.7},
    "alt": {"bass_freq":  85.0, "treble_freq": 6500.0, "bass_q": 0.9, "treble_q": 0.7},
}

if TONE_PROFILE not in TONE_PROFILES:
    raise ValueError(f"Unknown TONE_PROFILE {TONE_PROFILE!r}")


# ---------------------- Tone gain compensation ----------------------
# The compensation gain keeps the perceived loudness roughly constant when
# the user boosts or cuts both filters. The model is symmetric in the two
# gains:
#   - At N/S (bass = -treble): the two filters form a tilt. The energy is
#     redistributed, not added or removed; the perceived level is unchanged;
#     no compensation is needed (comp = 0).
#   - At E/W (bass = treble): the two filters add up to a global boost or
#     cut. The perceived level changes by the same amount; full compensation
#     is applied (comp = -0.25 * 2 * ±6 = ∓3).
#   - In between: linear interpolation, proportional to (bass + treble).
#
# Names of the filters used by the tone / loudness features.
# They must match the filter names in the YAML pipeline.

BASS_FILTER = "L_Bass"
TREBLE_FILTER = "L_Treble"
COMP_FILTER = "L_Compensation"
LOUDNESS_FILTER = "L_Loudness"
LOUDNESS2_FILTER = "L_Loudness2"   # second loudness stage (optional): its reference_level is
LOUDNESS2_OFFSET = -20.0           # ALWAYS LOUDNESS_FILTER's reference_level + this offset (dB)
LOUDNESS_FILTERS = (LOUDNESS_FILTER, LOUDNESS2_FILTER)

# ---------------------------------------------------------------------
#  INTERNAL - DO NOT EDIT
# ---------------------------------------------------------------------

TONE_MAX_DB = 6.0           # Bass / Treble range. Keep <= 9.0 (6-char display)

# Debug switches, to turn on temporarily
RAW_DEBUG = False           # Log every change of the active config text
LMS_SYNC_DEBUG = False      # Log volume/mute changes and raw LMS notifications
PROBE_DEBUG = False         # Log input probe measurements, to calibrate SIGNAL_ON_DB

# Ambient light sensor (ADC) -> display brightness
ADC_LEVELS = [150, 1000, 2500, 3500]
BRIGHTNESS_LEVELS = [0, 1, 2, 3, 7]

VOLUME_KEYS = (KEY_BINDINGS['VOLUMEDOWN'], KEY_BINDINGS['VOLUMEUP'])
ARROW_KEYS = (KEY_BINDINGS['UP'], KEY_BINDINGS['DOWN'],
              KEY_BINDINGS['RIGHT'], KEY_BINDINGS['LEFT'])

LOUDNESS_MIN, LOUDNESS_MAX = -50, -10   # dB
LOUDNESS_STEP = 5                       # dB per key press

# Loudness compensation: scales high_boost and low_boost of BOTH loudness filters
LOUDNESS_COMP_MIN, LOUDNESS_COMP_MAX = 0, 100   # %
LOUDNESS_COMP_STEP = 10                         # % per key press / slider step
LOUDNESS_COMP_FULL_LABEL = "F"                  # shown instead of 100 on the display (1 character)
LOUDNESS_BOOST_BASE_DB = {"high_boost": 4.2, "low_boost": 12.0}   # boost (dB) at 100 %

# Files. On piCorePlayer, both are on the persistent partition.
CONFIG_DIR = (PCP_DIR if os.path.isdir(PCP_DIR) else os.path.expanduser("~")) + "/camilladsp/configs/"
SETTINGS_PATH = (PCP_DIR + "/camilladsp/settings.json" if os.path.isdir(PCP_DIR)
                 else os.path.join(os.path.dirname(os.path.abspath(__file__)), "settings.json"))

_GROUP_RE = re.compile(r"^_([A-Z])-")   # Config group prefix "_X-"; no match = group A

# Tone values saved per config: settings.json key -> (CamillaDSP filter, parameter)
TONE_PARAMS = {"bass_gain": (BASS_FILTER, "gain"), "treble_gain": (TREBLE_FILTER, "gain")}


def tone_step(value, direction):
    """New value of a gain after one key press (direction +1 / -1): 0.5 dB
    further on the key grid. A gain off the grid (set from the
    web page, which works in 0.25 dB steps) lands on the grid, in the direction
    of the key. The caller clamps to ±TONE_MAX_DB."""
    n = value / 0.5
    if abs(n - round(n)) < 1e-6:        # already on the grid
        n = round(n) + direction
    elif direction > 0:
        n = math.ceil(n)
    else:
        n = math.floor(n)
    return n * 0.5

# =====================================================================
#  CORE - shared by every feature
# =====================================================================


def clamp(value, low, high):
    return max(low, min(high, value))


# ---------- Volume curve (level 0..100 <-> dB) ----------
# Based on the gain sent by LMS to Squeezelite (dB = 20 * log10(gain / 65536)).
# 0.5 dB per level from level 25 up (a 0.5 dB grid), 1.5 dB per level below.
# Strictly increasing, so the inverse is exact.
def pct_to_db(p):
    p = clamp(p, 0, 100)
    if p >= 25:
        return (p - 100) * 0.5          # 0.5 dB / level, up to 0 dB
    return -74.0 + p * 1.5              # 1.5 dB / level, -74 .. -38 dB

def db_to_pct(d):
    if d >= -37.5:
        return clamp(round(100 + d * 2), 25, 100)
    if d >= -74.0:
        return clamp(round((d + 74.0) / 1.5), 0, 24)
    return 0


# ---------- Shared CamillaDSP state ----------
class VolumeState:
    """Last CamillaDSP reading, published by a single reader (cdsp_poller).

    `stamp` is the time at which the reading STARTED, used to discard stale
    readings. `config_active` is the full content of cdsp.config.active():
    it is the change-detection source (INTERNAL or EXTERNAL), because it
    reflects what CamillaDSP actually plays, not what file_path() stores.
    `config_data` is published by change_config (config switch) and by
    _push_filters (tone / loudness change) for an INTERNAL change, so the
    watcher does not have to re-read active() while CamillaDSP is still
    applying it. A config switch publish never expires (a switch always ends
    up changing the config, however long CamillaDSP takes to load it). A
    tone / loudness publish expires after `max_polls` reads of active(): one
    that does not end up changing the config (arrow at its limit...) must not
    hide a later EXTERNAL change. Reads are counted, not timed, so holding a
    volume key (which pauses the reads) or a slow reload cannot expire it."""

    def __init__(self):
        self.db = None
        self.muted = None
        self.config_path = None
        self.config_data = None
        self.config_data_polls = 0         # reads of active() since config_data was published
        self.config_data_max_polls = None  # None = never expires
        self.config_active = None
        self.stamp = 0.0
        self.released = False              # True: final reading after a volume key release
        self._events = []

    def subscribe(self):
        ev = asyncio.Event()
        self._events.append(ev)
        return ev

    def unsubscribe(self, ev):
        self._events.remove(ev)

    def config_data_expired(self):
        return (self.config_data_max_polls is not None
                and self.config_data_polls > self.config_data_max_polls)

    def take_config_data(self):
        """Return the published config_data if it has not expired, and clear it."""
        expired = self.config_data_expired()
        data, self.config_data = self.config_data, None
        return None if expired else data

    def publish(self, db, muted, config_path=None, config_data=None,
                config_active=None, stamp=None, config_data_max_polls=None,
                released=False):
        self.released = released
        self.db = db
        self.muted = bool(muted)
        if config_path:                # empty path (during a reload) is ignored
            self.config_path = config_path
        if config_active is not None:  # overwritten every poll
            self.config_active = config_active
            self.config_data_polls += 1
        if config_data is not None:    # consumed by the watcher
            self.config_data = config_data
            self.config_data_polls = 0
            self.config_data_max_polls = config_data_max_polls
        self.stamp = time.monotonic() if stamp is None else stamp
        for ev in self._events:
            ev.set()


vol_state = VolumeState()


# ---------- Activity and silence clocks ----------
# All inactivity delays are computed from timestamps, never from counters
# incremented by a loop tick: the loops do not run at an exact rate, and a
# counter reset from another task is easy to forget.

silent_now = False
silent_since = None
last_activity = time.monotonic()


def touch_activity():
    global last_activity
    last_activity = time.monotonic()


def idle_age():
    return time.monotonic() - last_activity


def silence_age():
    if not silent_now or silent_since is None:
        return 0.0
    return time.monotonic() - silent_since


def quiet_age():
    if not silent_now:
        return 0.0
    return min(silence_age(), idle_age())


def is_silent():
    """RMS threshold, then crest factor (peak vs RMS). A steady noise floor
    has peak ≈ RMS; real audio does not. One CamillaDSP request
    (pycamilladsp >= 5: lists of floats, one value per channel)."""
    lv = cdsp.levels.levels()
    rms_db = max(lv["capture_rms"])
    if rms_db <= SILENCE_RMS_DB:
        return True
    return (max(lv["capture_peak"]) - rms_db) < CREST_MIN_DB


async def silence_monitor():
    """Single reader of the CamillaDSP levels. On a read error the previous
    value is kept (no power cut because of a glitch)."""
    global silent_now, silent_since
    while True:
        try:
            now_silent = is_silent()
            if now_silent and not silent_now:
                silent_since = time.monotonic()
            elif not now_silent:
                silent_since = None
            silent_now = now_silent
        except Exception as e:
            log.warning("Silence monitor: cannot read levels (%s)", e)
        await asyncio.sleep(1)


# ---------- Filters and settings.json ----------
prev_values = {}                # ENTER restore values (the two tone gains)
current_config_key = None
current_config_external = False # True when the config was chosen OUTSIDE this script
                                # (GUI, another client): its tone/loudness are neither
                                # saved nor copied to the next config


# ---------- Filter helpers ----------
def filter_params(filters, name):
    """The 'parameters' dict of filter `name` in a `filters` dict, or None
    (`filters` missing, filter absent, or no parameters)."""
    f = filters.get(name) if isinstance(filters, dict) else None
    params = f.get("parameters") if isinstance(f, dict) else None
    return params if isinstance(params, dict) else None


def active_filter_names(config):
    """Names of the filters really used by the pipeline. A filter defined in
    `filters:` but not listed in an (enabled) Filter step has no effect."""
    names = set()
    for step in config.get("pipeline") or []:
        if isinstance(step, dict) and step.get("type") == "Filter" and not step.get("bypassed"):
            step_names = step.get("names")
            if isinstance(step_names, list):
                names.update(n for n in step_names if isinstance(n, str))
    return names


def tone_filters_ready(config):
    """True if Bass, Treble AND Compensation are all defined AND used by the
    pipeline. Any missing or bypassed filter returns False: the tone screen
    then shows 'B----T' and no tone operation is performed. This single
    check is the only guard needed: everything downstream can then access
    the filters directly."""
    active = active_filter_names(config)
    filters = config.get("filters")
    return all(
        filt in active and filter_params(filters, filt) is not None
        for filt in (BASS_FILTER, TREBLE_FILTER, COMP_FILTER)
    )


def tone_gain_params(config=None):
    """(bass, treble) 'parameters' dicts of `config` (default: the active
    config). Only valid once tone_filters_ready() is true."""
    filters = (config_active if config is None else config)["filters"]
    return filters[BASS_FILTER]["parameters"], filters[TREBLE_FILTER]["parameters"]


def tone_param(config, filt, name):
    """Read one parameter of a filter, or None (absent or not used by the
    pipeline)."""
    if filt not in active_filter_names(config):
        return None
    params = filter_params(config.get("filters"), filt)
    return params.get(name) if params is not None else None


# ---------- Loudness enable / disable ----------
# The loudness is switched on and off by bypassing the pipeline step(s) that
# hold the loudness filter (one step per channel in a typical stereo pipeline).
# Such a step must hold ONLY the loudness filter: bypassing a step that also
# holds other filters would switch those off too.

def loudness_steps(config):
    """Pipeline Filter steps (bypassed or not) that contain the loudness filter."""
    return [step for step in (config.get("pipeline") or [])
            if isinstance(step, dict) and step.get("type") == "Filter"
            and isinstance(step.get("names"), list)
            and any(name in step["names"] for name in LOUDNESS_FILTERS)]


def loudness_state(config):
    """True: loudness enabled. False: disabled (all its steps bypassed).
    None: the loudness filter is not defined or not used by the pipeline."""
    steps = loudness_steps(config)
    if not steps or LOUDNESS_FILTER not in (config.get("filters") or {}):
        return None
    return any(not step.get("bypassed") for step in steps)


def loudness_ref(config):
    """Reference level of the loudness filter, or None if it is not in the
    pipeline. A bypassed step still counts: the level is kept (and saved)
    while the loudness is disabled."""
    if loudness_state(config) is None:
        return None
    params = filter_params(config.get("filters"), LOUDNESS_FILTER)
    return params.get("reference_level") if params is not None else None


def loudness_switchable(config):
    """True if every step holding the loudness filter holds nothing else."""
    steps = loudness_steps(config)
    return bool(steps) and all(set(step["names"]) <= set(LOUDNESS_FILTERS) for step in steps)


def sync_loudness2(filters):
    """Put the reference_level of the second loudness filter at LOUDNESS2_OFFSET dB
    from the first one's. True if its value changed. Does nothing (False) when
    either filter, or the first one's level, is missing."""
    p1 = filter_params(filters, LOUDNESS_FILTER)
    p2 = filter_params(filters, LOUDNESS2_FILTER)
    if p1 is None or p2 is None or p1.get("reference_level") is None:
        return False
    level2 = clamp(p1["reference_level"] + LOUDNESS2_OFFSET, -100.0, 20.0)
    if p2.get("reference_level") == level2:
        return False
    p2["reference_level"] = level2
    return True


def loudness_comp(config):
    """Compensation in % (multiple of LOUDNESS_COMP_STEP), read from the boosts
    of the first loudness filter, each relative to its own 100 % value.
    100 if no boost is set. None if the loudness is not in the pipeline."""
    if loudness_state(config) is None:
        return None
    params = filter_params(config.get("filters"), LOUDNESS_FILTER)
    if params is None:
        return None
    ratios = [params[k] / base for k, base in LOUDNESS_BOOST_BASE_DB.items()
              if isinstance(params.get(k), (int, float))]
    if not ratios:
        return LOUDNESS_COMP_MAX
    pct = round(max(ratios) * 100 / LOUDNESS_COMP_STEP) * LOUDNESS_COMP_STEP
    return clamp(pct, LOUDNESS_COMP_MIN, LOUDNESS_COMP_MAX)


def set_loudness_comp(filters, pct):
    """Set high_boost / low_boost of both loudness filters to pct % of their
    own base value (in place). True if a value changed."""
    changed = False
    for name in LOUDNESS_FILTERS:
        params = filter_params(filters, name)
        if params is None:
            continue
        for key, base in LOUDNESS_BOOST_BASE_DB.items():
            boost = round(base * pct / 100.0, 2)
            if params.get(key) != boost:
                params[key] = boost
                changed = True
    return changed


def change_loudness_comp(direction):
    """LEFT / RIGHT on the loudness screen: compensation -/+ one step."""
    old = loudness_comp(config_active)
    if old is None:
        return
    new = clamp(old + direction * LOUDNESS_COMP_STEP, LOUDNESS_COMP_MIN, LOUDNESS_COMP_MAX)
    if new != old and set_loudness_comp(config_active["filters"], new):
        _push_filters(LOUDNESS_FILTERS)
        log.info("[LOUDNESS] compensation %s %%", new)
    display_loudness_info()


def set_loudness_enabled(config, on):
    """Enable / disable the loudness in `config` (in place) by (un)bypassing
    its steps. True if the pipeline changed. Does nothing (False) if the
    loudness is absent or shares a step with other filters."""
    if not loudness_switchable(config):
        return False
    changed = False
    for step in loudness_steps(config):
        if bool(step.get("bypassed")) == on:    # not in the wanted state yet
            step["bypassed"] = not on
            changed = True
    return changed


def toggle_loudness():
    """Short ENTER on the loudness screen: enable / disable the loudness
    (same path as the web page: pipeline pushed, settings saved, screen
    redrawn)."""
    state = loudness_state(config_active)
    if state is None:
        return
    ok, err = set_loudness_api(enabled=not state)
    if not ok:
        log.warning("[LOUDNESS] %s", err)


def get_all_tone_params():
    """Return the two tone gains and the loudness reference level in one call.
    bass and treble are both None unless ALL THREE tone filters are present
    AND active."""
    bass, treble = get_tone_gains() or (None, None)
    return {
        "bass":     bass,
        "treble":   treble,
        "loudness":    loudness_ref(config_active),
        "loudness_on": loudness_state(config_active),
        "loudness_comp": loudness_comp(config_active),
    }


def config_key(path):
    return os.path.splitext(os.path.basename(path))[0]


def get_tone(config):
    tone = {}
    for key, (filt, param) in TONE_PARAMS.items():
        value = tone_param(config, filt, param)
        if value is not None:
            tone[key] = value
    return tone


def apply_tone(filters, tone):
    """Apply a saved tone dict, gains limited to ±TONE_MAX_DB. Filters
    missing from the config are ignored."""
    for key, (filt, param) in TONE_PARAMS.items():
        params = filter_params(filters, filt)
        if key in tone and params is not None:
            params[param] = clamp(tone[key], -TONE_MAX_DB, TONE_MAX_DB)


# ---------- Tone DSP profile ----------
def interp_log(v0, v1, t):
    """Geometric interpolation: the ear perceives ratios, not differences."""
    return v0 * (v1 / v0) ** t


def compute_dsp_params(bass, treble):
    """(bass freq, bass Q, treble freq, treble Q): blend between the tilt anchor
    and the TONE_PROFILE anchor, logarithmically, with the direction of
    (bass, treble) relative to the N/S axis:
      t = 0 : on N/S (bass = -treble)  -> tilt anchor
      t = 1 : 45° or more from N/S     -> profile anchor
    With bass == treble == 0, atan2(0, 0) gives t = 1 (inaudible anyway)."""
    angle = math.degrees(math.atan2(treble, bass)) % 360
    d = abs((angle - 135.0) % 180.0)
    if d > 90.0:
        d = 180.0 - d
    t = min(1.0, d / 45.0)

    profile = TONE_PROFILES[TONE_PROFILE]
    return (round(interp_log(TILT_BASS_FREQ,   profile["bass_freq"],   t), 1),
            round(interp_log(TILT_Q,           profile["bass_q"],      t), 2),
            round(interp_log(TILT_TREBLE_FREQ, profile["treble_freq"], t), 1),
            round(interp_log(TILT_Q,           profile["treble_q"],    t), 2))


def compute_comp(bass, treble):
    """comp = -0.25*(bass + treble). Zero on N/S (tilt preserves loudness);
    full at E/W (filters add up)."""
    return round(-0.25 * (bass + treble), 1) + 0.0   # + 0.0: no "-0.0"


def apply_tone_to_config(config):
    """Apply the tone profile in place. Returns False (nothing done) unless
    Bass, Treble AND Compensation are all present AND active (see
    tone_filters_ready)."""
    if not tone_filters_ready(config):
        return False

    bass_p, treble_p = tone_gain_params(config)
    bass   = bass_p.get("gain", 0.0) or 0.0
    treble = treble_p.get("gain", 0.0) or 0.0

    bass_p["freq"], bass_p["q"], treble_p["freq"], treble_p["q"] = compute_dsp_params(bass, treble)
    config["filters"][COMP_FILTER]["parameters"]["gain"] = compute_comp(bass, treble)
    return True


TONE_FILTERS = (BASS_FILTER, TREBLE_FILTER, COMP_FILTER)


def _patch_config(patch):
    """Send a PatchConfig to CamillaDSP and publish config_active, so the
    volume watcher does not take the change for an EXTERNAL one."""
    cdsp.config.patch(patch)
    vol_state.publish(vol_state.db, vol_state.muted,
                      config_data=config_active,
                      config_data_max_polls=4,
                      stamp=vol_state.stamp)


def _push_filters(filter_names):
    """Send only the requested filters via PatchConfig (each filter is sent
    WHOLE: PatchConfig replaces the leaf object)."""
    filters = config_active.get("filters") or {}
    patch_filters = {name: filters[name] for name in filter_names if name in filters}
    if not patch_filters:
        return
    _patch_config({"filters": patch_filters})


def _push_pipeline():
    """Send only the pipeline via PatchConfig (a loudness step was bypassed or
    restored). A list is replaced as a whole by a patch, so the complete
    pipeline is sent."""
    _patch_config({"pipeline": config_active.get("pipeline") or []})


def apply_tone_processing():
    """Push ONLY the affected filters to CamillaDSP (no full reload).
    No-op unless Bass, Treble AND Compensation are all present AND active."""
    if apply_tone_to_config(config_active):
        _push_filters(TONE_FILTERS)


def _clean_gains(item):
    """{'bass', 'treble'} clamped to ±TONE_MAX_DB, or None if `item` is not a
    pair of finite gains."""
    try:
        b, t = float(item["bass"]), float(item["treble"])
    except (KeyError, TypeError, ValueError):
        return None
    if not (math.isfinite(b) and math.isfinite(t)):
        return None
    return {"bass": clamp(b, -TONE_MAX_DB, TONE_MAX_DB),
            "treble": clamp(t, -TONE_MAX_DB, TONE_MAX_DB)}


def load_settings():
    try:
        with open(SETTINGS_PATH) as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    configs = data.get("configs")
    last_config = data.get("last_config")
    saved_presets = data.get("tone_presets")
    if not isinstance(saved_presets, dict):
        saved_presets = {}
    # Built-in presets. Keep these values in sync with DEFAULT_GAINS in tone_circle.html
    # (the page uses them for its "reset" action).
    defaults = {
        "Flat":    {"bass": 0.0,  "treble": 0.0},
        "Voice":   {"bass": -2.0, "treble": 0.0},
        "Clear":   {"bass": -2.0, "treble": 2.0},
        "Dark":    {"bass": 0.0,  "treble": -2.0},
    }
    clean_presets = {name: _clean_gains(saved_presets.get(name)) or dict(values)
                     for name, values in defaults.items()}
    for name, item in saved_presets.items():
        if name in clean_presets or not isinstance(name, str) or not name.strip():
            continue
        gains = _clean_gains(item)
        if gains is not None:
            clean_presets[name.strip()[:32]] = gains
    active = data.get("tone_active", "Flat")
    if active not in clean_presets:
        active = "Flat"
    tone_screen = data.get("tone_screen", "presets")
    if tone_screen not in ("tone", "presets"):
        tone_screen = "presets"
    clock_mode = data.get("clock_mode", "digits")
    if clock_mode not in ("digits", "binary"):
        clock_mode = "digits"
    return {
        "configs": configs if isinstance(configs, dict) else {},
        "last_config": last_config if isinstance(last_config, dict) else {},
        "tone_presets": clean_presets,
        "tone_active": active,
        "tone_screen": tone_screen,
        "clock_mode": clock_mode,
    }


def write_settings():
    """Atomic write (no half-written file on power loss)."""
    tmp_path = SETTINGS_PATH + ".tmp"
    with open(tmp_path, "w") as f:
        json.dump(settings, f, indent=4, ensure_ascii=False)
    os.replace(tmp_path, SETTINGS_PATH)


def save_audio_settings(config, write=True):
    """Store tone + loudness per config, then write settings.json (unless
    write=False: the caller writes it itself right after). How the values are
    shared between configs is decided in change_config.
    A config chosen OUTSIDE this script is not stored."""
    if not TONE_ACTIVE:
        return
    if (current_config_key and not current_config_external
            and is_complete_config(config)):
        entry = get_tone(config)
        entry["prev"] = {key: prev_values[key] for key in TONE_PARAMS}
        ref = loudness_ref(config)
        if ref is not None:
            entry["loudness_ref"] = ref
        comp = loudness_comp(config)
        if comp is not None:
            entry["loudness_comp"] = comp
        on = loudness_state(config)
        if on is not None:
            entry["loudness_on"] = on
        settings["configs"][current_config_key] = entry
    if write:
        write_settings()


def load_prev_values(saved=None):
    """Load the ENTER restore values (the two tone gains) from the saved
    entry of a config (defaults if none)."""
    saved_prev = saved.get("prev") if saved else None
    if not isinstance(saved_prev, dict):
        saved_prev = {}
    for key in TONE_PARAMS:
        prev_values[key] = saved_prev.get(key, 0)


def apply_saved_values(filters, saved):
    """Apply the saved tone + loudness of a config to a `filters` dict.
    Filters missing from the config are ignored (Loudness is optional)."""
    if saved:
        apply_tone(filters, saved)
        params = filter_params(filters, LOUDNESS_FILTER)
        if "loudness_ref" in saved and params is not None:
            params["reference_level"] = saved["loudness_ref"]
        if isinstance(saved.get("loudness_comp"), (int, float)) and params is not None:
            set_loudness_comp(filters, clamp(saved["loudness_comp"],
                                             LOUDNESS_COMP_MIN, LOUDNESS_COMP_MAX))
    sync_loudness2(filters)     # second loudness stage always LOUDNESS2_OFFSET dB below the first


def apply_saved_loudness_state(config, saved):
    """Apply the saved enabled / disabled state of the loudness to a config
    (in place). True if the pipeline changed: the caller must push it."""
    if saved and isinstance(saved.get("loudness_on"), bool):
        return set_loudness_enabled(config, saved["loudness_on"])
    return False


def is_complete_config(cfg):
    """A config without a non-empty 'devices' section is rejected by CamillaDSP."""
    return (isinstance(cfg, dict)
            and isinstance(cfg.get("devices"), dict)
            and bool(cfg["devices"]))


def init_tone():
    """Apply the saved tone/loudness of the config CamillaDSP started with,
    then push the tone filters (apply_tone_processing, which is a no-op
    unless Bass, Treble AND Compensation are all present and active), then the
    loudness (level and enabled state). Also applies the DSP profile so the
    filter params match the code."""
    global current_config_key
    path = cdsp.config.file_path()
    if not path:
        return
    current_config_key = config_key(path)
    saved = settings["configs"].get(current_config_key)
    load_prev_values(saved)
    if is_complete_config(config_active):
        apply_saved_values(config_active.get("filters"), saved)
        loudness_changed = apply_saved_loudness_state(config_active, saved)
        apply_tone_processing()
        # apply_tone_processing only pushes the tone filters: the saved
        # loudness level and enabled state must be pushed too.
        if loudness_state(config_active) is not None:
            _push_filters(LOUDNESS_FILTERS)
        if loudness_changed:
            _push_pipeline()


# ---------- CamillaDSP connection, polling and task supervision ----------
def reconnect_cdsp():
    """Reopen the SAME `cdsp` object, so every existing call keeps working."""
    try:
        cdsp.disconnect()
    except Exception:
        pass
    cdsp.connect()


def resync_after_reconnect():
    """After a CamillaDSP restart: re-read the active config, re-apply the
    saved tone/loudness, and push the config back. If CamillaDSP comes back
    with ANOTHER config (GUI restarting CamillaDSP, etc.), it is an external
    change: the config we leave is saved, the new one keeps its file values."""
    global config_active, current_config_key, current_config_external
    new_active = cdsp.config.active() or {}
    path = cdsp.config.file_path()
    new_key = config_key(path) if path else None
    switched = bool(new_key and current_config_key and new_key != current_config_key)
    if switched or (new_key == current_config_key and not current_config_external):
        # Another config: save the one we leave. Same config: CamillaDSP came
        # back with the file values; save the in-memory tone / loudness first,
        # so that they are re-applied below instead of the older values of
        # settings.json.
        try:
            save_audio_settings(config_active)
        except Exception as e:
            log.warning("Resync: could not save the settings (%s)", e)
    if switched:
        log.info("[CONFIG] External change after a CamillaDSP restart: %s -> %s (%s)",
                 current_config_key, new_key,
                 "previous config not saved: it was already external"
                 if current_config_external else "previous config saved")
        current_config_external = True
    if isinstance(new_active, dict) and new_active:
        config_active = new_active
    current_config_key = new_key
    update_ext_relay()
    saved = settings["configs"].get(current_config_key) if current_config_key else None
    load_prev_values(saved)
    if TONE_ACTIVE and is_complete_config(config_active):
        if not current_config_external:
            apply_saved_values(config_active.get("filters"), saved)
            apply_saved_loudness_state(config_active, saved)
            apply_tone_to_config(config_active)
        cdsp.config.set_active(config_active)


async def supervised(name, factory):
    """Restart a task that crashes, instead of bringing the whole script down."""
    while True:
        try:
            await factory()
            return
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Task '%s' crashed, restarting in %g s", name, 2.0)
            await asyncio.sleep(2.0)


def poll_delay():
    """Fast polling while the user interacts, slow otherwise."""
    if idle_age() < 10:
        return 0.25
    return 1.0


async def cdsp_poller():
    """Periodic reader of volume / mute / config path. Also publishes the full
    content of the active config: it is the change-detection source that
    works even when the GUI changed the config without updating file_path()
    (CamillaDSP stores the path but does not touch it on SetConfig: only
    change_config calls set_file_path).

    PERF: the active config is read as raw YAML text (active_raw, pycamilladsp
    >= 5) and only parsed when the text changed; otherwise the already
    published dict is reused.
    On error: reconnection, keep running."""
    n = 0
    failures = 0
    last_raw = None

    while True:
        try:
            t0 = time.monotonic()
            db = cdsp.volume.main_volume()
            muted = bool(cdsp.volume.main_mute())

            path = active = None
            if n % 2 == 0:
                path = cdsp.config.file_path()
                # Skip the config read while a volume key is held, otherwise
                # the volume display stutters on every repeat (the remote
                # handler already refreshes it directly).
                if not is_volume_key_held:
                    try:
                        raw = cdsp.config.active_raw()
                        if raw != last_raw or vol_state.config_active is None:
                            if RAW_DEBUG:
                                log.info("[RAW] changed")
                            active = _yaml.safe_load(raw) or {}
                            last_raw = raw
                        else:
                            active = vol_state.config_active    # unchanged
                    except Exception:
                        active = None
                        last_raw = None

            n += 1
            vol_state.publish(db, muted, config_path=path,
                              config_active=active, stamp=t0)
            if failures:
                log.info("CamillaDSP reachable again")
                failures = 0
        except Exception as e:
            failures += 1
            last_raw = None            # force a re-parse after the reconnection
            if failures == 1 or failures % 20 == 0:
                log.warning("CamillaDSP unreachable (%s), reconnecting...", e)
            await asyncio.sleep(2.0)
            try:
                reconnect_cdsp()
                resync_after_reconnect()
                log.info("CamillaDSP connection restored")
            except Exception as e2:
                log.warning("Reconnection failed (%s)", e2)
            continue
        await asyncio.sleep(poll_delay())


# ---------- Config switching ----------
def _prefix_of(path):
    """Group letter of a config file ('A', 'B', ...). Files that do not match
    the '_X-' pattern fall back to 'A'."""
    m = _GROUP_RE.match(os.path.basename(path or ""))
    return m.group(1) if m else "A"


def config_files_matching(pattern):
    """Sorted config files matching a glob pattern. Only .yml / .yaml files
    count: a backup (.bak, .orig) or an editor file left in the folder is
    never a config."""
    return sorted(p for p in glob.glob(pattern)
                  if p.lower().endswith((".yml", ".yaml")) and os.path.isfile(p))


def _list_groups():
    """Sorted list of groups that currently have at least one config file."""
    groups = set()
    for path in config_files_matching(CONFIG_DIR + "_*-*"):
        m = _GROUP_RE.match(os.path.basename(path))
        if m:
            groups.add(m.group(1))
    return sorted(groups)


async def cycle_group():
    """Switch to the next group (sorted order, wrapping around). Lands on the
    last used config of the target group. Does nothing if there is only one."""
    groups = _list_groups()
    if not groups:
        return
    current = _prefix_of(cdsp.config.file_path())
    target = groups[(groups.index(current) + 1) % len(groups)] if current in groups else groups[0]
    await change_config(CONFIG_DIR + "_" + target + "-*", cycle=False)


def find_config_file(active_config):
    """Return the YAML file matching active_config, or None. Used ONLY when
    the GUI changed the config without updating file_path() (CamillaDSP does
    not touch file_path() on SetConfig: only change_config calls set_file_path)."""
    if not isinstance(active_config, dict) or not active_config:
        return None
    for path in config_files_matching(CONFIG_DIR + "*"):
        try:
            data = cdsp.config.read_and_parse_file(path)
        except Exception:
            continue
        if isinstance(data, dict) and data == active_config:
            return path
    return None


async def change_config(config_pattern, cycle=True):
    """Switch config within the group of files matching the pattern.
    cycle=True : next file of the group if the active config belongs to it.
    Otherwise : last config used in this group.
    A file that cannot be read, or that is not a complete config, is skipped:
    the next file of the group is tried instead.

    Within a group, the tone + loudness of the config we leave are copied into
    the new one before it is applied. If CamillaDSP
    rejects the new config, the previous settings entry of the target is put
    back.

    The new config is published into vol_state so the other tasks notice it.
    The caller checks the result through vol_state.config_path."""
    global config_active, current_config_key, current_config_external

    group = _prefix_of(config_pattern)
    config_files = config_files_matching(config_pattern)
    if not config_files:
        return
    current_config = cdsp.config.file_path()

    # BACK on a single-config setup re-adopts the file as internal
    if (current_config_external and current_config in config_files
            and cycle and len(config_files) == 1):
        current_config_external = False
        settings["last_config"][group] = config_key(current_config)
        write_settings()
        if not scroll_active():
            display_volume_info()
        return

    if cycle and current_config in config_files:
        index = config_files.index(current_config)
        start = (index + 1) % len(config_files)
    else:
        last_key = settings["last_config"].get(group)
        first = next(
            (p for p in config_files if config_key(p) == last_key),
            config_files[0],
        )
        if first == current_config:
            return
        start = config_files.index(first)
    # Files to try, in order (the active one is never a candidate)
    candidates = [p for p in config_files[start:] + config_files[:start]
                  if p != current_config]
    if not candidates:
        return

    if current_config_external:
        log.info("[CONFIG] Leaving the external config %s: its tone / loudness are not saved",
                 current_config_key)
    save_audio_settings(config_active, write=False)   # written once, at the end of the switch

    # The config we leave is the last one used in its group: remember it now,
    # so coming back to this group lands on it with its latest values.
    if current_config:
        settings["last_config"][_prefix_of(current_config)] = config_key(current_config)

    new_config_path = new_config_data = None
    for path in candidates:
        try:
            data = cdsp.config.read_and_parse_file(path)
        except Exception as e:
            log.error("Cannot read %s: %s (skipped)", path, e)
            continue
        if not is_complete_config(data):
            log.error("Config %s is invalid or incomplete (skipped)", path)
            continue
        new_config_path, new_config_data = path, data
        break
    if new_config_path is None:
        log.error("No usable config in this group, switch aborted")
        return

    filters = new_config_data.get('filters')
    if not isinstance(filters, dict):
        filters = {}
        new_config_data['filters'] = filters

    new_key = config_key(new_config_path)
    new_group = _prefix_of(new_config_path)

    # Within a group, the values of the config we leave are copied into the new
    # one (stored in settings only once CamillaDSP has accepted the config).
    # Nothing is copied between groups, nor from a config chosen outside this script.
    saved = settings["configs"].get(new_key)
    if not current_config_external and new_group == _prefix_of(current_config):
        old_entry = settings["configs"].get(current_config_key)
        if isinstance(old_entry, dict):
            saved = dict(old_entry)
    apply_saved_values(filters, saved)
    apply_saved_loudness_state(new_config_data, saved)

    # Re-derive freq/q/comp AFTER apply_saved_values (which may have changed
    # the gains) and BEFORE set_active (so CamillaDSP receives final values).
    apply_tone_to_config(new_config_data)

    # Make relative filter file names absolute
    config_dir = os.path.dirname(os.path.abspath(new_config_path))
    for name in filters:
        params = filter_params(filters, name)
        filename = params.get("filename") if params is not None else None
        if isinstance(filename, str) and filename and not os.path.isabs(filename):
            params["filename"] = os.path.normpath(os.path.join(config_dir, filename))

    # Only update the local state if CamillaDSP accepted the config
    try:
        cdsp.config.set_active(new_config_data)
        cdsp.config.set_file_path(new_config_path)
    except Exception as e:
        log.error("Failed to apply config %s: %s", new_config_path, e)
        return

    config_active = new_config_data
    current_config_key = new_key
    current_config_external = False
    if saved is not None:
        settings["configs"][new_key] = saved
    update_ext_relay()

    load_prev_values(saved)

    settings["last_config"][group] = new_key
    write_settings()

    vol_state.publish(
        vol_state.db, vol_state.muted,
        config_path=new_config_path,
        config_data=new_config_data,
        stamp=vol_state.stamp,
    )

    # Let CamillaDSP finish loading before the display redraws.
    await asyncio.sleep(0.1)

    if not scroll_active():
        display_volume_info()


async def volume_watcher_loop():
    """Detect config changes by comparing the full active config content to
    the last known one. That content is the ONLY detection source: it changes
    on any config change, INTERNAL (change_config, tone / loudness tweak by the
    remote) or EXTERNAL (GUI).

    INTERNAL change: change_config / _push_filters published config_data
      (fresh, see VolumeState) -> skip.
    Already known content (current_active == config_active) -> nothing.
    EXTERNAL change (GUI): identify the file, save the config we leave, update
    state, reset prev_values, redraw. Do NOT restore the saved values of the
    external config, do NOT push it back."""
    global config_active, current_config_key, current_config_external

    ev = vol_state.subscribe()
    while vol_state.db is None or vol_state.config_active is None:
        await ev.wait()
        ev.clear()
    last_volume, last_mute = vol_state.db, vol_state.muted
    last_active = vol_state.config_active
    resync_retries = 0
    RESYNC_RETRIES = 5

    while True:
        await ev.wait()
        ev.clear()
        current_volume, current_mute = vol_state.db, vol_state.muted
        current_path = vol_state.config_path
        current_active = vol_state.config_active

        config_changed = (current_active is not last_active
                          and current_active != last_active)

        if config_changed:
            published = vol_state.take_config_data()

            if published is not None:
                last_active = current_active
                resync_retries = 0
                continue

            if current_active == config_active:
                last_active = current_active
                resync_retries = 0
                continue

            # EXTERNAL change (GUI). Give CamillaDSP time to finish loading.
            await asyncio.sleep(0.3)
            try:
                new_active = cdsp.config.active() or {}
            except Exception as e:
                log.warning("Volume watcher: could not fetch active config (%s)", e)
                new_active = None

            if is_complete_config(new_active):
                # Identify the file. file_path() may still point to the PREVIOUS
                # config (the GUI does not call set_file_path). Try the current
                # file first, then scan the YAML files, then keep the current path.
                new_path = None
                if current_path:
                    try:
                        same_file = cdsp.config.read_and_parse_file(current_path)
                    except Exception:
                        same_file = None
                    if isinstance(same_file, dict) and same_file == new_active:
                        new_path = current_path
                if new_path is None:
                    new_path = find_config_file(new_active)
                if new_path is None:
                    new_path = current_path
                elif new_path != current_path:
                    # The GUI does not update file_path(): do it, so that BACK,
                    # the groups and last_config start from the config really
                    # playing. Only the stored path changes, not the config.
                    try:
                        cdsp.config.set_file_path(new_path)
                        vol_state.publish(vol_state.db, vol_state.muted,
                                          config_path=new_path,
                                          stamp=vol_state.stamp)
                    except Exception as e:
                        log.warning("Volume watcher: could not update file_path (%s)", e)

                new_key = config_key(new_path) if new_path else None
                key_changed = new_key != current_config_key
                old_key, was_external = current_config_key, current_config_external

                if current_config_key and not current_config_external and key_changed:
                    try:
                        save_audio_settings(config_active)
                        log.info("[CONFIG] External change: %s -> %s (previous config saved)",
                                 old_key, new_key)
                    except Exception as e:
                        log.warning("Volume watcher: could not save the settings (%s)", e)
                elif key_changed:
                    log.info("[CONFIG] External change: %s -> %s (%s)", old_key, new_key,
                             "previous config not saved: it was already external"
                             if was_external else "same config reloaded")

                config_active = new_active
                current_config_key = new_key
                current_config_external = True
                update_ext_relay()

                load_prev_values(None)

                resync_retries = 0

                redraw = {"tone": display_tone_info,
                          "presets": display_presets_info,
                          "loudness": display_loudness_info}.get(last_displayed)
                if redraw and not scroll_active() and not display_is_off:
                    redraw()

                last_active = current_active

            else:
                # Incomplete config: probably still loading, wait for the next
                # readings. After RESYNC_RETRIES attempts, give up on this one.
                resync_retries += 1
                if resync_retries > RESYNC_RETRIES:
                    resync_retries = 0
                    log.warning("Config changed but active config is incomplete; keeping previous")
                    last_active = current_active

        elif (vol_state.config_data is not None
              and vol_state.config_data_expired()):
            # A publish that changed nothing (arrow at its limit...): drop it,
            # so it cannot hide a later EXTERNAL change.
            vol_state.config_data = None

        if current_volume != last_volume or current_mute != last_mute or config_changed:
            volume_changed = (current_volume != last_volume)
            mute_changed = (current_mute != last_mute)

            last_volume = current_volume
            last_mute = current_mute

            if ((volume_changed or mute_changed) and display_is_off
                    and not is_volume_key_held and not scroll_active()
                    and not shutting_down):
                # Volume or mute changed from OUTSIDE the remote (LMS, a web
                # player...) while the clock is shown: wake the display on the
                # volume screen. It counts as activity, otherwise
                # display_manager_loop would put the clock back at once.
                touch_activity()
                display_volume_info(current_volume, current_mute)

            elif ((volume_changed or last_displayed == "volume")
                    and not is_volume_key_held
                    and not scroll_active() and not display_is_off):
                display_volume_info(current_volume, current_mute)

# =====================================================================
#  LMS - Logitech Media Server
# =====================================================================


@functools.cache   # read once; a failure (exception) is not cached
def detect_player_mac():
    """MAC of the default network interface, raw lowercase (dc:a6:32:3c:1c:21)."""
    with open("/proc/net/route") as f:
        next(f)
        iface = next(
            (cols[0] for cols in map(str.split, f)
             if len(cols) >= 8 and cols[1] == cols[7] == "00000000"),
            None,
        )
    if not iface:
        raise RuntimeError("No default network interface found")
    with open(f"/sys/class/net/{iface}/address") as f:
        return f.read().strip().lower()


def player_id():
    return LMS_PLAYER_MANUAL or detect_player_mac()


def send_lms_command(command):
    """Own socket (no shared state): safe to run in a thread. The reply is
    read until LMS closes the connection (after our "exit")."""
    try:
        mac = quote(player_id(), safe="")
        with socket.create_connection(LMS_ADDR, timeout=5) as sock:
            sock.sendall(f"{mac} {command}\r\nexit\r\n".encode("utf-8"))
            chunks = []
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                chunks.append(chunk)
            return b"".join(chunks).decode("utf-8").strip()
    except Exception as e:
        log.error("LMS command failed: %s", e)
        return None


# ---------- Bluetooth pause (AVRCP) ----------
def bt_pause():
    """Send 'pause' to the Bluetooth source (AVRCP, 'menu player' of
    bluetoothctl). Blocking (~0.2 s): run it in a thread. Harmless if no
    phone is connected or if it is already paused."""
    try:
        subprocess.run(["bluetoothctl"], input="menu player\npause\nquit\n",
                       capture_output=True, text=True, timeout=4.0)
    except Exception as e:
        log.warning("[BT] pause failed: %s", e)


# ---------- LMS <-> CamillaDSP volume bridge ----------
# Reads the values published by cdsp_poller (no direct queries), uses asyncio
# streams for the LMS connection, and ignores CamillaDSP readings that started
# before our last write (otherwise a stale reading could undo a change just
# received from LMS). Inspired by mbrennwa/camilla_LMS_volume_sync.

class LmsBridge:
    RESTORE_WINDOW_S = 0.5      # after an unmute: LMS volumes are corrected for this long
    CONNECT_TIMEOUT_S = 5
    ECHO_WINDOW_S = 3.0         # an echo of our own push is ignored for this long
    RETRY_S = 5                 # delay before reconnecting to LMS

    def __init__(self, player):
        self.pq = quote(player, safe="")
        player_re = re.escape(player)
        self._re_vol = re.compile(
            rf"{player_re} prefset server volume (-?\d+(?:\.\d+)?)$", re.I)
        self._re_mute = re.compile(
            rf"{player_re} prefset server mute ([01])$", re.I)
        self._writer = None
        self._last_err = None      # last bridge error logged (one log line per distinct error)
        self._reset()

    def _reset(self):
        self.pct = 0
        self.muted = False
        self.restore_until = 0.0   # post-unmute window deadline
        self.prev = None           # previous CamillaDSP reading (change seen twice)
        self._written_at = 0.0     # time of our last write to CamillaDSP
        self._pushed = []          # (volume, time) sent to LMS, echo not yet received

    def _say(self, message):
        log.info("[LMS sync] %s", message)

    def _send(self, cmd):
        w = self._writer
        if w is None or w.is_closing():
            raise ConnectionError("LMS connection closed")
        w.write((cmd + "\n").encode())

    def _write_volume(self, p):
        self.prev = None
        try:
            cdsp.volume.set_main_volume(pct_to_db(p))
        except Exception as e:
            self._say(f"cannot write volume to CamillaDSP: {e!r}")
        self._written_at = time.monotonic()

    def _apply_mute_to_camilla(self, new):
        try:
            cdsp.volume.set_main_mute(new)
        finally:
            self._written_at = time.monotonic()

    def _set_mute(self, new, origin, apply):
        # After an unmute, LMS may announce a wrong volume (the +/- keys restart
        # from 0/5 %), or nothing at all (click on the mute icon). The restore
        # window starts here: during it, wrong volumes announced by LMS are
        # corrected, and no volume is pushed from CamillaDSP to LMS.
        self.muted = new
        if LMS_SYNC_DEBUG:
            self._say(f"{origin} mute={new}")
        apply(new)
        self.restore_until = 0.0 if new else time.monotonic() + self.RESTORE_WINDOW_S

    def _on_lms_volume(self, p):
        if time.monotonic() < self.restore_until:
            if p != self.pct:
                self._say(f"LMS unmute: restore LMS to {self.pct}%")
                self._send(f"{self.pq} mixer volume {self.pct}")
            else:
                self.restore_until = 0.0
            return
        now = time.monotonic()
        self._pushed = [(v, t) for v, t in self._pushed if now - t < self.ECHO_WINDOW_S]
        for i, (v, _) in enumerate(self._pushed):
            if v == p:                      # echo of our own push, even a late one
                del self._pushed[:i + 1]
                return
        if p != self.pct:   # echo of our own push has p == pct
            self.pct = p
            if LMS_SYNC_DEBUG:
                self._say(f"LMS {p}% -> Camilla {pct_to_db(p):.1f} dB")
            self._write_volume(p)

    def _on_line(self, line):
        if LMS_SYNC_DEBUG and "prefset server" in line:
            self._say(f"<< {line}")
        m = self._re_mute.match(line)
        if m:
            lms_muted = m[1] == "1"
            if lms_muted != self.muted:
                self._set_mute(lms_muted, "LMS -> Camilla",
                               self._apply_mute_to_camilla)
            return
        m = self._re_vol.match(line)
        if m and not self.muted:
            self._on_lms_volume(round(abs(float(m[1]))))

    def _on_camilla_reading(self, db, cam_muted, released=False):
        if cam_muted != self.muted:
            self._set_mute(cam_muted, "Camilla -> LMS",
                           lambda m: self._send(f"{self.pq} mixer muting {int(m)}"))
        # no push while muted, just after an unmute, or while a volume key is held
        if self.muted or is_volume_key_held or time.monotonic() < self.restore_until:
            self.prev = None
            return
        p = db_to_pct(db)
        # seen on two consecutive readings, or final value of the remote
        if p != self.pct and (released or p == self.prev):
            self.pct, self.prev = p, None
            if LMS_SYNC_DEBUG:
                self._say(f"Camilla {p}% -> LMS")
            self._pushed.append((p, time.monotonic()))
            self._send(f"{self.pq} mixer volume {p}")
        else:
            self.prev = p

    async def _lms_loop(self, reader):
        while True:
            raw = await reader.readline()
            if not raw:
                raise ConnectionError("LMS closed the connection")
            self._on_line(unquote(raw.decode(errors="replace")).strip())

    async def _cam_loop(self, ev):
        while True:
            await ev.wait()
            ev.clear()
            st = vol_state
            if st.stamp <= self._written_at:
                continue   # reading started before our last write: stale
            self._on_camilla_reading(st.db, bool(st.muted), st.released)

    async def run_session(self):
        """One bridge session. Ends only by raising an exception or being cancelled."""
        self._reset()
        ev = vol_state.subscribe()
        try:
            while vol_state.db is None:
                await ev.wait()
                ev.clear()
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(*LMS_ADDR, limit=1 << 20),
                timeout=self.CONNECT_TIMEOUT_S)
            self._writer = writer
            self._say("Connected to LMS CLI")
            self._last_err = None

            # At startup, CamillaDSP wins: its values are pushed to LMS
            self.pct = db_to_pct(vol_state.db)
            self.muted = bool(vol_state.muted)
            self._send("listen 1")
            self._send(f"{self.pq} mixer volume {self.pct}")
            self._send(f"{self.pq} mixer muting {int(self.muted)}")
            self._say(f"Startup: Camilla -> LMS {self.pct}% muted={self.muted}")
            ev.clear()

            tasks = [asyncio.create_task(self._lms_loop(reader)),
                     asyncio.create_task(self._cam_loop(ev))]
            try:
                done, _ = await asyncio.wait(
                    tasks, return_when=asyncio.FIRST_COMPLETED)
                for t in done:
                    t.result()
            finally:
                for t in tasks:
                    t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            vol_state.unsubscribe(ev)
            w, self._writer = self._writer, None
            if w is not None:
                try:
                    w.close()
                except Exception:
                    pass

    async def run_forever(self):
        while True:
            try:
                await self.run_session()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                if repr(e) != self._last_err:
                    self._say(f"Bridge error: {e!r}, retrying every {self.RETRY_S}s")
                    self._last_err = repr(e)
            await asyncio.sleep(self.RETRY_S)


async def lms_bridge_task():
    """Only the player detection is retried here (no network interface yet at
    boot). The bridge restarts itself after any error (run_forever): no need for
    `supervised`."""
    player = None
    warned = False
    while player is None:
        try:
            player = player_id()
        except Exception as e:
            if not warned:
                log.warning("[LMS sync] cannot find the player (%s), retrying every %s s",
                            e, 5)
                warned = True
            await asyncio.sleep(5)

    await LmsBridge(player).run_forever()


# =====================================================================
#  POWER - relay, auto power-off, halt
# =====================================================================

auto_power_enabled = True
is_waiting_for_sound = False
shutting_down = False           # set once by shutdown_system(): freezes the display
                                # on the HALT message and disables the clock redraw


def relay_is_off():
    """True when the relay is already off: POWER SAVE done (waiting for
    sound) or relay forced OFF by the POWER key."""
    return ENABLE_AUTO_POWEROFF and (is_waiting_for_sound or not auto_power_enabled)


def toggle_power():
    global auto_power_enabled, is_waiting_for_sound

    if not auto_power_enabled or is_waiting_for_sound:
        auto_power_enabled = True
        lgpio.gpio_write(h, POWER_GPIO, lgpio.HIGH)
        log.info("[POWER] Auto mode re-armed, relay ON")
        scroll_message("POWER AUTO")
        is_waiting_for_sound = False
    else:
        auto_power_enabled = False
        lgpio.gpio_write(h, POWER_GPIO, lgpio.LOW)
        log.info("[POWER] Relay forced OFF (auto mode disengaged)")
        scroll_message("POWER OFF")


def shutdown_system():
    global shutting_down
    shutting_down = True        # freeze the display: nothing may overwrite " HALT "
    try:
        save_audio_settings(config_active)
    except Exception as e:
        log.warning("Shutdown: could not save the settings (%s)", e)
    if ENABLE_AUTO_POWEROFF:
        lgpio.gpio_write(h, POWER_GPIO, lgpio.LOW)
    release_ext_relay()
    cancel_scroll()                 # nothing may overwrite the HALT message
    show(" HALT ")
    os.system("sudo poweroff")


async def auto_poweroff():
    """Cut the relay after POWER_OFF_DELAY min of silence AND no key press,
    back on when sound returns, and halt after HALT_DELAY hours of (audio)
    silence. The halt only depends on silence, not on key presses.
    The GPIO state is tracked by auto_power_enabled / is_waiting_for_sound
    (the relay is LOW whenever one of them says it is off), so it is never
    read back."""
    global is_waiting_for_sound
    power_off_done = False
    seen_activity = last_activity

    while True:
        await asyncio.sleep(1)

        if last_activity != seen_activity:
            seen_activity = last_activity
            power_off_done = False

        if silent_now:
            if (quiet_age() >= POWER_OFF_DELAY * 60
                    and not power_off_done and not is_waiting_for_sound):
                power_off_done = True
                if auto_power_enabled:
                    lgpio.gpio_write(h, POWER_GPIO, lgpio.LOW)
                    scroll_message("POWER SAVE")
                    is_waiting_for_sound = True
                    # If the scroll was cancelled (key pressed), the user is
                    # there: do not blank.
                    finished = await wait_scroll()
                    if finished and silent_now and is_waiting_for_sound:
                        sleep_display()
                # else: relay already forced off, nothing to cut. The display
                # is blanked by display_manager_loop.

            if silence_age() >= HALT_DELAY * 3600:
                shutdown_system()
                break

        else:
            power_off_done = False
            if auto_power_enabled and is_waiting_for_sound:
                lgpio.gpio_write(h, POWER_GPIO, lgpio.HIGH)
                if not scroll_active():
                    display_volume_info()
                is_waiting_for_sound = False


# =====================================================================
#  EXT RELAY - shared helpers
# =====================================================================

ext_relay_on = False             # Known state: the GPIO is only written on a change.
                                # The input is claimed (inactive) at startup.


def _free_ext_relay():
    try:
        lgpio.gpio_free(h, EXT_RELAY_GPIO)
    except Exception:
        pass


def release_ext_relay():
    if not ENABLE_EXT_RELAY:
        return
    _free_ext_relay()
    lgpio.gpio_claim_input(h, EXT_RELAY_GPIO)


def update_ext_relay():
    """Active (GPIO to ground) if the active config belongs to group B,
    inactive (high impedance) otherwise. Called after every change of
    current_config_key."""
    global ext_relay_on
    if not ENABLE_EXT_RELAY or not current_config_key:
        return
    want = _prefix_of(current_config_key) == 'B'
    if want == ext_relay_on:
        return
    _free_ext_relay()
    if want:
        lgpio.gpio_claim_output(h, EXT_RELAY_GPIO, 0)
    else:
        lgpio.gpio_claim_input(h, EXT_RELAY_GPIO)
    ext_relay_on = want
    log.info("[EXT RELAY] %s (config %s)", "ON" if want else "OFF", current_config_key)


# =====================================================================
#  DISPLAY - TM1637 and ambient light sensor
# =====================================================================


last_displayed = None           # "volume", "tone", "presets", "loudness", "message", "clock"
blank_volume_when_mute = False
half_db_dot_blinks = False     # VOLUME_DIGITS = 3: the volume on screen ends in .5
display_is_off = False


class NullDisplay:
    """Stand-in for the TM1637 when ENABLE_DISPLAY is False: accepts every
    call and shows nothing, so the rest of the code does not have to care."""
    def encode_string(self, text):
        return bytearray(len(text))

    def encode_char(self, char):
        return 0

    def write(self, segs):
        pass

    def brightness(self, level):
        pass


def swap(segs):
    """Reorder TM1637 segments to match the physical wiring of the display.
    Always called with 6 segments."""
    segs.extend(bytearray(max(0, 6 - len(segs))))
    segs[0], segs[2] = segs[2], segs[0]
    segs[3], segs[5] = segs[5], segs[3]
    return segs


# Extra segments for characters encode_char rejects:
#   _ : segment D only. Marks a label from a FILE NAME (not a title).
#   | : segments B+C. Safety net for a non-renamed "|tv.yml" file.
_EXTRA_SEGMENTS = {
    '_': 0x08,
    '|': 0x06,
}


def encode_string_extended(tm_obj, s):
    segs = bytearray(len(s))
    for i, c in enumerate(s):
        if c in _EXTRA_SEGMENTS:
            segs[i] = _EXTRA_SEGMENTS[c]
        else:
            segs[i] = tm_obj.encode_char(c)
    return segs


def show(text):
    tm.write(swap(encode_string_extended(tm, text)))


def clear_display():
    tm.write(tm.encode_string(" " * 6))


_last_clock_str = None          # Last (text, blink phase) drawn by draw_clock(), to
                                # skip writes when nothing changed. Reset to None
                                # before the first draw after the screen has been
                                # used for something else (see sleep_display).

def _bits_segment(v):
    """3 bits on the horizontal segments of one position:
    top (A) = 4, middle (G) = 2, bottom (D) = 1."""
    return (0x01 if v & 4 else 0) | (0x40 if v & 2 else 0) | (0x08 if v & 1 else 0)


def draw_clock():
    """Clock, two modes (settings["clock_mode"]):
      "digits" : HH-MM  (dash between hours and minutes blinking at 1 Hz, no dot,
                 last position empty)
      "binary" : HH SS MM : hours and minutes in normal digits, seconds in binary
                 on the two middle positions (3 stacked bars each: top / middle /
                 bottom; left = 32 / 16 / 8, right = 4 / 2 / 1).
    Writes only when the displayed time (or the mode) changes."""
    global _last_clock_str
    mode = settings.get("clock_mode", "digits")
    t = time.time()
    now = time.localtime(t)
    dash = t % 1.0 < 0.5                # 1 Hz: on 0.5 s, off 0.5 s ("digits" dash)
    key = (mode, now.tm_hour, now.tm_min,
           now.tm_sec if mode == "binary" else dash)
    if key == _last_clock_str:
        return
    _last_clock_str = key
    if mode == "binary":
        segs = tm.encode_string(time.strftime("%H", now) + "  " + time.strftime("%M", now))
        segs[2] = _bits_segment(now.tm_sec >> 3)    # seconds, left position (32/16/8)
        segs[3] = _bits_segment(now.tm_sec & 7)     # seconds, right position (4/2/1)
    else:
        segs = tm.encode_string(time.strftime("%H", now) + " " + time.strftime("%M", now) + " ")
        if dash:
            segs[2] = 0x40              # dash (segment G) between hours and minutes, blinking
    tm.write(swap(segs))


def toggle_clock_mode():
    """OK on the clock: switch between digits and binary (remembered)."""
    global _last_clock_str
    settings["clock_mode"] = "digits" if settings.get("clock_mode") == "binary" else "binary"
    write_settings()
    _last_clock_str = None              # force the redraw
    draw_clock()


def sleep_display():
    """Called when the display should sleep (silence + no key press): shows the
    clock (HH-MM or binary) and keeps display_is_off True, so any key press still wakes
    the volume screen.
    Does nothing once the shutdown has started: the HALT message must stay."""
    global display_is_off, last_displayed, _last_clock_str
    if not ENABLE_DISPLAY or shutting_down:
        return
    display_is_off = True
    last_displayed = "clock"
    # Force the next draw_clock to redraw from scratch: the previous clock
    # string was drawn with the same encoding, but the display may have been
    # used in between (a scroll, ...). Without this reset, draw_clock would
    # skip the write and the screen would stay blank.
    _last_clock_str = None
    draw_clock()


# ---------- Scrolling messages ----------
_scroll_task = None


def scroll_active():
    """True while a scrolling message runs. Every automatic redraw of the
    volume screen must check this, otherwise it would overwrite the message."""
    return _scroll_task is not None and not _scroll_task.done()


def cancel_scroll():
    """Stop the running scroll. The end-of-scroll callback does nothing for a
    task that is no longer current, so a cancel never triggers a redraw itself."""
    global _scroll_task
    task, _scroll_task = _scroll_task, None
    if task is not None and not task.done():
        task.cancel()
        return True
    return False


async def wait_scroll():
    """True if the scroll ran to the end, False if there was none or if it
    was cancelled (a key was pressed)."""
    task = _scroll_task
    if task is None:
        return False
    if not task.done():
        await asyncio.wait({task})
    return not task.cancelled()


def return_to_screen():
    """Redraw the volume screen after a scroll. Skipped if another screen has
    been shown or the display is blanked."""
    if last_displayed == "message" and not display_is_off and not scroll_active():
        display_volume_info()


def _start_scroll(coro):
    global _scroll_task, last_displayed
    cancel_scroll()
    last_displayed = "message"
    task = _scroll_task = asyncio.create_task(coro)

    def _on_done(t):
        if t.cancelled() or t is not _scroll_task:
            return
        asyncio.get_running_loop().call_soon(return_to_screen)

    task.add_done_callback(_on_done)


async def _scroll_coro(text):
    text = " " + text + " " * 6
    for i in range(len(text) - 5):
        show(text[i:i + 6])
        await asyncio.sleep(0.35)
    await asyncio.sleep(0.6)


def scroll_message(text):
    if not ENABLE_DISPLAY:
        return
    _start_scroll(_scroll_coro(text))


# ---------- Screens ----------
def blink_on():
    """1 Hz blink phase, derived from the clock at draw time: no state to keep
    in sync, and every dot blinks in phase."""
    return int(time.monotonic()) % 2 == 0


def fmt_loudness(value):
    """3 chars right-aligned: ' --' if the Loudness filter is absent from the
    pipeline, otherwise the reference level."""
    if value is None:
        return " --"
    return f"{round(value):3}"


def _strip_accents(s):
    return "".join(
        c for c in unicodedata.normalize('NFD', s)
        if unicodedata.category(c) != 'Mn'
    )


# Characters the display can show. Everything else is removed before encoding,
# to avoid a ValueError in encode_char().
_NOT_DISPLAYABLE_RE = re.compile(r"[^ *\-0-9A-Za-z_|]")


def get_config_display_label(width=2):
    """`width`-char label (2, or 3 with VOLUME_DIGITS = 3): title if present,
    else the file name. The group prefix "_X-" is reduced to a single "_"
    ("_B-television" -> "_t"). The '|' character is a safety net for a
    non-renamed file: it shows up instead of silently displaying a shifted name."""
    title = config_active.get("title")
    if title:
        label = title.strip()
    else:
        path = vol_state.config_path or cdsp.config.file_path()
        label = os.path.splitext(os.path.basename(path))[0] if path else ""
        m = _GROUP_RE.match(label)
        if m:
            label = "_" + label[m.end():]
    label = _strip_accents(label)
    label = _NOT_DISPLAYABLE_RE.sub("", label)
    if not label:
        label = "-" * width
    return label[:width].ljust(width)


def display_volume_info(current_volume=None, is_muted=None):
    """Show the config label and the volume, right aligned.

    VOLUME_DIGITS = 4: label (2 chars), separator, volume "45" (whole dB) or
                       "45.5" (half dB: point after the units + 5).
    VOLUME_DIGITS = 3: label (3 chars), separator, volume "45" (2 chars); the
                       decimal point after the units blinks to mark the half dB
                       (-45.5).

    Indicators (blink phase shared by all), with L = label length (2 or 3):
      segs[L-1] DP  : CONF MANUAL (auto switch OFF), blinking
      segs[L] DP    : POWER auto OFF (relay forced off by the POWER key), blinking
      segs[L] Seg G : separator / minus sign, always on
      segs[L+2] DP  : decimal point of the volume (always on with 4 digits,
                      only for a half dB with 3 digits, then blinking)
      label          : blinks when the config was chosen OUTSIDE this script
    """
    global blank_volume_when_mute, last_displayed, display_is_off, half_db_dot_blinks

    if not ENABLE_DISPLAY:
        return

    if current_volume is None:
        current_volume = vol_state.db
        if current_volume is None:
            current_volume = cdsp.volume.main_volume()

    if is_muted is None:
        is_muted = vol_state.muted
        if is_muted is None:
            is_muted = cdsp.volume.main_mute()

    label_len = 2 if VOLUME_DIGITS == 4 else 3
    config_label = get_config_display_label(label_len)
    if current_config_external and not blink_on():
        config_label = " " * label_len

    half = 0
    blank_volume_when_mute = bool(is_muted and not is_volume_key_held)
    if blank_volume_when_mute:
        digits = "-" * (VOLUME_DIGITS - 1)
    else:
        # Nearest 0.5 dB, limited to 99.5 (only 2 integer digits)
        halves = min(int(abs(current_volume) * 2 + 0.5), 199)
        whole, half = divmod(halves, 2)
        digits = f"{whole:02d}" + (("5" if half else " ") if VOLUME_DIGITS == 4 else "")
    volume_str = f"{config_label} {digits}"

    segs = encode_string_extended(tm, volume_str)

    # Decimal point after the units: fixed with 4 digits; with 3 digits it marks
    # a half dB, blinking. `half` stays 0 while the volume is blanked (mute).
    half_db_dot_blinks = VOLUME_DIGITS == 3 and bool(half)
    if ((VOLUME_DIGITS == 4 and half)
            or (half_db_dot_blinks and blink_on())):
        segs[label_len + 2] |= 0x80

    # Seg G on the separator: minus sign, always on.
    segs[label_len] |= 0x40

    # DP on the separator: POWER auto OFF (relay forced off by the POWER key), blinking.
    if ENABLE_AUTO_POWEROFF and not auto_power_enabled and blink_on():
        segs[label_len] |= 0x80

    # DP on the last label character: CONF MANUAL (auto switch OFF), blinking.
    if ENABLE_AUTO_SWITCH and not auto_switch_enabled and blink_on():
        segs[label_len - 1] |= 0x80

    tm.write(swap(segs))
    last_displayed = "volume"
    display_is_off = False


def _tone_segments(bass, treble):
    """Tone screen, 6 positions, according to TONE_STYLE:
      "bars"    : B | |bass| | bass sign | treble sign | |treble| | T
                  The sign is a bar: low (segment D) if negative, middle
                  (segment G) if zero, top (segment A) if positive.
      "classic" : B | bass sign | |bass| | treble sign | |treble| | T
                  The sign is a minus (segment G) if negative, blank otherwise.
    A decimal point on a digit marks an extra half unit (from 0.25 up: the web
    circle works in quarters, which are shown approximately)."""
    classic = TONE_STYLE == "classic"
    segs = bytearray(6)
    segs[0] = tm.encode_char('B')
    segs[5] = tm.encode_char('T')
    # (digit position, sign position, gain)
    bass_pos = (2, 1) if classic else (1, 2)
    for digit_pos, sign_pos, value in ((*bass_pos, bass), (4, 3, treble)):
        mag = abs(value)
        whole = int(mag)
        segs[digit_pos] = tm.encode_char(str(whole))
        if (mag - whole) >= 0.25:
            segs[digit_pos] |= 0x80
        if classic:
            segs[sign_pos] = 0x40 if value < -1e-9 else 0x00    # minus or blank
        elif value < -1e-9:
            segs[sign_pos] = 0x08       # segment D: low bar
        elif value > 1e-9:
            segs[sign_pos] = 0x01       # segment A: top bar
        else:
            segs[sign_pos] = 0x40       # segment G: middle bar
    return segs


def display_tone_info():
    """Tone screen (see _tone_segments), or 'B----T' if the three tone filters
    are not ready."""
    global last_displayed
    p = get_all_tone_params()

    if p['bass'] is None or p['treble'] is None:
        show("B----T")
    else:
        tm.write(swap(_tone_segments(p['bass'], p['treble'])))
    last_displayed = "tone"


def display_presets_info():
    """Presets screen: name of the preset matching the real gains, or 'User'."""
    global last_displayed
    name = active_tone_preset() if get_tone_gains() is not None else None
    # Name without accents / non-displayable characters, truncated to 6 (swap() pads)
    show("User" if name is None else _NOT_DISPLAYABLE_RE.sub("", _strip_accents(name))[:6])
    last_displayed = "presets"


def display_current_tone_screen():
    """Tone or presets screen, whichever was chosen last (settings.json)."""
    if settings.get("tone_screen") == "presets":
        display_presets_info()
    else:
        display_tone_info()


def toggle_tone_screen():
    """Long OK on the tone / presets screen: switch between the two. The choice
    is remembered in settings.json."""
    settings["tone_screen"] = "tone" if settings.get("tone_screen") == "presets" else "presets"
    write_settings()
    display_current_tone_screen()


def show_screen(draw):
    """Show a screen on request of the web page: wake the display first, and
    leave a scrolling message alone."""
    if ENABLE_DISPLAY and not scroll_active():
        if display_is_off:
            display_volume_info()
        draw()


def return_to_volume_screen():
    """The web page was closed: leave the tone / presets / loudness screen it was
    driving. Anything else on the display (volume, clock, message) is left alone."""
    if (ENABLE_DISPLAY and last_displayed in ("tone", "presets", "loudness")
            and not display_is_off and not scroll_active()):
        display_volume_info()


def display_loudness_info():
    global last_displayed
    p = get_all_tone_params()
    if p['loudness_on'] is False:
        show("LDNOFF")
    else:
        lvl, comp = p['loudness'], p['loudness_comp']
        half = False
        if lvl is None:
            lvl_s = "--"
        else:
            whole, half = divmod(int(round(abs(lvl) * 2)), 2)    # level in steps of 0.5 dB
            lvl_s = f"{whole:02d}"
        if comp is None:
            comp_s = "-"
        elif comp >= LOUDNESS_COMP_MAX:
            comp_s = LOUDNESS_COMP_FULL_LABEL       # 100 %: F
        else:
            comp_s = str(clamp(round(comp / 10), 0, 9))     # tens of %: 0 .. 9 (90 %)
        # "L-25c7" / "L-22.c7" (half dB: DP after the level), "c" = compensation
        segs = encode_string_extended(tm, "L-" + lvl_s + " " + comp_s)
        segs[4] = 0x58                  # small "c" (segments D+E+G), not the capital C
        if half:
            segs[3] |= 0x80             # DP: the level ends in .5 dB
        tm.write(swap(segs))
    last_displayed = "loudness"


# ---------- Brightness (ambient light sensor) ----------
adc_buffer = b""


def adc_to_brightness(adc_value):
    """Convert an ADC reading to a display brightness, with hysteresis."""
    global last_level

    for i, threshold in enumerate(ADC_LEVELS):
        if adc_value < threshold:
            target_level = i
            break
    else:
        target_level = len(BRIGHTNESS_LEVELS) - 1

    if target_level > last_level and adc_value > ADC_LEVELS[last_level] * (1 + 0.03):
        last_level = target_level
    elif target_level < last_level and adc_value < ADC_LEVELS[target_level] * (1 - 0.03):
        last_level = target_level

    return BRIGHTNESS_LEVELS[last_level]


async def adc_reader_loop():
    """Only the most recent complete line received since the last pass is used."""
    global adc_buffer

    if ser is None:
        log.info("Ambient light sensor unavailable; using fallback brightness")
        return

    last_brightness = -1

    while True:
        if ser.in_waiting:
            adc_buffer += ser.read(ser.in_waiting)
            *lines, adc_buffer = adc_buffer.split(b"\n")
            line = next(
                (l.decode('utf-8', errors='ignore').strip()
                 for l in reversed(lines) if l.strip()),
                None,
            )
            if line:
                try:
                    adc_value = int(line)
                    brightness = adc_to_brightness(adc_value)
                    if brightness != last_brightness:
                        tm.brightness(brightness)
                        last_brightness = brightness
                        log.info("ADC = %s -> Brightness = %s", adc_value, brightness)
                except ValueError:
                    log.warning("Non-numeric input received: %s", line)

        await asyncio.sleep(1.0)


# ---------- Display housekeeping ----------
async def display_manager_loop():
    """Return to volume after SCREEN_RETURN_DELAY s, sleep after a long quiet
    period, wake when sound returns. Every delay is a timestamp comparison
    (idle_age / silence_age): none of them depends on the loop rate."""
    while True:
        if (last_displayed != "volume"
                and not scroll_active()
                and not display_is_off
                and idle_age() >= SCREEN_RETURN_DELAY):
            display_volume_info()

        if silent_now:
            # Relay still on (managed): auto_poweroff cuts it, shows POWER SAVE,
            # then blanks the display itself.
            # Relay off (or not managed): silence must have lasted
            # POWER_OFF_DELAY, then the display sleeps after POWER_OFF_DELAY
            # without key press, or after WAKE_DISPLAY_DELAY when the relay is
            # already off (key wake-up).
            if not ENABLE_AUTO_POWEROFF or relay_is_off():
                is_off = relay_is_off()
                normal_delay = POWER_OFF_DELAY * 60
                key_delay = WAKE_DISPLAY_DELAY if is_off else normal_delay
                if (not display_is_off and not scroll_active()
                        and silence_age() >= normal_delay and idle_age() >= key_delay):
                    sleep_display()
        elif display_is_off and not shutting_down:
            display_volume_info()

        await asyncio.sleep(1.0)


async def blink_loop():
    """1 s tick, aligned on the monotonic clock, that redraws the volume
    screen while an indicator (or the half dB dot) must blink. The phase
    itself comes from blink_on() at draw time. Using monotonic is fine here: nothing on screen
    depends on the wall clock, only the alternating pattern does."""
    while True:
        await asyncio.sleep(1.0 - time.monotonic() % 1.0)

        blinking = (current_config_external
                    or half_db_dot_blinks
                    or (ENABLE_AUTO_SWITCH and not auto_switch_enabled)
                    or (ENABLE_AUTO_POWEROFF and not auto_power_enabled))

        if (blinking
                and last_displayed == "volume"
                and not display_is_off
                and not scroll_active()
                and not is_volume_key_held):
            display_volume_info()


async def clock_loop():
    """Refresh the clock while the display is in clock mode.

    0.5 s tick, aligned on the wall clock, for the 1 Hz blinking dash.
    draw_clock() only writes when something changes.

    The `not shutting_down` guard prevents the clock from overwriting the
    HALT message that shutdown_system() has just displayed."""
    while True:
        await asyncio.sleep(0.5 - time.time() % 0.5)
        if (display_is_off and last_displayed == "clock"
                and not scroll_active() and not shutting_down):
            draw_clock()

# =====================================================================
#  AUTO SWITCH - automatic _A- / _B- config switching
# =====================================================================

auto_switch_enabled = True
auto_switch_ready = False


def auto_switch_active():
    """True when the automatism can run: feature enabled AND monitor_auto_switch
    found its config files. Otherwise BACK/HOMEPAGE behave as if the feature
    were off."""
    return ENABLE_AUTO_SWITCH and auto_switch_ready


def toggle_auto_switch():
    global auto_switch_enabled
    auto_switch_enabled = not auto_switch_enabled
    log.info("[AUTO SWITCH] Automatism %s", "ON" if auto_switch_enabled else "OFF")
    scroll_message("CONF AUTO" if auto_switch_enabled else "CONF MANUAL")


# Only two groups are recognised by the automatism:
#
#   _A-XX : CamillaDSP captures the loopback -> the external input is free.
#           Probed directly through ALSA (0.5 s). A reading counts when
#           rms >= SIGNAL_ON_DB AND crest (peak - rms) >= CREST_MIN_DB
#           (a steady noise floor has peak ~= rms and is ignored).
#           2 consecutive readings -> switch to _B-XX
#
#   _B-XX : CamillaDSP captures the external input -> `silent_now` is its level,
#           and the loopback is free: it is probed the same way as the
#           the external input in group A. LMS and the Bluetooth source both play
#           through it, so a signal there means one of them is playing.
#             signal on the loopback + external input silent for SILENT_TICKS cycles
#                                                         -> back to _A-XX
#             signal on the loopback while the external input plays
#                                    -> LMS is paused, Bluetooth is paused
#
# A manual group ("_C-", "_D-", ...) is only meaningful in manual mode. While
# the automatism is ON and a manual group is active, the loop probes the external input
# once and immediately switches to the automatic group matching the state.
# After an external input -> streamer return the automatism lands on A, not on the manual
# group.
#
# Automatism OFF: no probing, no switching, no pause. BACK cycles within
# the active group, HOMEPAGE cycles groups.

def _levels(data):
    """Peak and RMS in dBFS of stereo S16_LE samples. The RMS is the one of the
    LOUDEST channel, not of the channels mixed together (a steady signal with
    different levels on the two channels would otherwise pass the CREST_MIN_DB
    test as if it were audio)."""
    if not data:
        return None, None
    peak = audioop.max(data, 2)
    rms = max(audioop.rms(audioop.tomono(data, 2, 1, 0), 2),
              audioop.rms(audioop.tomono(data, 2, 0, 1), 2))
    peak_db = 20.0 * math.log10(peak / 32768) if peak > 0 else -1000.0
    rms_db = 20.0 * math.log10(rms / 32768) if rms > 0 else -1000.0
    return peak_db, rms_db


def _probe_input(device):
    """Runs in a thread (blocks ~0.5 s). Used for the external input (group A)
    and for the loopback (group B). Opens through plughw, so the rate asked
    below does not need to match what the device actually uses.
    Returns (peak_db, rms_db, None) if the input is free,
    (None, None, err) if it cannot be opened, (None, None, None) if no samples."""
    try:
        pcm = alsaaudio.PCM(
            type=alsaaudio.PCM_CAPTURE, mode=alsaaudio.PCM_NONBLOCK,
            device=device, channels=2,
            rate=48000, format=alsaaudio.PCM_FORMAT_S16_LE,
            periodsize=4096,
        )
    except Exception as e:
        return None, None, e

    chunks = []
    try:
        deadline = time.monotonic() + 0.5
        while time.monotonic() < deadline:
            length, data = pcm.read()
            if length > 0:
                chunks.append(data)
            else:
                time.sleep(0.04)    # PERF: 25 wake-ups / s instead of 100
    finally:
        pcm.close()

    peak_db, rms_db = _levels(b"".join(chunks))
    return peak_db, rms_db, None


def signal_present(peak, rms):
    """A probe reading counts as audio: samples present, not a steady noise
    floor (crest), and level above SIGNAL_ON_DB."""
    return (peak is not None and (peak - rms) >= CREST_MIN_DB
            and rms >= SIGNAL_ON_DB)


async def monitor_auto_switch():
    """See the block comment 'Only two groups are recognised...' above
    _levels."""
    global auto_switch_ready
    loop = asyncio.get_running_loop()

    LOOP_S       = 2        # base cycle period; both probes also spend ~0.5 s probing
    SILENT_TICKS = 2        # consecutive silent cycles (source playing) -> back to _A-
    RETRY_BASE_S = 5.0      # first delay after a failed switch; doubled each failure
    RETRY_MAX_S  = 60.0     # backoff ceiling

    # External input device: read from the _B-* config (the card name depends on the
    # hardware and cannot be hardcoded). The loopback is always plughw:Loopback,1,0.
    ext_files = config_files_matching(CONFIG_DIR + "_B-*")
    if not ext_files:
        log.error("[AUTO SWITCH] No '_B-*' config file found in %s", CONFIG_DIR)
        return
    try:
        data = cdsp.config.read_and_parse_file(ext_files[0])
        ext_device = ((data.get("devices") or {}).get("capture") or {}).get("device")
    except Exception as e:
        log.error("[AUTO SWITCH] Cannot read %s: %s", ext_files[0], e)
        return
    if not ext_device:
        log.error("[AUTO SWITCH] No capture device in %s", ext_files[0])
        return
    # Force plughw on the external input device too, so the probe does not depend
    # on the exact format/rate in the config.
    if ext_device.startswith("hw:"):
        ext_device = "plug" + ext_device
    log.info("[AUTO SWITCH] Capture: %s", ext_device)

    if not config_files_matching(CONFIG_DIR + "_A-*"):
        log.error("[AUTO SWITCH] No '_A-*' config file found in %s", CONFIG_DIR)
        return
    log.info("[LOOPBACK] Capture: %s", "plughw:Loopback,1,0")

    auto_switch_ready = True

    last_config_path = cdsp.config.file_path() or ""
    ext_hits = 0
    silent_ticks = 0
    switch_failures = 0
    last_err = None
    last_loop_err = None

    async def try_switch(pattern, target_prefix):
        """Switch to the requested group and check that it really happened.
        On failure: exponential backoff instead of retrying every cycle."""
        nonlocal last_config_path, switch_failures
        await change_config(pattern, cycle=False)
        last_config_path = vol_state.config_path or ""
        if _prefix_of(last_config_path) == target_prefix:
            switch_failures = 0
            await asyncio.sleep(2.0)            # let the levels settle
            return
        switch_failures += 1
        delay = min(RETRY_MAX_S, RETRY_BASE_S * 2 ** (switch_failures - 1))
        log.warning("[AUTO SWITCH] Switch to '%s' failed (#%d), retry in %g s",
                    target_prefix, switch_failures, delay)
        await asyncio.sleep(delay)

    while True:
        await asyncio.sleep(LOOP_S)

        cp = vol_state.config_path
        if cp and cp != last_config_path:
            old_prefix, new_prefix = _prefix_of(last_config_path), _prefix_of(cp)
            last_config_path = cp
            if new_prefix != old_prefix:
                log.info("[AUTO SWITCH] Config change: %s -> %s",
                         old_prefix, new_prefix)
            ext_hits = silent_ticks = 0
            await asyncio.sleep(1.0)
            continue

        if not auto_switch_enabled:
            ext_hits = silent_ticks = 0
            continue

        try:
            current_group = _prefix_of(vol_state.config_path)

            # Manual group + automatism ON: pick the right automatic group
            # right away, based on a single external input probe.
            if current_group not in ('A', 'B'):
                peak, rms, err = await loop.run_in_executor(
                    None, _probe_input, ext_device)

                if err is None and signal_present(peak, rms):
                    log.info("[AUTO SWITCH] Automatism ON, manual group %s + EXT "
                             "playing -> _B-", current_group)
                    await try_switch(CONFIG_DIR + '_B-*', 'B')
                else:
                    log.info("[AUTO SWITCH] Automatism ON, leaving manual group "
                             "%s -> _A-", current_group)
                    await try_switch(CONFIG_DIR + '_A-*', 'A')
                continue

            if current_group != 'B':
                # Group A: the external input is free -> probe it. LMS is not touched:
                # the streamer group stays active until the external input really plays.
                silent_ticks = 0
                peak, rms, err = await loop.run_in_executor(
                    None, _probe_input, ext_device)

                if err is not None:
                    if repr(err) != last_err:
                        log.warning("[AUTO SWITCH] Probe failed: %r", err)
                        last_err = repr(err)
                    ext_hits = 0
                    await asyncio.sleep(2.0)
                    continue
                last_err = None

                if PROBE_DEBUG and peak is not None:
                    log.info("[AUTO SWITCH] probe: peak=%.1f rms=%.1f crest=%.1f",
                             peak, rms, peak - rms)

                # Protections 1 and 2: no samples, steady noise floor (peak ~= rms)
                # or RMS below the level threshold -> no audio
                if not signal_present(peak, rms):
                    ext_hits = 0
                    continue

                # Protection 3: 2 consecutive readings above threshold
                ext_hits += 1
                if ext_hits >= 2:
                    log.info("[AUTO SWITCH] EXT confirmed (peak=%.1f rms=%.1f) "
                             "-> switch to _B-XX", peak, rms)
                    ext_hits = 0
                    await try_switch(CONFIG_DIR + '_B-*', 'B')

            else:
                # _B-XX: external input captured by CamillaDSP, silent_now is its level.
                # The loopback is free: a signal there means LMS or the
                # Bluetooth source is playing.
                ext_hits = 0
                peak, rms, err = await loop.run_in_executor(
                    None, _probe_input, "plughw:Loopback,1,0")

                if err is not None:
                    if repr(err) != last_loop_err:
                        log.warning("[LOOPBACK] Probe failed: %r", err)
                        last_loop_err = repr(err)
                    silent_ticks = 0
                    await asyncio.sleep(2.0)
                    continue
                last_loop_err = None

                if PROBE_DEBUG and peak is not None:
                    log.info("[LOOPBACK] probe: peak=%.1f rms=%.1f crest=%.1f",
                             peak, rms, peak - rms)

                source_playing = signal_present(peak, rms)

                if source_playing and silent_now:
                    # Debounce: a single silent cycle (dialogue pause, stale
                    # reading after a switch) must not send us back to _A-XX
                    silent_ticks += 1
                    if silent_ticks >= SILENT_TICKS:
                        log.info("[LOOPBACK] Source playing + external input silent "
                                 "-> switch to _A-XX")
                        silent_ticks = 0
                        await try_switch(CONFIG_DIR + '_A-*', 'A')
                        continue
                elif source_playing:
                    silent_ticks = 0
                    log.info("[EXT] Source started while the external input plays -> pause LMS + BT")
                    # "pause 1" forces the pause (a bare "pause" toggles, and
                    # would restart playback if LMS was already paused)
                    await asyncio.to_thread(send_lms_command, "pause 1")
                    await asyncio.to_thread(bt_pause)
                    await asyncio.sleep(2.0)
                else:
                    silent_ticks = 0

        except Exception as e:
            ext_hits = silent_ticks = 0
            log.warning("[AUTO SWITCH] iteration failed: %s", e)
            await asyncio.sleep(2.0)


# =====================================================================
#  REMOTE - keys
# =====================================================================


is_volume_key_held = False      # True from a volume key press until 0.5 s after release


def get_repeat_speed(volume, exponent=1.0, pivot=-25):
    """Minimum delay between two volume steps while VOL+ is held (volume in dB)."""
    min_delay = 0.01
    max_delay = 0.5

    volume = clamp(volume, -99, 0)
    t = (volume - pivot) / (0 - pivot) if volume >= pivot else 0
    delay = min_delay + (t ** exponent) * (max_delay - min_delay)

    # Delay is given per dB: scale it by the real size of the next step
    pct = db_to_pct(volume)
    step_db = pct_to_db(min(pct + 1, 100)) - pct_to_db(pct)
    return max(min_delay, delay * step_db)


def change_volume_from_key(key, current_volume):
    pct = db_to_pct(current_volume)
    delta = -1 if key == KEY_BINDINGS['VOLUMEDOWN'] else 1
    new_pct = clamp(pct + delta, 0, 100)

    if new_pct != pct:
        new_volume = pct_to_db(new_pct)
        cdsp.volume.set_main_volume(new_volume)
        vol_state.db = new_volume       # no redraw with the old value
        display_volume_info(new_volume)
        return new_volume

    return current_volume


_volume_release_task = None


def cancel_volume_release():
    global _volume_release_task
    task, _volume_release_task = _volume_release_task, None
    if task is not None and not task.done():
        task.cancel()


async def _volume_release_coro():
    """0.5 s after the release: the volume key is no longer "held", the
    volume screen is redrawn (a muted state shows "--" again)."""
    global is_volume_key_held
    await asyncio.sleep(0.5)
    is_volume_key_held = False
    try:    # final value: the LMS bridge sends it at once
        vol_state.publish(cdsp.volume.main_volume(), cdsp.volume.main_mute(),
                          released=True)
    except Exception as e:
        log.warning("Volume release: cannot read the volume (%s)", e)
    if last_displayed == "volume" and not display_is_off and not scroll_active():
        display_volume_info()


def schedule_volume_release():
    global _volume_release_task
    cancel_volume_release()
    _volume_release_task = asyncio.create_task(_volume_release_coro())


def handle_arrow_keys(key):
    """Adjust the parameters of the screen currently displayed.
      tone      : UP/DOWN = Bass ±0.5 dB, RIGHT/LEFT = Treble
                  ±0.5 dB. A gain off the key grid lands on it at the
                  first press (see tone_step). Each gain stops at ±TONE_MAX_DB
                  on its own, the other one keeps moving until it reaches its
                  limit too. (no-op if the three tone filters are not ready)
      presets   : UP / DOWN = next / previous preset (FLAT excluded, wraps
                  around). LEFT / RIGHT do nothing.
      loudness  : UP/DOWN = loudness ±step (Loudness is optional; the keys
                  do nothing while it is disabled; short ENTER enables /
                  disables it, see toggle_loudness)
      any other : opens the tone or presets screen (the one chosen last)
    """
    up, down = KEY_BINDINGS['UP'], KEY_BINDINGS['DOWN']

    if last_displayed == "loudness":
        loud_filter, loud_param = LOUDNESS_FILTER, "reference_level"
        if loudness_state(config_active):
            if key in (up, down):
                params = config_active["filters"][loud_filter]["parameters"]
                old_level = params.get(loud_param, 0)
                new_level = clamp(old_level + (LOUDNESS_STEP if key == up else -LOUDNESS_STEP),
                                  LOUDNESS_MIN, LOUDNESS_MAX)
                params[loud_param] = new_level
                sync_loudness2(config_active["filters"])
                _push_filters(LOUDNESS_FILTERS)
                if new_level != old_level:
                    log.info("[LOUDNESS] level %s", new_level)
                display_loudness_info()
            else:   # LEFT / RIGHT: compensation
                change_loudness_comp(+1 if key == KEY_BINDINGS['RIGHT'] else -1)

    elif last_displayed == "tone":
        if not tone_filters_ready(config_active):
            return
        bass_p, treble_p = tone_gain_params()
        bass_dir, treble_dir = {up: (1, 0), down: (-1, 0),
                                KEY_BINDINGS['RIGHT']: (0, 1),
                                KEY_BINDINGS['LEFT']: (0, -1)}[key]
        # Each gain is limited on its own: when one reaches its limit the other
        # keeps moving until it reaches its own.
        changed = False
        for params, direction in ((bass_p, bass_dir), (treble_p, treble_dir)):
            if direction == 0:
                continue
            old = params.get('gain', 0) or 0
            new = clamp(tone_step(old, direction), -TONE_MAX_DB, TONE_MAX_DB)
            if new != old:
                params['gain'] = new
                changed = True
        if not changed:
            return          # both gains already at their limit: nothing to send
        apply_tone_processing()
        display_tone_info()

    elif last_displayed == "presets":
        if key == up:
            cycle_preset(+1)
        elif key == down:
            cycle_preset(-1)
        # LEFT / RIGHT: nothing

    else:
        display_current_tone_screen()


def handle_enter_press(screen):
    """Short ENTER press.
    - volume screen: opens the tone or presets screen (the one chosen last),
      like the arrow keys (nothing is changed yet).
    - tone screen: bass and treble are ALL set to 0, or ALL restored to their
      previous values if they are already all at 0.
      No-op if the three tone filters are not ready.
    - presets screen: FLAT <-> previous preset (see toggle_flat_preset).
    - loudness screen: enable / disable the loudness (bypass in the pipeline)."""
    if screen == "volume":
        display_current_tone_screen()
        return
    if screen == "loudness":
        toggle_loudness()
        return
    if screen == "presets":
        toggle_flat_preset()
        return
    if screen != "tone" or not tone_filters_ready(config_active):
        return

    bass, treble = tone_gain_params()
    params = {"bass_gain": bass, "treble_gain": treble}

    if bass.get('gain', 0) == 0 and treble.get('gain', 0) == 0:
        for key, p in params.items():
            p['gain'] = prev_values[key]
        prev_values.update(dict.fromkeys(TONE_PARAMS, 0))
    else:
        for key, p in params.items():
            prev_values[key] = p.get('gain', 0)
        for p in params.values():
            p['gain'] = 0

    apply_tone_processing()
    display_tone_info()


# ---------- Remote device and key events ----------
def find_remote():
    """Return the remote input device (grabbed), or None if it is not available.
    The grab makes this script the only receiver of the remote's events
    (logind no longer sees KEY_POWER)."""
    for path in evdev.list_devices():
        try:
            device = evdev.InputDevice(path)
        except OSError:                 # device vanished between list and open
            continue
        if device.name != REMOTE_NAME:
            device.close()
            continue
        try:
            device.grab()
        except OSError as e:            # EBUSY: another process holds it / ENODEV: gone
            log.warning("Cannot grab '%s' (%s), will retry", REMOTE_NAME, e)
            device.close()
            continue
        log.info("'%s' found at %s.", REMOTE_NAME, path)
        return device
    return None


async def remote_watcher():
    while True:
        device = find_remote()
        if device is None:
            await asyncio.sleep(1)
            continue
        try:
            await remote_events(device)
        finally:
            device.close()
        log.info("Remote disconnected, waiting for it to come back...")


async def remote_events(device):
    global is_volume_key_held

    key_hold_counter = 0            # Key-repeat events of the key being held
    enter_display_at_press = None   # Screen shown when ENTER was pressed (to tell short/long apart)
    last_seek_time = 0
    last_step_time = 0              # last volume step while VOL+ is held
    home_press_time = 0.0
    home_toggled = False
    current_volume = None
    swallowed_key = None            # key that only woke the display: ignored until released
    while True:
        try:
            async for event in device.async_read_loop():
                if event.type != evdev.ecodes.EV_KEY:
                    continue

                attrib = evdev.categorize(event)
                key = attrib.keycode

                # OK while the clock is shown: switch digits / binary. The display
                # stays on the clock, and this is not counted as activity.
                if (attrib.keystate == 1 and display_is_off and last_displayed == "clock"
                        and key == KEY_BINDINGS['ENTER'] and not shutting_down):
                    toggle_clock_mode()
                    swallowed_key = key         # the release and repeats are ignored
                    continue

                # Any key event restarts every inactivity delay. Done BEFORE
                # the display-off test, so the key that wakes the display
                # counts too.
                touch_activity()

                if attrib.keystate == 1 and display_is_off:
                    display_volume_info()
                    swallowed_key = key
                    continue
                if swallowed_key is not None and key == swallowed_key:
                    if attrib.keystate == 0:
                        swallowed_key = None
                    continue

                if attrib.keystate == 1:  # Key pressed
                    key_hold_counter = 0

                    # Stop any scroll so the key's action is visible immediately.
                    # A volume key is left alone: its handler shows the volume
                    # screen first when last_displayed is not "volume".
                    if cancel_scroll() and key not in VOLUME_KEYS:
                        display_volume_info()

                    if key in VOLUME_KEYS:
                        cancel_volume_release()
                        is_volume_key_held = False   # stays so if the read below fails
                        current_volume = cdsp.volume.main_volume()
                        is_muted = cdsp.volume.main_mute()
                        is_volume_key_held = True

                        if ENABLE_DISPLAY and (last_displayed != "volume" or blank_volume_when_mute):
                            display_volume_info(current_volume, is_muted)
                        else:
                            current_volume = change_volume_from_key(key, current_volume)

                    # `in`, not `==`: evdev returns a list when a code has several names
                    elif KEY_BINDINGS['MUTE'] in key:
                        cancel_volume_release()
                        is_volume_key_held = False
                        is_muted = not cdsp.volume.main_mute()
                        cdsp.volume.set_main_mute(is_muted)
                        vol_state.muted = is_muted
                        display_volume_info(vol_state.db, is_muted)

                    elif ENABLE_DISPLAY and key in ARROW_KEYS:
                        handle_arrow_keys(key)

                    elif key == KEY_BINDINGS['BACK']:
                        # Always: cycle INSIDE the active group, whatever the
                        # auto switch mode. Fresh read on purpose: change_config
                        # re-reads file_path() itself, both must agree.
                        prefix = _prefix_of(cdsp.config.file_path())
                        await change_config(CONFIG_DIR + '_' + prefix + '-*')

                    elif key == KEY_BINDINGS['HOMEPAGE']:
                        home_toggled = False
                        if auto_switch_active():
                            home_press_time = time.monotonic()

                    elif ENABLE_DISPLAY and key == KEY_BINDINGS['ENTER']:
                        # Remember the screen shown BEFORE any change, for the
                        # action on release and on hold.
                        enter_display_at_press = last_displayed

                elif attrib.keystate == 2:  # Key held down

                    if key in VOLUME_KEYS and is_volume_key_held:
                        now = time.monotonic()
                        # Braking on the way up only
                        if (key == KEY_BINDINGS['VOLUMEDOWN']
                                or now - last_step_time >= get_repeat_speed(current_volume)):
                            current_volume = change_volume_from_key(key, current_volume)
                            last_step_time = now

                    elif key in (KEY_BINDINGS['PREVIOUSSONG'], KEY_BINDINGS['NEXTSONG']):
                        key_hold_counter += 1
                        current_time = time.monotonic()
                        if key_hold_counter >= 10 and current_time - last_seek_time >= 0.8:
                            if key == KEY_BINDINGS['NEXTSONG']:
                                cmd = "time +30"       # seconds per seek, forward
                            else:
                                cmd = "time -10"       # seconds per seek, backward
                            await asyncio.to_thread(send_lms_command, cmd)
                            last_seek_time = current_time

                    elif key == KEY_BINDINGS['PLAYPAUSE']:
                        key_hold_counter += 1
                        if key_hold_counter == 10:
                            await asyncio.to_thread(send_lms_command, "stop")

                    elif key == KEY_BINDINGS['POWER']:
                        key_hold_counter += 1
                        if ENABLE_AUTO_POWEROFF and key_hold_counter == 10:
                            toggle_power()      # scroll_message handles the return to volume
                        elif key_hold_counter == 200:
                            shutdown_system()       # saves the settings itself

                    elif key == KEY_BINDINGS['HOMEPAGE'] and auto_switch_active():
                        # Real-time measurement: independent of the repeat rate
                        if (not home_toggled
                                and time.monotonic() - home_press_time >= 1.0):
                            home_toggled = True
                            toggle_auto_switch()

                    elif key == KEY_BINDINGS['ENTER']:
                        key_hold_counter += 1
                        if key_hold_counter == 15:
                            # ENTER long:
                            #   volume          -> Loudness
                            #   loudness        -> Volume
                            #   tone / presets  -> the other one (remembered)
                            if enter_display_at_press == "volume":
                                display_loudness_info()
                            elif enter_display_at_press == "loudness":
                                display_volume_info()
                            elif enter_display_at_press in ("tone", "presets"):
                                toggle_tone_screen()

                elif attrib.keystate == 0:  # Key released

                    # HOMEPAGE short press: nothing when the automatism is ON
                    # (the automatism is active, no manual action), otherwise
                    # cycle groups.
                    if key == KEY_BINDINGS['HOMEPAGE'] and not home_toggled:
                        if not (auto_switch_active() and auto_switch_enabled):
                            await cycle_group()

                    if ENABLE_DISPLAY and key == KEY_BINDINGS['ENTER'] and key_hold_counter < 15:
                        handle_enter_press(enter_display_at_press)

                    elif key == KEY_BINDINGS['PLAYPAUSE'] and key_hold_counter < 10:
                        await asyncio.to_thread(send_lms_command, "pause")

                    elif key in (KEY_BINDINGS['PREVIOUSSONG'], KEY_BINDINGS['NEXTSONG']) \
                            and key_hold_counter < 10:
                        await asyncio.to_thread(
                            send_lms_command,
                            "playlist index -1" if key == KEY_BINDINGS['PREVIOUSSONG']
                            else "playlist index +1")

                    elif key in VOLUME_KEYS:
                        schedule_volume_release()   # flag cleared + redraw after 0.5 s

                    key_hold_counter = 0
                    last_seek_time = 0
                    last_step_time = 0

        except OSError as e:
            log.warning("Remote disconnected: %s", e)
            cancel_volume_release()
            is_volume_key_held = False      # no release event will ever come
            return

        except Exception:
            # An error while handling a key must not stop the remote (or the script)
            log.exception("Remote handler error, continuing")
            await asyncio.sleep(0.2)


# =====================================================================
#  WEB - tone circle (HTTP server running inside the asyncio loop)
#  Everything runs in the same event loop as the keys, so the tone state
#  (config_active, prev_values, display) is shared without any lock.
# =====================================================================

WEB_PAGE_PATH = os.path.join(os.path.dirname(SETTINGS_PATH), "tone_circle.html")
WEB_MAX_BODY = 4096         # bytes accepted in a request body
WEB_TIMEOUT_S = 5           # seconds allowed to receive a request

_HTTP_REASONS = {200: "OK", 400: "Bad Request", 404: "Not Found", 409: "Conflict",
                 413: "Payload Too Large", 500: "Internal Server Error"}


def get_tone_gains():
    """(bass, treble) currently applied, or None if the tone filters are not
    ready (same guard as the arrow keys)."""
    if not tone_filters_ready(config_active):
        return None
    bass_p, treble_p = tone_gain_params()
    return (bass_p.get("gain", 0) or 0, treble_p.get("gain", 0) or 0)


def set_tone_gains(bass, treble):
    """Set both tone gains directly. Same path as the arrow keys on the tone
    screen: round to the 0.25 dB grid (STEP_DB in tone_circle.html),
    apply_tone_processing() (derives freq / Q /
    compensation and pushes only the tone filters), then refresh the display.
    The gains must already be finite and within ±TONE_MAX_DB (see _clean_gains).
    Returns False if the tone filters are not available in the active config."""
    touch_activity()        # a command from the page counts like a key press
    if not tone_filters_ready(config_active):
        return False

    bass = round(bass / 0.25) * 0.25
    treble = round(treble / 0.25) * 0.25
    bass_p, treble_p = tone_gain_params()

    if (bass_p.get("gain", 0) or 0) != bass or (treble_p.get("gain", 0) or 0) != treble:
        bass_p["gain"] = bass
        treble_p["gain"] = treble
        apply_tone_processing()

    show_screen(display_current_tone_screen)      # like the arrow keys
    return True


def get_loudness_status():
    """Return current loudness state for GET /api/loudness."""
    state = loudness_state(config_active)
    ref = loudness_ref(config_active)
    comp = loudness_comp(config_active)
    default_level = clamp(
        round(((LOUDNESS_MIN + LOUDNESS_MAX) / 2) / LOUDNESS_STEP) * LOUDNESS_STEP,
        LOUDNESS_MIN,
        LOUDNESS_MAX,
    )
    return {
        "ready": state is not None,
        "switchable": loudness_switchable(config_active),
        "enabled": bool(state),
        "level": ref if ref is not None else default_level,
        "min": LOUDNESS_MIN,
        "max": LOUDNESS_MAX,
        "step": LOUDNESS_STEP,
        "comp": comp if comp is not None else LOUDNESS_COMP_MAX,
        "comp_min": LOUDNESS_COMP_MIN,
        "comp_max": LOUDNESS_COMP_MAX,
        "comp_step": LOUDNESS_COMP_STEP,
    }


def set_loudness_api(enabled=None, level=None, comp=None):
    """Apply loudness enabled state, reference level and/or compensation."""
    touch_activity()
    if loudness_state(config_active) is None:
        return False, "loudness filter is not available in the active config"

    filters = config_active.get("filters")
    loud_p = filter_params(filters, LOUDNESS_FILTER)
    old_level = loudness_ref(config_active)
    old_state = loudness_state(config_active)
    old_comp = loudness_comp(config_active)
    level_changed = False
    state_changed = False

    if level is not None:
        try:
            lvl = float(level)
        except (TypeError, ValueError):
            return False, "invalid level"
        if not math.isfinite(lvl):
            return False, "invalid level"
        lvl = clamp(round(lvl / LOUDNESS_STEP) * LOUDNESS_STEP, LOUDNESS_MIN, LOUDNESS_MAX)
        if loud_p.get("reference_level") != lvl:
            loud_p["reference_level"] = lvl
            level_changed = True
        if sync_loudness2(filters):
            level_changed = True

    if comp is not None:
        try:
            c = float(comp)
        except (TypeError, ValueError):
            return False, "invalid compensation"
        if not math.isfinite(c):
            return False, "invalid compensation"
        c = clamp(round(c / LOUDNESS_COMP_STEP) * LOUDNESS_COMP_STEP,
                  LOUDNESS_COMP_MIN, LOUDNESS_COMP_MAX)
        if set_loudness_comp(filters, c):
            level_changed = True

    if enabled is not None:
        if not isinstance(enabled, bool):
            return False, "expected boolean for enabled"
        if enabled != old_state:
            if not loudness_switchable(config_active):
                return False, "loudness step cannot be bypassed alone"
            state_changed = set_loudness_enabled(config_active, enabled)

    if not level_changed and not state_changed:
        return True, None

    try:
        if level_changed:
            _push_filters(LOUDNESS_FILTERS)
        if state_changed:
            _push_pipeline()
    except Exception as e:
        if level_changed:
            if old_level is not None:
                loud_p["reference_level"] = old_level
            sync_loudness2(filters)
            if old_comp is not None:
                set_loudness_comp(filters, old_comp)
        if state_changed:
            set_loudness_enabled(config_active, old_state)
        return False, str(e)

    if level_changed:
        log.info("[LOUDNESS] level %s, compensation %s %%",
                 loudness_ref(config_active), loudness_comp(config_active))
    if state_changed:
        log.info("[LOUDNESS] %s", "ON" if enabled else "OFF")
    save_audio_settings(config_active)

    show_screen(display_loudness_info)
    return True, None


def active_tone_preset():
    """Name of the preset that matches the tone gains in use right now, or None.
    The stored name (settings["tone_active"]) only breaks ties between presets
    that share the same values: the answer always follows the real gains, so a
    change made with the remote or with the circle never leaves a stale preset
    highlighted in the page."""
    stored = settings["tone_active"]
    gains = get_tone_gains()
    if gains is None:
        return stored               # tone filters not ready: nothing to compare
    presets = settings["tone_presets"]

    def same(name):
        item = presets[name]
        return (abs(item["bass"] - gains[0]) < 0.01
                and abs(item["treble"] - gains[1]) < 0.01)

    if stored in presets and same(stored):
        return stored
    return next((name for name in presets if same(name)), None)


FLAT_NAME = "Flat"
last_preset = None      # preset left by the short OK (memory only, not saved)


def select_preset(name):
    """Apply a preset (same path as the web page). The caller writes the settings.
    Returns False if the preset does not exist or the tone filters are not ready."""
    global last_preset
    item = settings["tone_presets"].get(name)
    if item is None:
        return False
    previous = settings["tone_active"]
    settings["tone_active"] = name          # before set_tone_gains: the redraw reads it
    if not set_tone_gains(item["bass"], item["treble"]):
        settings["tone_active"] = previous
        return False
    if name != FLAT_NAME:
        last_preset = name
    return True


def cycle_preset(direction):
    """UP / DOWN on the presets screen: next / previous preset, FLAT excluded.
    From FLAT or from manual gains: UP goes to the first preset, DOWN to the last."""
    names = [n for n in settings["tone_presets"] if n != FLAT_NAME]
    if not names:
        return
    current = active_tone_preset()
    if current in names:
        target = names[(names.index(current) + direction) % len(names)]
    else:                                   # FLAT or manual gains
        target = names[0] if direction > 0 else names[-1]
    if select_preset(target):
        write_settings()


def toggle_flat_preset():
    """Short OK on the presets screen: FLAT <-> previous preset.
    No previous preset in memory (e.g. just after a start): nothing."""
    global last_preset
    current = active_tone_preset()
    if current == FLAT_NAME:
        if last_preset in settings["tone_presets"] and select_preset(last_preset):
            write_settings()
        return                              # no previous preset: nothing
    if current is not None:
        last_preset = current
    if select_preset(FLAT_NAME):
        write_settings()


def _json_reply(status, obj):
    return status, "application/json", json.dumps(obj).encode("utf-8")


async def _web_route(method, path, body):
    """Returns (status, content type, payload)."""
    if method == "GET" and path in ("/", "/index.html"):
        try:
            with open(WEB_PAGE_PATH, "rb") as f:
                return 200, "text/html; charset=utf-8", f.read()
        except OSError:
            return 404, "text/plain; charset=utf-8", \
                ("Page not found: " + WEB_PAGE_PATH).encode("utf-8")

    if method == "GET" and path == "/api/player":
        return _json_reply(200, {"mac": player_id()})

    if method == "POST" and path == "/api/close":
        # Sent by the page when its window is closed (pagehide)
        return_to_volume_screen()
        return _json_reply(200, {"ok": True})

    if path == "/api/tone-presets":
        if method == "GET":
            return _json_reply(200, {"presets": settings["tone_presets"],
                                     "active": active_tone_preset()})
        if method == "POST":
            try:
                data = json.loads(body.decode("utf-8"))
                action = data.get("action")
                presets = settings["tone_presets"]
                if action == "select":
                    name = data.get("name")
                    if name not in presets:
                        return _json_reply(404, {"ok": False, "error": "preset not found"})
                    if not select_preset(name):
                        return _json_reply(409, {"ok": False, "error": "tone filters are not available in the active config"})
                elif action == "save":
                    name = str(data.get("name", "")).strip()[:32]
                    if not name:
                        return _json_reply(400, {"ok": False, "error": "a preset name is required"})
                    if name in presets:
                        return _json_reply(409, {"ok": False, "error": "that preset already exists"})
                    gains = get_tone_gains()
                    if gains is None:
                        return _json_reply(409, {"ok": False, "error": "tone filters are not available"})
                    presets[name] = {"bass": round(float(gains[0]), 2), "treble": round(float(gains[1]), 2)}
                    settings["tone_active"] = name
                elif action == "update":
                    # Save the current circle position into an existing preset.
                    name = data.get("name")
                    if name not in presets:
                        return _json_reply(404, {"ok": False, "error": "preset not found"})
                    gains = _clean_gains(data)
                    if gains is None:
                        return _json_reply(400, {"ok": False, "error": "invalid tone values"})
                    presets[name] = {k: round(v, 2) for k, v in gains.items()}
                    settings["tone_active"] = name
                elif action == "rename":
                    old_name = data.get("old_name")
                    name = str(data.get("name", "")).strip()[:32]
                    if old_name in (FLAT_NAME, "Voice", "Clear", "Dark"):
                        return _json_reply(400, {"ok": False, "error": "built-in preset names cannot be changed"})
                    if old_name not in presets or not name:
                        return _json_reply(400, {"ok": False, "error": "invalid preset name"})
                    if name != old_name and name in presets:
                        return _json_reply(409, {"ok": False, "error": "that preset already exists"})
                    presets[name] = presets.pop(old_name)
                    if settings["tone_active"] == old_name:
                        settings["tone_active"] = name
                elif action == "delete":
                    name = data.get("name")
                    if name in (FLAT_NAME, "Voice", "Clear", "Dark"):
                        return _json_reply(400, {"ok": False, "error": "built-in presets cannot be deleted"})
                    if name not in presets:
                        return _json_reply(404, {"ok": False, "error": "preset not found"})
                    del presets[name]
                    if settings["tone_active"] == name:
                        settings["tone_active"] = FLAT_NAME
                        set_tone_gains(0, 0)
                else:
                    return _json_reply(400, {"ok": False, "error": "unknown action"})
                write_settings()
                return _json_reply(200, {"ok": True, "presets": presets,
                                         "active": active_tone_preset()})
            except (ValueError, TypeError, AttributeError):
                return _json_reply(400, {"ok": False, "error": "invalid request"})

    if path == "/api/tone":
        if method == "GET":
            gains = get_tone_gains()
            return _json_reply(200, {"ready": gains is not None,
                                     "bass": gains[0] if gains else 0,
                                     "treble": gains[1] if gains else 0})
        if method == "POST":
            try:
                gains = _clean_gains(json.loads(body.decode("utf-8")))
            except ValueError:
                gains = None
            if gains is None:
                return _json_reply(400, {"ok": False, "error": "expected {\"bass\": dB, \"treble\": dB}"})
            if not set_tone_gains(gains["bass"], gains["treble"]):
                return _json_reply(409, {"ok": False,
                                         "error": "tone filters are not available in the active config"})
            gains = get_tone_gains()
            return _json_reply(200, {"ok": True, "bass": gains[0], "treble": gains[1]})

    if path == "/api/loudness":
        if method == "GET":
            return _json_reply(200, get_loudness_status())
        if method == "POST":
            try:
                data = json.loads(body.decode("utf-8"))
                if not isinstance(data, dict):
                    raise ValueError("not an object")
            except (ValueError, TypeError):
                return _json_reply(400, {"ok": False, "error": "invalid JSON body"})
            ok, err = set_loudness_api(
                enabled=data.get("enabled") if "enabled" in data else None,
                level=data.get("level") if "level" in data else None,
                comp=data.get("comp") if "comp" in data else None,
            )
            if not ok:
                status = 409 if "not available" in (err or "") or "cannot be bypassed" in (err or "") else 400
                return _json_reply(status, {"ok": False, "error": err})
            return _json_reply(200, {"ok": True, **get_loudness_status()})

    return _json_reply(404, {"ok": False, "error": "not found"})


async def _web_client(reader, writer):
    status, ctype, payload = _json_reply(400, {"ok": False, "error": "bad request"})
    try:
        request_line = await asyncio.wait_for(reader.readline(), WEB_TIMEOUT_S)
        parts = request_line.decode("latin-1").split()
        if len(parts) >= 2:
            method, target = parts[0].upper(), parts[1]
            length = 0
            while True:
                header = await asyncio.wait_for(reader.readline(), WEB_TIMEOUT_S)
                if header in (b"\r\n", b"\n", b""):
                    break
                name, _, value = header.decode("latin-1").partition(":")
                if name.strip().lower() == "content-length":
                    length = int(value.strip() or 0)
            if length < 0 or length > WEB_MAX_BODY:
                status, ctype, payload = _json_reply(413, {"ok": False, "error": "body too large"})
            else:
                body = (await asyncio.wait_for(reader.readexactly(length), WEB_TIMEOUT_S)
                        if length else b"")
                status, ctype, payload = await _web_route(method, target.split("?", 1)[0], body)
    except (asyncio.TimeoutError, asyncio.IncompleteReadError, ConnectionError, ValueError):
        pass                    # incomplete or invalid request: the 400 above is sent
    except Exception:
        log.exception("[WEB] Request failed")
        status, ctype, payload = _json_reply(500, {"ok": False, "error": "internal error"})

    try:
        head = (f"HTTP/1.1 {status} {_HTTP_REASONS.get(status, 'Error')}\r\n"
                f"Content-Type: {ctype}\r\n"
                f"Content-Length: {len(payload)}\r\n"
                "Access-Control-Allow-Origin: *\r\n"
                "Cache-Control: no-store\r\n"
                "Connection: close\r\n\r\n")
        writer.write(head.encode("latin-1") + payload)
        await writer.drain()
    except ConnectionError:
        pass
    finally:
        try:
            writer.close()
        except Exception:
            pass


async def web_server_task():
    """Started by main(). If the port is taken, log it once and stop (no restart loop)."""
    try:
        server = await asyncio.start_server(_web_client, "0.0.0.0", WEB_PORT)
    except OSError as e:
        log.error("[WEB] Cannot listen on port %s: %s", WEB_PORT, e)
        return
    log.info("[WEB] Listening on port %s", WEB_PORT)
    async with server:
        await server.serve_forever()


# =====================================================================
#  STARTUP - serial, CamillaDSP, GPIO, display, settings (do not reorder)
# =====================================================================

ser = None
adc_value_init = 1500   # fallback if the sensor is absent (or the display is disabled)

if ENABLE_DISPLAY:
    try:
        ser = serial.Serial("/dev/serial0", 115200, timeout=1)
        try:
            adc_value_init = int(ser.readline().decode().strip())
        except ValueError:
            pass
        ser.timeout = 0
    except serial.SerialException as e:
        log.warning("Ambient light sensor unavailable: %s", e)

last_level = next(
    (i for i, t in enumerate(ADC_LEVELS) if adc_value_init < t),
    len(BRIGHTNESS_LEVELS) - 1,
)

cdsp = CamillaClient(*CAMILLA_ADDR)

# Wait for CamillaDSP instead of crashing if it is not up yet. bootlocal.sh
# launches us in the background, so this loop never blocks the boot.
while True:
    try:
        cdsp.connect()
        cdsp.general.reload()
        break
    except Exception as e:
        log.warning("CamillaDSP not reachable (%s), waiting %g s",
                    e, 2.0)
        time.sleep(2.0)

config_active = cdsp.config.active() or {}

h = None
if USE_GPIO:
    h = lgpio.gpiochip_open(0)
    if ENABLE_EXT_RELAY:
        lgpio.gpio_claim_input(h, EXT_RELAY_GPIO)    # inactive from the start (ext_relay_on = False)
    if ENABLE_AUTO_POWEROFF:
        lgpio.gpio_claim_output(h, POWER_GPIO, 0)   # LOW first: no LOW -> HIGH glitch
        time.sleep(1)                   # Keep the relay off so ampli can re-arm
        lgpio.gpio_write(h, POWER_GPIO, 1)

tm = TM1637(clk=CLK, dio=DIO) if ENABLE_DISPLAY else NullDisplay()
clear_display()
tm.brightness(BRIGHTNESS_LEVELS[last_level])
settings = load_settings()
load_prev_values()
if TONE_ACTIVE:
    init_tone()

if ENABLE_EXT_RELAY:
    if current_config_key is None:          # init_tone did not run (TONE_ACTIVE False)
        _p = cdsp.config.file_path()
        if _p:
            current_config_key = config_key(_p)
    update_ext_relay()


# =====================================================================
#  SHUTDOWN / MAIN
# =====================================================================

def exit_gracefully(signum, frame):
    try:
        save_audio_settings(config_active)
        if ENABLE_AUTO_POWEROFF:
            lgpio.gpio_write(h, POWER_GPIO, lgpio.LOW)
            time.sleep(0.5)
        release_ext_relay()
        if h is not None:
            lgpio.gpiochip_close(h)
        log.info("Gracefully shutting down the service...")
        sys.exit(0)
    except Exception as e:
        log.error("Error during cleanup: %s", e)
        sys.exit(1)


signal.signal(signal.SIGINT, exit_gracefully)
signal.signal(signal.SIGTERM, exit_gracefully)


async def main():
    if ENABLE_DISPLAY:
        display_volume_info()

    tasks = []

    def spawn(name, factory):
        tasks.append(asyncio.create_task(supervised(name, factory)))

    spawn("cdsp-poller", cdsp_poller)
    if ENABLE_AUTO_POWEROFF or ENABLE_DISPLAY or ENABLE_AUTO_SWITCH:
        spawn("silence", silence_monitor)
    if ENABLE_AUTO_POWEROFF:
        spawn("auto-poweroff", auto_poweroff)
    if ENABLE_DISPLAY:
        spawn("display", display_manager_loop)
        spawn("adc", adc_reader_loop)
        spawn("blink", blink_loop)
        spawn("clock", clock_loop)
    if ENABLE_DISPLAY or ENABLE_REMOTE or ENABLE_AUTO_SWITCH or ENABLE_EXT_RELAY or ENABLE_WEB:
        # Redraws and resyncs config_active after an external change (also
        # keeps the EXT relay in step with an external config change)
        spawn("volume-watcher", volume_watcher_loop)
    if ENABLE_LMS_SYNC:
        tasks.append(asyncio.create_task(lms_bridge_task()))
    if ENABLE_AUTO_SWITCH:
        spawn("auto-switch", monitor_auto_switch)
    if ENABLE_WEB:
        spawn("web", web_server_task)
    if ENABLE_REMOTE:
        spawn("remote", remote_watcher)

    await asyncio.gather(*tasks)


# Everything above (serial, CamillaDSP, GPIO) already ran at import time:
# this script is meant to be run directly, not imported.
asyncio.run(main())
