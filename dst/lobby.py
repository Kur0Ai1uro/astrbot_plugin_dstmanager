"""Klei 公共大厅客户端：列表、详情、Lua 字段解析。"""

from __future__ import annotations

import asyncio
import gzip
import json
import re
from dataclasses import dataclass, field
from typing import Any

import aiohttp
from astrbot.api import logger

_NETWORK_ERRORS = (aiohttp.ClientError, asyncio.TimeoutError, TimeoutError)

REGIONS = ("ap-east-1", "ap-southeast-1", "us-east-1", "eu-central-1")
LIST_URL = "https://lobby-v2-cdn.klei.com/{region}-{platform}.json.gz"
DETAIL_URL = "https://lobby-v2-{region}.klei.com/lobby/read"

# Klei 的 KU_ 是 Base64URL 风格，可能带下划线和连字符。
KU_ID = r"KU_[A-Za-z0-9_-]+"
KU_ID_RE = re.compile(KU_ID)


_PLACEHOLDER_NAMES = frozenset(
    {
        "",
        "host",
        "dedicated",
        "dedicated server",
        "server",
        "unknown",
        "服务器",
        "主机",
        "未知",
    }
)


@dataclass
class LobbyPlayer:
    name: str = ""
    prefab: str = ""
    netid: str = ""
    userid: str = ""
    eventlevel: int = 0

    @property
    def key(self) -> str:
        # KU_（持久账号 ID）最稳定，其次 SteamID，最后才退回昵称。
        return self.userid or self.netid or self.name

    def display_id(self) -> str:
        if self.userid and self.userid.startswith("KU_"):
            return self.userid
        return "-"

    def is_placeholder(self) -> bool:
        """专用服务器空房时，大厅常塞一个没有昵称/角色/KU_ 的占位玩家。"""
        if (self.userid or "").startswith("KU_"):
            return False
        netid = (self.netid or "").strip()
        if netid.startswith("7656"):
            return False
        if netid and netid.lower() not in {"0", "unknown", "nil", "null"}:
            return False
        if (self.prefab or "").strip():
            return False
        return (self.name or "").strip().lower() in _PLACEHOLDER_NAMES


@dataclass
class LobbyServer:
    row_id: str = ""
    name: str = ""
    addr: str = ""
    port: int = 0
    connected: int = 0
    max_connections: int = 0
    season: str = ""
    mode: str = ""
    intent: str = ""
    dedicated: bool = False
    paused: bool = False
    has_password: bool = False
    mods: bool = False
    pvp: bool = False
    region: str = ""
    platform: str = ""
    day: int | None = None
    days_elapsed_in_season: int | None = None
    days_left_in_season: int | None = None
    players: list[LobbyPlayer] = field(default_factory=list)
    roster_known: bool = False
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def real_players(self) -> list[LobbyPlayer]:
        return [p for p in self.players if not p.is_placeholder()]

    @property
    def player_count(self) -> int:
        if self.players:
            return len(self.real_players)
        return self.connected


class LobbyError(Exception):
    """大厅请求或解析失败。"""


class LobbyClient:
    def __init__(self, proxy: str = "") -> None:
        self._proxy = proxy.strip() or None
        self._session: aiohttp.ClientSession | None = None

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()
        self._session = None

    async def _session_get(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(
                total=90, connect=20, sock_connect=20, sock_read=60
            )
            self._session = aiohttp.ClientSession(timeout=timeout)
        return self._session

    async def fetch_list(self, region: str, platform: str) -> list[LobbyServer]:
        url = LIST_URL.format(region=region, platform=platform)
        raw: bytes | None = None
        last_exc: BaseException | None = None
        for attempt in range(2):
            session = await self._session_get()
            try:
                async with session.get(url, proxy=self._proxy) as resp:
                    if resp.status != 200:
                        raise LobbyError(f"大厅列表 HTTP {resp.status}（{region}）")
                    raw = await resp.read()
                break
            except _NETWORK_ERRORS as exc:
                last_exc = exc
                await self.close()
                if attempt == 0:
                    logger.warning(f"大厅列表超时或请求失败，将重试一次：{exc}")
                    continue
                raise LobbyError(f"大厅列表超时或请求失败：{exc}") from exc
        if raw is None:
            raise LobbyError(f"大厅列表超时或请求失败：{last_exc}") from last_exc

        text = _decode_maybe_gzip(raw)
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            raise LobbyError(f"大厅列表不是合法 JSON：{exc}") from exc

        rows = payload.get("GET", payload) if isinstance(payload, dict) else payload
        if not isinstance(rows, list):
            raise LobbyError("大厅列表格式异常")

        servers: list[LobbyServer] = []
        for item in rows:
            if isinstance(item, dict):
                servers.append(_server_from_list_item(item, region, platform))
        return servers

    async def fetch_details(
        self, region: str, row_id: str, token: str
    ) -> dict[str, Any]:
        url = DETAIL_URL.format(region=region)
        payloads = [
            {
                "__gameId": "DontStarveTogether",
                "__token": token,
                "query": {"__rowId": row_id},
            },
            {
                "gameId": "DontStarveTogether",
                "token": token,
                "query": {"rowId": row_id},
            },
        ]
        last_error = "未知错误"
        for payload in payloads:
            session = await self._session_get()
            try:
                async with session.post(
                    url,
                    json=payload,
                    proxy=self._proxy,
                    headers={"Content-Type": "application/json"},
                ) as resp:
                    text = await resp.text()
                    if resp.status != 200:
                        last_error = f"大厅详情 HTTP {resp.status}"
                        continue
                    data = json.loads(text)
            except (
                aiohttp.ClientError,
                asyncio.TimeoutError,
                TimeoutError,
                json.JSONDecodeError,
            ) as exc:
                last_error = str(exc)
                if isinstance(exc, _NETWORK_ERRORS):
                    await self.close()
                continue

            if isinstance(data, dict) and data.get("error"):
                last_error = str(data.get("error"))
                if "TOKEN" in last_error.upper() or "AUTH" in last_error.upper():
                    raise LobbyError(
                        f"Token 无效或过期（{last_error}）。请检查 cluster_token.txt。"
                    )
                continue

            rows = data.get("GET") if isinstance(data, dict) else None
            if isinstance(rows, list) and rows:
                first = rows[0]
                if isinstance(first, dict):
                    return first
            last_error = "详情返回为空"
        raise LobbyError(f"无法读取房间详情：{last_error}")

    async def find_servers(
        self,
        *,
        region: str,
        platform: str,
        name: str,
        ip: str = "",
        port: int = 0,
    ) -> tuple[list[LobbyServer], str]:
        """返回 (匹配结果, 实际查询到的地区)。"""
        name = name.strip()
        ip = ip.strip()
        regions = list(REGIONS) if region == "auto" else [region]
        if region != "auto" and region not in REGIONS:
            regions = [region]

        last_error: Exception | None = None
        fetched_any = False
        for current in regions:
            try:
                servers = await self.fetch_list(current, platform)
            except LobbyError as exc:
                last_error = exc
                logger.warning(f"查询大厅 {current} 失败：{exc}")
                continue
            fetched_any = True
            matched = match_servers(servers, name=name, ip=ip, port=port)
            if matched:
                return matched, current

        if region != "auto":
            for current in REGIONS:
                if current == region:
                    continue
                try:
                    servers = await self.fetch_list(current, platform)
                except LobbyError as exc:
                    last_error = exc
                    logger.warning(f"查询大厅 {current} 失败：{exc}")
                    continue
                fetched_any = True
                matched = match_servers(servers, name=name, ip=ip, port=port)
                if matched:
                    return matched, current

        # 只有所有地区的列表都请求失败才算“查询失败”；
        # 只要有一个地区拿到了列表，返回空列表就是真的没找到房间。
        if not fetched_any and last_error is not None:
            raise last_error
        return [], region if region != "auto" else ""


def match_servers(
    servers: list[LobbyServer],
    *,
    name: str,
    ip: str = "",
    port: int = 0,
) -> list[LobbyServer]:
    name_l = name.lower().strip()
    results: list[LobbyServer] = []
    for server in servers:
        if ip and server.addr != ip:
            continue
        if port and server.port != port:
            continue
        if name_l and name_l not in (server.name or "").lower():
            continue
        if not name_l and not ip and not port:
            continue
        results.append(server)
    exact = [s for s in results if (s.name or "").lower() == name_l]
    return exact or results


def _int_field(value: Any, fallback: int) -> int:
    if value is None or value == "":
        return fallback
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback


def _bool_field(value: Any, fallback: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in {"true", "1", "yes", "on"}:
            return True
        if text in {"false", "0", "no", "off", ""}:
            return False
    return fallback


def _players_raw_empty(raw: Any) -> bool:
    if raw is None:
        return True
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return True
        if text.startswith("return"):
            text = text[6:].strip()
        return bool(re.fullmatch(r"\{\s*\}|\{\s*\};?", text)) or text == "[]"
    if isinstance(raw, (list, dict)):
        return not raw
    return False


def apply_details(server: LobbyServer, details: dict[str, Any]) -> LobbyServer:
    server.raw.update(details)
    if "connected" in details:
        server.connected = _int_field(details.get("connected"), server.connected)
    if "maxconnections" in details:
        server.max_connections = _int_field(
            details.get("maxconnections"), server.max_connections
        )
    server.season = str(details.get("season") or server.season)
    server.mode = str(details.get("mode") or server.mode)
    if "serverpaused" in details:
        server.paused = _bool_field(details.get("serverpaused"), server.paused)
    players_raw = details.get("players")
    if players_raw is None:
        players_raw = details.get("player")
    parsed_players = [
        p for p in parse_players(players_raw) if not p.is_placeholder()
    ]
    if parsed_players:
        server.players = parsed_players
        server.connected = len(parsed_players)
        server.roster_known = True
    elif _players_raw_empty(players_raw):
        server.players = []
        server.roster_known = True
    else:
        # 详情里确实有玩家数据，但这次没解析出来：不要顺着把 connected 清成 0，
        # 否则状态会显示 0 人，进出推送也会一起消失。
        server.players = []
        server.roster_known = False
    world = parse_world_data(details.get("data"))
    if world.get("day") is not None:
        server.day = int(world["day"])
    if world.get("dayselapsedinseason") is not None:
        server.days_elapsed_in_season = int(world["dayselapsedinseason"])
    if world.get("daysleftinseason") is not None:
        server.days_left_in_season = int(world["daysleftinseason"])
    if world.get("season"):
        server.season = str(world["season"])
    return server


def parse_players(raw: Any) -> list[LobbyPlayer]:
    if raw is None or raw == "":
        return []
    if isinstance(raw, list):
        return [_player_from_dict(x) for x in raw if isinstance(x, dict)]
    if isinstance(raw, dict):
        if _looks_like_array_table(raw):
            ordered = [raw[k] for k in sorted(raw, key=lambda x: int(str(x)))]
            return [_player_from_dict(v) for v in ordered if isinstance(v, dict)]
        return [_player_from_dict(raw)]
    if not isinstance(raw, str):
        return []
    text = raw.strip()
    if not text or text in {"return {}", "return { }", "{}", "[]"}:
        return []
    try:
        data = _lua_to_obj(text)
    except (json.JSONDecodeError, ValueError) as exc:
        fallback = _players_from_regex(text)
        if fallback:
            return fallback
        logger.warning(f"解析大厅玩家列表失败：{exc}")
        return []
    if isinstance(data, dict):
        values = (
            [data[k] for k in sorted(data, key=lambda x: int(str(x)))]
            if _looks_like_array_table(data)
            else [data]
        )
        parsed = [_player_from_dict(v) for v in values if isinstance(v, dict)]
    elif isinstance(data, list):
        parsed = [_player_from_dict(v) for v in data if isinstance(v, dict)]
    else:
        parsed = []
    return _fill_missing_prefabs(text, parsed)


def _fill_missing_prefabs(text: str, players: list[LobbyPlayer]) -> list[LobbyPlayer]:
    if not players or any((player.prefab or "").strip() for player in players):
        return players
    fallback = _players_from_regex(text)
    by_name = {player.name: player.prefab for player in fallback if player.name and player.prefab}
    if not by_name:
        return players
    for player in players:
        if not (player.prefab or "").strip():
            player.prefab = by_name.get(player.name, "")
    return players


def parse_world_data(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        data = _lua_to_obj(raw.strip())
    except (json.JSONDecodeError, ValueError) as exc:
        logger.warning(f"解析世界 data 失败：{exc}")
        return {}
    return data if isinstance(data, dict) else {}


def _server_from_list_item(
    item: dict[str, Any], region: str, platform: str
) -> LobbyServer:
    port = item.get("port") or 0
    try:
        port_i = int(port)
    except (TypeError, ValueError):
        port_i = 0
    return LobbyServer(
        row_id=str(item.get("__rowId") or item.get("rowId") or ""),
        name=str(item.get("name") or ""),
        addr=str(item.get("__addr") or item.get("addr") or ""),
        port=port_i,
        connected=_int_field(item.get("connected"), 0),
        max_connections=_int_field(item.get("maxconnections"), 0),
        season=str(item.get("season") or ""),
        mode=str(item.get("mode") or ""),
        intent=str(item.get("intent") or ""),
        dedicated=bool(item.get("dedicated")),
        paused=bool(item.get("serverpaused")),
        has_password=bool(item.get("password")),
        mods=bool(item.get("mods")),
        pvp=bool(item.get("pvp")),
        region=region,
        platform=platform,
        raw=item,
    )


def _extract_ku(data: dict[str, Any]) -> str:
    for key in ("userid", "userId", "user_id", "ku", "klei_id", "kleiId"):
        val = str(data.get(key) or "").strip()
        if val.startswith("KU_"):
            return val
    for value in data.values():
        if isinstance(value, str) and value.strip().startswith("KU_"):
            return value.strip()
    return ""


def _player_from_dict(data: dict[str, Any]) -> LobbyPlayer:
    userid = _extract_ku(data)
    netid = str(data.get("netid") or data.get("netId") or "")
    if userid.startswith("7656") and not netid:
        netid, userid = userid, ""
    if netid.startswith("KU_") and not userid:
        userid, netid = netid, ""
    return LobbyPlayer(
        name=str(data.get("name") or ""),
        prefab=str(
            data.get("prefab")
            or data.get("character")
            or data.get("lobbycharacter")
            or ""
        ),
        netid=netid,
        userid=userid,
        eventlevel=int(data.get("eventlevel") or 0),
    )


def _looks_like_array_table(data: dict[str, Any]) -> bool:
    return bool(data) and all(str(k).isdigit() for k in data)


def _players_from_regex(text: str) -> list[LobbyPlayer]:
    # 兼容 return { {...}, {...} } 与 return { [1] = {...}, [2] = {...} } 两种写法。
    blocks = re.split(
        r"\}\s*[,;]\s*(?:\[\s*\d+\s*\]\s*=\s*)?\{", text
    )
    players: list[LobbyPlayer] = []
    for block in blocks:
        name = _re_field(block, "name")
        netid = _re_field(block, "netid")
        prefab = _re_field(block, "prefab")
        userid = (
            _re_field(block, "userid")
            or _re_field(block, "userId")
            or _re_field(block, "user_id")
        )
        if not userid:
            ku_match = KU_ID_RE.search(block)
            userid = ku_match.group(0) if ku_match else ""
        if name or netid or userid:
            players.append(
                _player_from_dict(
                    {
                        "name": name,
                        "netid": netid,
                        "prefab": prefab,
                        "userid": userid,
                    }
                )
            )
    return players


_LUA_ESCAPES = {
    "a": "\a",
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "v": "\v",
    "\\": "\\",
    '"': '"',
    "'": "'",
}


def _lua_unescape(text: str) -> str:
    out: list[str] = []
    index = 0
    while index < len(text):
        char = text[index]
        if char != "\\" or index + 1 >= len(text):
            out.append(char)
            index += 1
            continue
        nxt = text[index + 1]
        if nxt.isdigit():
            digits = nxt
            index += 2
            while index < len(text) and len(digits) < 3 and text[index].isdigit():
                digits += text[index]
                index += 1
            try:
                out.append(chr(int(digits)))
            except ValueError:
                out.append(digits)
            continue
        out.append(_LUA_ESCAPES.get(nxt, nxt))
        index += 2
    return "".join(out)


def _re_field(block: str, key: str) -> str:
    name = re.escape(key)
    prefix = rf"(?<![\w])(?:{name}|[\"']{name}[\"'])\s*=\s*"
    quoted = re.search(prefix + r'"((?:\\.|[^"\\])*)"', block)
    if quoted:
        return _lua_unescape(quoted.group(1))
    quoted = re.search(prefix + r"'((?:\\.|[^'\\])*)'", block)
    if quoted:
        return _lua_unescape(quoted.group(1))
    bare = re.search(prefix + r"([A-Za-z_]\w*)", block)
    return bare.group(1) if bare else ""


def _decode_maybe_gzip(raw: bytes) -> str:
    if raw[:2] == b"\x1f\x8b":
        return gzip.decompress(raw).decode("utf-8")
    try:
        return gzip.decompress(raw).decode("utf-8")
    except OSError:
        return raw.decode("utf-8", errors="replace")


_LUA_NUMBER_RE = re.compile(
    r"-?(?:0[xX][0-9A-Fa-f]+|\d+(?:\.\d*)?(?:[eE][+-]?\d+)?|\.\d+(?:[eE][+-]?\d+)?)"
)
_LUA_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


class _LuaParser:
    """解析 Klei 返回的 Lua 表字面量。

    支持 ``{ ... }`` 数组表、``key = value``、``[1] = value``、
    ``["key"] = value``、嵌套表、带转义的字符串、数字、布尔和 nil。
    """

    def __init__(self, text: str) -> None:
        self.text = text
        self.pos = 0
        self.length = len(text)

    def parse(self) -> Any:
        self._skip_space()
        if self._match_keyword("return"):
            self._skip_space()
        value = self._parse_value()
        self._skip_space()
        return value

    def _match_keyword(self, word: str) -> bool:
        if not self.text.startswith(word, self.pos):
            return False
        end = self.pos + len(word)
        if end < self.length:
            nxt = self.text[end]
            if nxt.isalnum() or nxt == "_":
                return False
        self.pos = end
        return True

    def _skip_space(self) -> None:
        while self.pos < self.length:
            char = self.text[self.pos]
            if char.isspace():
                self.pos += 1
                continue
            if self.text.startswith("--", self.pos):
                self.pos += 2
                if self.text.startswith("[[", self.pos):
                    end = self.text.find("]]", self.pos + 2)
                    self.pos = self.length if end < 0 else end + 2
                else:
                    end = self.text.find("\n", self.pos)
                    self.pos = self.length if end < 0 else end + 1
                continue
            break

    def _parse_value(self) -> Any:
        if self.pos >= self.length:
            raise ValueError("内容不完整")
        char = self.text[self.pos]
        if char == "{":
            return self._parse_table()
        if char in {'"', "'"}:
            return self._parse_string()
        number = _LUA_NUMBER_RE.match(self.text, self.pos)
        if number:
            raw = number.group(0)
            self.pos = number.end()
            unsigned = raw.lstrip("-")
            if unsigned.lower().startswith("0x"):
                return int(raw, 16)
            if "." in raw or "e" in raw.lower():
                return float(raw)
            return int(raw)
        ident = _LUA_IDENT_RE.match(self.text, self.pos)
        if ident:
            self.pos = ident.end()
            word = ident.group(0)
            lowered = word.lower()
            if lowered == "true":
                return True
            if lowered == "false":
                return False
            if lowered == "nil":
                return None
            return word
        raise ValueError(f"无法识别的内容：{self.text[self.pos:self.pos + 20]!r}")

    def _parse_string(self) -> str:
        quote = self.text[self.pos]
        self.pos += 1
        chunks: list[str] = []
        while self.pos < self.length:
            char = self.text[self.pos]
            if char == quote:
                self.pos += 1
                return "".join(chunks)
            if char == "\\" and self.pos + 1 < self.length:
                nxt = self.text[self.pos + 1]
                if nxt.isdigit():
                    digits = nxt
                    self.pos += 2
                    while (
                        self.pos < self.length
                        and len(digits) < 3
                        and self.text[self.pos].isdigit()
                    ):
                        digits += self.text[self.pos]
                        self.pos += 1
                    chunks.append(chr(int(digits)))
                    continue
                chunks.append(_LUA_ESCAPES.get(nxt, nxt))
                self.pos += 2
                continue
            chunks.append(char)
            self.pos += 1
        raise ValueError("字符串没有闭合")

    def _parse_table(self) -> Any:
        self.pos += 1  # {
        array: list[Any] = []
        mapping: dict[Any, Any] = {}
        keyed = False
        while True:
            self._skip_space()
            if self.pos >= self.length:
                raise ValueError("表没有闭合")
            if self.text[self.pos] == "}":
                self.pos += 1
                break
            if self.text[self.pos] == "[":
                self.pos += 1
                self._skip_space()
                key = self._parse_value()
                self._skip_space()
                if self.pos >= self.length or self.text[self.pos] != "]":
                    raise ValueError("表键缺少 ]")
                self.pos += 1
                self._skip_space()
                if self.pos >= self.length or self.text[self.pos] != "=":
                    raise ValueError("表键缺少 =")
                self.pos += 1
                self._skip_space()
                value = self._parse_value()
                try:
                    mapping[key] = value
                except TypeError:
                    mapping[str(key)] = value
                keyed = True
            else:
                ident = _LUA_IDENT_RE.match(self.text, self.pos)
                take_as_key = False
                if ident:
                    probe = ident.end()
                    while probe < self.length and self.text[probe] in " \t\r\n":
                        probe += 1
                    if (
                        probe < self.length
                        and self.text[probe] == "="
                        and not self.text.startswith("==", probe)
                    ):
                        take_as_key = True
                if take_as_key and ident:
                    self.pos = ident.end()
                    self._skip_space()
                    self.pos += 1  # =
                    self._skip_space()
                    mapping[ident.group(0)] = self._parse_value()
                    keyed = True
                else:
                    array.append(self._parse_value())
            self._skip_space()
            if self.pos < self.length and self.text[self.pos] in ",;":
                self.pos += 1
                continue
            if self.pos < self.length and self.text[self.pos] == "}":
                self.pos += 1
                break
            if self.pos >= self.length:
                raise ValueError("表没有闭合")
            raise ValueError(
                f"表内出现意外字符：{self.text[self.pos:self.pos + 20]!r}"
            )
        if not keyed:
            return array
        for index, value in enumerate(array, 1):
            mapping.setdefault(index, value)
        return mapping


def _lua_to_obj(text: str) -> Any:
    try:
        return _LuaParser(text).parse()
    except (IndexError, ValueError) as exc:
        raise ValueError(f"Lua 表解析失败：{exc}") from exc
