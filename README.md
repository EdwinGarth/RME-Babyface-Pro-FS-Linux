# Babyface panel

A control panel and recorder for the **RME Babyface Pro / Pro FS on Linux**, in your browser.
No installation beyond Python 3 and `alsa-utils` (`arecord`, `amixer`), which most
distributions already have.

    ./babyface.py           # opens http://localhost:8377
    ./babyface.py --demo    # simulated device: safe to explore, never touches hardware

Not affiliated with or endorsed by RME. *Babyface* and *TotalMix* are trademarks of RME.

## What it does

**Simple view** (the default): one picture of where the sound goes
- Sound leaves the two microphones, crosses the level picture and arrives at the record
  button. Each microphone keeps its own colour throughout.
- Drag the sound up or down to set the recording level. What you have just heard is redrawn
  at the new level, so you can see whether it would have been too faint or crackled.
- "Set it for me": make your loudest sound for 8 seconds and both mics are set.
- Switches for microphone power and very loud sources. The lit side is how it is; a dashed
  outline means the panel can't be sure. Anything that could do harm (power on, sound to the
  computer's output) has to be held rather than clicked.
- Hear the mics in headphones plugged into the Babyface (instant), or through the computer,
  Bluetooth included (late; headphones only, as loudspeakers will howl). Two small traces show
  what the mics hear and roughly when it reaches your ears.
- One line says how things are, with a button that puts it right where there is one.
- "All controls" switches to the full panel described below.

**Recorder**
- Space starts a recording; Space again retakes; Enter stops and keeps.
- Retaken and discarded takes go to a `discarded` folder. Nothing is ever deleted.
- 24-bit WAV from any of the 12 inputs, 44.1 to 192 kHz. Files stay playable if the
  computer crashes mid-take.
- Pre-roll: optionally include the seconds before you pressed Record.
- Meters with peak hold and clip memory on every input, and a phase-correlation meter
  for a stereo pair.
- After a recording you can play it back and see its shape, to check how it came out. Older
  recordings are simply files in the folder you chose.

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

## On the Babyface itself

The unit can tell you two things the panel cannot read, and do a few jobs without it
(from RME's manual; in Class Compliant mode):

- **Is phantom power on?** An orange light at the bottom of meters 1 and 2 says so.
  To switch it at the unit: IN until inputs 1/2 are chosen, SELECT for left, right or
  both, then SET.
- **Gain:** IN, SELECT, then turn the wheel. The meters show the setting and overloads.
- **Hear the mics in wired headphones:** OUT until Phones is chosen, IN for inputs 1/2,
  press MIX, then turn the wheel.

## A driver bug the panel works around

On some kernels (seen on 7.0) the driver's mixer level controls have a fault: once an
odd-numbered value has been written to a routing control (for example microphone to
headphones), every later change to that control is sent to the wrong place on the device
and has no effect, while the control still reads back as if it had worked. It stays that
way until the Babyface is unplugged and plugged in again. Other mixer tools can trigger
it too. In `snd_bbfpro_vol_put` the value is stored shifted by 9 bits but the cell number
is read back with a 10-bit mask.

The panel only ever writes even values, which avoids the fault (the difference is far
below audibility), and it tells you when it finds routes that are already jammed. Output
levels and gains are not affected.

## Requirements and limits

- A recent Linux kernel. Older kernels lack the gain and output-level controls but still
  get phantom power, pad, routing and recording.
- The Babyface in **Class Compliant mode**, using the kernel's built-in `snd-usb-audio`
  driver. In this mode the unit spells "CC" on its meters when it powers up, and `lsusb`
  lists it as `2a39:3fb0 ... (Class Compliant Mode)`. If yours shows nothing at power-up
  it is in PC mode, which Linux does not support out of the box: hold SELECT and DIM
  while plugging in the USB cable to switch (RME manual, chapter 34).
- Changes made with the Babyface's own knob and buttons are not seen by the panel, for
  the same reason it cannot read settings back.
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
