"""Drive OBS recording over obs-websocket v5 — for capturing demo videos.

Requires the WebSocket server enabled in OBS:
    Tools -> WebSocket Server Settings -> Enable WebSocket server

The password lives in %APPDATA%/obs-studio/plugin_config/obs-websocket/config.json
and is picked up from there automatically, or from $OBS_WS_PASSWORD.

    python tools/obs_record.py scene    # one-time: build a clean capture scene
    python tools/obs_record.py start [--scene NAME]
    python tools/obs_record.py stop
    python tools/obs_record.py status
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import sys
from pathlib import Path

import websocket  # websocket-client

DEFAULT_PORT = 4455


def _config_path() -> Path:
    appdata = os.environ.get("APPDATA", "")
    return Path(appdata) / "obs-studio" / "plugin_config" / "obs-websocket" / "config.json"


def _load_settings() -> tuple[int, str]:
    """Port and password, from the env first, then OBS's own config."""
    port = int(os.environ.get("OBS_WS_PORT", 0) or 0)
    password = os.environ.get("OBS_WS_PASSWORD", "")
    cfg = _config_path()
    if cfg.exists():
        data = json.loads(cfg.read_text(encoding="utf-8"))
        if not data.get("server_enabled", False):
            print("OBS WebSocket server is disabled — enable it in "
                  "Tools -> WebSocket Server Settings.", file=sys.stderr)
        port = port or int(data.get("server_port", DEFAULT_PORT))
        password = password or (data.get("server_password", "")
                                if data.get("auth_required", True) else "")
    return port or DEFAULT_PORT, password


class Obs:
    """Minimal obs-websocket v5 client: connect, identify, request."""

    def __init__(self, port: int, password: str, timeout: float = 5.0):
        self._ws = websocket.create_connection(
            f"ws://127.0.0.1:{port}", timeout=timeout)
        self._identify(password)
        self._seq = 0

    def _recv(self) -> dict:
        return json.loads(self._ws.recv())

    def _identify(self, password: str) -> None:
        hello = self._recv()  # op 0
        payload = {"rpcVersion": 1}
        auth = hello.get("d", {}).get("authentication")
        if auth:
            secret = base64.b64encode(hashlib.sha256(
                (password + auth["salt"]).encode()).digest()).decode()
            payload["authentication"] = base64.b64encode(hashlib.sha256(
                (secret + auth["challenge"]).encode()).digest()).decode()
        self._ws.send(json.dumps({"op": 1, "d": payload}))
        if self._recv().get("op") != 2:  # Identified
            raise RuntimeError("OBS rejected the connection — wrong password?")

    def request(self, kind: str, data: dict | None = None) -> dict:
        self._seq += 1
        rid = str(self._seq)
        self._ws.send(json.dumps({"op": 6, "d": {
            "requestType": kind, "requestId": rid, "requestData": data or {}}}))
        # Events (op 5) interleave freely with responses; skip past them.
        while True:
            msg = self._recv()
            if msg.get("op") == 7 and msg["d"]["requestId"] == rid:
                break
        status = msg["d"]["requestStatus"]
        if not status["result"]:
            raise RuntimeError(
                f"{kind} failed: {status.get('comment') or status['code']}")
        return msg["d"].get("responseData") or {}

    def close(self) -> None:
        self._ws.close()


DEMO_SCENE = "Batch Demo"
WINDOW_MATCH = "MVL"  # substring of the app's window title


def build_scene(obs: Obs, scene: str, match: str) -> None:
    """A scene holding just the app window — no desktop, no mic.

    The app must already be running: OBS can only list windows that exist.
    """
    existing = {s["sceneName"] for s in obs.request("GetSceneList")["scenes"]}
    if scene not in existing:
        obs.request("CreateScene", {"sceneName": scene})

    source = "App Window"
    try:
        item = obs.request("CreateInput", {
            "sceneName": scene,
            "inputName": source,
            # method 2 = Windows Graphics Capture; keeps up with a repainting canvas.
            "inputKind": "window_capture",
            "inputSettings": {"method": 2, "cursor": True},
        })
        item_id = item["sceneItemId"]
    except RuntimeError:  # already there from a previous run
        item_id = obs.request("GetSceneItemId", {
            "sceneName": scene, "sourceName": source})["sceneItemId"]

    windows = obs.request("GetInputPropertiesListPropertyItems", {
        "inputName": source, "propertyName": "window"})["propertyItems"]
    hit = next((w for w in windows if match.lower() in w["itemName"].lower()), None)
    if hit is None:
        raise RuntimeError(
            f"No open window matching {match!r} — start the app first.")
    obs.request("SetInputSettings", {
        "inputName": source, "inputSettings": {"window": hit["itemValue"]}})

    video = obs.request("GetVideoSettings")
    obs.request("SetSceneItemTransform", {
        "sceneName": scene,
        "sceneItemId": item_id,
        "sceneItemTransform": {
            "boundsType": "OBS_BOUNDS_SCALE_INNER",
            "boundsWidth": video["baseWidth"],
            "boundsHeight": video["baseHeight"],
        },
    })
    print(f"Scene {scene!r} capturing: {hit['itemName']}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("action", choices=["scene", "start", "stop", "status"])
    ap.add_argument("--scene", help="switch to this scene before recording")
    ap.add_argument("--match", default=WINDOW_MATCH,
                    help="window-title substring for the 'scene' action")
    args = ap.parse_args(argv)

    port, password = _load_settings()
    try:
        obs = Obs(port, password)
    except (ConnectionRefusedError, OSError) as exc:
        print(f"Cannot reach OBS on port {port}: {exc}", file=sys.stderr)
        return 1

    try:
        if args.action == "scene":
            build_scene(obs, args.scene or DEMO_SCENE, args.match)
        elif args.action == "start":
            if args.scene:
                obs.request("SetCurrentProgramScene", {"sceneName": args.scene})
            if obs.request("GetRecordStatus")["outputActive"]:
                print("Already recording.")
            else:
                obs.request("StartRecord")
                print("Recording started.")
        elif args.action == "stop":
            out = obs.request("StopRecord")
            print(f"Saved: {out.get('outputPath', '(unknown path)')}")
        else:
            st = obs.request("GetRecordStatus")
            print(f"active={st['outputActive']} paused={st['outputPaused']} "
                  f"elapsed={st['outputTimecode']} bytes={st['outputBytes']}")
    except RuntimeError as exc:
        print(exc, file=sys.stderr)
        return 1
    finally:
        obs.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
