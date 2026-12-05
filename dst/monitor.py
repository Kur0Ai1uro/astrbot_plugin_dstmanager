"""大厅轮询：对比快照，产出进出/上下线文案。"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from astrbot.api import logger

from .i18n import character_name, season_name, status_mode_intent
from .lobby import (
    LobbyClient,
    LobbyError,
    LobbyPlayer,
    LobbyServer,
    apply_details,
)
from .store import PluginStore, format_local_time


@dataclass
class PendingJoin:
    """已出现在大厅、但还没读到角色的玩家。"""

    player: LobbyPlayer
    polls: int = 0


@dataclass
class Snapshot:
    found: bool = False
    missing_streak: int = 0
    server: LobbyServer | None = None
    players: dict[str, LobbyPlayer] = field(default_factory=dict)
    pending: dict[str, PendingJoin] = field(default_factory=dict)
    # 已经推过进入、但这轮名单里没看到的连续次数。闪断一轮先留着。
    absent: dict[str, int] = field(default_factory=dict)
    # 还在等角色、但这轮名单里没看到的连续次数。
    pending_absent: dict[str, int] = field(default_factory=dict)
    connected: int = 0


# 角色没读到时最多等几轮再推“进入”。45 秒一轮，默认再等两轮。
JOIN_PREFAB_WAIT_POLLS = 3
# 连续几轮没看到才推“离开”。留一轮余量，避免大厅闪断造成离开后又进入。
LEAVE_CONFIRM_POLLS = 2


class ServerMonitor:
    def __init__(self, store: PluginStore) -> None:
        self.store = store
        self.snapshot = Snapshot()
        self._ready = False
        self.last_error = ""
        self.last_server: LobbyServer | None = None
        self.last_token_warning = ""
        self.last_ok_at = 0.0
        self.last_extra_matches = 0

    async def poll(self, config: dict[str, Any], client: LobbyClient) -> list[str]:
        name = str(config.get("server_name") or "").strip()
        if not name and not str(config.get("server_ip") or "").strip():
            self.last_error = "未配置房间名或 IP，监测已暂停。"
            return []

        try:
            matched, region = await client.find_servers(
                region=str(config.get("region") or "ap-east-1"),
                platform=str(config.get("platform") or "Steam"),
                name=name,
                ip=str(config.get("server_ip") or "").strip(),
                port=int(config.get("server_port") or 0),
            )
        except LobbyError as exc:
            self.last_error = str(exc)
            logger.warning(f"大厅查询失败：{exc}")
            return []

        messages: list[str] = []
        if not matched:
            messages.extend(self._mark_missing(config))
            self.last_error = "大厅里没找到匹配的房间。请核对房间名、地区和平台。"
            return self._after_poll(messages)

        self.last_extra_matches = max(0, len(matched) - 1)
        if len(matched) > 1:
            logger.info(
                f"匹配到 {len(matched)} 个房间，使用「{matched[0].name}」。"
                "可填写 IP/端口以精确匹配。"
            )
        server = matched[0]
        server.region = region or server.region
        token = str(config.get("klei_token") or "").strip()
        self.last_token_warning = ""
        roster_ok = False
        if token and server.row_id:
            try:
                details = await client.fetch_details(server.region, server.row_id, token)
                apply_details(server, details)
                roster_ok = server.roster_known
                self.store.enrich_players(server.players)
            except LobbyError as exc:
                self.last_token_warning = str(exc)
                logger.warning(f"读取房间详情失败：{exc}")
        elif not token:
            self.last_token_warning = "未配置 Token，无法显示玩家详情和谁进谁出。"

        joined, left, messages = self._mark_found(
            config, server, roster_ok=roster_ok
        )
        pending_keys = set(self.snapshot.pending)
        settled_players = [
            p for p in server.players if p.key not in pending_keys
        ]
        if self._ready:
            await self.store.record_players(joined, joined=True)
            await self.store.record_players(left, joined=False)
            if settled_players:
                await self.store.record_players(settled_players, joined=None)
        elif settled_players:
            await self.store.record_players(settled_players, joined=None)
        self.last_error = ""
        self.last_ok_at = time.monotonic()
        return self._after_poll(messages)

    def snapshot_fresh(self, interval: float) -> bool:
        if not self.last_server or not self.snapshot.found or not self.last_ok_at:
            return False
        return time.monotonic() - self.last_ok_at <= interval

    def _after_poll(self, messages: list[str]) -> list[str]:
        if not self._ready:
            self._ready = True
            return []
        return messages

    def _mark_missing(self, config: dict[str, Any]) -> list[str]:
        threshold = max(1, int(config.get("offline_threshold") or 3))
        self.snapshot.missing_streak += 1
        if self.snapshot.missing_streak < threshold:
            return []
        was_found = self.snapshot.found
        self.snapshot.found = False
        self.snapshot.players = {}
        self.snapshot.pending = {}
        self.snapshot.absent = {}
        self.snapshot.pending_absent = {}
        self.snapshot.connected = 0
        if was_found and bool(config.get("notify_online_offline", True)):
            title = (self.last_server.name if self.last_server else "") or "目标房间"
            return [
                f"**[饥荒]** 「{md_escape(title)}」**已离开大厅**（可能关服、重启或未公开）。"
            ]
        return []

    def _mark_found(
        self,
        config: dict[str, Any],
        server: LobbyServer,
        *,
        roster_ok: bool = True,
    ) -> tuple[list[LobbyPlayer], list[LobbyPlayer], list[str]]:
        messages: list[str] = []
        prev = self.snapshot
        just_online = not prev.found
        collapsed = _collapse_roster(server.players)
        server.players = collapsed
        incoming = [player for player in collapsed if player.key]
        if roster_ok and not incoming and server.player_count > 0:
            # 详情说有人在线，却没给出名单：按“名单不可用”处理，别把旧名单清空。
            roster_ok = False

        notify_online = bool(config.get("notify_online_offline", True))
        notify_join = bool(config.get("notify_join_leave", True))

        if not roster_ok:
            if just_online and notify_online:
                appear = [
                    f"**[饥荒]** 「{md_escape(server.name)}」**已出现在大厅**"
                    f"（{server.player_count}/{server.max_connections or '?'}）。"
                ]
                appear.extend(_online_digest(server))
                messages.append("\n".join(appear))
            elif not just_online and notify_join and prev.connected != server.player_count:
                hint = ""
                if self.last_token_warning:
                    hint = f"；{self.last_token_warning}"
                messages.append(
                    f"**[饥荒]** 在线人数 **{prev.connected} → {server.player_count}**"
                    f"（{server.player_count}/{server.max_connections or '?'}{hint}）"
                )
            self.last_server = server
            self.snapshot = Snapshot(
                found=True,
                missing_streak=0,
                server=server,
                players=dict(prev.players),
                pending=dict(prev.pending),
                absent=dict(prev.absent),
                pending_absent=dict(prev.pending_absent),
                connected=server.player_count,
            )
            return [], [], messages

        if just_online:
            if notify_online:
                appear = [
                    f"**[饥荒]** 「{md_escape(server.name)}」**已出现在大厅**"
                    f"（{server.player_count}/{server.max_connections or '?'}）。"
                ]
                appear.extend(_online_digest(server))
                messages.append("\n".join(appear))
            self.last_server = server
            self.snapshot = Snapshot(
                found=True,
                missing_streak=0,
                server=server,
                players={player.key: player for player in incoming},
                connected=server.player_count,
            )
            return [], [], messages

        pool: list[tuple[str, LobbyPlayer, str]] = [
            (key, player, "players") for key, player in prev.players.items()
        ]
        pool.extend(
            (key, item.player, "pending") for key, item in prev.pending.items()
        )
        assignments = _assign_previous(incoming, pool)
        used_player_keys: set[str] = set()
        used_pending_keys: set[str] = set()

        joined: list[LobbyPlayer] = []
        brief: list[LobbyPlayer] = []
        left: list[LobbyPlayer] = []
        next_players: dict[str, LobbyPlayer] = {}
        next_pending: dict[str, PendingJoin] = {}
        next_absent: dict[str, int] = {}
        next_pending_absent: dict[str, int] = {}
        renames: list[tuple[str, str]] = []
        swaps: list[tuple[str, str, str]] = []

        for player in incoming:
            assigned = assignments.get(id(player))
            if assigned is None:
                self._admit_newcomer(player, joined, next_players, next_pending)
                continue
            old_key, previous, kind = assigned
            if kind == "players":
                used_player_keys.add(old_key)
                self._keep_announced(player, previous, next_players, renames, swaps)
            else:
                used_pending_keys.add(old_key)
                waited = prev.pending.get(old_key)
                polls = (waited.polls if waited else 0) + 1
                self._keep_pending(
                    player, polls, joined, next_players, next_pending
                )

        for key, player in prev.players.items():
            if key in used_player_keys or _already_tracked(player, next_players, next_pending):
                continue
            misses = prev.absent.get(key, 0) + 1
            if misses >= LEAVE_CONFIRM_POLLS:
                left.append(player)
            elif key not in next_players:
                next_players[key] = player
                next_absent[key] = misses

        for key, item in prev.pending.items():
            if key in used_pending_keys or _already_tracked(
                item.player, next_players, next_pending
            ):
                continue
            misses = prev.pending_absent.get(key, 0) + 1
            if misses >= LEAVE_CONFIRM_POLLS:
                brief.append(item.player)
            elif key not in next_pending:
                next_pending[key] = item
                next_pending_absent[key] = misses

        if notify_join:
            lines: list[str] = []
            lines.extend(
                f"**[饥荒]** {md_escape(new)} **已改名**（{md_escape(old)} → {md_escape(new)}）"
                for old, new in renames
            )
            lines.extend(
                f"**[饥荒]** {md_escape(name)} **已更换角色**（{md_escape(old)} → {md_escape(new)}）"
                for name, old, new in swaps
            )
            if lines:
                messages.append("\n".join(lines))

            if joined or left or brief:
                chunk: list[str] = []
                missing_ku: list[str] = []
                for player in joined:
                    chunk.append(_join_leave_line(server, player, joined=True))
                    if not (player.userid or "").startswith("KU_"):
                        missing_ku.append(player.name or "未知")
                for player in left:
                    chunk.append(_join_leave_line(server, player, joined=False))
                for player in brief:
                    chunk.append(_brief_visit_line(server, player))
                    if not (player.userid or "").startswith("KU_"):
                        missing_ku.append(player.name or "未知")
                if missing_ku:
                    names = "、".join(md_escape(name) for name in missing_ku)
                    sample = missing_ku[0]
                    chunk.append(
                        f"{names} 尚未录入 KU_。录入：`/饥荒新玩家 \"{sample}\" KU_xxxxxxxx`"
                    )
                if chunk:
                    chunk.extend(_online_digest(server))
                    messages.append("\n".join(chunk))
            elif not incoming and not next_players and not next_pending:
                old_count = prev.connected
                new_count = server.player_count
                if old_count != new_count:
                    hint = ""
                    if self.last_token_warning:
                        hint = "；未配置有效 Token，只能看到人数"
                    messages.append(
                        f"**[饥荒]** 在线人数 **{old_count} → {new_count}**"
                        f"（{new_count}/{server.max_connections or '?'}{hint}）"
                    )

        self.last_server = server
        self.snapshot = Snapshot(
            found=True,
            missing_streak=0,
            server=server,
            players=next_players,
            pending=next_pending,
            absent=next_absent,
            pending_absent=next_pending_absent,
            connected=server.player_count,
        )
        return joined + brief, left + brief, messages

    def _admit_newcomer(
        self,
        player: LobbyPlayer,
        joined: list[LobbyPlayer],
        players: dict[str, LobbyPlayer],
        pending: dict[str, PendingJoin],
    ) -> None:
        if (player.prefab or "").strip():
            joined.append(player)
            players[player.key] = player
            return
        pending[player.key] = PendingJoin(player=player, polls=1)

    def _keep_pending(
        self,
        player: LobbyPlayer,
        polls: int,
        joined: list[LobbyPlayer],
        players: dict[str, LobbyPlayer],
        pending: dict[str, PendingJoin],
    ) -> None:
        if (player.prefab or "").strip() or polls >= JOIN_PREFAB_WAIT_POLLS:
            joined.append(player)
            players[player.key] = player
            return
        pending[player.key] = PendingJoin(player=player, polls=polls)

    def _keep_announced(
        self,
        player: LobbyPlayer,
        previous: LobbyPlayer,
        players: dict[str, LobbyPlayer],
        renames: list[tuple[str, str]],
        swaps: list[tuple[str, str, str]],
    ) -> None:
        if previous.name and player.name and previous.name != player.name:
            old = self.store.adopt_rename(player) or previous.name
            if old and old != player.name:
                renames.append((old, player.name))
        old_prefab = (previous.prefab or "").strip()
        new_prefab = (player.prefab or "").strip()
        if not new_prefab and old_prefab:
            # 过图或慢加载时角色会短暂变空：沿用上一轮已经推送过的角色。
            player.prefab = previous.prefab
            new_prefab = old_prefab
        if old_prefab and new_prefab and old_prefab.lower() != new_prefab.lower():
            swaps.append(
                (
                    player.name,
                    character_name(old_prefab),
                    character_name(new_prefab),
                )
            )
        players[player.key] = player


def _already_tracked(
    player: LobbyPlayer,
    players: dict[str, LobbyPlayer],
    pending: dict[str, PendingJoin],
) -> bool:
    others = list(players.values()) + [item.player for item in pending.values()]
    return any(_same_identity(player, other) for other in others)


def _ids_conflict(left: LobbyPlayer, right: LobbyPlayer) -> bool:
    if left.userid and right.userid and left.userid != right.userid:
        return True
    return bool(left.netid and right.netid and left.netid != right.netid)


def _same_identity(left: LobbyPlayer, right: LobbyPlayer) -> bool:
    """KU_、网号或唯一昵称能对上，且账号标识不互相矛盾。"""
    if _ids_conflict(left, right):
        return False
    if left.userid and left.userid == right.userid:
        return True
    if left.netid and left.netid == right.netid:
        return True
    name_left = (left.name or "").strip().lower()
    name_right = (right.name or "").strip().lower()
    return bool(name_left and name_left == name_right)


def _merge_player(dst: LobbyPlayer, src: LobbyPlayer) -> None:
    if not (dst.prefab or "").strip() and (src.prefab or "").strip():
        dst.prefab = src.prefab
    if not dst.userid and src.userid:
        dst.userid = src.userid
    if not dst.netid and src.netid:
        dst.netid = src.netid
    if not (dst.name or "").strip() and (src.name or "").strip():
        dst.name = src.name


def _collapse_roster(players: list[LobbyPlayer]) -> list[LobbyPlayer]:
    """同一轮里同一个人被拆成两条时合成一条，避免紧接着一进一出。"""
    collapsed: list[LobbyPlayer] = []
    for player in players:
        if player.is_placeholder():
            continue
        if not (player.userid or player.netid or (player.name or "").strip()):
            continue
        target = next(
            (other for other in collapsed if _same_identity(player, other)), None
        )
        if target is None:
            collapsed.append(player)
        else:
            _merge_player(target, player)
    return collapsed


def _match_score(player: LobbyPlayer, previous: LobbyPlayer, prev_key: str) -> int:
    if player.userid and previous.userid and player.userid == previous.userid:
        return 30
    if player.userid and previous.userid and player.userid != previous.userid:
        return 0
    if player.netid and previous.netid and player.netid == previous.netid:
        return 20
    if player.netid and previous.netid and player.netid != previous.netid:
        return 0
    if player.key and player.key == prev_key:
        return 15
    name = (player.name or "").strip().lower()
    prev_name = (previous.name or "").strip().lower()
    if name and name == prev_name:
        return 10
    return 0


def _assign_previous(
    incoming: list[LobbyPlayer],
    pool: list[tuple[str, LobbyPlayer, str]],
) -> dict[int, tuple[str, LobbyPlayer, str]]:
    """每个上一轮的人最多对上一个当前玩家，优先 KU_，其次网号，最后才是昵称。"""
    names: dict[str, int] = {}
    for _key, previous, _kind in pool:
        name = (previous.name or "").strip().lower()
        if name:
            names[name] = names.get(name, 0) + 1
    pairs: list[tuple[int, int, int]] = []
    for new_index, player in enumerate(incoming):
        for old_index, (prev_key, previous, _kind) in enumerate(pool):
            score = _match_score(player, previous, prev_key)
            if score == 10 and names.get((player.name or "").strip().lower(), 0) > 1:
                continue
            if score:
                pairs.append((score, new_index, old_index))
    pairs.sort(key=lambda item: (-item[0], item[1], item[2]))
    used_new: set[int] = set()
    used_old: set[int] = set()
    assigned: dict[int, tuple[str, LobbyPlayer, str]] = {}
    for _score, new_index, old_index in pairs:
        if new_index in used_new or old_index in used_old:
            continue
        used_new.add(new_index)
        used_old.add(old_index)
        prev_key, previous, kind = pool[old_index]
        assigned[id(incoming[new_index])] = (prev_key, previous, kind)
    return assigned


def _brief_visit_line(server: LobbyServer, player: LobbyPlayer) -> str:
    char = character_name(player.prefab)
    pid = player.display_id()
    name = md_escape(player.name or "未知玩家")
    return (
        f"**[饥荒]** {name} **进入后离开**"
        f"（{md_escape(char)} / `{md_escape(pid)}`，"
        f"{server.player_count}/{server.max_connections or '?'}）"
    )


def md_escape(text: str) -> str:
    return (
        str(text)
        .replace("\\", "\\\\")
        .replace("`", "\\`")
        .replace("*", "\\*")
    )


def _md_cell(text: str) -> str:
    return md_escape(str(text).replace("|", "｜").replace("\n", " "))


def _md_table(
    headers: list[str],
    rows: list[list[str]],
    aligns: list[str] | None = None,
) -> str:
    seps = []
    for i, _header in enumerate(headers):
        seps.append(aligns[i] if aligns and i < len(aligns) else "---")
    lines = [
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join(seps) + " |",
    ]
    for row in rows:
        lines.append("| " + " | ".join(row) + " |")
    return "\n".join(lines)


def format_player_table(players: list[LobbyPlayer]) -> str:
    if not players:
        return ""
    lines = [
        "| 序号 | 昵称 | 角色 | KU_ |",
        "| ---: | --- | --- | --- |",
    ]
    for i, player in enumerate(players, 1):
        ku = player.display_id()
        ku_cell = f"`{_md_cell(ku)}`" if ku != "-" else "-"
        lines.append(
            f"| {i} | {_md_cell(player.name or '未知')} | "
            f"{_md_cell(character_name(player.prefab))} | {ku_cell} |"
        )
    return "\n".join(lines)


def _online_digest(server: LobbyServer) -> list[str]:
    if not server.real_players:
        if server.player_count > 0:
            return [
                f"当前在线 {server.player_count}/{server.max_connections or '?'}"
                "（玩家名单暂不可用）"
            ]
        return ["当前在线：无人"]
    lines = [f"当前在线 {len(server.real_players)}/{server.max_connections or '?'}"]
    table = format_player_table(server.real_players)
    if table:
        lines.append("")
        lines.append(table)
    return lines


def _join_leave_line(
    server: LobbyServer,
    player: LobbyPlayer,
    joined: bool,
    prefab_fallback: str = "",
) -> str:
    action = "进入服务器" if joined else "离开服务器"
    char = character_name(prefab_fallback or player.prefab)
    pid = player.display_id()
    name = md_escape(player.name or "未知玩家")
    return (
        f"**[饥荒]** {name} **{action}**"
        f"（{md_escape(char)} / `{md_escape(pid)}`，"
        f"{server.player_count}/{server.max_connections or '?'}）"
    )


def format_status(
    server: LobbyServer | None,
    *,
    error: str = "",
    token_warning: str = "",
    extra_matches: int = 0,
) -> str:
    if error and not server:
        return f"**查询失败**\n\n{md_escape(error)}"
    if not server:
        return f"**饥荒状态**\n\n{md_escape(error or '还没有查到服务器。')}"

    progress = _day_suffix(server).strip("（）") or "-"
    shown_mode, shown_intent = status_mode_intent(server.mode, server.intent)
    headers = ["模式"]
    cells = [_md_cell(shown_mode)]
    if shown_intent:
        headers.append("倾向")
        cells.append(_md_cell(shown_intent))
    headers.extend(["季节", "进度"])
    cells.extend([_md_cell(season_name(server.season)), _md_cell(progress)])
    lines = [
        f"**{md_escape(server.name)}** · {server.player_count}/{server.max_connections or '?'}",
        "",
        _md_table(headers, [cells]),
    ]
    flags: list[str] = []
    if server.paused:
        flags.append("已暂停")
    if server.has_password:
        flags.append("有密码")
    if server.mods:
        flags.append("有模组")
    if server.pvp:
        flags.append("PvP")
    if flags:
        lines.append(" · ".join(flags))
    if extra_matches > 0:
        lines.append(f"另匹配到 {extra_matches} 个同名房间，已显示第一个")
    if token_warning:
        lines.append(md_escape(token_warning))
    if server.real_players:
        table = format_player_table(server.real_players)
        if table:
            lines.append("")
            lines.append(table)
    elif token_warning:
        lines.append("暂无玩家详情")
    elif server.player_count > 0:
        lines.append(f"在线 {server.player_count} 人，玩家名单暂不可用")
    else:
        lines.append("当前无人在线")
    if error:
        lines.append(md_escape(error))
    return "\n".join(lines)


def format_player_rows(
    rows: list[dict[str, Any]], keyword: str, start: int = 1, *, listing: bool = False
) -> str:
    title = "**玩家列表**" if listing else f"**玩家检索** · `{md_escape(keyword)}`"
    if not rows:
        empty = "进过服后才会留下记录。" if listing else "没有找到，进过服后才会留下记录。"
        return f"{title}\n{empty}"
    table_rows: list[list[str]] = []
    for i, row in enumerate(rows, start):
        name_text = str(row.get("name") or "").strip()
        ku = str(row.get("userid") or "")
        ku_cell = f"`{_md_cell(ku)}`" if ku.startswith("KU_") else "-"
        table_rows.append(
            [
                str(i),
                _md_cell(name_text or "未知"),
                _md_cell(character_name(str(row.get("prefab") or ""))),
                ku_cell,
                str(row.get("join_count") or 0),
                _md_cell(format_local_time(str(row.get("last_seen") or ""))),
            ]
        )
    return (
        f"{title}\n\n"
        + _md_table(
            ["序号", "昵称", "角色", "KU_", "进服", "上次见到"],
            table_rows,
            ["---:", "---", "---", "---", "---:", "---"],
        )
    )


def _row_names(row: dict[str, Any]) -> list[str]:
    names: list[str] = []
    seen: set[str] = set()
    for raw in [row.get("name"), *(row.get("names") or [])]:
        text = str(raw or "").strip()
        key = text.lower()
        if not text or key in seen:
            continue
        seen.add(key)
        names.append(text)
    return names


def _row_identity(row: dict[str, Any]) -> str:
    return str(row.get("userid") or row.get("netid") or row.get("key") or id(row))


def format_name_collisions(
    matched: list[dict[str, Any]], everyone: list[dict[str, Any]]
) -> str:
    """查询结果里的昵称若还对应其他玩家，标明这些不是同一个人。"""
    if not matched:
        return ""
    interesting = {name.lower() for row in matched for name in _row_names(row)}
    grouped: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    for row in everyone:
        seen_in_row: set[str] = set()
        for name in _row_names(row):
            key = name.lower()
            if key not in interesting or key in seen_in_row:
                continue
            seen_in_row.add(key)
            grouped.setdefault(key, []).append((name, row))
    lines: list[str] = []
    for items in grouped.values():
        unique: list[tuple[str, dict[str, Any]]] = []
        seen_ids: set[str] = set()
        for name, row in items:
            identity = _row_identity(row)
            if identity in seen_ids:
                continue
            seen_ids.add(identity)
            unique.append((name, row))
        if len(unique) < 2:
            continue
        display = unique[0][0]
        lines.append(
            f"**重名** `{md_escape(display)}` 对应 {len(unique)} 个不同玩家，不是同一个人。"
        )
        for _name, row in unique:
            ku = str(row.get("userid") or "")
            ku_text = f"`{md_escape(ku)}`" if ku.startswith("KU_") else "无 KU_"
            lines.append(
                f"- {ku_text}  上次见到 {md_escape(format_local_time(str(row.get('last_seen') or '')))}"
            )
        lines.append("请用 `KU_` 区分，例如 `/饥荒玩家 KU_xxxxxxxx`。")
    if not lines:
        return ""
    return "\n\n" + "\n".join(lines)


def format_items(
    rows: list[dict[str, Any]], keyword: str, start: int = 1
) -> str:
    title = f"**物品检索** · `{md_escape(keyword)}`"
    if not rows:
        return f"{title}\n没有找到，可试中文名、英文名或 prefab。"
    table_rows: list[list[str]] = []
    for i, row in enumerate(rows, start):
        prefab = str(row.get("prefab") or "?")
        give = str(row.get("give") or f'c_give("{prefab}", 1)')
        table_rows.append(
            [
                str(i),
                _md_cell(str(row.get("zh") or "")),
                _md_cell(str(row.get("en") or "")),
                f"`{_md_cell(prefab)}`",
                f"`{_md_cell(give)}`",
            ]
        )
    return (
        f"{title}\n\n"
        + _md_table(
            ["序号", "中文", "英文", "prefab", "给予"],
            table_rows,
            ["---:", "---", "---", "---", "---"],
        )
    )


def format_commands(
    rows: list[dict[str, Any]], keyword: str, start: int = 1
) -> str:
    title = f"**指令检索** · `{md_escape(keyword)}`"
    if not rows:
        return f"{title}\n没有找到，可试中文或命令名，如 `give`、`godmode`。"
    table_rows: list[list[str]] = []
    for i, row in enumerate(rows, start):
        usage = str(row.get("usage") or row.get("name") or "")
        table_rows.append(
            [
                str(i),
                _md_cell(str(row.get("zh") or row.get("name") or "")),
                f"`{_md_cell(usage)}`",
                "需管理员" if row.get("admin") else "-",
                _md_cell(str(row.get("desc") or "-")),
            ]
        )
    return (
        f"{title}\n\n"
        + _md_table(
            ["序号", "名称", "用法", "权限", "说明"],
            table_rows,
            ["---:", "---", "---", "---", "---"],
        )
        + "\n\n只检索用法，不会代为执行。"
    )


def _day_suffix(server: LobbyServer) -> str:
    parts: list[str] = []
    if server.day is not None:
        parts.append(f"第 {server.day} 天")
    if server.days_left_in_season is not None:
        parts.append(f"本季剩余 {server.days_left_in_season} 天")
    if not parts:
        return ""
    return "（" + "，".join(parts) + "）"
