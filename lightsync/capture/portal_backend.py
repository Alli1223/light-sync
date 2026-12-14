"""Wayland screen capture via the xdg-desktop-portal ScreenCast API + PipeWire.

Wayland compositors don't let applications read the screen directly (and X11
capture via XWayland sees only black for native Wayland windows).  Instead we
ask the compositor through ``org.freedesktop.portal.ScreenCast``: it shows a
permission dialog where the user picks a monitor, then hands us a PipeWire
remote (a file descriptor) and the node id of the screen's video stream.

* D-Bus: ``jeepney`` (pure Python, blocking I/O, can receive file descriptors).
* Video: GStreamer's ``pipewiresrc`` called directly through ``ctypes`` against
  ``libgstreamer-1.0``, ``libgstapp-1.0`` and ``libgstvideo-1.0`` — no
  PyGObject / ``gi`` build required, so it works in any virtualenv and in
  standalone Linux bundles.  ``videoconvert`` runs in passthrough mode when
  the compositor already delivers BGRx, and the appsink keeps only the newest
  frame (``drop=true max-buffers=1``).  Each frame is mapped zero-copy and
  strided-subsampled in NumPy (~160 px wide), which is sub-millisecond and
  also keeps full-resolution pixels available for ``Frame.probe``.

With ``persist_mode=2`` the portal returns a *restore token*; passing it the
next time re-opens the same monitor without asking again.  Tokens are single
use — every successful Start returns a fresh one — so ``on_restore_token`` is
called each time and the caller must save it.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import logging
import os
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import numpy as np

from .base import TARGET_WIDTH, CaptureBackend, CaptureError, Frame, MonitorInfo, bgra_to_linear, clip_rect

log = logging.getLogger(__name__)

PORTAL_BUS = "org.freedesktop.portal.Desktop"
PORTAL_PATH = "/org/freedesktop/portal/desktop"
SCREENCAST_IFACE = "org.freedesktop.portal.ScreenCast"
REQUEST_IFACE = "org.freedesktop.portal.Request"
SESSION_IFACE = "org.freedesktop.portal.Session"

SOURCE_MONITOR = 1
CURSOR_HIDDEN = 1
PERSIST_UNTIL_REVOKED = 2

# Response codes of org.freedesktop.portal.Request.Response
RESPONSE_OK = 0
RESPONSE_CANCELLED = 1

# GStreamer C constants (stable 1.0 ABI)
_GST_STATE_NULL = 1
_GST_STATE_PLAYING = 4
_GST_STATE_CHANGE_FAILURE = 0
_GST_MESSAGE_EOS = 1 << 0
_GST_MESSAGE_ERROR = 1 << 1
_GST_MSECOND = 1_000_000
_GST_MAP_READ = 1

INSTALL_HINT = (
    "Wayland capture needs GStreamer and its PipeWire plugin: "
    "Debian/Ubuntu `sudo apt install gstreamer1.0-pipewire gstreamer1.0-plugins-base`, "
    "Fedora `sudo dnf install gstreamer1 pipewire-gstreamer gstreamer1-plugins-base`, "
    "Arch `sudo pacman -S gstreamer gst-plugins-base gst-plugin-pipewire`"
)

JEEPNEY_HINT = "Wayland capture needs `jeepney` (`pip install jeepney`)."

try:
    import jeepney
    from jeepney import DBusAddress, MatchRule, Properties, message_bus, new_method_call
    from jeepney.wrappers import DBusErrorResponse, unwrap_msg
except ImportError:  # pragma: no cover - exercised on systems without jeepney
    jeepney = None


# --------------------------------------------------------------------- helpers
def new_token() -> str:
    return "lightsync_" + secrets.token_hex(6)


def request_path(unique_name: str, token: str) -> str:
    """Object path the portal uses for a Request made with `handle_token`."""
    sender = unique_name.lstrip(":").replace(".", "_")
    return f"{PORTAL_PATH}/request/{sender}/{token}"


def unvariant(value: Any) -> Any:
    """jeepney decodes D-Bus variants as (signature, value) tuples."""
    if isinstance(value, tuple) and len(value) == 2 and isinstance(value[0], str):
        return value[1]
    return value


def unvariant_dict(d: dict[str, Any]) -> dict[str, Any]:
    return {k: unvariant(v) for k, v in d.items()}


def select_sources_options(version: int, cursor_modes: int, restore_token: str) -> dict[str, tuple[str, Any]]:
    """Options for ScreenCast.SelectSources: one monitor, cursor hidden, remembered."""
    opts: dict[str, tuple[str, Any]] = {
        "types": ("u", SOURCE_MONITOR),
        "multiple": ("b", False),
    }
    if cursor_modes & CURSOR_HIDDEN:
        # The pointer would otherwise tint whatever light samples the area under it.
        opts["cursor_mode"] = ("u", CURSOR_HIDDEN)
    if version >= 4:  # persist_mode / restore_token were added in version 4
        opts["persist_mode"] = ("u", PERSIST_UNTIL_REVOKED)
        if restore_token:
            opts["restore_token"] = ("s", restore_token)
    return opts


def pipeline_description(fd: int, node_id: int) -> str:
    """GStreamer pipeline: PipeWire node -> BGRx frames in an appsink."""
    return (
        f"pipewiresrc name=src fd={fd} path={node_id} ! "
        "videoconvert ! "
        "video/x-raw,format=BGRx ! "
        "appsink name=sink drop=true max-buffers=1 sync=false emit-signals=false"
    )


def frame_from_bgrx(
    data: bytes | bytearray | memoryview | np.ndarray,
    width: int,
    height: int,
    source_size: tuple[int, int] | None = None,
    *,
    stride: int | None = None,
    offset: int = 0,
    target_width: int = TARGET_WIDTH,
    probe_rect: tuple[int, int, int, int] | None = None,
) -> Frame:
    """BGRx/BGRA buffer (rows may be padded) -> downscaled linear-light Frame."""
    if width <= 0 or height <= 0:
        raise CaptureError(f"bad frame size {width}x{height}")
    buf = data if isinstance(data, np.ndarray) else np.frombuffer(data, dtype=np.uint8)
    avail = len(buf) - offset
    row_stride = (avail // height) if stride is None else stride
    if offset < 0 or row_stride < width * 4 or avail < row_stride * height:
        raise CaptureError(f"short frame: {len(buf)} bytes for {width}x{height} BGRx")
    rows = buf[offset : offset + row_stride * height].reshape(height, row_stride)
    raw = rows[:, : width * 4].reshape(height, width, 4)
    step = max(1, width // target_width) if target_width > 0 else 1
    small = raw[step // 2 :: step, step // 2 :: step] if step > 1 else raw
    probe = None
    rect = clip_rect(probe_rect, width, height) if probe_rect else None
    if rect is not None:
        px, py, pw, ph = rect
        probe = bgra_to_linear(raw[py : py + ph, px : px + pw])
    return Frame(image=bgra_to_linear(small), source_size=source_size or (width, height), probe=probe)


def list_monitors() -> list[MonitorInfo]:
    """The portal can't enumerate outputs: the user picks one in its dialog."""
    return [
        MonitorInfo(
            index=0,
            name="Screen chosen in the system share dialog",
            x=0,
            y=0,
            width=0,
            height=0,
            primary=True,
            hdr=False,
        )
    ]


# ---------------------------------------------------------------------- portal
@dataclass
class PortalStream:
    fd: int  # PipeWire remote, owned by the caller
    node_id: int
    size: tuple[int, int] | None  # stream size in compositor coordinates, if reported
    restore_token: str  # "" when the portal didn't issue one


def open_session_bus():  # noqa: ANN201 - jeepney DBusConnection
    if jeepney is None:
        raise CaptureError(JEEPNEY_HINT, retry=False)
    from jeepney.io.blocking import open_dbus_connection

    try:
        return open_dbus_connection(bus="SESSION", enable_fds=True)
    except Exception as exc:  # noqa: BLE001 - KeyError (no address), OSError, ...
        raise CaptureError(f"cannot connect to the D-Bus session bus: {exc}") from exc


class ScreenCastPortal:
    """Minimal blocking client for ``org.freedesktop.portal.ScreenCast``.

    The portal session lives as long as the D-Bus connection, so keep this
    object open while capturing and `close()` it afterwards.
    """

    def __init__(self, connection: Any = None, abort: Callable[[], bool] | None = None) -> None:
        if jeepney is None:
            raise CaptureError(JEEPNEY_HINT, retry=False)
        self.conn = connection if connection is not None else open_session_bus()
        self.abort = abort or (lambda: False)
        self.addr = DBusAddress(PORTAL_PATH, bus_name=PORTAL_BUS, interface=SCREENCAST_IFACE)
        self.session: str | None = None
        self.version = 0
        self._closed_filter = None
        self._closed = False

    # -- low level -------------------------------------------------------------
    def _call(self, method: str, signature: str, *args: Any, timeout: float = 10.0) -> tuple:
        msg = new_method_call(self.addr, method, signature, args)
        try:
            return unwrap_msg(self.conn.send_and_get_reply(msg, timeout=timeout))
        except DBusErrorResponse as exc:
            name = exc.name or ""
            if any(e in name for e in ("ServiceUnknown", "UnknownInterface", "UnknownMethod", "UnknownObject")):
                raise CaptureError(
                    "this desktop has no screen-cast portal (install xdg-desktop-portal and the backend for your "
                    "desktop, e.g. xdg-desktop-portal-gnome or xdg-desktop-portal-kde)",
                    retry=False,
                ) from exc
            raise CaptureError(f"screen-cast portal {method} failed: {exc.name}: {exc.data}") from exc

    def _property(self, name: str, default: int) -> int:
        try:
            reply = self.conn.send_and_get_reply(Properties(self.addr).get(name), timeout=5.0)
            return int(unvariant(unwrap_msg(reply)[0]))
        except DBusErrorResponse as exc:
            if "ServiceUnknown" in (exc.name or ""):
                raise CaptureError("this desktop has no xdg-desktop-portal service running", retry=False) from exc
            return default

    def _add_match(self, rule: Any) -> None:
        # Signals are only routed to us if the bus knows we want them.
        self.conn.send_and_get_reply(message_bus.AddMatch(rule), timeout=5.0)

    def _request(self, method: str, signature: str, *args: Any, options: dict, timeout: float | None) -> dict:
        """Call a portal method that answers with a Request.Response signal."""
        token = new_token()
        path = request_path(self.conn.unique_name, token)
        rule = MatchRule(type="signal", interface=REQUEST_IFACE, member="Response", path=path)
        with self.conn.filter(rule, bufsize=4) as queue:
            self._add_match(rule)
            (handle,) = self._call(method, signature + "a{sv}", *args, {**options, "handle_token": ("s", token)})
            if handle != path:  # pre-0.9 portals ignore handle_token
                raise CaptureError(f"unexpected portal request path {handle}", retry=False)
            reply = self._wait(queue, method, handle, timeout)
        code, results = reply.body
        if code == RESPONSE_CANCELLED:
            raise CaptureError("screen sharing was cancelled - start sync again to choose a screen", retry=False)
        if code != RESPONSE_OK:
            raise CaptureError(f"screen sharing was refused by the desktop ({method}, code {code})", retry=False)
        return unvariant_dict(results)

    def _wait(self, queue: Any, method: str, handle: str, timeout: float | None) -> Any:
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            try:
                return self.conn.recv_until_filtered(queue, timeout=0.25)
            except TimeoutError:
                pass
            if self.abort():
                self._close_object(handle, REQUEST_IFACE)
                raise CaptureError("screen sharing request abandoned", retry=False)
            if deadline is not None and time.monotonic() > deadline:
                self._close_object(handle, REQUEST_IFACE)
                raise CaptureError(f"the screen-cast portal did not answer {method}")

    def _close_object(self, path: str, interface: str) -> None:
        try:
            msg = new_method_call(DBusAddress(path, bus_name=PORTAL_BUS, interface=interface), "Close")
            self.conn.send_and_get_reply(msg, timeout=2.0)
        except Exception:  # noqa: BLE001 - best effort
            log.debug("closing %s failed", path, exc_info=True)

    # -- API ---------------------------------------------------------------------
    def start(self, restore_token: str = "") -> PortalStream:
        """CreateSession -> SelectSources -> Start -> OpenPipeWireRemote.

        Blocks while the permission dialog is open (no timeout; `abort` is
        polled every 250 ms).
        """
        self.version = self._property("version", 1)
        cursor_modes = self._property("AvailableCursorModes", 0) if self.version >= 2 else 0
        res = self._request("CreateSession", "", options={"session_handle_token": ("s", new_token())}, timeout=30)
        self.session = str(res["session_handle"])
        self._watch_session()
        self._request(
            "SelectSources",
            "o",
            self.session,
            options=select_sources_options(self.version, cursor_modes, restore_token),
            timeout=None,
        )
        res = self._request("Start", "os", self.session, "", options={}, timeout=None)
        streams = res.get("streams") or []
        if not streams:
            raise CaptureError("the screen-cast portal returned no screen")
        node_id, props = streams[0]
        props = unvariant_dict(props)
        size = props.get("size")
        (fd,) = self._call("OpenPipeWireRemote", "oa{sv}", self.session, {})
        raw_fd = fd.to_raw_fd() if hasattr(fd, "to_raw_fd") else int(fd)
        return PortalStream(
            fd=raw_fd,
            node_id=int(node_id),
            size=(int(size[0]), int(size[1])) if size else None,
            restore_token=str(res.get("restore_token", "")),
        )

    def _watch_session(self) -> None:
        rule = MatchRule(type="signal", interface=SESSION_IFACE, member="Closed", path=self.session)
        self._closed_filter = self.conn.filter(rule, bufsize=1)
        self._add_match(rule)

    def session_closed(self) -> bool:
        """True once the compositor has ended the session (user pressed stop)."""
        if self._closed or self._closed_filter is None:
            return self._closed
        try:
            # Returns (and pops) a queued Closed signal, or reads what's pending.
            self.conn.recv_until_filtered(self._closed_filter.queue, timeout=0.001)
            self._closed = True
        except TimeoutError:
            pass
        return self._closed

    def close(self) -> None:
        if self._closed_filter is not None:
            self._closed_filter.close()
            self._closed_filter = None
        if self.session is not None:
            self._close_object(self.session, SESSION_IFACE)
            self.session = None
        try:
            self.conn.close()
        except Exception:  # noqa: BLE001
            pass


# ----------------------------------------------------------- GStreamer (ctypes)
class _GError(ctypes.Structure):
    _fields_ = [("domain", ctypes.c_uint32), ("code", ctypes.c_int), ("message", ctypes.c_char_p)]


class _GstMapInfo(ctypes.Structure):
    _fields_ = [
        ("memory", ctypes.c_void_p),
        ("flags", ctypes.c_int),
        ("data", ctypes.c_void_p),
        ("size", ctypes.c_size_t),
        ("maxsize", ctypes.c_size_t),
        ("user_data", ctypes.c_void_p * 4),
        ("_gst_reserved", ctypes.c_void_p * 4),
    ]


class _GstMeta(ctypes.Structure):
    _fields_ = [("info", ctypes.c_void_p), ("flags", ctypes.c_int)]


class _GstVideoMeta(ctypes.Structure):
    _fields_ = [
        ("meta", _GstMeta),
        ("buffer", ctypes.c_void_p),
        ("flags", ctypes.c_int),
        ("format", ctypes.c_int),
        ("id", ctypes.c_int),
        ("width", ctypes.c_uint),
        ("height", ctypes.c_uint),
        ("n_planes", ctypes.c_uint),
        ("offset", ctypes.c_size_t * 4),
        ("stride", ctypes.c_int * 4),
    ]


def _load_cdll(soname: str, fallback_name: str) -> ctypes.CDLL:
    try:
        return ctypes.CDLL(soname)
    except OSError:
        found = ctypes.util.find_library(fallback_name)
        if found:
            return ctypes.CDLL(found)
        raise


class _GstLib:
    """Minimal ctypes binding to libgstreamer-1.0 + libgstapp-1.0 + libgstvideo-1.0."""

    def __init__(self) -> None:
        try:
            gst = _load_cdll("libgstreamer-1.0.so.0", "gstreamer-1.0")
            gstapp = _load_cdll("libgstapp-1.0.so.0", "gstapp-1.0")
            glib = _load_cdll("libglib-2.0.so.0", "glib-2.0")
        except OSError as exc:
            raise CaptureError(f"GStreamer libraries are missing ({exc}). {INSTALL_HINT}", retry=False) from exc
        try:
            gstvideo: ctypes.CDLL | None = _load_cdll("libgstvideo-1.0.so.0", "gstvideo-1.0")
        except OSError:
            gstvideo = None

        c_vp = ctypes.c_void_p
        c_cp = ctypes.c_char_p
        c_int = ctypes.c_int
        c_uint = ctypes.c_uint

        gst.gst_is_initialized.argtypes = []
        gst.gst_is_initialized.restype = c_int
        gst.gst_init.argtypes = [c_vp, c_vp]
        gst.gst_init.restype = None
        gst.gst_element_factory_find.argtypes = [c_cp]
        gst.gst_element_factory_find.restype = c_vp
        gst.gst_parse_launch.argtypes = [c_cp, ctypes.POINTER(ctypes.POINTER(_GError))]
        gst.gst_parse_launch.restype = c_vp
        gst.gst_bin_get_by_name.argtypes = [c_vp, c_cp]
        gst.gst_bin_get_by_name.restype = c_vp
        gst.gst_element_get_bus.argtypes = [c_vp]
        gst.gst_element_get_bus.restype = c_vp
        gst.gst_element_set_state.argtypes = [c_vp, c_int]
        gst.gst_element_set_state.restype = c_int
        gst.gst_bus_pop_filtered.argtypes = [c_vp, c_uint]
        gst.gst_bus_pop_filtered.restype = c_vp
        gst.gst_message_parse_error.argtypes = [c_vp, ctypes.POINTER(ctypes.POINTER(_GError)), ctypes.POINTER(c_vp)]
        gst.gst_message_parse_error.restype = None
        gst.gst_sample_get_caps.argtypes = [c_vp]
        gst.gst_sample_get_caps.restype = c_vp
        gst.gst_sample_get_buffer.argtypes = [c_vp]
        gst.gst_sample_get_buffer.restype = c_vp
        gst.gst_caps_get_size.argtypes = [c_vp]
        gst.gst_caps_get_size.restype = c_uint
        gst.gst_caps_get_structure.argtypes = [c_vp, c_uint]
        gst.gst_caps_get_structure.restype = c_vp
        gst.gst_structure_get_int.argtypes = [c_vp, c_cp, ctypes.POINTER(c_int)]
        gst.gst_structure_get_int.restype = c_int
        gst.gst_buffer_map.argtypes = [c_vp, ctypes.POINTER(_GstMapInfo), c_int]
        gst.gst_buffer_map.restype = c_int
        gst.gst_buffer_unmap.argtypes = [c_vp, ctypes.POINTER(_GstMapInfo)]
        gst.gst_buffer_unmap.restype = None
        gst.gst_mini_object_unref.argtypes = [c_vp]
        gst.gst_mini_object_unref.restype = None
        gst.gst_object_unref.argtypes = [c_vp]
        gst.gst_object_unref.restype = None

        gstapp.gst_app_sink_try_pull_sample.argtypes = [c_vp, ctypes.c_uint64]
        gstapp.gst_app_sink_try_pull_sample.restype = c_vp

        if gstvideo is not None:
            gstvideo.gst_buffer_get_video_meta.argtypes = [c_vp]
            gstvideo.gst_buffer_get_video_meta.restype = ctypes.POINTER(_GstVideoMeta)

        glib.g_error_free.argtypes = [ctypes.POINTER(_GError)]
        glib.g_error_free.restype = None
        glib.g_free.argtypes = [c_vp]
        glib.g_free.restype = None

        self.gst = gst
        self.gstapp = gstapp
        self.gstvideo = gstvideo
        self.glib = glib

        if not gst.gst_is_initialized():
            gst.gst_init(None, None)
        fac = gst.gst_element_factory_find(b"pipewiresrc")
        if not fac:
            raise CaptureError(f"GStreamer's PipeWire plugin (pipewiresrc) is missing. {INSTALL_HINT}", retry=False)
        gst.gst_object_unref(fac)

    def open_pipeline(self, description: str) -> _GstPipeline:
        return _GstPipeline(self, description)


class _GstPipeline:
    """Running GStreamer pipeline with an appsink named ``sink`` and source named ``src``."""

    def __init__(self, lib: _GstLib, description: str) -> None:
        self._lib = lib
        self._pipe: int | None = None
        self._sink: int | None = None
        self._src: int | None = None
        self._bus: int | None = None

        err = ctypes.POINTER(_GError)()
        pipe = lib.gst.gst_parse_launch(description.encode("utf-8"), ctypes.byref(err))
        if err:
            msg = err.contents.message.decode("utf-8", errors="replace") if err.contents.message else "parse error"
            lib.glib.g_error_free(err)
            if pipe:
                lib.gst.gst_object_unref(pipe)
            raise CaptureError(f"could not build the PipeWire capture pipeline: {msg}", retry=False)
        if not pipe:
            raise CaptureError("could not build the PipeWire capture pipeline", retry=False)
        self._pipe = pipe
        self._sink = lib.gst.gst_bin_get_by_name(pipe, b"sink")
        self._src = lib.gst.gst_bin_get_by_name(pipe, b"src")
        self._bus = lib.gst.gst_element_get_bus(pipe)
        if not (self._sink and self._src and self._bus):
            self.close()
            raise CaptureError("PipeWire capture pipeline is missing sink/src/bus", retry=False)
        if lib.gst.gst_element_set_state(pipe, _GST_STATE_PLAYING) == _GST_STATE_CHANGE_FAILURE:
            try:
                self.check_bus()
            finally:
                self.close()
            raise CaptureError("could not start PipeWire capture")
        self.check_bus()

    def check_bus(self) -> None:
        if not self._bus:
            return
        gst = self._lib.gst
        err_msg = gst.gst_bus_pop_filtered(self._bus, _GST_MESSAGE_ERROR)
        if err_msg:
            gerr = ctypes.POINTER(_GError)()
            debug = ctypes.c_void_p()
            try:
                gst.gst_message_parse_error(err_msg, ctypes.byref(gerr), ctypes.byref(debug))
                text = (
                    gerr.contents.message.decode("utf-8", errors="replace")
                    if gerr and gerr.contents.message
                    else "unknown GStreamer error"
                )
                dbg_text = ctypes.string_at(debug).decode("utf-8", errors="replace") if debug else ""
            finally:
                if gerr:
                    self._lib.glib.g_error_free(gerr)
                if debug:
                    self._lib.glib.g_free(debug)
                gst.gst_mini_object_unref(err_msg)
            log.debug("pipewiresrc error: %s (%s)", text, dbg_text)
            raise CaptureError(f"PipeWire capture failed: {text}")
        eos_msg = gst.gst_bus_pop_filtered(self._bus, _GST_MESSAGE_EOS)
        if eos_msg:
            gst.gst_mini_object_unref(eos_msg)
            raise CaptureError("screen sharing ended - start sync again to share", retry=False)

    def pull_frame(
        self,
        timeout_ms: int,
        *,
        target_width: int = TARGET_WIDTH,
        probe_rect: tuple[int, int, int, int] | None = None,
    ) -> Frame | None:
        if not self._sink:
            raise CaptureError("capture is closed")
        sample = self._lib.gstapp.gst_app_sink_try_pull_sample(self._sink, max(1, timeout_ms) * _GST_MSECOND)
        if not sample:
            return None
        gst = self._lib.gst
        try:
            caps = gst.gst_sample_get_caps(sample)
            if not caps or gst.gst_caps_get_size(caps) == 0:
                return None
            st = gst.gst_caps_get_structure(caps, 0)
            w, h = ctypes.c_int(), ctypes.c_int()
            if not (
                gst.gst_structure_get_int(st, b"width", ctypes.byref(w))
                and gst.gst_structure_get_int(st, b"height", ctypes.byref(h))
            ):
                return None
            width, height = w.value, h.value
            buf = gst.gst_sample_get_buffer(sample)
            if not buf:
                return None
            info = _GstMapInfo()
            if not gst.gst_buffer_map(buf, ctypes.byref(info), _GST_MAP_READ):
                return None
            try:
                if not info.data or info.size <= 0:
                    return None
                offset = 0
                stride: int | None = None
                if self._lib.gstvideo is not None:
                    meta_ptr = self._lib.gstvideo.gst_buffer_get_video_meta(buf)
                    if meta_ptr:
                        meta = meta_ptr.contents
                        if (
                            meta.width == width
                            and meta.height == height
                            and meta.stride[0] >= width * 4
                            and meta.offset[0] + meta.stride[0] * height <= info.size
                        ):
                            offset = int(meta.offset[0])
                            stride = int(meta.stride[0])
                raw = np.ctypeslib.as_array((ctypes.c_uint8 * info.size).from_address(info.data))
                return frame_from_bgrx(
                    raw,
                    width,
                    height,
                    (width, height),
                    stride=stride,
                    offset=offset,
                    target_width=target_width,
                    probe_rect=probe_rect,
                )
            finally:
                gst.gst_buffer_unmap(buf, ctypes.byref(info))
        finally:
            gst.gst_mini_object_unref(sample)

    def close(self) -> None:
        gst = self._lib.gst
        if self._pipe:
            gst.gst_element_set_state(self._pipe, _GST_STATE_NULL)
        for attr in ("_bus", "_sink", "_src", "_pipe"):
            ptr = getattr(self, attr)
            if ptr:
                gst.gst_object_unref(ptr)
                setattr(self, attr, None)


_gst_lock = threading.Lock()
_gst_lib: _GstLib | None = None


def load_gstreamer() -> Any:
    """Initialise GStreamer via ctypes and confirm ``pipewiresrc`` is installed."""
    global _gst_lib
    with _gst_lock:
        if _gst_lib is None:
            _gst_lib = _GstLib()
        return _gst_lib


# --------------------------------------------------------------------- backend
class PortalBackend(CaptureBackend):
    """Capture through xdg-desktop-portal + PipeWire (GNOME, KDE, wlroots...)."""

    name = "portal"

    def __init__(
        self,
        restore_token: str = "",
        on_restore_token: Callable[[str], None] | None = None,
        abort: Callable[[], bool] | None = None,
        width: int = TARGET_WIDTH,
    ) -> None:
        super().__init__(monitor=0)
        gst = load_gstreamer()  # fail before showing a dialog if we couldn't use the result
        self._width = width
        self._pipeline: Any = None
        self._fd = -1
        self._portal: ScreenCastPortal | None = ScreenCastPortal(abort=abort)
        self._last_poll = time.monotonic()
        try:
            stream = self._portal.start(restore_token)
            if on_restore_token is not None:
                on_restore_token(stream.restore_token)  # the old token is spent either way
            self._fd = stream.fd
            log.info(
                "portal screen cast: node %s, size %s, portal v%s",
                stream.node_id,
                stream.size,
                self._portal.version,
            )
            self._pipeline = gst.open_pipeline(pipeline_description(stream.fd, stream.node_id))
        except BaseException:
            self.close()
            raise

    def grab(self, timeout_ms: int = 100) -> Frame | None:
        if self._pipeline is None:
            raise CaptureError("capture is closed")
        frame = self._pipeline.pull_frame(timeout_ms, target_width=self._width, probe_rect=self.probe_rect)
        if frame is None:
            self._pipeline.check_bus()
            now = time.monotonic()
            if now - self._last_poll > 1.0:  # static screen: is the session still alive?
                self._last_poll = now
                if self._portal is not None and self._portal.session_closed():
                    raise CaptureError("screen sharing was stopped - start sync again to share", retry=False)
            return None
        return frame

    def close(self) -> None:
        if self._pipeline is not None:
            self._pipeline.close()
            self._pipeline = None
        if self._fd >= 0:  # pipewiresrc dup()s the fd; ours is still ours to close
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = -1
        if self._portal is not None:
            self._portal.close()
            self._portal = None
