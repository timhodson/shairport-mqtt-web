#!/usr/bin/env python3
"""
Shairport-Sync MQTT Web Interface

A Flask web application that displays now-playing information from
shairport-sync via MQTT and provides transport controls.
"""

import json
import math
import os
import queue
import shutil
import socket
import subprocess
import threading
import time
import yaml
import paho.mqtt.client as mqtt
from paho.mqtt.enums import CallbackAPIVersion
from flask import Flask, render_template, jsonify, redirect, request, Response

app = Flask(__name__)

# Global state for current playback
state = {
    "active": False,
    "artist": "",
    "album": "",
    "title": "",
    "genre": "",
    "volume": "",
    "client_name": "",
    "cover_art": None,  # Binary image data
    "cover_art_type": "image/jpeg",
    "cover_version": 0,  # Incremented when cover changes
    "progress_start": 0,
    "progress_current": 0,
    "progress_end": 0,
    "progress_version": 0,  # Incremented when progress changes
    "shuffle": False,  # Shuffle mode
    "repeat": False,   # Repeat mode (any loop status other than None)
    "loop_status": "None",  # MPRIS LoopStatus: None, Playlist or Track
    "playback_status": "",  # MPRIS PlaybackStatus: Playing, Paused, Stopped
    "mpris_volume": None,  # MPRIS Volume, 0.0 to 1.0
    "muted": False,
    "mpris": False,  # True while shairport's MPRIS interface is reachable
    "mpris_position": 0.0,  # seconds into the track, from MPRIS Position
    "mpris_length": 0.0,  # track length in seconds, from MPRIS mpris:length
    "mpris_position_at": 0.0,  # time.monotonic() when mpris_position was read
    "mpris_trackid": "",  # MPRIS mpris:trackid of the current track
    "ended_trackid": "",  # trackid playing when the last session ended
}

# Shairport-sync's MPRIS interface on the system D-Bus. With an AirPlay 2
# session this is the only way to set shuffle, repeat or an absolute volume:
# the MQTT remote topic has no repeat command, and "mutetoggle" is a DACP-only
# command that shairport 5.x forwards to AirPlay 2 clients as media-remote
# command 18 (skip backward), which replays a few seconds of the track.
MPRIS_DEST = "org.mpris.MediaPlayer2.ShairportSync"
MPRIS_PATH = "/org/mpris/MediaPlayer2"
MPRIS_IFACE = "org.mpris.MediaPlayer2.Player"
MPRIS_POLL_SECONDS = 1.5
# The browser interpolates progress between updates, so only push a position
# update when it jumps (seek, track change) by more than this many seconds.
POSITION_JUMP_SECONDS = 2.0
LOOP_CYCLE = ["None", "Playlist", "Track"]
# Only cover files from shairport-sync's cover art cache are read
COVER_CACHE_PREFIX = "/tmp/shairport-sync/"
DEFAULT_UNMUTE_VOLUME = 0.5
unmute_volume = None  # MPRIS volume to restore on unmute
mpris_error = ""  # last busctl failure, shown in /api/state for debugging
mpris_enabled = False  # set by init_app from config (mpris.enabled) and busctl
# Guards the MPRIS fields of state: the poll thread and request threads
# (control commands, SSE snapshots) both read and write them.
mpris_lock = threading.RLock()

# Audio sample rate (standard for AirPlay)
SAMPLE_RATE = 44100

# MQTT client instance
mqtt_client = None
config = None

# SSE clients - list of queues for connected clients
sse_clients = []


def load_config(config_path="config.yaml"):
    """Load configuration from YAML file."""
    with open(config_path, "r") as f:
        return yaml.safe_load(f)


def get_state_dict():
    """Build and return current state as a dictionary."""
    with mpris_lock:
        return _get_state_dict()


def _get_state_dict():
    duration = 0
    elapsed = 0
    remaining = 0
    if state["mpris"] and state["mpris_length"] > 0:
        # AirPlay 2 senders never send the RTP "prgr" progress, so use MPRIS
        duration = state["mpris_length"]
        elapsed = state["mpris_position"]
        if state["playback_status"] == "Playing":
            elapsed += time.monotonic() - state["mpris_position_at"]
        elapsed = min(elapsed, duration)
        remaining = max(0, duration - elapsed)
    elif state["progress_end"] > state["progress_start"]:
        duration = (state["progress_end"] - state["progress_start"]) / SAMPLE_RATE
        elapsed = (state["progress_current"] - state["progress_start"]) / SAMPLE_RATE
        remaining = max(0, duration - elapsed)

    return {
        "active": state["active"],
        "artist": state["artist"],
        "album": state["album"],
        "title": state["title"],
        "genre": state["genre"],
        "volume": state["volume"],
        "client_name": state["client_name"],
        "has_cover": state["cover_art"] is not None,
        "cover_version": state["cover_version"],
        "duration": round(duration, 1),
        "elapsed": round(elapsed, 1),
        "remaining": round(remaining, 1),
        "shuffle": state["shuffle"],
        "repeat": state["repeat"],
        "loop_status": state["loop_status"],
        "playing": state["playback_status"] == "Playing",
        "playback_status": state["playback_status"],
        "muted": state["muted"],
        "mpris": state["mpris"],
        # MPRIS Volume as a percentage: the same position as the sender's
        # AirPlay volume slider (100 = full volume, no attenuation)
        "volume_percent": (round(state["mpris_volume"] * 100)
                           if state["mpris"] and state["mpris_volume"] is not None
                           else None),
        "mpris_error": mpris_error,
    }


def notify_clients():
    """Send current state to all connected SSE clients."""
    state_data = get_state_dict()
    message = f"data: {json.dumps(state_data)}\n\n"
    dead_clients = []
    for client_queue in sse_clients:
        try:
            client_queue.put_nowait(message)
        except queue.Full:
            dead_clients.append(client_queue)
    # Remove dead clients
    for dead in dead_clients:
        if dead in sse_clients:
            sse_clients.remove(dead)


def on_connect(client, userdata, flags, reason_code, properties=None):
    """Callback when connected to MQTT broker."""
    if reason_code != 0:
        print(f"Failed to connect to MQTT broker, code: {reason_code}")
    else:
        print("Connected to MQTT broker")
        # Subscribe to all shairport topics
        base_topic = config["mqtt"]["topic"]
        client.subscribe(f"{base_topic}/#")
        print(f"Subscribed to {base_topic}/#")


def on_message(client, userdata, msg):
    """Callback when MQTT message received."""
    # Same lock as the MPRIS poll, which also writes track details and cover
    with mpris_lock:
        _on_message(msg)


def _on_message(msg):
    topic = msg.topic
    base_topic = config["mqtt"]["topic"]

    # Extract the subtopic (everything after base topic)
    if topic.startswith(base_topic + "/"):
        subtopic = topic[len(base_topic) + 1:]
    else:
        return

    # Get the final part of the subtopic (handles ssnc/xxx nesting)
    topic_key = subtopic.split("/")[-1]

    # Track whether we should notify clients (skip for volume-only updates during playback)
    should_notify = True

    # Handle different message types (topic_key is final segment, e.g. "prgr" from "ssnc/prgr")
    if topic_key == "artist":
        state["artist"] = msg.payload.decode("utf-8", errors="ignore")
    elif topic_key == "album":
        state["album"] = msg.payload.decode("utf-8", errors="ignore")
    elif topic_key == "title":
        state["title"] = msg.payload.decode("utf-8", errors="ignore")
    elif topic_key == "genre":
        state["genre"] = msg.payload.decode("utf-8", errors="ignore")
    elif topic_key == "volume":
        state["volume"] = msg.payload.decode("utf-8", errors="ignore")
        # Don't notify for volume-only changes to avoid resetting progress display
        should_notify = False
    elif topic_key == "client_name":
        state["client_name"] = msg.payload.decode("utf-8", errors="ignore")
    elif topic_key == "cover":
        # Cover art is sent as binary data
        if msg.payload and len(msg.payload) > 0:
            state["cover_art"] = msg.payload
            state["cover_version"] += 1
            # Detect image type from magic bytes
            if msg.payload[:3] == b'\xff\xd8\xff':
                state["cover_art_type"] = "image/jpeg"
            elif msg.payload[:8] == b'\x89PNG\r\n\x1a\n':
                state["cover_art_type"] = "image/png"
    elif topic_key == "prgr":
        # Progress: "start/current/end" as RTP timestamps
        try:
            parts = msg.payload.decode("utf-8").split("/")
            if len(parts) == 3:
                state["progress_start"] = int(parts[0])
                state["progress_current"] = int(parts[1])
                state["progress_end"] = int(parts[2])
                # Receiving progress means we're actively playing
                state["active"] = True
        except (ValueError, UnicodeDecodeError):
            pass
    elif topic_key == "active_start":
        state["active"] = True
        print("Playback session started")
    elif topic_key == "active_end":
        state["active"] = False
        # Clear metadata on session end
        state["artist"] = ""
        state["album"] = ""
        state["title"] = ""
        state["genre"] = ""
        state["cover_art"] = None
        state["cover_version"] += 1
        # MPRIS can still describe this track for a while; don't refill from it
        state["ended_trackid"] = state["mpris_trackid"]
        print("Playback session ended")
    elif topic_key == "play_start":
        state["active"] = True
    elif topic_key == "play_end":
        pass  # Keep metadata visible after song ends
    elif topic_key == "pbeg":
        # Playback began
        state["active"] = True
    elif topic_key == "pend":
        # Playback ended/paused - keep metadata but stop progress
        state["active"] = False
    elif topic_key == "shsw" and not state["mpris"]:
        # Shuffle state: 0=off, 1=on
        try:
            shuffle_value = int(msg.payload.decode("utf-8"))
            state["shuffle"] = (shuffle_value == 1)
        except (ValueError, UnicodeDecodeError):
            pass
    elif topic_key == "rpte" and not state["mpris"]:
        # Repeat state: 0=off, 1=one, 2=all
        try:
            repeat_value = int(msg.payload.decode("utf-8"))
            state["repeat"] = (repeat_value > 0)
        except (ValueError, UnicodeDecodeError):
            pass
    else:
        # Unknown topic, don't notify
        should_notify = False

    # Notify all connected SSE clients of state change (except for volume-only updates)
    if should_notify:
        notify_clients()


def on_disconnect(client, userdata, disconnect_flags, reason_code, properties=None):
    """Callback when disconnected from MQTT broker."""
    print(f"Disconnected from MQTT broker: {reason_code}")


def setup_mqtt():
    """Initialize and connect MQTT client."""
    global mqtt_client

    mqtt_config = config["mqtt"]

    # Create client with hostname-based unique ID
    base_client_id = mqtt_config.get("client_id", "shairport-web")
    client_id = f"{base_client_id}-{socket.gethostname()}"
    mqtt_client = mqtt.Client(
        callback_api_version=CallbackAPIVersion.VERSION2,
        client_id=client_id,
        protocol=mqtt.MQTTv311
    )
    print(f"MQTT client ID: {client_id}")

    # Set callbacks
    mqtt_client.on_connect = on_connect
    mqtt_client.on_message = on_message
    mqtt_client.on_disconnect = on_disconnect

    # Set authentication if provided
    username = mqtt_config.get("username", "")
    password = mqtt_config.get("password", "")
    if username:
        mqtt_client.username_pw_set(username, password)

    # Connect to broker
    host = mqtt_config.get("host", "localhost")
    port = mqtt_config.get("port", 1883)
    print(f"Connecting to MQTT broker at {host}:{port}")
    try:
        mqtt_client.connect(host, port, keepalive=60)
        # Start MQTT loop in background thread
        mqtt_client.loop_start()
    except Exception as e:
        print(f"Failed to connect to MQTT broker: {e}")


def busctl(*args, timeout=3):
    """Run busctl against the system bus; return stdout, or None on failure."""
    global mpris_error
    if not shutil.which("busctl"):
        mpris_error = "busctl not found on PATH"
        return None
    try:
        result = subprocess.run(
            ["busctl", "--system", *args],
            capture_output=True, text=True, timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        error = f"busctl {args[0]}: {e}"
    else:
        if result.returncode == 0:
            mpris_error = ""
            return result.stdout
        error = f"busctl {args[0]} exit {result.returncode}: {result.stderr.strip()}"
    if error != mpris_error:
        print(f"MPRIS: {error}", flush=True)
    mpris_error = error
    return None


def mpris_get(*props):
    """Read MPRIS player properties; return a dict, or None if unavailable."""
    out = busctl("--json=short", "get-property", MPRIS_DEST, MPRIS_PATH, MPRIS_IFACE, *props)
    if out is None:
        return None
    values = [json.loads(line)["data"] for line in out.splitlines() if line.strip()]
    if len(values) != len(props):
        return None
    return dict(zip(props, values))


def shairport_client_name():
    """Read the AirPlay client's name from shairport-sync's own D-Bus API."""
    out = busctl("--json=short", "get-property", "org.gnome.ShairportSync",
                 "/org/gnome/ShairportSync", "org.gnome.ShairportSync.RemoteControl",
                 "ClientName")
    if out is None:
        return ""
    try:
        return json.loads(out)["data"]
    except (ValueError, KeyError):
        return ""


def mpris_set(prop, signature, value):
    """Set an MPRIS player property; return True on success."""
    if isinstance(value, bool):
        value = "true" if value else "false"
    return busctl("set-property", MPRIS_DEST, MPRIS_PATH, MPRIS_IFACE,
                  prop, signature, str(value)) is not None


def refresh_mpris():
    """Pull shuffle, repeat, play state, volume and progress from MPRIS.

    Returns True if anything the browser shows changed.
    """
    with mpris_lock:
        return _refresh_mpris()


def _refresh_mpris():
    if not mpris_enabled:
        changed = state["mpris"]
        state["mpris"] = False
        return changed

    props = mpris_get("Shuffle", "LoopStatus", "PlaybackStatus", "Volume")
    if props is None:
        changed = state["mpris"]
        state["mpris"] = False
        return changed

    # Progress is read separately, so that if it fails (e.g. no track yet)
    # the controls above keep working; the bar then falls back to prgr.
    now = time.monotonic()
    position = length = 0.0
    metadata = {}
    progress = mpris_get("Position", "Metadata")
    if progress is not None:
        metadata = progress["Metadata"]
        state["mpris_trackid"] = (metadata.get("mpris:trackid") or {}).get("data", "")
        position = int(progress["Position"]) / 1e6  # microseconds
        length_entry = progress["Metadata"].get("mpris:length") or {}
        length = int(length_entry.get("data", 0)) / 1e6

    # Where the browser thinks we are, to spot seeks and track changes
    expected = state["mpris_position"]
    if state["playback_status"] == "Playing":
        expected += now - state["mpris_position_at"]
    position_jumped = (abs(position - expected) > POSITION_JUMP_SECONDS
                       or abs(length - state["mpris_length"]) > 0.5)
    state["mpris_position"] = position
    state["mpris_length"] = length
    state["mpris_position_at"] = now

    volume = float(props["Volume"])
    new = {
        "mpris": True,
        "shuffle": bool(props["Shuffle"]),
        "loop_status": props["LoopStatus"],
        "repeat": props["LoopStatus"] != "None",
        "playback_status": props["PlaybackStatus"],
        "mpris_volume": volume,
        "muted": volume <= 0.001,
    }
    # Session details normally arrive over MQTT only when a session starts,
    # so after a restart mid-session they would be missing until the next
    # one. (AirPlay 2 senders also never send the "prgr" that used to set
    # active.) Fill them in from D-Bus.
    # Not for the track that was playing when the last session ended: MPRIS
    # can keep describing it (and saying Playing) for a while afterwards.
    ended_track = bool(state["mpris_trackid"]) and state["mpris_trackid"] == state["ended_trackid"]
    if props["PlaybackStatus"] == "Playing" and not ended_track:
        new["active"] = True
        if not state["client_name"]:
            name = shairport_client_name()
            if name:
                new["client_name"] = name
        new.update(track_details_from_mpris(metadata))

    old_percent = round((state["mpris_volume"] or 0) * 100)
    changed = any(state[k] != v for k, v in new.items() if k != "mpris_volume")
    changed = changed or round(volume * 100) != old_percent
    state.update(new)
    return changed or position_jumped


def track_details_from_mpris(metadata):
    """Title, artist, album and cover from MPRIS metadata, for any missing.

    Like the session details, these arrive over MQTT only at the start of a
    track, so they are blank after a restart until the next track.
    """
    def value(key):
        return (metadata.get(key) or {}).get("data")

    new = {}
    artists = value("xesam:artist")
    found = {
        "title": value("xesam:title") or "",
        "artist": ", ".join(artists) if isinstance(artists, list) else (artists or ""),
        "album": value("xesam:album") or "",
    }
    for key, text in found.items():
        if text and not state[key]:
            new[key] = text

    art_url = value("mpris:artUrl") or ""
    if state["cover_art"] is None and art_url.startswith("file://"):
        path = os.path.realpath(art_url[len("file://"):])
        if path.startswith(COVER_CACHE_PREFIX):
            try:
                with open(path, "rb") as f:
                    data = f.read()
            except OSError:
                data = b""
            if data:
                state["cover_art"] = data
                state["cover_art_type"] = ("image/png" if data[:8] == b"\x89PNG\r\n\x1a\n"
                                           else "image/jpeg")
                new["cover_version"] = state["cover_version"] + 1
    return new


def mpris_set_volume(percent):
    """Set the AirPlay volume to percent (0-100) via MPRIS."""
    with mpris_lock:
        refresh_mpris()
        if not state["mpris"]:
            return False
        ok = mpris_set("Volume", "d", max(0, min(100, percent)) / 100)
        if ok:
            refresh_mpris()
            notify_clients()
        return ok


def mpris_poll_loop():
    """Background thread: poll MPRIS and push changes to SSE clients."""
    while True:
        try:
            if refresh_mpris():
                notify_clients()
        except Exception as e:  # keep polling whatever happens
            print(f"MPRIS poll error: {e}")
        time.sleep(MPRIS_POLL_SECONDS)


def mpris_command(command):
    """Handle shuffle, repeat and mute via MPRIS.

    Returns True if handled, False if MPRIS is unavailable (caller falls back
    to MQTT where that makes sense).
    """
    # Held throughout so a poll can't change state between reading the
    # current shuffle/repeat/volume and setting the new value.
    with mpris_lock:
        return _mpris_command(command)


def _mpris_command(command):
    global unmute_volume
    changed = refresh_mpris()
    if not state["mpris"]:
        if changed:
            notify_clients()
        return False

    ok = False
    if command == "shuffle":
        ok = mpris_set("Shuffle", "b", not state["shuffle"])
    elif command == "repeat":
        current = state["loop_status"]
        idx = LOOP_CYCLE.index(current) if current in LOOP_CYCLE else 0
        ok = mpris_set("LoopStatus", "s", LOOP_CYCLE[(idx + 1) % len(LOOP_CYCLE)])
    elif command == "mute":
        if state["muted"]:
            ok = mpris_set("Volume", "d", unmute_volume or DEFAULT_UNMUTE_VOLUME)
        else:
            unmute_volume = state["mpris_volume"]
            ok = mpris_set("Volume", "d", 0.0)
    if ok:
        refresh_mpris()
    if ok or changed:
        notify_clients()
    return ok


@app.route("/")
def index():
    """Render the main web interface."""
    return render_template("index.html")


@app.route("/api/state")
def get_state():
    """Return current playback state as JSON."""
    return jsonify(get_state_dict())


@app.route("/api/events")
def events():
    """Server-Sent Events endpoint for real-time updates."""
    def stream():
        client_queue = queue.Queue(maxsize=10)
        sse_clients.append(client_queue)
        try:
            # Send initial state immediately
            yield f"data: {json.dumps(get_state_dict())}\n\n"
            while True:
                try:
                    message = client_queue.get(timeout=30)
                    yield message
                except queue.Empty:
                    # Send keepalive comment to prevent timeout
                    yield ": keepalive\n\n"
        except GeneratorExit:
            pass
        finally:
            if client_queue in sse_clients:
                sse_clients.remove(client_queue)

    response = Response(stream(), mimetype="text/event-stream")
    response.headers["Cache-Control"] = "no-cache"
    response.headers["X-Accel-Buffering"] = "no"
    response.headers["Connection"] = "keep-alive"
    return response


@app.route("/api/cover")
def get_cover():
    """Return current cover art image."""
    if state["cover_art"]:
        return Response(
            state["cover_art"],
            mimetype=state["cover_art_type"]
        )
    else:
        # Redirect to placeholder
        return redirect("/static/placeholder.svg")


@app.route("/api/volume", methods=["POST"])
def set_volume():
    """Set the volume: JSON {"percent": 0-100}. Needs MPRIS."""
    body = request.get_json(silent=True) or {}
    try:
        percent = float(body["percent"])
    except (KeyError, TypeError, ValueError):
        percent = math.nan
    if not math.isfinite(percent):
        return jsonify({"error": "expected JSON {\"percent\": 0-100}"}), 400
    percent = max(0.0, min(100.0, percent))
    if mpris_set_volume(percent):
        return jsonify({"success": True, "percent": round(percent)})
    return jsonify({"error": "setting the volume needs shairport-sync's MPRIS "
                             "interface, which is not available"}), 503


@app.route("/api/control/<command>", methods=["POST"])
def control(command):
    """Send transport control command via MQTT.

    Supported commands:
    - play: Resume playback
    - pause: Pause playback
    - playpause: Toggle play/pause
    - next: Skip to next track (nextitem)
    - previous: Go to previous track (previtem)
    - volumeup: Increase volume
    - volumedown: Decrease volume
    - stop: Stop playback
    - shuffle: Toggle shuffle (MPRIS, falling back to MQTT shuffle_songs)
    - repeat: Cycle repeat off / all / one (MPRIS only)
    - mute: Toggle mute by setting the volume to 0 and back (MPRIS only)
    """
    command = command.lower()

    # Shuffle, repeat and mute go through MPRIS (see MPRIS_DEST above)
    if command in ("shuffle", "repeat", "mute"):
        if mpris_command(command):
            return jsonify({"success": True, "command": command, "via": "mpris"})
        if command != "shuffle":
            return jsonify({"error": f"{command} needs shairport-sync's MPRIS "
                                     "interface, which is not available"}), 503

    if not mqtt_client:
        return jsonify({"error": "MQTT not connected"}), 503

    # Map user-friendly commands to DACP commands
    command_map = {
        "play": "play",
        "pause": "pause",
        "playpause": "playpause",
        "playresume": "playresume",
        "next": "nextitem",
        "previous": "previtem",
        "volumeup": "volumeup",
        "volumedown": "volumedown",
        "stop": "stop",
        "shuffle": "shuffle_songs",  # fallback only; MPRIS is tried first
    }

    dacp_command = command_map.get(command)
    if not dacp_command:
        return jsonify({"error": f"Unknown command: {command}"}), 400

    # Publish to the remote control topic
    base_topic = config["mqtt"]["topic"]
    remote_topic = f"{base_topic}/remote"

    try:
        mqtt_client.publish(remote_topic, dacp_command)
        return jsonify({"success": True, "command": dacp_command})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


def init_app():
    """Initialize the application (config and MQTT)."""
    global config, mpris_enabled
    if config is None:
        config = load_config()
        setup_mqtt()
        mpris_enabled = bool(config.get("mpris", {}).get("enabled", True)
                             and shutil.which("busctl"))
        if mpris_enabled:
            threading.Thread(target=mpris_poll_loop, daemon=True).start()
            print("Polling shairport-sync MPRIS for shuffle/repeat/play state", flush=True)


# Initialize on module load for Gunicorn compatibility
init_app()


def main():
    """Main entry point for development server."""
    server_config = config.get("server", {})
    host = server_config.get("host", "0.0.0.0")
    port = server_config.get("port", 5000)
    debug = server_config.get("debug", False)

    print(f"Starting web server on {host}:{port}")
    app.run(host=host, port=port, debug=debug, threaded=True)


if __name__ == "__main__":
    main()
