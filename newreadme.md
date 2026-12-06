# LyBriCa

**Tone circle, LMS volume bridge, remote, display and automatic source switching for piCorePlayer + CamillaDSP.**

LyBriCa is a single Python daemon (`lybrica.py`) that runs next to CamillaDSP 5 on a Raspberry Pi running piCorePlayer (Debian is also supported). It turns a Squeezelite / CamillaDSP streamer into a complete hi-fi preamp: a web tone control, a two-way volume bridge with Logitech Media Server, a remote control, a 6-digit display, automatic switching between streamer and external input, and power management.

Every feature is a block that can be switched on or off at the top of the script (`ENABLE_*`). A disabled block is never started and its hardware libraries are not even imported.

> LyBriCa is not affiliated with, endorsed by or sponsored by Bang & Olufsen.

---

## 1. Tone circle (web interface)

A web page served by LyBriCa itself (port `5010`, inside the same asyncio loop as everything else) lets you set Bass and Treble with a single circular control, and also drives the loudness.

Open it at `http://<address of the Pi>:5010/`, or from the button that the installer adds to Material Skin (`custom.js`).
<img width="1201" height="877" alt="image" src="https://github.com/user-attachments/assets/bd69a93f-1c4e-4fa4-9766-a39017949d27" />

### How it works

You move one point on a circle. Its position gives two gains, **Bass** and **Treble**, each within ±6 dB (0.25 dB steps on the page, 0.5 dB steps with the remote arrows). LyBriCa derives all the DSP parameters from those two numbers by blending between two anchors:

| Direction on the circle | Behaviour |
|---|---|
| **North / South** (bass = -treble) | *Tilt*: the two filters form a see-saw (Q = 0.35, pivot around 620 Hz). Energy is redistributed, perceived level is unchanged, no compensation. |
| **East / West** (bass = treble) | Classic *shelving* tone control (frequencies and Q of the chosen profile). The filters add up to a global boost or cut, fully compensated. |
| **In between** | Smooth logarithmic interpolation of frequencies and Q according to the angular distance to the N/S axis. |

<img width="1900" height="650" alt="image" src="https://github.com/user-attachments/assets/a56270eb-d878-4814-9158-e11d245cf588" />


The gain compensation (`L_Compensation`) is `-0.25 × (bass + treble)`: zero on the N/S axis, full on the E/W axis, so the perceived loudness stays roughly constant.

Two profiles are available (`TONE_PROFILE` in the script, restart required):

- `def`: 110 Hz / 3500 Hz, Q 0.7 / 0.7
- `alt`: 85 Hz / 6500 Hz, Q 0.9 / 0.7

Changes are pushed to CamillaDSP with a `PatchConfig` of only the affected filters (no config reload, no audio interruption). The same code path is used by the remote arrow keys, so the display, the page and the remote always agree.

### Presets

Built-in presets: **Neutral** (0 / 0), **Voice** (-2 / 0), **Clear** (-2 / +2), **Dark** (0 / -2). You can save, update, rename and delete your own presets (built-ins cannot be renamed or deleted). The highlighted preset always follows the real gains, so a change made with the remote never leaves a stale preset selected.

### Loudness

The page also controls the loudness filter: enable / disable (the pipeline step is bypassed) and reference level from -50 to -10 dB in 5 dB steps.

### Per-config memory

Tone and loudness are saved per CamillaDSP config in `settings.json` and restored when the config is selected again. Inside a group the values follow you from config to config; they are never copied between groups. A config chosen outside LyBriCa (CamillaGUI, another client) is left alone.

### HTTP API

| Method | Path | Body | Purpose |
|---|---|---|---|
| GET | `/api/tone` | | `{ready, bass, treble}` |
| POST | `/api/tone` | `{"bass": dB, "treble": dB}` | Set both gains |
| GET | `/api/tone-presets` | | Presets and active one |
| POST | `/api/tone-presets` | `{"action": "select\|save\|update\|rename\|delete", ...}` | Manage presets |
| GET | `/api/loudness` | | Loudness state, level, range |
| POST | `/api/loudness` | `{"enabled": bool, "level": dB}` | Set loudness |
| GET | `/api/player` | | LMS player MAC |
| POST | `/api/close` | | The page was closed: display returns to the volume screen |

### Requirements in the CamillaDSP config

The tone needs these filters, **defined and used by the pipeline**: `L_Bass` (Lowshelf Biquad), `L_Treble` (Highshelf Biquad), `L_Compensation` (Gain). The loudness needs `L_Loudness` in its own pipeline step(s). The installer writes configs that already contain all of them. If one is missing, the display shows `B----T` and no tone operation is performed.

---

## 2. LMS <-> CamillaDSP volume bridge

CamillaDSP does the volume, Logitech Media Server (LMS) shows it. The bridge keeps both in sync in both directions: change the volume in the Material Skin / a phone app / the remote, and the other side follows, including mute.

### How it works

- Talks to the LMS CLI (`127.0.0.1:9090`) with asyncio streams, using `listen 1` to receive notifications.
- The player is detected automatically (MAC of the default network interface, as Squeezelite announces it). Set `LMS_PLAYER_MANUAL` if auto-detection picks the wrong interface.
- At startup **CamillaDSP wins**: its volume and mute are pushed to LMS.
- Reads the values published by a single CamillaDSP poller (no extra queries) and ignores readings that started before the bridge's own last write, so a stale reading can never undo a change that just arrived from LMS.
- A CamillaDSP change is forwarded only when seen on two consecutive readings (debounce).
- After an unmute, LMS may announce a wrong volume (the +/- keys restart from 0 or 5 %): during a short restore window (0.5 s) wrong values are corrected back.
- The connection is retried every 5 s; the task is supervised and restarted if it ever crashes.

Inspired by [mbrennwa/camilla_LMS_volume_sync](https://github.com/mbrennwa/camilla_LMS_volume_sync).

### Volume curve

Level 0 to 100 maps to dB following the gain LMS sends to Squeezelite:

- from level 25 up: **0.5 dB per level**, up to 0 dB (level 100)
- below 25: 1.5 dB per level, from -74 dB to -38 dB

The curve is strictly increasing, so the conversion back is exact.

Disable with `ENABLE_LMS_SYNC = False`. The LMS CLI is still used by the remote keys (play / pause / seek) and by the automatic switch.

---

## 3. Everything else

### Remote control

Reads a Bluetooth LE HID remote (name `pCP BLE HID Keyboard` on piCorePlayer, `HID Remote01 Keyboard` on Debian). Key names are configurable in `KEY_BINDINGS`.

| Key | Action |
|---|---|
| Volume up / down | Volume (hold to repeat) |
| Mute | Mute |
| Play/Pause | Pause (short) / stop (long), LMS |
| Previous / Next | Previous / next track (short), rewind / fast-forward (long) |
| Up / Down | Tone screen: Bass ±0.5 dB. Loudness screen: level ±5 dB |
| Left / Right | Tone screen: Treble ∓/± 0.5 dB |
| Enter | Short: volume → tone screen; tone: reset / restore; loudness: enable / disable. Long: volume or tone → loudness, loudness → volume |
| Back | Cycle through the configs of the active group |
| Homepage | Cycle groups; long press (1 s) enables / disables the automatism |
| Power | Long: toggle the power relay. Very long: shut the Pi down |

### Display (TM1637 + ambient light sensor)

6-digit display showing the config label and the volume (with a half-dB dot). Indicators: blinking dot for manual mode, blinking dot when the relay is forced off, blinking label when the config was chosen outside LyBriCa. Brightness follows an ambient light sensor read over the serial port. Tone screen (`B 2+-1 T` style), loudness screen, scrolling messages (`POWER SAVE`, `CONF AUTO`...). After silence the display shows the time (`HHh MM`); any key press brings the volume screen back. Set the system time zone in the pCP web interface.

### Config groups and automatic source switching

CamillaDSP configs are YAML files named `_X-name.yml` in the configs folder. The letter is the **group**.

- **Group A** (`_A-*`): the streamer (Squeezelite / Bluetooth through the ALSA loopback).
- **Group B** (`_B-*`): an external input (TOSLINK, S/PDIF, line-in: any ALSA capture device).

With the automatism on:

- in group A, audio detected on the external input (2 consecutive probes) → switch to B;
- in group B, signal on the loopback while the external input is silent → back to A;
- in group B, signal on the loopback while the external input plays → LMS and Bluetooth are paused.

The detection uses a level threshold (`SIGNAL_ON_DB`) and a crest-factor test, so a steady noise floor is not taken for audio. Other groups (`_C-`, `_D-`...) are for manual use; while the automatism is on, they are replaced by A or B.

### Power management

- A relay on `POWER_GPIO` (default 4) is cut after `POWER_OFF_DELAY` minutes of silence with no key press, and comes back when sound returns.
- The Pi shuts down after `HALT_DELAY` hours (default 48) of continuous silence.
- A second relay on `EXT_RELAY_GPIO` (default 12) follows group B: active as long as a `_B-*` config is active.

### Robustness

- Waits for CamillaDSP at boot and reconnects (re-applying saved settings) if it restarts.
- Each task is supervised and restarted on crash.
- External config changes (CamillaGUI) are detected and respected.
- `settings.json` is written atomically.

---

## Installation (piCorePlayer)

Download `install_lybrica_full_pcp.sh` and run it over SSH as user `tc` (not root):

```sh
sh install_lybrica_full_pcp.sh
```

An interactive menu offers three independent phases, or all of them in order:

1. **CamillaDSP 5 + CamillaGUI**: installs the `CDSPpiCore.tcz` extension, writes `_A-loopback.yml` and `_B-External.yml`, configures Squeezelite for the loopback (web interface on port 5005).
2. **LyBriCa**: installs `lybrica.tcz`, patches the BLE HID bridge of `pcp-bt.tcz`, installs the Material Skin `custom.js` and the tone circle page, and registers the launcher as `USER_COMMAND_2`.
3. **ESP32C3 power button** (optional hardware): `config.txt` GPIO lines and `shutdown-monitor.tcz`.

Reboot at the end: `pcp reboot`.

### Daemon commands

```
lybrica help | start | restart | stop | status | log [N] | reset
```

To customize the script: `lybrica reset` creates the editable `/home/tc/lybrica-mod.py`, edit it, then `sudo lybrica restart` and `pcp bu` to make it persistent.

Logs: `/home/tc/lybrica.log` and `/home/tc/pcp_startup.log`.

---

## Hardware used

Raspberry Pi, a DAC, optional external input capture card, TM1637 6-digit display on GPIO 23 / 24, an ambient light sensor on the serial port, a BLE HID remote, and optionally a power relay (GPIO 4), an external-input relay (GPIO 12) and an ESP32C3 power button.

## Configuration

All user settings are at the top of `lybrica.py`: the `ENABLE_*` switches, GPIO pins, delays, silence thresholds, key bindings, tone profile.

## Credits and license

Copyright (c) 2026 Domenico GUERRA.

- The circular tone control logic is adapted from [Beocreate 2](https://github.com/bang-olufsen/create), Copyright (c) 2018 Bang & Olufsen a/s, MIT License.
- The installer is adapted from [piCoreCDSP](https://github.com/JWahle/piCoreCDSP), Copyright (c) 2023 Johannes Wahle, MIT License.
- The volume bridge is inspired by [camilla_LMS_volume_sync](https://github.com/mbrennwa/camilla_LMS_volume_sync).
- Built on [CamillaDSP](https://github.com/HEnquist/camilladsp) by Henrik Enquist.
