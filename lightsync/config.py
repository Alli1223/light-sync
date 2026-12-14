"""Configuration model and JSON persistence.

Coordinate conventions used throughout LightSync
-----------------------------------------------
Room (top-down, viewer facing the screen):
    x  -1 (left wall) .. +1 (right wall)
    y  -1 (screen wall) .. +1 (back wall)
    z   0 (floor) .. 1 (ceiling); 0.5 is roughly the screen's centre height

Screen (normalised image coordinates):
    u   0 (left) .. 1 (right)
    v   0 (top)  .. 1 (bottom)
"""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import shutil
import typing
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from platformdirs import user_config_dir

APP_NAME = "LightSync"
# Set to use another config file (the GUI's --config sets it too).
CONFIG_ENV = "LIGHTSYNC_CONFIG"

# Up to 0.6 the app was called EspSync.  Its settings folder is copied to
# LightSync's on the first run after the update, and its variable still works.
LEGACY_APP_NAME = "EspSync"
LEGACY_CONFIG_ENV = "ESPSYNC_CONFIG"

log = logging.getLogger(__name__)

Transport = Literal["api", "wled", "e131", "hue", "virtual"]
LightKind = Literal["lamp", "strip"]
StripLayout = Literal["room", "screen"]


def new_id() -> str:
    return uuid.uuid4().hex[:10]


@dataclass
class DeviceConfig:
    """An ESPHome node reachable over the native API (TCP 6053)."""

    id: str = field(default_factory=new_id)
    name: str = ""
    host: str = ""
    port: int = 6053
    # Base64 noise PSK from the device's `api: encryption: key:`. Empty = plaintext.
    encryption_key: str = ""
    # Legacy API password (deprecated in ESPHome, still supported).
    password: str = ""


@dataclass
class HueBridgeConfig:
    """A paired Philips Hue bridge, streamed to with the Entertainment API."""

    id: str = field(default_factory=new_id)
    name: str = ""
    host: str = ""
    bridge_id: str = ""  # the bridge's own id, e.g. 001788fffe6b7641 (from mDNS / config)
    # From pairing (POST /api with generateclientkey): the REST "username" sent as
    # the hue-application-key header and DTLS PSK identity, and the 32-hex-digit
    # DTLS pre-shared key.
    app_key: str = ""
    client_key: str = ""
    # Entertainment area (CLIP v2 entertainment_configuration id) to stream to.
    # A bridge streams one area at a time.
    entertainment_id: str = ""
    entertainment_name: str = ""

    @property
    def paired(self) -> bool:
        return bool(self.app_key and self.client_key)


@dataclass
class LightConfig:
    id: str = field(default_factory=new_id)
    name: str = "Light"
    enabled: bool = True
    kind: LightKind = "lamp"

    # --- how colours are delivered -------------------------------------------
    # api     : ESPHome native API light_command (any ESPHome light, one colour)
    # wled    : WLED realtime UDP (ESPHome `wled` light effect), per-LED
    # e131    : sACN/E1.31 UDP (ESPHome `e131` light effect), per-LED
    # hue     : Philips Hue Entertainment stream (one packet per frame for all
    #           Hue lights on a bridge, ~50 Hz)
    # virtual : nothing is sent; preview only (handy for testing layouts)
    transport: Transport = "api"
    device_id: str = ""  # DeviceConfig.id for transport=api (and effect control for UDP)
    entity: str = ""  # ESPHome light object_id on that device
    udp_host: str = ""  # defaults to the device host when empty
    udp_port: int = 0  # 0 = protocol default (wled 21324, e131 5568)
    universe: int = 1  # E1.31 start universe
    # Name of the light effect to switch on for UDP transports ("WLED", "E1.31").
    # Empty = don't touch the effect (configure it yourself in HA).
    udp_effect: str = ""
    # transport=hue: HueBridgeConfig.id and the entertainment channel ids this
    # light drives.  A lamp sends its colour to every listed channel; a strip
    # sends LED i to channel i (gradient lightstrips have several channels).
    hue_bridge: str = ""
    hue_channels: list[int] = field(default_factory=list)

    # --- placement in the room -------------------------------------------------
    x: float = 0.0
    y: float = -0.8
    z: float = 0.5
    # Strip end point in the room (kind=strip, layout=room)
    x2: float = 0.3
    y2: float = -0.8
    z2: float = 0.5

    # --- screen sampling -------------------------------------------------------
    # Fraction of the screen width the sample region covers (lamps), or the
    # sample depth / size per LED for strips.
    region_size: float = 0.3
    # Manual override [u0, v0, u1, v1]; None = derived from the room position.
    region: list[float] | None = None

    # Strip settings
    led_count: int = 30
    strip_layout: StripLayout = "room"
    # Polyline in screen coordinates [[u, v], ...] used when strip_layout=screen.
    screen_path: list[list[float]] = field(default_factory=lambda: [[0.0, 1.0], [1.0, 1.0]])
    reverse: bool = False

    # --- per-light colour tweaks ----------------------------------------------
    brightness: float = 1.0
    gains: list[float] = field(default_factory=lambda: [1.0, 1.0, 1.0])


@dataclass
class AreaConfig:
    """A named set of lights to sync on their own, e.g. "Desk" (see AppConfig.active_area)."""

    id: str = field(default_factory=new_id)
    name: str = "Area"
    light_ids: list[str] = field(default_factory=list)  # LightConfig.id


@dataclass
class RoomConfig:
    width_m: float = 4.0
    depth_m: float = 4.0
    # Fraction of the room width the TV/monitor occupies (drawing + strip presets).
    tv_width: float = 0.35
    # How much of the room width maps onto the screen width. 1.0 = left wall is
    # the left screen edge. Smaller values push side lights to the screen edges.
    horizontal_spread: float = 1.0


@dataclass
class SyncSettings:
    monitor: int = 0  # 0-based display index
    capture_backend: Literal["auto", "dxgi", "portal", "mss"] = "auto"
    # Wayland: token from the screen-cast portal that re-opens the screen picked
    # last time without showing the share dialog again.  Single use; the portal
    # backend replaces it on every start and the GUI/CLI save it.
    portal_restore_token: str = ""
    target_fps: int = 60
    # Raise GPU scheduling priority (Windows) so capture isn't stuck behind a
    # game's queued frames.
    gpu_priority: bool = True

    # Colour processing
    mode: Literal["average", "vivid"] = "vivid"
    saturation: float = 1.15  # 1.0 = unchanged
    brightness: float = 1.0
    min_brightness: float = 0.02  # floor while the screen is dark (0 = allow off)
    black_turns_off: bool = False
    smoothing_ms: float = 80.0  # EMA time constant; 0 = instant
    letterbox_detection: bool = True

    # HDR (Windows DXGI backend only)
    hdr: Literal["auto", "on", "off"] = "auto"
    sdr_white_nits: float = 0.0  # 0 = read Windows' "SDR content brightness"
    hdr_peak_nits: float = 0.0  # 0 = use the display's reported peak
    hdr_saturation: float = 1.1

    # Output
    api_rate_hz: float = 30.0  # max commands/second per native-API light
    udp_rate_hz: float = 60.0
    # Hue Entertainment packets/second per bridge.  The bridge forwards ~25 Hz
    # to the lights; Hue recommends streaming at 50-60 Hz to ride out UDP loss.
    hue_rate_hz: float = 50.0
    transition_ms: float = 0.0  # ESPHome transition per update (0 = immediate)
    # Network load.  Hold back colour changes smaller than this share of full
    # scale (0 = send every change); a held-back colour still goes out after a
    # moment, so the lights settle on the exact value.
    min_change: float = 0.0
    # Ceiling on updates/second summed over every Wi-Fi light (native API and
    # UDP): with many lights each one is slowed down to fit.  0 = no ceiling.
    max_total_rate_hz: float = 0.0
    restore_on_stop: bool = True

    # Game effects (World of Warcraft + the LightSync addon, integrations/wow).
    # Active only while the game runs and its signal strip is on screen.
    wow_effects: bool = True
    wow_low_health: float = 0.35  # red pulse below this share of health
    # Overwatch: health is read off the HUD's health bar (lightsync.overwatch),
    # active only while the game runs.
    ow_effects: bool = True
    ow_low_health: float = 0.3  # heartbeat below this share of health


@dataclass
class UpdateConfig:
    check_automatically: bool = True  # look at GitHub Releases on start and every few hours
    install_automatically: bool = True  # installed app: update without asking (never mid-sync)
    skipped_version: str = ""  # "Skip this version" in the update prompt


@dataclass
class AppConfig:
    devices: list[DeviceConfig] = field(default_factory=list)
    hue_bridges: list[HueBridgeConfig] = field(default_factory=list)
    lights: list[LightConfig] = field(default_factory=list)
    # Areas: sync (and set scenes on) only some of the lights.  active_area is
    # an AreaConfig.id; "" (or an id that no longer exists) = the full room.
    areas: list[AreaConfig] = field(default_factory=list)
    active_area: str = ""
    room: RoomConfig = field(default_factory=RoomConfig)
    sync: SyncSettings = field(default_factory=SyncSettings)
    updates: UpdateConfig = field(default_factory=UpdateConfig)
    version: int = 1

    # -- lookups ---------------------------------------------------------------
    def device(self, device_id: str) -> DeviceConfig | None:
        return next((d for d in self.devices if d.id == device_id), None)

    def hue_bridge(self, bridge_id: str) -> HueBridgeConfig | None:
        return next((b for b in self.hue_bridges if b.id == bridge_id), None)

    def light(self, light_id: str) -> LightConfig | None:
        return next((l for l in self.lights if l.id == light_id), None)

    def area(self, area_id: str | None = None) -> AreaConfig | None:
        """The area with this id; no argument = the active one (None = the full room)."""
        wanted = self.active_area if area_id is None else area_id
        return next((a for a in self.areas if a.id == wanted), None) if wanted else None

    def is_active(self, light: LightConfig) -> bool:
        """Whether sync and scenes drive this light: it is enabled and in the active area."""
        if not light.enabled:
            return False
        area = self.area()
        return area is None or light.id in area.light_ids

    def active_lights(self) -> list[LightConfig]:
        return [l for l in self.lights if self.is_active(l)]

    def prune_areas(self) -> None:
        """Forget lights that no longer exist."""
        known = {l.id for l in self.lights}
        for area in self.areas:
            area.light_ids = [i for i in area.light_ids if i in known]

    # -- (de)serialisation -----------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AppConfig:
        return _from_dict(cls, data)


def _from_dict(cls: type, data: Any) -> Any:
    """Build dataclass `cls` from a dict, ignoring unknown keys (forward compat)."""
    if not isinstance(data, dict):
        return cls()
    hints = typing.get_type_hints(cls)
    kwargs: dict[str, Any] = {}
    for f in dataclasses.fields(cls):
        if f.name not in data:
            continue
        value = data[f.name]
        hint = hints[f.name]
        origin = typing.get_origin(hint)
        if dataclasses.is_dataclass(hint):
            value = _from_dict(hint, value)
        elif origin is list:
            (item_t,) = typing.get_args(hint) or (Any,)
            if dataclasses.is_dataclass(item_t) and isinstance(value, list):
                value = [_from_dict(item_t, v) for v in value]
        kwargs[f.name] = value
    return cls(**kwargs)


CONFIG_FILE = "config.json"


def config_dir(app_name: str = APP_NAME) -> Path:
    """The settings folder: %LOCALAPPDATA%\\LightSync on Windows, ~/.config/LightSync on Linux."""
    return Path(user_config_dir(app_name, appauthor=False))


def default_config_path() -> Path:
    for var in (CONFIG_ENV, LEGACY_CONFIG_ENV):
        override = os.environ.get(var)
        if override:
            return Path(override)
    return config_dir() / CONFIG_FILE


def migrate_legacy_config(new_dir: Path | None = None, old_dir: Path | None = None) -> bool:
    """Copy the EspSync settings folder to LightSync's, the first time LightSync runs.

    Only when the new folder has no config.json yet and the old one has; never
    when a config file was chosen with --config or an environment variable.
    The old folder is left as it is, and its log files aren't copied.
    config.json goes last, so an interrupted copy is simply redone next time.
    Returns True if the settings were copied.
    """
    if new_dir is None:
        if os.environ.get(CONFIG_ENV) or os.environ.get(LEGACY_CONFIG_ENV):
            return False
        new_dir = config_dir()
    old_dir = old_dir or config_dir(LEGACY_APP_NAME)
    old_config = old_dir / CONFIG_FILE
    if (new_dir / CONFIG_FILE).exists() or not old_config.is_file():
        return False
    try:
        new_dir.mkdir(parents=True, exist_ok=True)
        for item in old_dir.iterdir():
            if item.name == CONFIG_FILE or item.name.lower() == "logs" or item.suffix == ".tmp":
                continue
            target = new_dir / item.name
            if target.exists():
                continue
            if item.is_dir():
                shutil.copytree(item, target)
            else:
                shutil.copy2(item, target)
        partial = new_dir / (CONFIG_FILE + ".migrating")
        shutil.copy2(old_config, partial)
        os.replace(partial, new_dir / CONFIG_FILE)
    except OSError as exc:
        log.warning("couldn't copy the settings from %s to %s: %s", old_dir, new_dir, exc)
        return False
    log.info("copied the settings from %s to %s; the old folder is kept", old_dir, new_dir)
    return True


def load_config(path: Path | None = None) -> AppConfig:
    path = path or default_config_path()
    if not path.exists():
        return AppConfig()
    with path.open("r", encoding="utf-8") as fh:
        return AppConfig.from_dict(json.load(fh))


def save_config(config: AppConfig, path: Path | None = None) -> Path:
    path = path or default_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        json.dump(config.to_dict(), fh, indent=2)
    os.replace(tmp, path)
    return path
