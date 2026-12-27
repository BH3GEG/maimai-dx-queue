import json
import logging
import re
from typing import Any

from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.core.queue_service import InvalidPositionError, QueueService, bind_key
from app.db.models import Arcade, NfcCard, Player
from app.onebot.manager import OneBotManager

logger = logging.getLogger(__name__)

QUERY_ALL_COMMANDS = {"几卡", "舞萌几卡", "/queue"}
HELP_COMMANDS = {"/帮助", "/help"}
QUEUE_PREFIX_RE = re.compile(r"^(.+?)\s*几卡$")
QUEUE_CMD_ARG_RE = re.compile(r"^/queue\s+(.+)$", re.IGNORECASE)
BIND_RE = re.compile(r"^/绑定\s*(\d{4})$")
LEAVE_RE = re.compile(r"^/退卡(?:\s+(.+))?$")
CLEAR_RE = re.compile(r"^/清队(?:\s+(.+))?$")
KICK_RE = re.compile(r"^/踢出\s+(.+)$")
MAINT_RE = re.compile(r"^/维护\s+(.+)$")


def query_cd_key(group_id: int, scope: str = "all") -> str:
    return f"mq:bot:cd:{group_id}:queue:{scope}"


def help_cd_key(group_id: int) -> str:
    return f"mq:bot:cd:{group_id}:help"


def _parse_aliases(arcade: Arcade) -> list[str]:
    raw = (arcade.short_name or "").replace("，", ",").replace("/", ",")
    aliases: list[str] = []
    for part in raw.split(","):
        cleaned = part.strip()
        if cleaned:
            aliases.append(cleaned)
    return aliases


def _primary_short(arcade: Arcade) -> str:
    aliases = _parse_aliases(arcade)
    return aliases[0] if aliases else arcade.name


def _match_arcade(arcades: list[Arcade], keyword: str) -> Arcade | None:
    target = keyword.strip().lower()
    if not target:
        return None
    for arcade in arcades:
        for alias in _parse_aliases(arcade):
            if alias.lower() == target:
                return arcade
    for arcade in arcades:
        if arcade.name.strip().lower() == target:
            return arcade
    return None


def _available_shorts_hint(arcades: list[Arcade]) -> str:
    return "、".join(_primary_short(a) for a in arcades)


def extract_plain_text(message: Any) -> str:
    """Extract concatenated text from OneBot v11 array message segments only."""
    if not isinstance(message, list):
        return ""
    parts: list[str] = []
    for seg in message:
        if isinstance(seg, dict) and seg.get("type") == "text":
            data = seg.get("data") or {}
            if isinstance(data, dict) and "text" in data:
                parts.append(str(data["text"]))
    return "".join(parts).strip()


class OneBotDispatcher:
    """Routes whitelisted QQ group commands (with multi-arcade short names) over OneBot v11."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        redis: Redis,
        queue_service: QueueService,
        manager: OneBotManager,
        settings: Settings,
    ) -> None:
        self._session_factory = session_factory
        self._redis = redis
        self._queue_service = queue_service
        self._manager = manager
        self._settings = settings

    async def _reply(self, self_id: int, group_id: int, text: str) -> None:
        try:
            await self._manager.send_group_msg(
                self_id=self_id,
                group_id=group_id,
                segments=[{"type": "text", "data": {"text": text}}],
            )
        except Exception:
            logger.exception("Failed to reply to group_id=%s", group_id)

    async def _is_admin(self, qq_id: int) -> bool:
        async with self._session_factory() as session:
            player = await session.scalar(select(Player).where(Player.qq_id == qq_id))
            return bool(player and player.is_admin)

    def _format_help(self, arcades: list[Arcade]) -> str:
        arcade_lines = []
        for a in arcades:
            aliases = _parse_aliases(a)
            if aliases:
                arcade_lines.append(f"  - {a.name}（简称：{' / '.join(aliases)}）")
            else:
                arcade_lines.append(f"  - {a.name}（未设简称，可在后台设置）")
        sample = _primary_short(arcades[0])
        lines = [
            "【排卡指令帮助】",
            "本群机台：",
            *arcade_lines,
            "",
            "常用指令：",
            "  几卡 / /queue — 查询本群全部机台",
            f"  {sample}几卡 / /queue {sample} — 查询指定机台",
            "  /绑定 1234 — 关联实体卡或游客扫码身份",
            f"  /退卡 [{sample}] — 退出等待中的排队",
            "管理员指令：",
            f"  /清队 [{sample}]",
            f"  /踢出 [{sample}] <序号>",
            f"  /维护 [{sample}] 开 / 关",
        ]
        return "\n".join(lines)

    async def _handle_bind(
        self,
        self_id: int,
        group_id: int,
        qq_id: int,
        code4: str,
    ) -> str:
        raw = await self._redis.get(bind_key(code4))
        if not raw:
            return f"绑定码 {code4} 无效或已过期，请在机台重新刷卡/扫码获取。"
        try:
            bind_data = json.loads(raw)
        except json.JSONDecodeError:
            await self._redis.delete(bind_key(code4))
            return "绑定数据异常，请重新获取绑定码。"

        temp_player_id = int(bind_data["player_id"])
        card_hash = bind_data.get("card_hash")
        web_token = bind_data.get("web_token")

        group_card = await self._manager.get_group_member_info(self_id, group_id, qq_id)
        merge_from_id: int | None = None

        async with self._session_factory() as session:
            temp_player = await session.get(Player, temp_player_id)
            if temp_player is None:
                await self._redis.delete(bind_key(code4))
                return "未找到待绑定的临时玩家记录，请重新刷卡或扫码。"

            existing_qq_player = await session.scalar(
                select(Player).where(Player.qq_id == qq_id)
            )
            display_name = group_card or (
                existing_qq_player.nickname if existing_qq_player else temp_player.nickname
            )

            if existing_qq_player is not None and existing_qq_player.id != temp_player.id:
                temp_cards = list(
                    (
                        await session.scalars(
                            select(NfcCard).where(NfcCard.player_id == temp_player.id)
                        )
                    ).all()
                )
                for card in temp_cards:
                    card.player_id = existing_qq_player.id

                if temp_player.web_token:
                    new_wt = temp_player.web_token
                    temp_player.web_token = None
                    await session.flush()
                    existing_qq_player.web_token = new_wt

                existing_qq_player.nickname = display_name
                merge_from_id = temp_player.id
                target_player_id = existing_qq_player.id
                await session.flush()
                if temp_player.qq_id is None:
                    await session.delete(temp_player)
            else:
                temp_player.qq_id = qq_id
                temp_player.nickname = display_name
                target_player_id = temp_player.id

            await session.commit()

        await self._redis.delete(bind_key(code4))
        await self._queue_service.refresh_player_in_queues(
            player_id=target_player_id,
            nickname=display_name,
            qq_id=qq_id,
            merge_from_player_id=merge_from_id,
        )

        if card_hash:
            kind = "实体卡"
        elif web_token:
            kind = "无卡扫码游客身份"
        else:
            kind = "排卡身份"
        if merge_from_id is not None:
            return f"已将{kind}合并绑定到【{display_name}】，队列昵称已同步更新。"
        return f"绑定成功！{kind}已关联【{display_name}】，队列昵称已同步更新。"

    def _resolve_admin_target(
        self,
        arcades: list[Arcade],
        short_arg: str | None,
        cmd_hint: str,
    ) -> tuple[Arcade | None, str | None]:
        if short_arg and short_arg.strip():
            matched = _match_arcade(arcades, short_arg)
            if matched is None:
                return (
                    None,
                    f"未找到机台简称「{short_arg.strip()}」，本群可用简称：{_available_shorts_hint(arcades)}。",
                )
            return matched, None
        if len(arcades) == 1:
            return arcades[0], None
        return (
            None,
            f"本群有多台机台，请指定简称（{cmd_hint}）。可用简称：{_available_shorts_hint(arcades)}。",
        )

    async def handle_event(self, payload: dict[str, Any], self_id: int) -> str | None:
        if payload.get("post_type") != "message" or payload.get("message_type") != "group":
            return None

        group_id = int(payload.get("group_id") or 0)
        user_id = int(payload.get("user_id") or 0)
        if group_id <= 0 or user_id <= 0:
            return None

        arcades = await self._queue_service.get_arcades_by_group(group_id)
        if not arcades:
            return None

        text = extract_plain_text(payload.get("message"))
        if not text:
            return None

        reply_text: str | None = None

        if text.lower() in HELP_COMMANDS:
            allowed = await self._redis.set(
                help_cd_key(group_id),
                "1",
                nx=True,
                ex=self._settings.bot_query_cd_sec,
            )
            if not allowed:
                return None
            reply_text = self._format_help(arcades)

        elif text in QUERY_ALL_COMMANDS:
            allowed = await self._redis.set(
                query_cd_key(group_id, "all"),
                "1",
                nx=True,
                ex=self._settings.bot_query_cd_sec,
            )
            if not allowed:
                return None
            parts: list[str] = []
            for arcade in arcades:
                snapshot = await self._queue_service.build_snapshot(arcade.id)
                parts.append(
                    self._queue_service.format_queue_message(
                        snapshot, short_name=arcade.short_name
                    )
                )
            reply_text = "\n\n".join(parts)

        elif (q_match := QUEUE_CMD_ARG_RE.match(text)) is not None or (
            q_match := QUEUE_PREFIX_RE.match(text)
        ) is not None:
            alias_kw = q_match.group(1).strip()
            target = _match_arcade(arcades, alias_kw)
            if target is None:
                # Ignore unmatched "<random>几卡" chat; give hint only for explicit /queue <kw>.
                if text.lower().startswith("/queue"):
                    reply_text = f"未找到机台简称「{alias_kw}」，本群可用简称：{_available_shorts_hint(arcades)}。"
                else:
                    return None
            else:
                allowed = await self._redis.set(
                    query_cd_key(group_id, str(target.id)),
                    "1",
                    nx=True,
                    ex=self._settings.bot_query_cd_sec,
                )
                if not allowed:
                    return None
                snapshot = await self._queue_service.build_snapshot(target.id)
                reply_text = self._queue_service.format_queue_message(
                    snapshot, short_name=target.short_name
                )

        elif (match := BIND_RE.match(text)) is not None:
            reply_text = await self._handle_bind(self_id, group_id, user_id, match.group(1))

        elif (match := LEAVE_RE.match(text)) is not None:
            short_arg = match.group(1)
            if short_arg and short_arg.strip():
                target = _match_arcade(arcades, short_arg)
                if target is None:
                    reply_text = f"未找到机台简称「{short_arg.strip()}」，本群可用简称：{_available_shorts_hint(arcades)}。"
                else:
                    _, reply_text = await self._queue_service.leave_by_qq(target.id, user_id)
            elif len(arcades) == 1:
                _, reply_text = await self._queue_service.leave_by_qq(arcades[0].id, user_id)
            else:
                waiting_ids = await self._queue_service.get_player_waiting_arcade_ids(
                    [a.id for a in arcades], user_id
                )
                if len(waiting_ids) == 1:
                    _, reply_text = await self._queue_service.leave_by_qq(
                        waiting_ids[0], user_id
                    )
                elif len(waiting_ids) > 1:
                    waiting_arcades = [a for a in arcades if a.id in waiting_ids]
                    reply_text = (
                        f"你在多台机台排队中，请指定简称：/退卡 <简称>。"
                        f"当前排队：{_available_shorts_hint(waiting_arcades)}。"
                    )
                else:
                    reply_text = "你当前不在任何机台的等待队列中。"

        elif (match := CLEAR_RE.match(text)) is not None:
            if not await self._is_admin(user_id):
                reply_text = "权限不足：仅管理员可执行 /清队。"
            else:
                target, err = self._resolve_admin_target(arcades, match.group(1), "/清队 <简称>")
                if err:
                    reply_text = err
                elif target is not None:
                    await self._queue_service.clear_queue(target.id)
                    reply_text = f"已清空 {target.name} 的全部队列与当前局状态。"

        elif (match := KICK_RE.match(text)) is not None:
            if not await self._is_admin(user_id):
                reply_text = "权限不足：仅管理员可执行 /踢出。"
            else:
                tokens = match.group(1).strip().split()
                short_arg: str | None = None
                pos: int | None = None
                if len(tokens) == 1 and tokens[0].isdigit():
                    pos = int(tokens[0])
                elif len(tokens) == 2:
                    if tokens[0].isdigit() and not tokens[1].isdigit():
                        pos = int(tokens[0])
                        short_arg = tokens[1]
                    elif tokens[1].isdigit() and not tokens[0].isdigit():
                        short_arg = tokens[0]
                        pos = int(tokens[1])
                if pos is None:
                    reply_text = "用法：/踢出 <序号>（多机台群请用 /踢出 <简称> <序号>）。"
                else:
                    target, err = self._resolve_admin_target(
                        arcades, short_arg, "/踢出 <简称> <序号>"
                    )
                    if err:
                        reply_text = err
                    elif target is not None:
                        try:
                            kicked_name, _ = await self._queue_service.kick_position(
                                target.id, pos
                            )
                            reply_text = f"已从 {target.name} 移出第 {pos} 位玩家：{kicked_name}。"
                        except InvalidPositionError as exc:
                            reply_text = str(exc)

        elif (match := MAINT_RE.match(text)) is not None:
            if not await self._is_admin(user_id):
                reply_text = "权限不足：仅管理员可切换维护模式。"
            else:
                tokens = match.group(1).strip().split()
                short_arg = None
                enabled: bool | None = None
                if len(tokens) == 1 and tokens[0] in {"开", "关"}:
                    enabled = tokens[0] == "开"
                elif len(tokens) == 2:
                    if tokens[0] in {"开", "关"}:
                        enabled = tokens[0] == "开"
                        short_arg = tokens[1]
                    elif tokens[1] in {"开", "关"}:
                        short_arg = tokens[0]
                        enabled = tokens[1] == "开"
                if enabled is None:
                    reply_text = "用法：/维护 开|关（多机台群请用 /维护 <简称> 开|关）。"
                else:
                    target, err = self._resolve_admin_target(
                        arcades, short_arg, "/维护 <简称> 开|关"
                    )
                    if err:
                        reply_text = err
                    elif target is not None:
                        await self._queue_service.set_maintenance(target.id, enabled)
                        reply_text = (
                            f"{target.name} 已进入维护模式，暂停新排卡。"
                            if enabled
                            else f"{target.name} 已关闭维护模式，恢复排卡。"
                        )

        if reply_text is not None:
            await self._reply(self_id, group_id, reply_text)
        return reply_text
