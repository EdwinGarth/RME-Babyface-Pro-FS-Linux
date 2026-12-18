# Babyface panel

A control panel and recorder for the **RME Babyface Pro / Pro FS on Linux**, in your browser.
No installation beyond Python 3 and `alsa-utils` (`arecord`, `amixer`), which most
distributions already have.

    ./babyface.py           # opens http://localhost:8377
    ./babyface.py --demo    # simulated device: safe to explore, never touches hardware

Not affiliated with or endorsed by RME. *Babyface* and *TotalMix* are trademarks of RME.

## What it does

**Simple view** (the default) — no audio jargon
- Tells you in plain words whether both microphones are working, whether they match, and
  whether the sound is too quiet, good, or distorting.
- "Set the level for me": make your loudest sound for a few seconds and both mics are set
  to the same, sensible level.
- One slider for both mics, microphone power on/off, hear-yourself-in-headphones, and a
  switch for very loud sources.
- "All controls" switches to the full panel described below.

**Recorder**
- Space starts a recording; Space again retakes; Enter stops and keeps.
- Retaken and discarded takes go to a `discarded` folder. Nothing is ever deleted.
- 24-bit WAV from any of the 12 inputs, 44.1 to 192 kHz. Files stay playable if the
  computer crashes mid-take.
- Pre-roll: optionally include the seconds before you pressed Record.
- Meters with peak hold and clip memory on every input, and a phase-correlation meter
  for a stereo pair.
- Take list with playback, rename, peak level and clip warnings.

**Device**
- Mic gain, 48 V phantom power and pad; line gain and −10 dBV / +4 dBu sensitivity.
- Monitor mix for every output: each input and each playback stream, with level, pan
  and mute, mixed inside the Babyface with no latency. A warning appears if a microphone
  is routed to the main outputs.
- Routing overview, output levels with Dim and Mute, clock source, S/PDIF / ADAT options.
- Setups: save the whole state under a name and apply it in one click.

## The one thing to understand

The Linux driver can send settings to the Babyface but **cannot read them back**. After
plugging in, Linux believes everything is zero or off, whatever the device is really doing.

So the panel remembers every setting you make in it. A "?" or dashed outline marks a
control that has never been set from the panel, whose real state is therefore unknown.
After reconnecting, the panel offers to send your settings again, and can do so
automatically (Setups tab).

## Requirements and limits

- A recent Linux kernel. Older kernels lack the gain and output-level controls but still
  get phantom power, pad, routing and recording.
- The Babyface in its normal USB mode, using the kernel's built-in `snd-usb-audio` driver.
- While live meters are on, the panel holds the inputs open, so other programs cannot
  record from the device at the same time. Turn live meters off to release it.
- Not available through this driver: the hardware EQ and low cut, reverb/echo, phase
  invert, M/S processing and loopback. The separate
  [snd-usb-babyface-pro](https://github.com/ismail-bahloul/babyface-pro-linux) driver
  exposes some of these.
- The server listens on localhost only.

## Credits

The mixer controls exist thanks to Thomas Ebeling (MrBollie), who wrote the Babyface Pro
support in the Linux kernel and the original
[bbfpromix](https://github.com/MrBollie/bbfpromix). The workaround for output levels
shifting after a gain change comes from
[rme-control-cli](https://github.com/stistrup/rme-control-cli) by stistrup, and the idea
of keeping the panel's own state and writing it back on connect from
[bbmix](https://github.com/TukeCS/bbmix).

## Licence

Copyright (C) 2026 Edwin Garth.

Free software under the [GNU General Public License, version 3 or later](LICENSE): do
what you like with it, and pass it on with the same freedom. Anything arising from this
is for anyone who needs it. It comes with no warranty.
