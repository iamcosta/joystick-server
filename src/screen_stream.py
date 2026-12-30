"""Minimal MJPEG PC screen streaming server for joystick-app.

Dependencies:
    pip install mss pillow

Usage:
    python src/screen_stream.py --port 8765 --fps 30 --quality 60 --scale 0.75
"""

import argparse
import ctypes
import io
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    import dxcam
except ImportError:
    dxcam = None

try:
    import mss
    from PIL import Image, ImageDraw
except ImportError as exc:
    raise SystemExit(
        f"Missing dependency: {exc}. Install with: pip install mss pillow"
    ) from exc


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


_user32 = getattr(getattr(ctypes, "windll", None), "user32", None)


_CURSOR_BASE = (
    (0, 0),
    (0, 16),
    (4, 12),
    (7, 18),
    (9, 17),
    (6, 11),
    (11, 11),
)
_cursor_cache: dict[float, tuple[tuple[int, int], ...]] = {}


def _get_cursor_offsets(scale: float) -> tuple[tuple[int, int], ...]:
    offsets = _cursor_cache.get(scale)
    if offsets is None:
        s = max(0.8, min(1.4, scale + 0.35))
        offsets = tuple((int(x * s), int(y * s)) for x, y in _CURSOR_BASE)
        _cursor_cache[scale] = offsets
    return offsets


def _draw_cursor(img: Image.Image, mon_left: int, mon_top: int, scale: float):
    """Overlay the Windows mouse cursor onto the captured frame."""
    if _user32 is None:
        return
    pt = _POINT()
    if not _user32.GetCursorPos(ctypes.byref(pt)):
        return
    cx = int((pt.x - mon_left) * scale)
    cy = int((pt.y - mon_top) * scale)
    if cx < 0 or cy < 0 or cx >= img.width or cy >= img.height:
        return
    offsets = _get_cursor_offsets(scale)
    arrow = [(cx + ox, cy + oy) for ox, oy in offsets]
    ImageDraw.Draw(img).polygon(arrow, fill=(255, 255, 255), outline=(0, 0, 0))


class StreamConfig:
    def __init__(self, fps: int = 50, quality: int = 45, scale: float = 0.6, monitor: int = 1):
        self.fps = max(1, fps)
        self.quality = max(10, min(95, quality))
        self.scale = max(0.2, min(1.0, scale))
        self.monitor = monitor


CONFIG = StreamConfig()


class StreamHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, server_address, handler_class, config: StreamConfig | None = None):
        self.config = config or StreamConfig()
        self.stop_event = threading.Event()
        super().__init__(server_address, handler_class)


class MJPEGHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path not in ("/", "/stream"):
            self.send_error(404)
            return

        config: StreamConfig = getattr(self.server, "config", CONFIG)
        stop_event: threading.Event | None = getattr(self.server, "stop_event", None)

        self.send_response(200)
        self.send_header("Age", "0")
        self.send_header("Cache-Control", "no-cache, private")
        self.send_header("Pragma", "no-cache")
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        self.end_headers()

        try:
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass

        frame_interval = 1.0 / config.fps
        buf = io.BytesIO()

        def _send_image(img: Image.Image, mon_left: int = 0, mon_top: int = 0):
            if config.scale < 1.0:
                new_size = (
                    max(1, int(img.width * config.scale)),
                    max(1, int(img.height * config.scale)),
                )
                img = img.resize(new_size, Image.Resampling.NEAREST)

            _draw_cursor(img, mon_left, mon_top, config.scale)

            buf.seek(0)
            buf.truncate()
            img.save(
                buf,
                format="JPEG",
                quality=config.quality,
                subsampling=2,
                optimize=False,
            )
            jpeg = buf.getvalue()

            payload = (
                b"--frame\r\n"
                b"Content-Type: image/jpeg\r\n"
                + f"Content-Length: {len(jpeg)}\r\n\r\n".encode("ascii")
                + jpeg
                + b"\r\n"
            )
            self.wfile.write(payload)

        cam = None
        if dxcam is not None:
            try:
                output_idx = max(0, config.monitor - 1)
                cam = dxcam.create(output_idx=output_idx, output_color="BGRA")
                cam.start(target_fps=config.fps, video_mode=True)
            except Exception:
                if cam is not None:
                    try:
                        cam.stop()
                    except Exception:
                        pass
                cam = None

        if cam is not None:
            latest_lock = threading.Condition()
            latest_state = {"jpeg": None, "seq": 0, "done": False}

            def _capture_encode():
                local_buf = io.BytesIO()
                try:
                    while not latest_state["done"] and not (stop_event and stop_event.is_set()):
                        frame = cam.get_latest_frame()
                        if frame is None:
                            if stop_event:
                                stop_event.wait(0.002)
                            else:
                                time.sleep(0.002)
                            continue
                        img = Image.frombuffer(
                            "RGB",
                            (frame.shape[1], frame.shape[0]),
                            frame,
                            "raw",
                            "BGRX",
                            0,
                            1,
                        )
                        if config.scale < 1.0:
                            new_size = (
                                max(1, int(img.width * config.scale)),
                                max(1, int(img.height * config.scale)),
                            )
                            img = img.resize(new_size, Image.Resampling.NEAREST)
                        _draw_cursor(img, 0, 0, config.scale)
                        local_buf.seek(0)
                        local_buf.truncate()
                        img.save(
                            local_buf,
                            format="JPEG",
                            quality=config.quality,
                            subsampling=2,
                            optimize=False,
                        )
                        jpeg = local_buf.getvalue()
                        with latest_lock:
                            latest_state["jpeg"] = jpeg
                            latest_state["seq"] += 1
                            latest_lock.notify()
                finally:
                    with latest_lock:
                        latest_state["done"] = True
                        latest_lock.notify()

            producer = threading.Thread(target=_capture_encode, daemon=True)
            producer.start()

            last_seq = 0
            try:
                while not (stop_event and stop_event.is_set()):
                    with latest_lock:
                        while latest_state["seq"] == last_seq and not latest_state["done"]:
                            latest_lock.wait(timeout=0.5)
                        if latest_state["done"] and latest_state["seq"] == last_seq:
                            break
                        jpeg = latest_state["jpeg"]
                        last_seq = latest_state["seq"]
                    if jpeg is None:
                        continue
                    payload = (
                        b"--frame\r\n"
                        b"Content-Type: image/jpeg\r\n"
                        + f"Content-Length: {len(jpeg)}\r\n\r\n".encode("ascii")
                        + jpeg
                        + b"\r\n"
                    )
                    self.wfile.write(payload)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                with latest_lock:
                    latest_state["done"] = True
                    latest_lock.notify()
                producer.join(timeout=1.0)
                try:
                    cam.stop()
                except Exception:
                    pass
            return

        with mss.mss() as sct:
            mon_idx = min(config.monitor, len(sct.monitors) - 1)
            monitor = sct.monitors[mon_idx]
            try:
                while not (stop_event and stop_event.is_set()):
                    start = time.monotonic()
                    shot = sct.grab(monitor)
                    img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
                    _send_image(img, monitor["left"], monitor["top"])

                    elapsed = time.monotonic() - start
                    sleep_time = frame_interval - elapsed
                    if sleep_time > 0:
                        if stop_event:
                            stop_event.wait(sleep_time)
                        else:
                            time.sleep(sleep_time)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

    def log_message(self, format, *args):
        print(f"[screen-stream] {self.address_string()} - {format % args}")


def create_stream_server(
    host: str = "0.0.0.0",
    port: int = 8765,
    config: StreamConfig | None = None,
) -> StreamHTTPServer:
    cfg = config or StreamConfig()
    server = StreamHTTPServer((host, port), MJPEGHandler, config=cfg)
    print(f"Screen stream listening on http://{host}:{port}/stream")
    print(f"  fps={cfg.fps}, quality={cfg.quality}, scale={cfg.scale}, monitor={cfg.monitor}")
    return server


def start_stream_server(
    host: str = "0.0.0.0",
    port: int = 8765,
    config: StreamConfig | None = None,
) -> tuple[StreamHTTPServer, threading.Thread]:
    server = create_stream_server(host=host, port=port, config=config)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def stop_stream_server(server: StreamHTTPServer):
    server.stop_event.set()
    server.shutdown()
    server.server_close()
    print("Screen stream server closed")


def main():
    parser = argparse.ArgumentParser(description="MJPEG PC screen stream server")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--fps", type=int, default=50)
    parser.add_argument("--quality", type=int, default=45)
    parser.add_argument("--scale", type=float, default=0.6)
    parser.add_argument("--monitor", type=int, default=1)
    args = parser.parse_args()

    global CONFIG
    CONFIG = StreamConfig(
        fps=args.fps,
        quality=args.quality,
        scale=args.scale,
        monitor=args.monitor,
    )

    server = create_stream_server(host=args.host, port=args.port, config=CONFIG)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping screen stream server.")
    finally:
        server.stop_event.set()
        server.server_close()


if __name__ == "__main__":
    main()
