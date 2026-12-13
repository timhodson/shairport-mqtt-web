# Shairport-Sync MQTT Web Interface

A Flask web application that displays now-playing information from [shairport-sync](https://github.com/mikebrady/shairport-sync) via MQTT and provides transport controls.

![A screenshot of the web view in action](image-1.png)

## Features

- Real-time display of currently playing track (title, artist, album) and progress
- Album artwork, with a blurred copy of it as the page background
- Landscape layout for a TV or monitor (e.g. 1280×720) that stacks on phones
- Full screen: the corner button, the <kbd>F</kbd> key, or double-click the artwork; the button and cursor hide when idle
- Transport controls: play/pause, previous, next
- Volume slider with a percentage label, matching the sender's AirPlay volume slider (falls back to volume up/down buttons without MPRIS)
- Shuffle, repeat (off / all / one) and mute, with buttons that show the current state (see [Shuffle, repeat and mute](#shuffle-repeat-and-mute))
- Shows active AirPlay client name

## Prerequisites

- Python 3.9+
- [Poetry](https://python-poetry.org/) for dependency management
- shairport-sync configured with MQTT metadata output
- An MQTT broker (e.g., Mosquitto)
- Optional, for shuffle/repeat/mute: shairport-sync built with MPRIS support (`--with-mpris-interface`), with this app on the same machine

## Installation

1. Clone the repository:
   ```bash
   git clone https://github.com/yourusername/shairport-mqtt-web.git
   cd shairport-mqtt-web
   ```

2. Install dependencies:
   ```bash
   make install
   ```

3. Copy the example config and edit with your settings:
   ```bash
   cp config.yaml.example config.yaml
   ```

4. Edit `config.yaml` with your MQTT broker details:
   ```yaml
   mqtt:
     host: "your-mqtt-broker"
     port: 1883
     username: ""  # if required
     password: ""  # if required
     topic: "shairport"  # must match shairport-sync config
   ```

## Usage

### Development

```bash
make dev
```

### Production

```bash
make prod
```

The web interface will be available at `http://localhost:5001` (or the port configured in `config.yaml`).

### Linux Service Installation

To install as a systemd service on Linux (e.g., Raspberry Pi):

1. First, ensure you have configured `config.yaml` with your settings.

2. Deploy and install the service:
   ```bash
   make deploy
   ```

   This will:
   - Copy files to `/opt/shairport-mqtt-web`
   - Create a Python virtual environment
   - Install the systemd service
   - Enable the service to start on boot

3. Start the service:
   ```bash
   sudo systemctl start shairport-mqtt-web
   ```

4. Check status:
   ```bash
   sudo systemctl status shairport-mqtt-web
   ```

5. View logs:
   ```bash
   sudo journalctl -u shairport-mqtt-web -f
   ```

To update and redeploy after making changes:
```bash
make redeploy
```

To uninstall the service:
```bash
make uninstall-service
```

**Note:** The service runs as the system user `shairport-web`, which `make deploy` and `make redeploy` create if it doesn't exist. It used to run under systemd's `DynamicUser`, but the system D-Bus daemon drops connections from dynamic users, which breaks the MPRIS controls. The unit sets the same sandbox options explicitly.

## shairport-sync Configuration

Ensure your shairport-sync is configured to publish metadata via MQTT. Add the following to your shairport-sync configuration:

```
mqtt = {
    enabled = "yes";
    hostname = "your-mqtt-broker";
    port = 1883;
    topic = "shairport";
    publish_cover = "yes";
    enable_remote = "yes";  // for transport controls
};
```

## Shuffle, repeat and mute

shairport-sync's MQTT remote can't do these reliably with an AirPlay 2 source:

- it has no repeat command;
- its `mutetoggle` is a DACP-only command, which shairport-sync 5.x forwards to AirPlay 2 clients as "skip backward", so a few seconds of the track replay;
- it doesn't publish shuffle or repeat state, so the buttons can't show it.

So these three use shairport-sync's [MPRIS](https://specifications.freedesktop.org/mpris-spec/latest/) interface on the system D-Bus instead, through `busctl`:

| Button | What it does |
|--------|--------------|
| Shuffle | Toggles MPRIS `Shuffle` |
| Repeat | Cycles MPRIS `LoopStatus`: `None` → `Playlist` → `Track` |
| Mute | Sets MPRIS `Volume` to 0, then back to the previous volume |
| Volume slider | Sets MPRIS `Volume`. 100% is the sender's AirPlay slider at full, with no attenuation. The scale is in decibels, so 50% sounds much quieter than half |

The app also checks MPRIS every 1.5 s, so the shuffle, repeat, mute and play/pause buttons show the real state.

Session and track details (Active, the sender's name, title, artist, album, cover art) normally arrive over MQTT only when a session or track starts. After a restart mid-track, the app fills in any missing ones from D-Bus instead (cover art from shairport-sync's cache in `/tmp/shairport-sync/`).

MPRIS also drives the progress bar: its `Position` and the track's `mpris:length`. AirPlay 2 senders never send shairport-sync the progress (`prgr`) message, so it never reaches MQTT. The bar falls back to `prgr` when MPRIS isn't available. shairport-sync's MPRIS reports the position for AirPlay 1 sessions too.

This needs the app to run on the same machine as shairport-sync, built with MPRIS support. Check with:

```bash
busctl --system get-property org.mpris.MediaPlayer2.ShairportSync \
    /org/mpris/MediaPlayer2 org.mpris.MediaPlayer2.Player Shuffle
```

Without MPRIS, shuffle falls back to the MQTT `shuffle_songs` command, and repeat and mute return an error. `/api/state` reports `mpris` (reachable or not) and `mpris_error` (the last `busctl` failure). To turn MPRIS off, set this in `config.yaml`:

```yaml
mpris:
  enabled: false
```

Whether shuffle and repeat take effect is up to the app playing on the sending device. Tested working with Spotify on iOS.

## API Endpoints

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/` | GET | Main web interface |
| `/api/state` | GET | Current playback state as JSON |
| `/api/events` | GET | Server-Sent Events stream of state changes |
| `/api/cover` | GET | Current album artwork |
| `/api/control/<command>` | POST | Send transport control |
| `/api/volume` | POST | Set the volume: JSON `{"percent": 0-100}` (needs MPRIS) |

### Available Commands

- `play` - Resume playback
- `pause` - Pause playback
- `playpause` - Toggle play/pause
- `next` - Skip to next track
- `previous` - Go to previous track
- `volumeup` - Increase volume
- `volumedown` - Decrease volume
- `shuffle` - Toggle shuffle (MPRIS; falls back to MQTT)
- `repeat` - Cycle repeat off / all / one (MPRIS only)
- `mute` - Toggle mute (MPRIS only)

## License

MIT
