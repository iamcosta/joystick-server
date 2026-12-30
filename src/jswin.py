import ctypes
import json
import os
from pathlib import Path
import socket
import threading
import time
import tkinter as tk
from tkinter import messagebox
import pyvjoystick.vigem as vg

try:
    from screen_stream import (
        StreamConfig,
        StreamHTTPServer,
        start_stream_server,
        stop_stream_server,
    )
except ImportError:
    from src.screen_stream import (
        StreamConfig,
        StreamHTTPServer,
        start_stream_server,
        stop_stream_server,
    )

HOST = "0.0.0.0"
DEFAULT_PORT = 65432
DEFAULT_STREAM_PORT = 8765

CONFIG_PATH = Path(os.getenv("APPDATA", Path.home())) / "JoystickServer" / "config.json"
DEFAULT_CONFIG = {
    "fps": 50,
    "scale": 0.6,
    "quality": 45,
}


def load_config() -> dict:
    try:
        if CONFIG_PATH.exists():
            data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {**DEFAULT_CONFIG, **data}
    except Exception as exc:
        print(f"Failed to load config: {exc}")
    return dict(DEFAULT_CONFIG)


def save_config(cfg: dict) -> None:
    try:
        CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        CONFIG_PATH.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    except Exception as exc:
        print(f"Failed to save config: {exc}")

# ── server / joystick state ────────────────────────────────────────────────────

_server: socket.socket | None = None
_server_thread: threading.Thread | None = None
_mouse_thread: threading.Thread | None = None
_mouse_stop_event = threading.Event()
_stream_server: StreamHTTPServer | None = None
_stream_thread: threading.Thread | None = None

_state_lock = threading.Lock()
_input_mode: str = "joystick"  # "joystick" | "mouse"
_mouse_sensitivity: float = 14.0
_mouse_left_down: bool = False
_mouse_right_down: bool = False
_held_keys: set[int] = set()

MOUSE_DEADZONE = 0.15
MOUSE_TICK_HZ = 120
SCROLL_MAX_DELTA = 120  # standard Windows wheel notch

axisLX = float(0)
axisLY = float(0)
axisRX = float(0)
axisRY = float(0)

# ── Windows SendInput helpers (zero external deps) ─────────────────────────────

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x1000

KEYEVENTF_KEYUP = 0x0002
VK_TAB = 0x09      # Tab key
VK_SHIFT = 0x10    # Shift key
VK_CONTROL = 0x11  # Ctrl key
VK_MENU = 0x12     # Alt key
VK_ESCAPE = 0x1B   # Esc key
VK_LEFT = 0x25     # Left arrow
VK_UP = 0x26       # Up arrow
VK_RIGHT = 0x27    # Right arrow
VK_DOWN = 0x28     # Down arrow
VK_APPS = 0x5D     # Context menu key

TRIGGER_KEY_THRESHOLD = 512  # ~50% press for analog LT/RT

ULONG_PTR = ctypes.c_size_t


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", ctypes.c_long),
        ("dy", ctypes.c_long),
        ("mouseData", ctypes.c_ulong),
        ("dwFlags", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("dwExtraInfo", ULONG_PTR),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", ctypes.c_ushort),
        ("wScan", ctypes.c_ushort),
        ("dwFlags", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("dwExtraInfo", ULONG_PTR),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", _MOUSEINPUT),
        ("ki", _KEYBDINPUT),
    ]


class _INPUT(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_ulong),
        ("union", _INPUT_UNION),
    ]


_user32 = ctypes.windll.user32


def _send_mouse(dx: int = 0, dy: int = 0, data: int = 0, flags: int = 0):
    inp = _INPUT(
        type=INPUT_MOUSE,
        union=_INPUT_UNION(mi=_MOUSEINPUT(dx, dy, data & 0xFFFFFFFF, flags, 0, 0)),
    )
    _user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT))


def _send_key(vk: int, key_up: bool = False):
    flags = KEYEVENTF_KEYUP if key_up else 0
    inp = _INPUT(
        type=INPUT_KEYBOARD,
        union=_INPUT_UNION(ki=_KEYBDINPUT(vk, 0, flags, 0, 0)),
    )
    _user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT))


def _release_mouse_buttons():
    global _mouse_left_down, _mouse_right_down
    if _mouse_left_down:
        _send_mouse(flags=MOUSEEVENTF_LEFTUP)
        _mouse_left_down = False
    if _mouse_right_down:
        _send_mouse(flags=MOUSEEVENTF_RIGHTUP)
        _mouse_right_down = False
    for vk in list(_held_keys):
        _send_key(vk, key_up=True)
    _held_keys.clear()


def _set_key_state(vk: int, pressed: bool):
    if pressed and vk not in _held_keys:
        _send_key(vk, key_up=False)
        _held_keys.add(vk)
    elif not pressed and vk in _held_keys:
        _send_key(vk, key_up=True)
        _held_keys.discard(vk)


def _apply_deadzone(value: float, deadzone: float = MOUSE_DEADZONE) -> float:
    mag = abs(value)
    if mag < deadzone:
        return 0.0
    scaled = (mag - deadzone) / (1.0 - deadzone)
    # quadratic curve for fine precision at low tilt and fast movement at full tilt
    curved = scaled * scaled
    return curved if value >= 0 else -curved


def _mouse_loop(stop_event: threading.Event):
    interval = 1.0 / MOUSE_TICK_HZ
    rem_x = 0.0
    rem_y = 0.0
    rem_scroll_y = 0.0
    rem_scroll_x = 0.0

    while not stop_event.is_set():
        with _state_lock:
            mode = _input_mode
            sens = _mouse_sensitivity
            lx, ly, rx, ry = axisLX, axisLY, axisRX, axisRY

        if mode == "mouse":
            mx = _apply_deadzone(lx) * sens
            # axisLY is already inverted (+1 = up) for ViGEm; Windows Y grows downward
            my = -_apply_deadzone(ly) * sens

            rem_x += mx
            rem_y += my
            dx = int(rem_x)
            dy = int(rem_y)
            rem_x -= dx
            rem_y -= dy

            if dx != 0 or dy != 0:
                _send_mouse(dx=dx, dy=dy, flags=MOUSEEVENTF_MOVE)

            # Right stick scrolling (scaled smoothly by tick rate)
            sy = _apply_deadzone(ry) * (SCROLL_MAX_DELTA * 0.35)
            sx = _apply_deadzone(rx) * (SCROLL_MAX_DELTA * 0.35)
            rem_scroll_y += sy
            rem_scroll_x += sx
            wdy = int(rem_scroll_y)
            wdx = int(rem_scroll_x)
            rem_scroll_y -= wdy
            rem_scroll_x -= wdx

            if wdy != 0:
                _send_mouse(data=wdy, flags=MOUSEEVENTF_WHEEL)
            if wdx != 0:
                _send_mouse(data=wdx, flags=MOUSEEVENTF_HWHEEL)
            stop_event.wait(interval)
        else:
            rem_x = rem_y = rem_scroll_y = rem_scroll_x = 0.0
            stop_event.wait(0.05)

    _release_mouse_buttons()

# ── networking helpers ─────────────────────────────────────────────────────────

def create_server(host: str = HOST, port: int = DEFAULT_PORT) -> socket.socket:
    server = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        server.bind((host, port))
        print(f"Server successfully started on {host}:{port}")
        return server
    except Exception as exc:
        print(f"Failed to start server: {exc}")
        raise

def close_server(server: socket.socket):
    server.close()
    print("Server closed")

# ── joystick loop (runs in background thread) ──────────────────────────────────

def joystick_control(server: socket.socket):
    global axisLX, axisLY, axisRX, axisRY
    global _input_mode, _mouse_sensitivity
    global _mouse_left_down, _mouse_right_down

    gp = vg.VX360Gamepad()
    last_mode = "joystick"
    XBUTTON_MAPPER = {
        "304": vg.XUSB_BUTTON.XUSB_GAMEPAD_A,
        "305": vg.XUSB_BUTTON.XUSB_GAMEPAD_B,
        "307": vg.XUSB_BUTTON.XUSB_GAMEPAD_X,
        "308": vg.XUSB_BUTTON.XUSB_GAMEPAD_Y,
        "315": vg.XUSB_BUTTON.XUSB_GAMEPAD_START,
        "314": vg.XUSB_BUTTON.XUSB_GAMEPAD_BACK,
        "317": vg.XUSB_BUTTON.XUSB_GAMEPAD_LEFT_THUMB,
        "318": vg.XUSB_BUTTON.XUSB_GAMEPAD_RIGHT_THUMB,
        "310": vg.XUSB_BUTTON.XUSB_GAMEPAD_LEFT_SHOULDER,
        "311": vg.XUSB_BUTTON.XUSB_GAMEPAD_RIGHT_SHOULDER,
        "DPU": vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_UP,
        "DPD": vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_DOWN,
        "DPL": vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_LEFT,
        "DPR": vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_RIGHT,
    }
    try:
        while True:
            data, addr = server.recvfrom(1024)
            recv_input: str = data.decode("utf-8")
            if ":" not in recv_input:
                continue

            data_members = recv_input.split(":")
            msg_type = data_members[0]
            if msg_type == "MODE" and len(data_members) >= 2:
                requested = data_members[1].strip().lower()
                if requested in ("joystick", "mouse"):
                    with _state_lock:
                        _input_mode = requested
                continue
            if msg_type == "SENS" and len(data_members) >= 2:
                try:
                    sens = max(1.0, min(40.0, float(data_members[1])))
                    with _state_lock:
                        _mouse_sensitivity = sens
                except ValueError:
                    pass
                continue
            if len(data_members) < 3:
                continue
            code = data_members[1]
            val = data_members[2]

            # Update shared analog state regardless of mode
            if code == "0":
                axisLX = float(val) / 32767
            elif code == "1":
                axisLY = float(val) / -32767
            elif code == "3":
                axisRX = float(val) / 32767
            elif code == "4":
                axisRY = float(val) / -32767

            with _state_lock:
                mode = _input_mode

            # Handle clean transitions between modes
            if mode != last_mode:
                if mode == "mouse":
                    gp.reset()
                    gp.update()
                else:
                    _release_mouse_buttons()
                last_mode = mode

            if mode == "mouse":
                if msg_type == "BTN":
                    pressed = val == "1"
                    if code == "305":  # B -> left click
                        if pressed and not _mouse_left_down:
                            _send_mouse(flags=MOUSEEVENTF_LEFTDOWN)
                            _mouse_left_down = True
                        elif not pressed and _mouse_left_down:
                            _send_mouse(flags=MOUSEEVENTF_LEFTUP)
                            _mouse_left_down = False
                    elif code == "308":  # Y -> right click
                        if pressed and not _mouse_right_down:
                            _send_mouse(flags=MOUSEEVENTF_RIGHTDOWN)
                            _mouse_right_down = True
                        elif not pressed and _mouse_right_down:
                            _send_mouse(flags=MOUSEEVENTF_RIGHTUP)
                            _mouse_right_down = False
                    elif code == "315":  # Start -> context menu key
                        _set_key_state(VK_APPS, pressed)
                    elif code == "314":  # Back -> Esc key
                        _set_key_state(VK_ESCAPE, pressed)
                    elif code == "310":  # LB -> Shift
                        _set_key_state(VK_SHIFT, pressed)
                    elif code == "311":  # RB -> Tab
                        _set_key_state(VK_TAB, pressed)
                elif msg_type == "AXIS":
                    if code == "5":  # LT -> Ctrl
                        _set_key_state(VK_CONTROL, float(val) >= TRIGGER_KEY_THRESHOLD)
                    elif code == "2":  # RT -> Alt
                        _set_key_state(VK_MENU, float(val) >= TRIGGER_KEY_THRESHOLD)
                    elif code == "17":  # D-Pad Y -> Up / Down
                        _set_key_state(VK_UP, val == "-1")
                        _set_key_state(VK_DOWN, val == "1")
                    elif code == "16":  # D-Pad X -> Left / Right
                        _set_key_state(VK_LEFT, val == "-1")
                        _set_key_state(VK_RIGHT, val == "1")
                continue

            # ── Joystick (ViGEm) mode ─────────────────────────────────────────
            if msg_type == "BTN" and code in XBUTTON_MAPPER:
                if val == "1":
                    gp.press_button(button=XBUTTON_MAPPER[code])
                elif val == "0":
                    gp.release_button(button=XBUTTON_MAPPER[code])
            elif msg_type == "AXIS":
                if code == "17":
                    if val == "-1":
                        gp.press_button(button=XBUTTON_MAPPER["DPU"])
                    elif val == "1":
                        gp.press_button(button=XBUTTON_MAPPER["DPD"])
                    else:
                        gp.release_button(button=XBUTTON_MAPPER["DPU"])
                        gp.release_button(button=XBUTTON_MAPPER["DPD"])
                elif code == "16":
                    if val == "-1":
                        gp.press_button(button=XBUTTON_MAPPER["DPL"])
                    elif val == "1":
                        gp.press_button(button=XBUTTON_MAPPER["DPR"])
                    else:
                        gp.release_button(button=XBUTTON_MAPPER["DPL"])
                        gp.release_button(button=XBUTTON_MAPPER["DPR"])
            if code == "5":
                gp.left_trigger_float(float(val) / 1023)
            if code == "2":
                gp.right_trigger_float(float(val) / 1023)

            gp.left_joystick_float(x_value_float=axisLX, y_value_float=axisLY)
            gp.right_joystick_float(x_value_float=axisRX, y_value_float=axisRY)
            gp.update()
    except OSError:
        print("Server socket closed, joystick loop stopped.")
    except Exception as exc:
        print(f"Joystick loop error: {exc}")
    finally:
        _release_mouse_buttons()

# ── colour palette ─────────────────────────────────────────────────────────────

C = {
    "bg":        "#0d0d12",
    "surface":   "#16161f",
    "surface2":  "#1e1e2a",
    "border":    "#2a2a3d",
    "accent":    "#6d28d9",
    "accent2":   "#8b5cf6",
    "green":     "#16a34a",
    "green_h":   "#22c55e",
    "green_glow":"#052e16",
    "red":       "#dc2626",
    "red_h":     "#ef4444",
    "text":      "#f1f5f9",
    "text2":     "#94a3b8",
    "muted":     "#475569",
    "entry_bg":  "#0a0a10",
}

# ── custom rounded button ──────────────────────────────────────────────────────

class RoundButton(tk.Canvas):
    """Canvas button with rounded corners that updates label/colour at runtime."""

    W, H, R = 280, 44, 11

    def __init__(self, parent, label, bg, hover, command):
        super().__init__(
            parent,
            width=self.W, height=self.H,
            bg=C["surface2"], highlightthickness=0, cursor="hand2",
        )
        self._label   = label
        self._bg      = bg
        self._hover   = hover
        self._command = command
        self._over    = False
        self._draw(bg)
        self.bind("<Enter>",    lambda _: self._enter())
        self.bind("<Leave>",    lambda _: self._leave())
        self.bind("<Button-1>", lambda _: self._click())

    def _draw(self, fill):
        w, h, r = self.W, self.H, self.R
        self.delete("all")
        # filled rounded rectangle built from arcs + rects
        for x0, y0, x1, y1, start in (
            (0,     0,     2*r,   2*r,   90),
            (w-2*r, 0,     w,     2*r,   0),
            (0,     h-2*r, 2*r,   h,     180),
            (w-2*r, h-2*r, w,     h,     270),
        ):
            self.create_arc(x0, y0, x1, y1, start=start, extent=90,
                            fill=fill, outline=fill)
        self.create_rectangle(r, 0, w-r, h, fill=fill, outline=fill)
        self.create_rectangle(0, r, w, h-r, fill=fill, outline=fill)
        self.create_text(w // 2, h // 2, text=self._label,
                         fill="white", font=("Segoe UI", 10, "bold"))

    def set_style(self, label: str, bg: str, hover: str):
        self._label = label
        self._bg    = bg
        self._hover = hover
        self._draw(hover if self._over else bg)

    def _enter(self):
        self._over = True
        self._draw(self._hover)

    def _leave(self):
        self._over = False
        self._draw(self._bg)

    def _click(self):
        self._command()


# ── main window ────────────────────────────────────────────────────────────────

class JoystickServerApp(tk.Tk):

    def __init__(self):
        super().__init__()
        self.title("Joystick Server")
        self.resizable(False, False)
        self.configure(bg=C["bg"])
        self._running   = False
        self._pulse_on  = False
        self._saved_cfg = load_config()
        self._build_ui()

    # ── layout ────────────────────────────────────────────────────────────────

    def _build_ui(self):
        # gradient-like top bar (two thin strips)
        tk.Frame(self, bg=C["accent"],  height=3).pack(fill="x")
        tk.Frame(self, bg=C["accent2"], height=1).pack(fill="x")

        # ── header ────────────────────────────────────────────────────────────
        hdr = tk.Frame(self, bg=C["bg"], pady=18)
        hdr.pack(fill="x")

        icon_lbl = tk.Label(hdr, text="🎮", font=("Segoe UI", 26),
                            bg=C["bg"], fg=C["text"])
        icon_lbl.pack()
        tk.Label(hdr, text="Joystick Server",
                 font=("Segoe UI", 15, "bold"),
                 fg=C["text"], bg=C["bg"]).pack()
        tk.Label(hdr, text="Virtual gamepad via UDP",
                 font=("Segoe UI", 9),
                 fg=C["text2"], bg=C["bg"]).pack(pady=(2, 0))

        # ── card ──────────────────────────────────────────────────────────────
        card = tk.Frame(self, bg=C["surface"],
                        highlightbackground=C["border"], highlightthickness=1)
        card.pack(padx=28, pady=(4, 20), fill="x")

        inner = tk.Frame(card, bg=C["surface"], padx=22, pady=22)
        inner.pack(fill="x")

        # host IP row
        tk.Label(inner, text="HOST IP",
                 font=("Segoe UI", 8, "bold"),
                 fg=C["text2"], bg=C["surface"]).pack(anchor="w", pady=(0, 4))

        ip_frame = tk.Frame(inner, bg=C["entry_bg"],
                            highlightbackground=C["border"], highlightthickness=1)
        ip_frame.pack(fill="x", pady=(0, 16))

        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("8.8.8.8", 80))
            host_ip = s.getsockname()[0]
            s.close()
        except Exception:
            host_ip = "Unavailable"

        tk.Label(ip_frame, text=host_ip,
                 font=("Consolas", 13, "bold"),
                 fg=C["accent2"], bg=C["entry_bg"],
                 bd=8, relief="flat", justify="center").pack(fill="x")

        # port label row
        port_hdr = tk.Frame(inner, bg=C["surface"])
        port_hdr.pack(fill="x", pady=(0, 4))
        tk.Label(port_hdr, text="SERVER PORT",
                 font=("Segoe UI", 8, "bold"),
                 fg=C["text2"], bg=C["surface"]).pack(side="left")

        # port entry with accent border
        ef = tk.Frame(inner, bg=C["entry_bg"],
                      highlightbackground=C["accent2"], highlightthickness=1)
        ef.pack(fill="x", pady=(0, 14))

        self.port_var = tk.StringVar(value=str(DEFAULT_PORT))
        self.port_entry = tk.Entry(
            ef,
            textvariable=self.port_var,
            font=("Consolas", 13, "bold"),
            fg=C["text"], bg=C["entry_bg"],
            insertbackground=C["accent2"],
            relief="flat", highlightthickness=0, bd=8,
            justify="center",
        )
        self.port_entry.pack(fill="x")

        # screen stream toggle & port
        stream_hdr = tk.Frame(inner, bg=C["surface"])
        stream_hdr.pack(fill="x", pady=(0, 4))

        self.stream_enabled_var = tk.BooleanVar(value=True)
        self.stream_chk = tk.Checkbutton(
            stream_hdr,
            text="SCREEN STREAM PORT",
            variable=self.stream_enabled_var,
            font=("Segoe UI", 8, "bold"),
            fg=C["text2"], bg=C["surface"],
            activebackground=C["surface"], activeforeground=C["text"],
            selectcolor=C["entry_bg"],
            command=self._on_stream_toggle,
        )
        self.stream_chk.pack(side="left")

        sef = tk.Frame(inner, bg=C["entry_bg"],
                       highlightbackground=C["border"], highlightthickness=1)
        sef.pack(fill="x", pady=(0, 12))

        self.stream_port_var = tk.StringVar(value=str(DEFAULT_STREAM_PORT))
        self.stream_port_entry = tk.Entry(
            sef,
            textvariable=self.stream_port_var,
            font=("Consolas", 13, "bold"),
            fg=C["text"], bg=C["entry_bg"],
            insertbackground=C["accent2"],
            relief="flat", highlightthickness=0, bd=8,
            justify="center",
        )
        self.stream_port_entry.pack(fill="x")

        # stream config row: FPS, SCALE, QUALITY
        cfg_row = tk.Frame(inner, bg=C["surface"])
        cfg_row.pack(fill="x", pady=(0, 18))

        def _make_cfg_field(parent, label, default_val, padx=(0, 0)):
            col = tk.Frame(parent, bg=C["surface"])
            col.pack(side="left", fill="x", expand=True, padx=padx)
            tk.Label(
                col, text=label,
                font=("Segoe UI", 8, "bold"),
                fg=C["text2"], bg=C["surface"],
            ).pack(anchor="w", pady=(0, 4))
            box = tk.Frame(col, bg=C["entry_bg"],
                           highlightbackground=C["border"], highlightthickness=1)
            box.pack(fill="x")
            var = tk.StringVar(value=default_val)
            entry = tk.Entry(
                box,
                textvariable=var,
                font=("Consolas", 11, "bold"),
                fg=C["text"], bg=C["entry_bg"],
                insertbackground=C["accent2"],
                relief="flat", highlightthickness=0, bd=6,
                justify="center", width=6,
            )
            entry.pack(fill="x")
            return var, entry

        self.fps_var, self.fps_entry = _make_cfg_field(
            cfg_row, "FPS", str(self._saved_cfg.get("fps", 50)), padx=(0, 6)
        )
        self.scale_var, self.scale_entry = _make_cfg_field(
            cfg_row, "SCALE", str(self._saved_cfg.get("scale", 0.6)), padx=(0, 6)
        )
        self.quality_var, self.quality_entry = _make_cfg_field(
            cfg_row, "QUALITY", str(self._saved_cfg.get("quality", 45))
        )

        # toggle button (start / stop)
        self.toggle_btn = RoundButton(
            inner,
            label="▶   Start Server",
            bg=C["green"], hover=C["green_h"],
            command=self._on_toggle,
        )
        self.toggle_btn.pack()

        # ── status bar ────────────────────────────────────────────────────────
        sf = tk.Frame(self, bg=C["bg"], pady=10)
        sf.pack(fill="x", padx=28)

        self._dot = tk.Canvas(sf, width=12, height=12,
                              bg=C["bg"], highlightthickness=0)
        self._dot.pack(side="left", padx=(0, 8))
        self._dot_id = self._dot.create_oval(1, 1, 11, 11,
                                             fill=C["muted"], outline="")

        self.status_var = tk.StringVar(value="Idle  —  server not running")
        self.status_lbl = tk.Label(
            sf, textvariable=self.status_var,
            font=("Segoe UI", 9), fg=C["muted"], bg=C["bg"],
        )
        self.status_lbl.pack(side="left")

        # ── footer ────────────────────────────────────────────────────────────
        tk.Frame(self, bg=C["border"], height=1).pack(fill="x")
        tk.Label(self, text="UDP  ·  MJPEG  ·  ViGEm  ·  Windows",
                 font=("Segoe UI", 8),
                 fg=C["muted"], bg=C["bg"], pady=10).pack()

        self.protocol("WM_DELETE_WINDOW", self._on_close)

    # ── pulse animation ───────────────────────────────────────────────────────

    def _pulse(self):
        if not self._pulse_on:
            return
        cur = self._dot.itemcget(self._dot_id, "fill")
        nxt = C["green_h"] if cur != C["green_h"] else C["green"]
        self._dot.itemconfig(self._dot_id, fill=nxt)
        self.after(700, self._pulse)

    # ── toggle ────────────────────────────────────────────────────────────────

    def _on_toggle(self):
        if self._running:
            self._stop()
        else:
            self._start()

    def _set_stream_entries_state(self, state: str):
        for entry in (
            self.stream_port_entry,
            self.fps_entry,
            self.scale_entry,
            self.quality_entry,
        ):
            entry.config(state=state)

    def _on_stream_toggle(self):
        if self._running:
            return
        state = "normal" if self.stream_enabled_var.get() else "disabled"
        self._set_stream_entries_state(state)

    def _start(self):
        global _server, _server_thread, _mouse_thread, _stream_server, _stream_thread

        port_text = self.port_var.get().strip()
        if not port_text.isdigit() or not (1 <= int(port_text) <= 65535):
            messagebox.showerror(
                "Invalid port",
                "Please enter a port number between 1 and 65535.",
            )
            return

        stream_enabled = self.stream_enabled_var.get()
        stream_port = None
        stream_cfg = None
        if stream_enabled:
            stream_port_text = self.stream_port_var.get().strip()
            if not stream_port_text.isdigit() or not (1 <= int(stream_port_text) <= 65535):
                messagebox.showerror(
                    "Invalid stream port",
                    "Please enter a stream port number between 1 and 65535.",
                )
                return
            stream_port = int(stream_port_text)

            try:
                fps = int(self.fps_var.get().strip())
                scale = float(self.scale_var.get().strip())
                quality = int(self.quality_var.get().strip())
            except ValueError:
                messagebox.showerror(
                    "Invalid stream config",
                    "FPS and Quality must be integers; Scale must be a number (e.g. 0.75).",
                )
                return
            stream_cfg = StreamConfig(fps=fps, quality=quality, scale=scale)
            save_config({"fps": fps, "scale": scale, "quality": quality})

        port = int(port_text)
        try:
            _server = create_server(HOST, port)
        except Exception as exc:
            messagebox.showerror("Start failed", str(exc))
            return

        if stream_enabled and stream_port is not None:
            try:
                _stream_server, _stream_thread = start_stream_server(
                    host=HOST,
                    port=stream_port,
                    config=stream_cfg,
                )
            except Exception as exc:
                close_server(_server)
                _server = None
                messagebox.showerror("Screen stream failed", str(exc))
                return

        _mouse_stop_event.clear()
        _mouse_thread = threading.Thread(
            target=_mouse_loop, args=(_mouse_stop_event,), daemon=True
        )
        _mouse_thread.start()

        _server_thread = threading.Thread(
            target=joystick_control, args=(_server,), daemon=True
        )
        _server_thread.start()
        self._running = True

        self.port_entry.config(state="disabled")
        self.stream_chk.config(state="disabled")
        self._set_stream_entries_state("disabled")
        self.toggle_btn.set_style("■   Stop Server", C["red"], C["red_h"])
        if stream_enabled and stream_port is not None:
            self.status_var.set(f"UDP :{port}  ·  Stream :{stream_port}")
        else:
            self.status_var.set(f"Listening on port {port}")
        self.status_lbl.config(fg=C["green_h"])
        self._pulse_on = True
        self._pulse()

    def _stop(self):
        global _server, _server_thread, _mouse_thread, _stream_server, _stream_thread

        self._pulse_on = False
        self._running  = False

        _mouse_stop_event.set()
        _mouse_thread = None

        if _stream_server:
            stop_stream_server(_stream_server)
            _stream_server = None
        _stream_thread = None

        if _server:
            close_server(_server)
            _server = None
        _server_thread = None

        _release_mouse_buttons()

        self.port_entry.config(state="normal")
        self.stream_chk.config(state="normal")
        self._set_stream_entries_state(
            "normal" if self.stream_enabled_var.get() else "disabled"
        )
        self.toggle_btn.set_style("▶   Start Server", C["green"], C["green_h"])
        self.status_var.set("Idle  —  server not running")
        self.status_lbl.config(fg=C["muted"])
        self._dot.itemconfig(self._dot_id, fill=C["muted"])

    def _on_close(self):
        self._pulse_on = False
        try:
            save_config({
                "fps": int(self.fps_var.get().strip()),
                "scale": float(self.scale_var.get().strip()),
                "quality": int(self.quality_var.get().strip()),
            })
        except ValueError:
            pass
        _mouse_stop_event.set()
        _release_mouse_buttons()
        if _stream_server:
            stop_stream_server(_stream_server)
        if _server:
            close_server(_server)
        self.destroy()


# ── entry point ────────────────────────────────────────────────────────────────

def run_app():
    app = JoystickServerApp()
    app.mainloop()


if __name__ == "__main__":
    run_app()
