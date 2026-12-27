import os
import time
from typing import Literal

import pygame
import qrcode

from state import StateView

SCREEN_W = 480
SCREEN_H = 320

# Full-width layout rectangles designed for non-touch physical-button terminals
TOP_BAR_RECT = pygame.Rect(0, 0, SCREEN_W, 42)
STATUS_CARD_RECT = pygame.Rect(10, 48, 460, 108)
QUEUE_CARD_RECT = pygame.Rect(10, 162, 460, 104)
BTN_NEXT_RECT = pygame.Rect(10, 274, 225, 38)
BTN_QR_RECT = pygame.Rect(245, 274, 225, 38)

# High-contrast dark palette
BG_COLOR = (13, 18, 30)
TOP_BAR_COLOR = (22, 30, 48)
CARD_COLOR = (26, 36, 56)
SEAT_CARD_COLOR = (19, 28, 45)
CARD_BORDER = (52, 68, 98)
SEAT_BORDER = (44, 59, 86)
TEXT_PRIMARY = (248, 250, 252)
TEXT_MUTED = (148, 163, 184)
ACCENT_BLUE = (56, 189, 248)
BTN_NEXT_COLOR = (194, 65, 12)
BTN_NEXT_CONFIRM = (220, 38, 38)
BTN_QR_COLOR = (2, 132, 199)
KEY_BADGE_BG = (15, 23, 42)
ONLINE_GREEN = (34, 197, 94)
OFFLINE_RED = (239, 68, 68)
CALLING_AMBER = (245, 158, 11)
MAINT_RED = (185, 28, 28)

TOAST_COLORS: dict[str, tuple[int, int, int]] = {
    "success": (22, 163, 74),
    "info": (2, 132, 199),
    "warn": (217, 119, 6),
    "error": (220, 38, 38),
}

FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/simhei.ttf",
    "/System/Library/Fonts/PingFang.ttc",
)

HitAction = Literal["NEXT_PLAYER", "SHOW_QR", "DISMISS_MODAL"] | None


def _load_font(size: int) -> pygame.font.Font:
    for path in FONT_CANDIDATES:
        if os.path.exists(path):
            try:
                return pygame.font.Font(path, size)
            except OSError:
                continue
    return pygame.font.SysFont("microsoftyahei,simhei,wenquanyizenhei,sans", size)


class UIRenderer:
    """Renders the fixed 480x320 high-contrast dark UI for physical-button dual-seat displays."""

    def __init__(self) -> None:
        if not pygame.font.get_init():
            pygame.font.init()
        self.font_xs = _load_font(13)
        self.font_sm = _load_font(16)
        self.font_md = _load_font(20)
        self.font_lg = _load_font(26)
        self.font_xl = _load_font(32)
        self._cached_qr_url: str | None = None
        self._cached_qr_surface: pygame.Surface | None = None

    def hit_test(self, pos: tuple[int, int], modal_active: bool) -> HitAction:
        if modal_active:
            return "DISMISS_MODAL"
        if BTN_NEXT_RECT.collidepoint(pos):
            return "NEXT_PLAYER"
        if BTN_QR_RECT.collidepoint(pos):
            return "SHOW_QR"
        return None

    def _get_qr_surface(self, url: str) -> pygame.Surface:
        if self._cached_qr_url == url and self._cached_qr_surface is not None:
            return self._cached_qr_surface
        qr = qrcode.QRCode(
            version=None,
            error_correction=qrcode.constants.ERROR_CORRECT_M,
            box_size=6,
            border=2,
        )
        qr.add_data(url)
        qr.make(fit=True)
        pil_img = qr.make_image(fill_color="black", back_color="white").convert("RGB")
        size = 216
        pil_img = pil_img.resize((size, size))
        raw = pil_img.tobytes()
        surf = pygame.image.frombuffer(raw, (size, size), "RGB").copy()
        self._cached_qr_url = url
        self._cached_qr_surface = surf
        return surf

    def _draw_text(
        self,
        surface: pygame.Surface,
        text: str,
        font: pygame.font.Font,
        color: tuple[int, int, int],
        pos: tuple[int, int],
        center: bool = False,
        right: bool = False,
        max_width: int | None = None,
    ) -> None:
        display = text
        if max_width is not None:
            while len(display) > 1 and font.size(display)[0] > max_width:
                display = display[:-2] + "…"
        rendered = font.render(display, True, color)
        if center:
            rect = rendered.get_rect(center=pos)
        elif right:
            rect = rendered.get_rect(topright=pos)
        else:
            rect = rendered.get_rect(topleft=pos)
        surface.blit(rendered, rect)

    def _draw_top_bar(self, surface: pygame.Surface, view: StateView) -> None:
        pygame.draw.rect(surface, TOP_BAR_COLOR, TOP_BAR_RECT)
        pygame.draw.line(surface, CARD_BORDER, (0, 42), (SCREEN_W, 42), 1)
        snap = view.snapshot
        name = str(snap.get("arcade_name") or "舞萌DX")
        self._draw_text(surface, name, self.font_md, TEXT_PRIMARY, (14, 9), max_width=245)

        dot_color = ONLINE_GREEN if view.ws_connected else OFFLINE_RED
        status_label = "在线" if view.ws_connected else "重连中"
        pygame.draw.circle(surface, dot_color, (296, 21), 6)
        self._draw_text(surface, status_label, self.font_xs, TEXT_MUTED, (308, 13))

        total_cards = int(snap.get("total_cards") or 0)
        badge_rect = pygame.Rect(392, 5, 78, 32)
        pygame.draw.rect(surface, ACCENT_BLUE, badge_rect, border_radius=10)
        self._draw_text(
            surface,
            f"{total_cards}卡",
            self.font_md,
            (8, 24, 38),
            badge_rect.center,
            center=True,
        )

    def _extract_seats(self, snap: dict) -> tuple[list[dict], list[dict]]:
        playing_list = snap.get("playing_list")
        if not isinstance(playing_list, list):
            p = snap.get("playing")
            playing_list = [p] if isinstance(p, dict) else []
        calling_list = snap.get("calling_list")
        if not isinstance(calling_list, list):
            c = snap.get("calling")
            calling_list = [c] if isinstance(c, dict) else []
        return playing_list, calling_list

    def _draw_status_card(self, surface: pygame.Surface, view: StateView) -> None:
        snap = view.snapshot
        status = str(snap.get("status") or "IDLE")
        now_ts = view.estimated_server_ts()
        playing_list, calling_list = self._extract_seats(snap)
        join_window_until = int(snap.get("join_window_until") or 0)
        est = int(snap.get("est_wait_min") or 0)

        border_color = CARD_BORDER
        if status == "CALLING" or calling_list:
            border_color = CALLING_AMBER
        elif status == "MAINTENANCE":
            border_color = MAINT_RED

        pygame.draw.rect(surface, CARD_COLOR, STATUS_CARD_RECT, border_radius=12)
        pygame.draw.rect(surface, border_color, STATUS_CARD_RECT, width=2, border_radius=12)

        if status == "MAINTENANCE":
            self._draw_text(
                surface,
                "维护中",
                self.font_lg,
                (252, 165, 165),
                (STATUS_CARD_RECT.centerx, STATUS_CARD_RECT.centery - 14),
                center=True,
            )
            self._draw_text(
                surface,
                "暂停新玩家排卡",
                self.font_sm,
                TEXT_MUTED,
                (STATUS_CARD_RECT.centerx, STATUS_CARD_RECT.centery + 20),
                center=True,
            )
            return

        if not playing_list and not calling_list:
            self._draw_text(
                surface,
                "当前空闲",
                self.font_lg,
                ONLINE_GREEN,
                (STATUS_CARD_RECT.centerx, STATUS_CARD_RECT.centery - 14),
                center=True,
            )
            self._draw_text(
                surface,
                "刷卡或按 [键2] 扫码直接上机 (1~2人)",
                self.font_sm,
                TEXT_MUTED,
                (STATUS_CARD_RECT.centerx, STATUS_CARD_RECT.centery + 20),
                center=True,
                max_width=430,
            )
            return

        if calling_list:
            header_text = "叫号确认中"
            header_color = CALLING_AMBER
        else:
            header_text = "本局游玩中"
            header_color = ONLINE_GREEN
        self._draw_text(surface, header_text, self.font_sm, header_color, (22, 55))
        self._draw_text(
            surface,
            f"预计等待约 {est} 分钟",
            self.font_xs,
            TEXT_MUTED,
            (458, 57),
            right=True,
            max_width=220,
        )

        # Build up to 2 seat display entries: (kind, nickname, state_label, nick_color)
        seats: list[tuple[str, str, str, tuple[int, int, int]]] = []
        for p in playing_list[:2]:
            seats.append(
                ("PLAYING", str(p.get("nickname") or "玩家"), "游玩中", TEXT_PRIMARY)
            )
        for c in calling_list:
            if len(seats) >= 2:
                break
            remain = max(0, int(c.get("expire_at") or 0) - now_ts)
            nick = str(c.get("nickname") or "玩家")
            seats.append(("CALLING", nick, f"请刷卡 {remain}s", CALLING_AMBER))

        queue_top = snap.get("queue_top") or []
        tile_rects = (
            pygame.Rect(20, 82, 214, 64),
            pygame.Rect(246, 82, 214, 64),
        )
        for idx, tile in enumerate(tile_rects):
            seat_label = f"{idx + 1}P"
            if idx < len(seats):
                kind, nick, state_label, nick_color = seats[idx]
                tag_bg = ONLINE_GREEN if kind == "PLAYING" else CALLING_AMBER
                tag_fg = (8, 47, 73)
                tile_border = ONLINE_GREEN if kind == "PLAYING" else CALLING_AMBER
                status_color = (134, 239, 172) if kind == "PLAYING" else (253, 224, 71)
                pygame.draw.rect(surface, SEAT_CARD_COLOR, tile, border_radius=10)
                pygame.draw.rect(surface, tile_border, tile, width=1, border_radius=10)
                pygame.draw.rect(surface, tag_bg, (tile.x + 10, tile.y + 8, 34, 20), border_radius=5)
                self._draw_text(
                    surface,
                    seat_label,
                    self.font_xs,
                    tag_fg,
                    (tile.x + 27, tile.y + 18),
                    center=True,
                )
                self._draw_text(
                    surface,
                    state_label,
                    self.font_xs,
                    status_color,
                    (tile.x + 52, tile.y + 10),
                    max_width=152,
                )
                self._draw_text(
                    surface,
                    nick,
                    self.font_md,
                    nick_color,
                    (tile.x + 10, tile.y + 34),
                    max_width=194,
                )
            else:
                can_join = (not calling_list) and (not queue_top) and join_window_until > now_ts
                pygame.draw.rect(surface, SEAT_CARD_COLOR, tile, border_radius=10)
                pygame.draw.rect(
                    surface,
                    ACCENT_BLUE if can_join else SEAT_BORDER,
                    tile,
                    width=1,
                    border_radius=10,
                )
                pygame.draw.rect(
                    surface, (51, 65, 85), (tile.x + 10, tile.y + 8, 34, 20), border_radius=5
                )
                self._draw_text(
                    surface,
                    seat_label,
                    self.font_xs,
                    TEXT_MUTED,
                    (tile.x + 27, tile.y + 18),
                    center=True,
                )
                if can_join:
                    remain_join = max(0, join_window_until - now_ts)
                    self._draw_text(
                        surface,
                        f"可拼机 {remain_join}s",
                        self.font_xs,
                        ACCENT_BLUE,
                        (tile.x + 52, tile.y + 10),
                        max_width=152,
                    )
                    self._draw_text(
                        surface,
                        "空位 · 刷卡拼机",
                        self.font_sm,
                        ACCENT_BLUE,
                        (tile.x + 10, tile.y + 36),
                        max_width=194,
                    )
                else:
                    self._draw_text(
                        surface,
                        "本局已锁",
                        self.font_xs,
                        TEXT_MUTED,
                        (tile.x + 52, tile.y + 10),
                        max_width=152,
                    )
                    self._draw_text(
                        surface,
                        "—",
                        self.font_md,
                        TEXT_MUTED,
                        (tile.x + 10, tile.y + 34),
                    )

    def _draw_queue_card(self, surface: pygame.Surface, view: StateView) -> None:
        pygame.draw.rect(surface, CARD_COLOR, QUEUE_CARD_RECT, border_radius=12)
        pygame.draw.rect(surface, CARD_BORDER, QUEUE_CARD_RECT, width=1, border_radius=12)
        self._draw_text(surface, "等待队列", self.font_sm, ACCENT_BLUE, (22, 169))

        queue_top = view.snapshot.get("queue_top") or []
        if not queue_top:
            self._draw_text(surface, "暂无等待", self.font_xs, TEXT_MUTED, (458, 171), right=True)
            self._draw_text(
                surface,
                "暂无等待玩家 · 请贴近刷卡排卡",
                self.font_sm,
                TEXT_MUTED,
                (QUEUE_CARD_RECT.centerx, QUEUE_CARD_RECT.centery + 10),
                center=True,
            )
            return

        extra = max(0, len(queue_top) - 4)
        right_label = f"共 {len(queue_top)} 人等待"
        if extra > 0:
            right_label = f"共 {len(queue_top)} 人 · 另有 {extra} 人"
        self._draw_text(
            surface,
            right_label,
            self.font_xs,
            TEXT_MUTED,
            (458, 171),
            right=True,
            max_width=240,
        )

        # 2x2 grid showing up to 4 waiting players with position badges
        positions = (
            (22, 196),
            (248, 196),
            (22, 228),
            (248, 228),
        )
        for item, (px, py) in zip(queue_top[:4], positions):
            pos_label = str(item.get("pos", "?"))
            nickname = str(item.get("nickname") or "玩家")
            pill = pygame.Rect(px, py + 1, 24, 22)
            pygame.draw.rect(surface, (51, 65, 85), pill, border_radius=6)
            self._draw_text(surface, pos_label, self.font_xs, ACCENT_BLUE, pill.center, center=True)
            self._draw_text(
                surface,
                nickname,
                self.font_md,
                TEXT_PRIMARY,
                (px + 32, py - 1),
                max_width=174,
            )

    def _draw_button_bar(self, surface: pygame.Surface, view: StateView) -> None:
        # Button 1: Next Batch / End Round
        if view.confirm_next_active:
            pygame.draw.rect(surface, BTN_NEXT_CONFIRM, BTN_NEXT_RECT, border_radius=10)
            pygame.draw.rect(surface, TEXT_PRIMARY, BTN_NEXT_RECT, width=2, border_radius=10)
            self._draw_text(
                surface,
                "[键1] 再按一次确认切下批!",
                self.font_sm,
                TEXT_PRIMARY,
                BTN_NEXT_RECT.center,
                center=True,
                max_width=BTN_NEXT_RECT.width - 12,
            )
        else:
            pygame.draw.rect(surface, BTN_NEXT_COLOR, BTN_NEXT_RECT, border_radius=10)
            badge1 = pygame.Rect(BTN_NEXT_RECT.x + 10, BTN_NEXT_RECT.y + 8, 42, 22)
            pygame.draw.rect(surface, KEY_BADGE_BG, badge1, border_radius=6)
            self._draw_text(surface, "键1", self.font_xs, (255, 237, 213), badge1.center, center=True)
            self._draw_text(
                surface,
                "下一批 / 结束本局",
                self.font_sm,
                TEXT_PRIMARY,
                (badge1.right + 10, BTN_NEXT_RECT.centery - 9),
                max_width=BTN_NEXT_RECT.right - badge1.right - 16,
            )

        # Button 2: Guest QR Code
        pygame.draw.rect(surface, BTN_QR_COLOR, BTN_QR_RECT, border_radius=10)
        badge2 = pygame.Rect(BTN_QR_RECT.x + 10, BTN_QR_RECT.y + 8, 42, 22)
        pygame.draw.rect(surface, KEY_BADGE_BG, badge2, border_radius=6)
        self._draw_text(surface, "键2", self.font_xs, (224, 242, 254), badge2.center, center=True)
        self._draw_text(
            surface,
            "无卡扫码排卡",
            self.font_sm,
            TEXT_PRIMARY,
            (badge2.right + 12, BTN_QR_RECT.centery - 9),
            max_width=BTN_QR_RECT.right - badge2.right - 18,
        )

    def _draw_qr_modal(self, surface: pygame.Surface, url: str, expire_at: float) -> None:
        surface.fill((255, 255, 255))
        qr_surf = self._get_qr_surface(url)
        qr_rect = qr_surf.get_rect(center=(SCREEN_W // 2, 148))
        surface.blit(qr_surf, qr_rect)

        remain = max(0, int(expire_at - time.monotonic()) + 1)
        self._draw_text(
            surface,
            "手机微信/浏览器扫码排卡",
            self.font_md,
            (15, 23, 42),
            (SCREEN_W // 2, 22),
            center=True,
        )
        self._draw_text(
            surface,
            f"{remain}s 后自动关闭 · 按任意键返回",
            self.font_sm,
            (71, 85, 105),
            (SCREEN_W // 2, 286),
            center=True,
        )

    def _draw_toast_overlay(
        self,
        surface: pygame.Surface,
        level: str,
        title: str,
        subtitle: str,
    ) -> None:
        bg = TOAST_COLORS.get(level, TOAST_COLORS["info"])
        surface.fill(bg)
        self._draw_text(
            surface,
            title,
            self.font_xl,
            TEXT_PRIMARY,
            (SCREEN_W // 2, SCREEN_H // 2 - (22 if subtitle else 0)),
            center=True,
            max_width=SCREEN_W - 28,
        )
        if subtitle:
            self._draw_text(
                surface,
                subtitle,
                self.font_md,
                (241, 245, 249),
                (SCREEN_W // 2, SCREEN_H // 2 + 28),
                center=True,
                max_width=SCREEN_W - 32,
            )

    def render(self, surface: pygame.Surface, view: StateView) -> None:
        if view.toast is not None:
            self._draw_toast_overlay(
                surface,
                view.toast.level,
                view.toast.title,
                view.toast.subtitle,
            )
            return

        if view.qr_modal is not None:
            self._draw_qr_modal(surface, view.qr_modal.url, view.qr_modal.expire_at)
            return

        surface.fill(BG_COLOR)
        self._draw_top_bar(surface, view)
        self._draw_status_card(surface, view)
        self._draw_queue_card(surface, view)
        self._draw_button_bar(surface, view)
