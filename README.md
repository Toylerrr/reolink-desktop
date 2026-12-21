# Reolink Desktop

An unofficial desktop client for Reolink cameras, NVRs and Home Hubs. It runs on **Windows and Linux** and is built on
[reolink_aio](https://github.com/starkillerOG/reolink_aio), the library Home Assistant uses, with a Qt (PySide6) interface.
It is not affiliated with Reolink.

![Live View](docs/live-view.png)

![Playback with the full-day timeline](docs/playback.png)

![Event feed with filters](docs/events.png)

<sub>Screenshots use the built-in demo device (`--demo`).</sub>

## Features

- **Devices sidebar:** add any number of NVRs and standalone cameras. Each one shows its connection status, NVRs list their
  channels (online and offline), and a red dot shows live motion or AI detection.
- **Automatic reconnect:** if an NVR or camera restarts, loses power or drops off the network, the app notices (usually
  within a minute), shows it as "Offline, reconnecting…" and keeps trying until it is back, also when it was off as the app
  started. Live video and alerts then continue by themselves. You get a notification when a device has been offline for
  3 minutes (while desktop alerts are on), and another when it is back. The app stops trying only if the device refuses
  the password, so it can't lock your account.
- **Live View:** 1, 4, 9 or 16 camera grid with pages. Click a tile, then click a camera to place it there. Double-click a tile
  for single view. Scroll the mouse wheel on any video (live or playback) to zoom in, drag to move around, middle-click to reset. Grid tiles use the fluent (sub) stream and single view uses the clear (main) stream, or pick one yourself.
  Live streams use RTSP over TCP (decoded with PyAV) and reconnect by themselves if the network hiccups.
  They fall back to fast snapshots if RTSP is off or the camera runs on battery. Turning audio on for a
  tile switches that tile to Qt's player so you can hear it.
- **Controls panel** (sliders button or a channel's gear): PTZ pad (hold to move), zoom, speed, presets, patrol,
  infrared, floodlight with brightness, status LED, scheduled and manual recording, siren, and motion/person/vehicle/animal indicators.
  Cameras that support them also get auto-tracking on/off and a home position to return to after being moved.
- **Dual-lens cameras** (TrackMix on an NVR) show up as two channels, "(Wide)" and "(Tracking)". Put both in the grid,
  or right-click a tile and choose "Switch to tracking/wide lens". Playback works per lens too.
  If the camera reports motion and detections per lens, each lens shows and alerts for its own.
- **Playback:** calendar with recorded days highlighted, clip list with event type filter (Person, Vehicle, Animal…),
  a full-day timeline at the bottom (scroll to zoom, drag to move, click to play from any moment and keep going through the day) that marks the moments something was detected, play/pause, seek, Right arrow +30 s and Left arrow −10 s, 0.5× to 8× speed, previous/next clip with auto-advance, frame snapshot, and **download as MP4**.
- **Events:** everything your cameras detected on a day in one feed, newest first, with a picture of each. Click one to play
  it from a few seconds before. Choose which events and which cameras to show on the right (remembered between runs);
  events that are only motion are hidden until you switch them on. Click a camera on the left to see just that one, and
  again to see all. Today's feed looks for new events every minute while it is open. If the device can't say when
  something was detected inside a long recording, the feed shows the whole recording's time instead.
- **Saved layouts and camera tour:** save the current grid under a name (bookmark button) and switch between layouts;
  the last grid is restored at start-up. The tour button cycles through pages, or through cameras one by one
  (right-click it to set the interval).
- **Record from Live View:** the record button saves the selected camera's stream to `Videos/ReolinkDesktop` as MP4
  (video only, no re-encoding).
- **Desktop alerts** (bell button): notifications for person, vehicle, animal, doorbell, package or any motion, plus line crossing,
  zone intrusion, loitering and items left or taken (draw those zones in the Reolink app first), per camera,
  with a repeat limit, and each camera can be turned on or off. Choose either a small always-on-top live pop-up of the
  camera (it appears once the picture is ready; click it to open the camera) or a normal system notification. Alerts are
  skipped while the app is the window in front, unless you turn that on.
  Events are pushed by the NVR/camera when supported, otherwise polled every 3 seconds.
- **System tray**: minimizing or closing the window hides it to the tray, where the app keeps running and alerts keep
  coming. Click the tray icon to bring the window back; right-click it and choose Quit to exit. Both behaviours can be
  turned off in the app settings (gear button). Live video pauses while hidden, unless a clip is being recorded.
- **One copy at a time:** starting the app again while it is already running (even hidden in the tray) brings the
  existing window to the front instead of opening a second copy.
- **Automatic updates:** the app checks GitHub for a new release at start-up and twice a day. When one is out it shows
  what's new and offers **Install and restart**: the build for your system is downloaded, checked against GitHub's
  SHA-256 checksum, and swapped in place of the app folder, then the app opens again (your settings are kept, they live
  elsewhere). Skip a version, or turn the check off, under the gear button. Running from source only links to the
  download page. The app folder's parent must be writable (for example not `C:\Program Files`), otherwise update by hand.
- **Camera settings** (gear next to a camera): name, infrared, status LED, privacy mask on/off, recording, post-motion recording time,
  floodlight mode, brightness/contrast/saturation/sharpness/hue, day/night, HDR, motion and AI sensitivity, a
  motion-zone painter on top of a live snapshot, auto-tracking method, delays and pan limits, home position delay, and restart.
- **Device health** (gear on a device, then Device info): disk or SD card status, restart, and checking for and installing firmware
  updates for the NVR and its cameras. The check contacts reolink.com and only runs when you press the button.
- **Two-way talk (experimental)** (microphone button in Live View): talk through the selected camera's speaker
  using your default microphone. reolink_aio has no talk support, so this speaks Reolink's port 9000 protocol
  directly, following the open-source Neolink project. It may break with firmware updates.
- **Recording thumbnails:** each row in the recordings list shows a small picture from that clip. They load as you scroll
  and are kept in memory only.
- **Synced playback** (layers button on Playback): other cameras appear under the main video showing the same moment,
  updated every few seconds. Click cameras on the left to add them, click a small view to make it the main one.
- Snapshots (camera button) go to `Pictures/ReolinkDesktop`. Full screen with F11, Esc to leave.
- Passwords are stored in Windows Credential Manager or the Linux Secret Service (GNOME Keyring/KWallet) through `keyring`.
  If no keyring is available they fall back to the config file, which is only readable by your user.
- `--demo` adds a simulated NVR so you can try every screen without a camera.

## Run from source

You need Python 3.11 or newer.

### Windows

1. Install Python from <https://www.python.org/downloads/> (tick "Add python.exe to PATH").
2. Double-click `run.bat`. The first run creates a `.venv` folder and installs the packages, which takes a minute.

Or in PowerShell:

```powershell
cd "C:\Users\<you>\Desktop\Reolink Python"
py -3 -m venv .venv
.venv\Scripts\pip install -r requirements.txt
.venv\Scripts\python run_app.py
```

### Linux

```bash
cd reolink-desktop
./run.sh            # creates .venv on first run
# or: ./run.sh --demo
```

On Debian/Ubuntu you may need `sudo apt install python3-venv libxcb-cursor0 libegl1` for Qt.
For audio and some hardware video decoding, PulseAudio/PipeWire and VA-API are used when present.

Live View decodes on the graphics card when it can (D3D11VA/DXVA2 on Windows, VA-API on Linux, CUDA or Quick Sync
where available) and falls back to the CPU automatically. Turn it off under the gear button (App settings) if live
video looks broken.

## Build a standalone app (no Python needed to run it)

PyInstaller does not cross-compile, so build on each OS:

- **Windows:** double-click `build_windows.bat`, then run `dist\ReolinkDesktop\ReolinkDesktop.exe`.
  Zip the whole `dist\ReolinkDesktop` folder to move it to another PC.
- **Linux:** `./build_linux.sh`, then run `dist/ReolinkDesktop/ReolinkDesktop`.

Pushing a `v*` tag (for example `v0.0.7`) builds both on GitHub Actions and publishes a release. That release is what
installed copies pick up as an update, so bump `__version__` in `reolink_desktop/__init__.py` to match the tag.

## Not supported yet

- **Recording schedules:** editing the weekly schedule grid is not available in reolink_aio.

## Camera setup tips

- Use the camera/NVR admin account or a user with enough rights. Port can stay on Auto.
- In the Reolink app or web UI, under **Network → Advanced → Port Settings**, enable **RTSP** for live streams and
  **HTTP/HTTPS** for the API. Playback on NVRs also uses **RTMP**/FLV on the NVR.
- Playback (Auto) downloads the recording over the Baichuan protocol (port 9000, the one the official app uses),
  remuxes it with a bundled ffmpeg and plays it while it downloads, so you can seek. Downloads use the same path.
  If a recording still won't play, switch **Auto** in the playback toolbar to FLV, MP4 or RTMP and click the clip again.
- Battery cameras have no RTSP and are shown with snapshots.

## Project layout

```
run_app.py                 entry point (also used by PyInstaller)
reolink_desktop/
  app.py                   main window, top tabs, command line
  bridge.py                asyncio loop in a worker thread, results back to Qt
  camera.py                wrapper around reolink_aio.Host (state, controls, playback search/URLs/downloads)
  devices.py               saved devices, connections, 3 s polling of motion/AI state
  config.py                devices.json + keyring
  updater.py               checks GitHub releases, downloads and installs updates
  media.py                 ffmpeg lookup + local HLS server for playback
  demo.py                  simulated NVR for --demo
  ui/                      theme, icons, sidebar, live view, controls panel, playback, event feed, dialogs
```

Settings files are saved safely (written to a temporary file, then swapped in), so a crash or power cut can't leave
them half written. If one can't be read, it is kept next to it as `devices.json.broken-<date>` instead of being overwritten.

Settings live in `%LOCALAPPDATA%\ReolinkDesktop\Reolink Desktop\devices.json` on Windows and
`~/.config/ReolinkDesktop/Reolink Desktop/devices.json` on Linux.
Run with `--debug` for detailed logs.
