import logging
import os
import struct
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

logger = logging.getLogger(__name__)

# Linux GPIO character device v2 ioctl constants (<linux/gpio.h>)
GPIO_GET_CHIPINFO_IOCTL = 0x8044B401  # _IOR(0xB4, 0x01, sizeof(gpiochip_info)=68)
GPIO_V2_GET_LINE_IOCTL = 0xC250B407  # _IOWR(0xB4, 0x07, sizeof(gpio_v2_line_request)=592)
GPIO_V2_LINE_GET_VALUES_IOCTL = 0xC010B40E  # _IOWR(0xB4, 0x0E, sizeof(gpio_v2_line_values)=16)

GPIO_V2_LINE_FLAG_INPUT = 1 << 2
GPIO_V2_LINE_FLAG_EDGE_FALLING = 1 << 5
GPIO_V2_LINE_FLAG_BIAS_PULL_UP = 1 << 8

GPIO_V2_LINE_EVENT_FALLING_EDGE = 2

CHIPINFO_FMT = "<32s32sI"
LINE_REQUEST_SIZE = 592
LINE_EVENT_FMT = "<QIIII6I"
LINE_EVENT_SIZE = struct.calcsize(LINE_EVENT_FMT)
LINE_VALUES_FMT = "<QQ"

PREFERRED_CHIP_LABELS = ("pinctrl-bcm", "pinctrl-rp1", "gpio-brcmstb")


class ButtonDebouncer:
    """Per-pin monotonic software debouncer for physical pushbuttons."""

    def __init__(self, debounce_sec: float = 0.22) -> None:
        self._debounce_sec = max(0.0, float(debounce_sec))
        self._last_accepted: dict[int, float] = {}

    def allow(self, pin: int, now: float | None = None) -> bool:
        ts = time.monotonic() if now is None else now
        last = self._last_accepted.get(pin)
        if last is not None and (ts - last) < self._debounce_sec:
            return False
        self._last_accepted[pin] = ts
        return True


def find_gpio_chip(preferred: str = "") -> str | None:
    """Locate the main SoC GPIO character device (e.g. /dev/gpiochip0)."""
    if preferred and os.path.exists(preferred):
        return preferred
    if not sys.platform.startswith("linux"):
        return None
    try:
        import fcntl

        chips = sorted(Path("/dev").glob("gpiochip*"))
        for chip in chips:
            chip_str = str(chip)
            try:
                fd = os.open(chip_str, os.O_RDONLY)
            except OSError:
                continue
            try:
                buf = bytearray(struct.calcsize(CHIPINFO_FMT))
                fcntl.ioctl(fd, GPIO_GET_CHIPINFO_IOCTL, buf)
                _name, label_raw, _lines = struct.unpack(CHIPINFO_FMT, buf)
                label = label_raw.split(b"\x00", 1)[0].decode("utf-8", errors="ignore").lower()
                if any(key in label for key in PREFERRED_CHIP_LABELS):
                    return chip_str
            except OSError:
                continue
            finally:
                os.close(fd)
    except Exception:
        pass
    if os.path.exists("/dev/gpiochip0"):
        return "/dev/gpiochip0"
    return None


def build_line_request(pins: list[int], consumer: str = "maimai-buttons") -> bytearray:
    """Pack a 592-byte Linux struct gpio_v2_line_request with pull-up + falling-edge flags."""
    if not pins:
        raise ValueError("pins must not be empty")
    if len(pins) > 64:
        raise ValueError("Linux GPIO v2 supports at most 64 lines per request")

    buf = bytearray(LINE_REQUEST_SIZE)
    for idx, pin in enumerate(pins):
        struct.pack_into("<I", buf, idx * 4, int(pin))

    consumer_bytes = consumer.encode("ascii", errors="ignore")[:31]
    buf[256 : 256 + len(consumer_bytes)] = consumer_bytes

    flags = (
        GPIO_V2_LINE_FLAG_INPUT
        | GPIO_V2_LINE_FLAG_EDGE_FALLING
        | GPIO_V2_LINE_FLAG_BIAS_PULL_UP
    )
    struct.pack_into("<Q", buf, 288, flags)
    struct.pack_into("<I", buf, 560, len(pins))
    struct.pack_into("<I", buf, 564, 16)  # event_buffer_size
    return buf


class GPIOButtonReader(threading.Thread):
    """Background daemon reading active-low physical buttons via Linux GPIO v2 cdev ioctl."""

    def __init__(
        self,
        pin_actions: dict[int, str],
        on_press: Callable[[str], None],
        chip_path: str = "",
        debounce_ms: int = 220,
        settle_ms: int = 15,
    ) -> None:
        super().__init__(name="gpio-buttons", daemon=True)
        self._pin_actions = {int(k): v for k, v in pin_actions.items() if int(k) >= 0 and v}
        self._on_press = on_press
        self._chip_path = chip_path
        self._debounce_ms = max(50, int(debounce_ms))
        self._debouncer = ButtonDebouncer(debounce_sec=self._debounce_ms / 1000.0)
        self._settle_sec = max(0.0, int(settle_ms) / 1000.0)
        self._stop_event = threading.Event()

    def stop(self) -> None:
        self._stop_event.set()

    def _is_still_low(self, line_fd: int, line_index: int) -> bool:
        import fcntl

        mask = 1 << line_index
        vbuf = bytearray(struct.pack(LINE_VALUES_FMT, 0, mask))
        try:
            fcntl.ioctl(line_fd, GPIO_V2_LINE_GET_VALUES_IOCTL, vbuf)
            bits, _ = struct.unpack(LINE_VALUES_FMT, vbuf)
            return (bits & mask) == 0
        except OSError:
            return True

    def run(self) -> None:
        if not sys.platform.startswith("linux") or not self._pin_actions:
            return

        import fcntl
        import select

        chip = find_gpio_chip(self._chip_path)
        if not chip:
            logger.warning("No GPIO chip found; physical buttons disabled")
            return

        pins = list(self._pin_actions.keys())
        pin_index = {pin: idx for idx, pin in enumerate(pins)}

        try:
            chip_fd = os.open(chip, os.O_RDONLY)
        except OSError as exc:
            logger.warning("Cannot open GPIO chip %s (%s); physical buttons disabled", chip, exc)
            return

        line_fd = -1
        try:
            req_buf = build_line_request(pins)
            try:
                fcntl.ioctl(chip_fd, GPIO_V2_GET_LINE_IOCTL, req_buf)
            except OSError as exc:
                logger.warning(
                    "GPIO v2 line request failed on %s pins=%s (%s); physical buttons disabled",
                    chip,
                    pins,
                    exc,
                )
                return
            line_fd = struct.unpack_from("<i", req_buf, 588)[0]
        finally:
            os.close(chip_fd)

        if line_fd < 0:
            logger.warning("GPIO v2 returned invalid line fd (%d); physical buttons disabled", line_fd)
            return

        logger.info(
            "GPIOButtonReader active: %s pins=%s debounce=%dms",
            chip,
            self._pin_actions,
            self._debounce_ms,
        )

        buf = bytearray()
        try:
            while not self._stop_event.is_set():
                rlist, _, _ = select.select([line_fd], [], [], 0.2)
                if not rlist:
                    continue
                try:
                    chunk = os.read(line_fd, LINE_EVENT_SIZE * 8)
                except BlockingIOError:
                    continue
                except OSError as exc:
                    logger.warning("GPIO button read error: %s", exc)
                    break
                if not chunk:
                    break
                buf.extend(chunk)
                while len(buf) >= LINE_EVENT_SIZE:
                    raw_ev = bytes(buf[:LINE_EVENT_SIZE])
                    del buf[:LINE_EVENT_SIZE]
                    _ts_ns, event_id, offset, _seq, _line_seq = struct.unpack_from(
                        "<QIIII", raw_ev, 0
                    )
                    if event_id != GPIO_V2_LINE_EVENT_FALLING_EDGE:
                        continue
                    action = self._pin_actions.get(offset)
                    if not action:
                        continue
                    if self._settle_sec > 0:
                        time.sleep(self._settle_sec)
                        if not self._is_still_low(line_fd, pin_index[offset]):
                            continue
                    if self._debouncer.allow(offset):
                        logger.info("GPIO button pressed: pin=%d action=%s", offset, action)
                        self._on_press(action)
        finally:
            try:
                os.close(line_fd)
            except OSError:
                pass
