import logging
import os
import struct
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import BinaryIO

import pygame

logger = logging.getLogger(__name__)

# Linux ioctl constants
FBIOGET_VSCREENINFO = 0x4600
FBIOGET_FSCREENINFO = 0x4602
EV_SYN = 0x00
EV_KEY = 0x01
EV_ABS = 0x03
SYN_REPORT = 0x00
BTN_TOUCH = 0x14A
ABS_X = 0x00
ABS_Y = 0x01
# _IOR('E', 0x40 + axis, struct input_absinfo[24 bytes])
_EVIOCGABS_BASE = 0x80184540

TOUCH_NAME_KEYWORDS = ("ads7846", "touch", "xpt2046", "goodix", "ft5406", "tsc2007")


def _read_sysfs_int(path: Path) -> int | None:
    try:
        return int(path.read_text(encoding="utf-8").strip())
    except Exception:
        return None


def _default_masks(bpp: int) -> tuple[int, int, int, int]:
    if bpp == 32:
        return (0x00FF0000, 0x0000FF00, 0x000000FF, 0)
    return (0xF800, 0x07E0, 0x001F, 0)


def _bitfield_mask(offset: int, length: int) -> int:
    if length <= 0:
        return 0
    return ((1 << length) - 1) << offset


def _probe_fb_geometry(
    fb_device: str,
) -> tuple[int, int, int, int, tuple[int, int, int, int]]:
    """Return (width, height, bpp, stride_bytes, (r_mask, g_mask, b_mask, a_mask))."""
    name = Path(fb_device).name
    sys_dir = Path("/sys/class/graphics") / name
    width, height = 480, 320
    bpp = 16
    stride = 0
    masks: tuple[int, int, int, int] | None = None

    if sys.platform.startswith("linux") and os.path.exists(fb_device):
        try:
            import fcntl

            with open(fb_device, "rb") as f:
                vbuf = bytearray(160)
                fcntl.ioctl(f.fileno(), FBIOGET_VSCREENINFO, vbuf)
                xres, yres = struct.unpack_from("<II", vbuf, 0)
                bits_pp = struct.unpack_from("<I", vbuf, 24)[0]
                if xres > 0 and yres > 0:
                    width, height = int(xres), int(yres)
                if bits_pp in (16, 24, 32):
                    bpp = int(bits_pp)
                # fb_bitfield offsets: red=32, green=44, blue=56, transp=68 (each: offset, length, msb_right)
                r_off, r_len = struct.unpack_from("<II", vbuf, 32)
                g_off, g_len = struct.unpack_from("<II", vbuf, 44)
                b_off, b_len = struct.unpack_from("<II", vbuf, 56)
                if r_len > 0 and g_len > 0 and b_len > 0:
                    masks = (
                        _bitfield_mask(r_off, r_len),
                        _bitfield_mask(g_off, g_len),
                        _bitfield_mask(b_off, b_len),
                        0,
                    )

                fbuf = bytearray(68)
                fcntl.ioctl(f.fileno(), FBIOGET_FSCREENINFO, fbuf)
                line_len = struct.unpack_from("<I", fbuf, 48)[0]
                if line_len > 0:
                    stride = int(line_len)
        except Exception:
            pass

    if sys_dir.exists():
        vsize = sys_dir / "virtual_size"
        if vsize.exists() and (width, height) == (480, 320):
            try:
                raw = vsize.read_text(encoding="utf-8").strip()
                w_str, h_str = raw.split(",", 1)
                width, height = int(w_str), int(h_str)
            except Exception:
                pass
        sys_bpp = _read_sysfs_int(sys_dir / "bits_per_pixel")
        if sys_bpp in (16, 24, 32) and masks is None:
            bpp = sys_bpp
        sys_stride = _read_sysfs_int(sys_dir / "stride")
        if stride <= 0 and sys_stride and sys_stride > 0:
            stride = sys_stride

    if stride <= 0:
        stride = width * (bpp // 8)
    if masks is None:
        masks = _default_masks(bpp)
    return width, height, bpp, stride, masks


class FramebufferOutput:
    """Direct writer to /dev/fb0 for SPI TFT displays without EGL/3D GPU support."""

    def __init__(
        self,
        fb_device: str = "/dev/fb0",
        size: tuple[int, int] | None = None,
        bpp: int | None = None,
        stride: int | None = None,
        masks: tuple[int, int, int, int] | None = None,
        rotate: str | int = "auto",
        flip_x: bool = False,
        flip_y: bool = False,
    ) -> None:
        self.fb_device = fb_device
        self.rotate = str(rotate).strip().lower()
        self.flip_x = flip_x
        self.flip_y = flip_y

        probed_w, probed_h, probed_bpp, probed_stride, probed_masks = _probe_fb_geometry(
            fb_device
        )
        self.width = size[0] if size else probed_w
        self.height = size[1] if size else probed_h
        self.bpp = bpp if bpp in (16, 32) else (probed_bpp if probed_bpp in (16, 32) else 16)
        self.bytes_per_pixel = self.bpp // 8
        self.row_bytes = self.width * self.bytes_per_pixel
        self.stride = (
            stride
            if (stride and stride >= self.row_bytes)
            else max(probed_stride, self.row_bytes)
        )
        self.masks = masks if masks is not None else (
            probed_masks if bpp is None else _default_masks(self.bpp)
        )

        self._convert_surface = pygame.Surface(
            (self.width, self.height), 0, self.bpp, self.masks
        )
        self._fh: BinaryIO = open(fb_device, "wb+", buffering=0)
        logger.info(
            "FramebufferOutput opened: %s (%dx%d, %dbpp, stride=%d, masks=%s, rotate=%s, flip=%s/%s)",
            fb_device,
            self.width,
            self.height,
            self.bpp,
            self.stride,
            tuple(hex(m) for m in self.masks),
            self.rotate,
            self.flip_x,
            self.flip_y,
        )

    def _resolve_angle(self, src_size: tuple[int, int]) -> int:
        if self.rotate in {"0", "90", "180", "270"}:
            return int(self.rotate)
        src_w, src_h = src_size
        # Auto-rotate landscape UI (480x320) to match portrait SPI framebuffer (320x480).
        if (src_w > src_h and self.width < self.height) or (
            src_w < src_h and self.width > self.height
        ):
            return 90
        return 0

    def _to_frame_bytes(self, surface: pygame.Surface) -> bytes:
        src = surface
        if self.flip_x or self.flip_y:
            src = pygame.transform.flip(src, self.flip_x, self.flip_y)
        angle = self._resolve_angle(src.get_size())
        if angle:
            src = pygame.transform.rotate(src, angle)
        if src.get_size() != (self.width, self.height):
            src = pygame.transform.smoothscale(src, (self.width, self.height))
        self._convert_surface.blit(src, (0, 0))
        # get_buffer() is row-major (height, width), matching Linux /dev/fb0 layout.
        raw = self._convert_surface.get_buffer().raw
        if self.stride == self.row_bytes:
            return raw
        pad = b"\x00" * (self.stride - self.row_bytes)
        out = bytearray(self.stride * self.height)
        for y in range(self.height):
            src_off = y * self.row_bytes
            dst_off = y * self.stride
            out[dst_off : dst_off + self.row_bytes] = raw[src_off : src_off + self.row_bytes]
            if pad:
                out[dst_off + self.row_bytes : dst_off + self.stride] = pad
        return bytes(out)

    def present(self, surface: pygame.Surface) -> None:
        frame = self._to_frame_bytes(surface)
        self._fh.seek(0)
        self._fh.write(frame)

    def close(self) -> None:
        try:
            self._fh.close()
        except Exception:
            pass


def map_touch_coords(
    raw_x: int,
    raw_y: int,
    min_x: int,
    max_x: int,
    min_y: int,
    max_y: int,
    width: int,
    height: int,
    swap_xy: bool = True,
    inv_x: bool = False,
    inv_y: bool = False,
) -> tuple[int, int]:
    """Normalize raw evdev coordinates into display pixels with swap/invert options."""
    span_x = max(1, max_x - min_x)
    span_y = max(1, max_y - min_y)
    nx = max(0.0, min(1.0, (raw_x - min_x) / span_x))
    ny = max(0.0, min(1.0, (raw_y - min_y) / span_y))
    if swap_xy:
        nx, ny = ny, nx
    if inv_x:
        nx = 1.0 - nx
    if inv_y:
        ny = 1.0 - ny
    px = int(round(nx * max(0, width - 1)))
    py = int(round(ny * max(0, height - 1)))
    return max(0, min(width - 1, px)), max(0, min(height - 1, py))


def find_touch_device(preferred: str = "") -> str | None:
    if preferred and os.path.exists(preferred):
        return preferred
    input_sys = Path("/sys/class/input")
    if not input_sys.exists():
        return None
    for event_dir in sorted(input_sys.glob("event*")):
        name_file = event_dir / "device" / "name"
        if not name_file.exists():
            continue
        try:
            dev_name = name_file.read_text(encoding="utf-8").strip().lower()
        except Exception:
            continue
        if any(kw in dev_name for kw in TOUCH_NAME_KEYWORDS):
            dev_path = f"/dev/input/{event_dir.name}"
            if os.path.exists(dev_path):
                return dev_path
    return None


def _probe_abs_range(fd: int, axis: int) -> tuple[int, int]:
    if not sys.platform.startswith("linux"):
        return 0, 4095
    try:
        import fcntl

        buf = bytearray(24)
        fcntl.ioctl(fd, _EVIOCGABS_BASE + axis, buf)
        _val, minimum, maximum, _fuzz, _flat, _res = struct.unpack("<iiiiii", buf)
        if maximum > minimum:
            return int(minimum), int(maximum)
    except Exception:
        pass
    return 0, 4095


class EvdevTouchReader(threading.Thread):
    """Background daemon reading Linux evdev touch events (e.g. ADS7846/XPT2046)."""

    def __init__(
        self,
        dev_path: str,
        width: int,
        height: int,
        on_touch: Callable[[int, int], None],
        swap_xy: bool = True,
        inv_x: bool = False,
        inv_y: bool = False,
    ) -> None:
        super().__init__(name="evdev-touch", daemon=True)
        self._dev_path = dev_path
        self._width = width
        self._height = height
        self._on_touch = on_touch
        self._swap_xy = swap_xy
        self._inv_x = inv_x
        self._inv_y = inv_y
        self._stop_event = threading.Event()

    def stop(self) -> None:
        self._stop_event.set()

    def run(self) -> None:
        if not sys.platform.startswith("linux"):
            return
        import select

        # struct input_event: (timeval tv_sec, tv_usec, uint16 type, uint16 code, int32 value)
        ev_fmt = "llHHi"
        ev_size = struct.calcsize(ev_fmt)
        try:
            fd = os.open(self._dev_path, os.O_RDONLY | os.O_NONBLOCK)
        except Exception:
            logger.warning("Cannot open touch device %s", self._dev_path)
            return

        try:
            min_x, max_x = _probe_abs_range(fd, ABS_X)
            min_y, max_y = _probe_abs_range(fd, ABS_Y)
            logger.info(
                "EvdevTouchReader active: %s X=[%d..%d] Y=[%d..%d] swap=%s inv_x=%s inv_y=%s",
                self._dev_path,
                min_x,
                max_x,
                min_y,
                max_y,
                self._swap_xy,
                self._inv_x,
                self._inv_y,
            )
            raw_x, raw_y = min_x, min_y
            touch_pending_down = False
            buf = bytearray()

            while not self._stop_event.is_set():
                rlist, _, _ = select.select([fd], [], [], 0.2)
                if not rlist:
                    continue
                try:
                    chunk = os.read(fd, ev_size * 16)
                except BlockingIOError:
                    continue
                except OSError:
                    break
                if not chunk:
                    break
                buf.extend(chunk)
                while len(buf) >= ev_size:
                    raw_ev = bytes(buf[:ev_size])
                    del buf[:ev_size]
                    _sec, _usec, ev_type, code, value = struct.unpack(ev_fmt, raw_ev)
                    if ev_type == EV_ABS:
                        if code == ABS_X:
                            raw_x = value
                        elif code == ABS_Y:
                            raw_y = value
                    elif ev_type == EV_KEY and code == BTN_TOUCH:
                        if value == 1:
                            touch_pending_down = True
                    elif ev_type == EV_SYN and code == SYN_REPORT and touch_pending_down:
                        touch_pending_down = False
                        px, py = map_touch_coords(
                            raw_x,
                            raw_y,
                            min_x,
                            max_x,
                            min_y,
                            max_y,
                            self._width,
                            self._height,
                            swap_xy=self._swap_xy,
                            inv_x=self._inv_x,
                            inv_y=self._inv_y,
                        )
                        self._on_touch(px, py)
        finally:
            os.close(fd)
