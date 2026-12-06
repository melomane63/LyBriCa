# LyBriCa

**Tone circle CamillaDSP and volume bridge with LMS , bluetooth remote, display , power trigger management and automatic source switching for piCorePlayer + CamillaDSP.**

LyBriCa is a single Python daemon (`lybrica.py`) that runs next to CamillaDSP 5 on a Raspberry Pi running piCorePlayer (Debian is also supported). It turns a Squeezelite / CamillaDSP streamer into a complete hi-fi preamp: a web tone control, a two-way volume bridge with Logitech Media Server, a remote control, a 6-digit display, automatic switching between streamer and external input, and power management.

Every feature is a block that can be switched on or off at the top of the script (`ENABLE_*`). A disabled block is never started and its hardware libraries are not even imported.

> LyBriCa is not affiliated with, endorsed by or sponsored by Bang & Olufsen.

---

## 1. Tone circle (web interface)

A web page served by LyBriCa itself lets you set Bass and Treble with a single circular control, and also drives the loudness.

Open it at `http://<address of the Pi>:5010/`, or from the button that the installer adds to Material Skin.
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

Tone and loudness are saved per CamillaDSP group config in `settings.json` and restored when the config is selected again. Inside a group the values follow you from config to config; they are never copied between groups. A config chosen outside LyBriCa (CamillaGUI, another client) is left alone.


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

### Requirements

Set the player volume to **fixed 100%**, and in Material Skin allow volume control for fixed-volume players.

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
| Left / Right | Tone screen: Treble −/+ 0.5 dB |
| Enter | Short: volume → tone screen; tone: reset / restore; loudness: enable / disable. Long: volume or tone → loudness, loudness → volume |
| Back | Cycle through the configs of the active group |
| Homepage | Short: cycle groups (only while the automatism is off). Long (1 s): enable / disable the automatism |
| Power | Long: toggle the power relay. Very long: shut the Pi down |

With the optional ESP32-C3 board (see [section 4](#4-esp32-c3-power-button-optional-hardware)), any key of the same remote also wakes the Pi when it is off.

### Display (TM1637 + ambient light sensor)

6-digit display showing the config label and the volume (with a half-dB dot). Indicators: blinking dot for manual mode, blinking dot when the relay is forced off, blinking label when the config was chosen outside LyBriCa. Brightness follows an ambient light sensor (LDR on the ESP32-C3, sent over the serial port, see [section 4](#4-esp32-c3-power-button-optional-hardware)). Tone screen (`B 2+-1 T` style), loudness screen, scrolling messages (`POWER SAVE`, `CONF AUTO`...). After silence the display shows the time (`HHh MM`); any key press brings the volume screen back. Set the system time zone in the pCP web interface.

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

- The power relay on `POWER_GPIO` (default 4, it feeds the amplifier) is cut after `POWER_OFF_DELAY` minutes of silence with no key press, and comes back when sound returns. The Power key (long press) forces it off or re-arms the automatic mode.
- The Pi shuts down (`sudo poweroff`) after `HALT_DELAY` hours (default 48) of continuous silence. Key presses do not delay this.
- `EXT_RELAY_GPIO` (default 12) is the input of an optocoupler relay board that follows group B: the pin is pulled to ground (relay active) as long as a `_B-*` config is active, and left in high impedance otherwise. To avoid a pulse while the Pi boots, add `gpio=12=ip,np` to `config.txt`.

Not to be confused with the relay of the optional ESP32-C3 board (section 4), which powers the Pi itself.

### Robustness

- Waits for CamillaDSP at boot and reconnects (re-applying saved settings) if it restarts.
- Each task is supervised and restarted on crash.
- External config changes (CamillaGUI) are detected and respected.
- `settings.json` is written atomically.

---

## 4. ESP32-C3 power button (optional hardware)

A small ESP32-C3 stays powered all the time and acts as the "standby brain" of the system. It turns the Raspberry Pi on and off, and forwards the ambient light level to LyBriCa. The firmware is written with ESP-IDF, based on Espressif's `esp_hid_host` example.

### What it does

- **Wakes the Pi from the BLE remote.** The ESP32 connects to the same BLE HID remote as the Pi. While the Pi is off, **any key** on the remote closes the power relay (GPIO5) and the Pi boots.
- **Wakes the Pi from a physical button** (GPIO7) with the same effect.
- **Hands the remote over to the Pi.** Once the relay is closed, the ESP32 shuts its Bluetooth controller down, because a BLE remote can only be connected to one host. The Pi then takes over the remote.
- **Requests a clean shutdown.** While the Pi is on, a press of the button raises GPIO10, which the Pi sees as a shutdown request (handled by `shutdown-monitor.tcz`).
- **Cuts the power after the shutdown.** The ESP32 watches a "power good" signal from the Pi on GPIO6. When the Pi has really stopped, the relay is opened and the ESP32 returns to standby, ready to wake the Pi again.
- **Sends the ambient light** (LDR on GPIO0) over a serial line to the Pi, used by the display to adjust its brightness.

### Pins

| ESP32-C3 pin | Direction | Function |
|---|---|---|
| GPIO0 | analog in | LDR (ambient light), 12 bit, 0-3.3 V range |
| GPIO5 | out | Relay that powers the Pi |
| GPIO6 | in (pull-down) | "Power good" from the Pi: high = Pi running, low = Pi off |
| GPIO7 | in (pull-up) | Push button to ground (active low) |
| GPIO8 | out | Status LED (inverted logic: low = on) |
| GPIO10 | out | Shutdown request to the Pi (high = request) |
| GPIO21 | UART TX | Light level to the Pi (115200 baud, 8N1) |

All signals are 3.3 V logic. The ESP32 and the Pi must share a common ground.

### First pairing of the remote

1. Put the remote in advertising / pairing mode and **keep it very close** to the ESP32.
2. Reset or power-cycle the ESP32 **while holding the button** (GPIO7).
3. The ESP32 scans BLE for 5 seconds and keeps the device with the strongest signal (at least -80 dBm).
4. Its address is stored in flash (NVS, key `target_mac`) and the ESP32 restarts by itself.
5. Release the button. From now on the ESP32 reconnects to this remote automatically.

Because the strongest advertiser wins, keep other BLE devices away during pairing. To pair another remote, repeat the procedure.

### Normal operation

| Step | What happens |
|---|---|
| Standby | Relay open, ESP32 connected to the remote (LED on). If the link drops, it retries every 5 s (LED off). |
| Wake-up | Any remote key or the button closes the relay. Bluetooth is switched off on the ESP32. |
| Boot of the Pi | GPIO6 is ignored until it has stayed high for about 1 s. A low level during boot therefore never cuts the relay. |
| Running | Press the button again: GPIO10 goes high and the Pi shuts down cleanly. |
| Power off | If GPIO6 stays low for about 10 s (20 x 500 ms) after having been high, the relay opens, then the ESP32 restarts into standby. |

### Status LED

| LED | Meaning |
|---|---|
| On, steady | BLE remote connected |
| Off | Remote not connected, or Pi powered (Bluetooth off) |
| Short flash every 2 s | No remote stored in flash: degraded mode (see below) |

### Degraded mode

If no remote has been paired yet, the ESP32 still works: the physical button controls the relay and the shutdown request, only the wake-up by remote is missing.

### Light sensor over serial

Every 200 ms the ESP32 averages 20 ADC readings, smooths them with an exponential filter (alpha = 0.2) and sends the result as a line of text (for example `2315`, range 0-4095) on GPIO21. The Pi reads it on `/dev/serial0` (115200 baud), and LyBriCa maps it to the display brightness. Wire GPIO21 to the Pi RX pin. Without a sensor, LyBriCa keeps a fixed brightness.

### Building the firmware

Requirements: ESP-IDF with the `esp_hid` component (`esp_hidh`, `esp_hid_gap`), target `esp32c3`, BLE enabled in `menuconfig`.

```sh
idf.py set-target esp32c3
idf.py build flash monitor
```

---

## Installation (piCorePlayer)

Download `install_lybrica_full_pcp.sh` and run it over SSH as user `tc` (not root):

```sh
sh install_lybrica_full_pcp.sh
```

An interactive menu offers three independent phases, or all of them in order:

1. **CamillaDSP 5 + CamillaGUI**: installs the `CDSPpiCore.tcz` extension, writes `_A-loopback.yml` and `_B-External.yml`, configures Squeezelite for the loopback (web interface on port 5005).
2. **LyBriCa**: installs `lybrica.tcz`, patches the BLE HID bridge of `pcp-bt.tcz`, installs the Material Skin `custom.js` and the tone circle page, and registers the launcher as `USER_COMMAND_2`.
3. **ESP32C3 power button** (optional hardware, see [section 4](#4-esp32-c3-power-button-optional-hardware)): `config.txt` GPIO lines and `shutdown-monitor.tcz`.

Reboot at the end: `pcp reboot`.

### Daemon commands

```
lybrica help | start | restart | stop | status | log [N] | reset
```

To customize the script: `lybrica reset` creates the editable `/home/tc/lybrica-mod.py`, edit it, then `sudo lybrica restart` and `pcp bu` to make it persistent.

Logs: `/home/tc/lybrica.log` and `/home/tc/pcp_startup.log`.

---

## Hardware used

Raspberry Pi, a DAC, optional external input capture card, TM1637 6-digit display on GPIO 23 / 24, a BLE HID remote, an ambient light sensor read on the serial port (`/dev/serial0`, 115200 baud), and optionally a power relay on GPIO 4, an optocoupler relay board on GPIO 12 that follows group B, and the ESP32-C3 power button (see [section 4](#4-esp32-c3-power-button-optional-hardware)), whose LDR provides the ambient light value.

## Configuration

All user settings are at the top of `lybrica.py`: the `ENABLE_*` switches, GPIO pins, delays, silence thresholds, key bindings, tone profile.

## Credits and license

Copyright (c) 2026 Domenico GUERRA.

- The circular tone control logic is adapted from [Beocreate 2](https://github.com/bang-olufsen/create), Copyright (c) 2018 Bang & Olufsen a/s, MIT License.
- The installer is adapted from [piCoreCDSP](https://github.com/JWahle/piCoreCDSP), Copyright (c) 2023 Johannes Wahle, MIT License.
- The volume bridge is inspired by [camilla_LMS_volume_sync](https://github.com/mbrennwa/camilla_LMS_volume_sync).
- Built on [CamillaDSP](https://github.com/HEnquist/camilladsp) by Henrik Enquist.
- The ESP32-C3 firmware is based on the `esp_hid_host` example of ESP-IDF, Copyright (c) 2021 Espressif Systems (Shanghai) CO LTD, Unlicense OR CC0-1.0.
