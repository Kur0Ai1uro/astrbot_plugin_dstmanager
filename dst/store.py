"""本服玩家历史与订阅会话，写到 AstrBot data 目录。"""

from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from astrbot.api import logger

from .lobby import KU_ID, LobbyPlayer

PLUGIN_NAME = "astrbot_plugin_dst"
PLUGIN_DIR = Path(__file__).resolve().parent.parent
TZ_SHANGHAI = timezone(timedelta(hours=8))
_KU_LINE = re.compile(rf"^({KU_ID})\s*=\s*(.+?)\s*$")


def canonical_umo(umo: str) -> str:
    """群推送统一成「平台:GroupMessage:群号」。

    隔离对话会把同一个群记成 ``发送者_群号``。QQ 官方机器人更是只剩发送者，
    主动推送却按群号找会话，对不上就静默丢掉。
    """
    text = (umo or "").strip()
    parts = text.split(":", 2)
    if len(parts) != 3:
        return text
    platform, message_type, session_id = parts
    if message_type == "GroupMessage" and "_" in session_id:
        session_id = session_id.rsplit("_", 1)[-1]
    if not platform or not message_type or not session_id:
        return text
    return f"{platform}:{message_type}:{session_id}"


def _now_iso() -> str:
    return datetime.now(TZ_SHANGHAI).isoformat(timespec="seconds")


def _shown_in_history(row: dict[str, Any]) -> bool:
    """只展示真正进过服的人。KU_test / 未进服的测试录入不算。"""
    userid = str(row.get("userid") or "").strip()
    if userid.upper() == "KU_TEST":
        return False
    names = [str(row.get("name") or ""), *(row.get("names") or [])]
    dummy_name = any(str(name).strip().lower() == "test" for name in names)
    if dummy_name and not str(row.get("prefab") or "").strip():
        return False
    return int(row.get("join_count") or 0) > 0


def format_local_time(value: str) -> str:
    text = (value or "").strip()
    if not text:
        return "-"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return text
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(TZ_SHANGHAI).strftime("%Y-%m-%d %H:%M:%S")


def _data_dir() -> Path:
    try:
        from astrbot.api.star import StarTools

        return Path(StarTools.get_data_dir(PLUGIN_NAME))
    except Exception:
        fallback = Path(__file__).resolve().parent.parent / "runtime_data"
        fallback.mkdir(parents=True, exist_ok=True)
        logger.warning(f"无法使用 StarTools 数据目录，回退到 {fallback}")
        return fallback


class PluginStore:
    def __init__(self) -> None:
        self._dir = _data_dir()
        self._players_path = self._dir / "players.json"
        self._subs_path = self._dir / "subscriptions.json"
        self._lock = asyncio.Lock()
        self.players: dict[str, dict[str, Any]] = self._load_json(
            self._players_path, {}
        )
        raw_subs = self._load_json(self._subs_path, {"sessions": []})
        sessions = raw_subs.get("sessions", []) if isinstance(raw_subs, dict) else []
        self.subscriptions: list[str] = [
            str(x) for x in sessions if isinstance(x, str) and x
        ]
        self._migrate_subscriptions()
        self.ku_by_name: dict[str, str] = {}
        self._load_ku_maps()
        self._backfill_ku()

    def _load_json(self, path: Path, default: Any) -> Any:
        if not path.exists():
            return default
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning(f"读取 {path} 失败，将使用默认值：{exc}")
            return default

    async def _write_json(self, path: Path, data: Any) -> None:
        tmp = path.with_suffix(path.suffix + ".tmp")
        text = json.dumps(data, ensure_ascii=False, indent=2)
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(path)

    def _load_ku_maps(self) -> None:
        paths = [
            PLUGIN_DIR / "data" / "player.txt",
            self._dir / "player.txt",
        ]
        for path in paths:
            if not path.is_file():
                continue
            try:
                text = path.read_text(encoding="utf-8-sig")
            except OSError as exc:
                logger.warning(f"读取 {path} 失败：{exc}")
                continue
            loaded: list[tuple[str, str]] = []
            for raw in text.splitlines():
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                match = _KU_LINE.match(line)
                if not match:
                    continue
                ku, name = match.group(1), match.group(2).strip()
                if name:
                    loaded.append((name, ku))
            if not loaded:
                continue
            by_ku: dict[str, str] = {}
            for name, ku in loaded:
                by_ku[ku] = name
            for old_name, old_ku in list(self.ku_by_name.items()):
                if old_ku in by_ku and old_name != by_ku[old_ku]:
                    self.ku_by_name.pop(old_name, None)
            for ku, name in by_ku.items():
                self._drop_ku_names(ku, keep=name)
                self.ku_by_name[name] = ku
            logger.info(f"已从 {path.name} 载入 {len(by_ku)} 条 KU_ 对照")

    def _write_player_txt(self) -> None:
        path = self._dir / "player.txt"
        ordered: list[str] = []
        if path.is_file():
            try:
                for raw in path.read_text(encoding="utf-8-sig").splitlines():
                    match = _KU_LINE.match(raw.strip())
                    if match:
                        ordered.append(match.group(2).strip())
            except OSError as exc:
                logger.warning(f"读取 {path} 失败：{exc}")
        by_ku: dict[str, str] = {}
        for name in [*ordered, *self.ku_by_name.keys()]:
            ku = self.ku_by_name.get(name)
            if name and ku:
                by_ku[ku] = name
        lines = [f"{ku}={name}" for ku, name in by_ku.items()]
        path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
        self.ku_by_name = {name: ku for ku, name in by_ku.items()}

    def _drop_ku_names(self, ku: str, keep: str) -> list[str]:
        removed = [
            name
            for name, mapped in self.ku_by_name.items()
            if mapped == ku and name != keep
        ]
        for name in removed:
            self.ku_by_name.pop(name, None)
        return removed

    def _assign_ku(self, name: str, ku: str) -> list[str]:
        """同一 KU_ 只保留这次的昵称。返回被替换掉的旧昵称。"""
        name = (name or "").strip()
        ku = (ku or "").strip()
        if ku.upper().startswith("KU_"):
            ku = "KU_" + ku[3:]
        if not name or not ku.startswith("KU_"):
            return []
        removed = self._drop_ku_names(ku, keep=name)
        self.ku_by_name[name] = ku
        return removed

    async def add_ku_mapping(self, name: str, ku: str) -> dict[str, str]:
        name = (name or "").strip()
        ku = (ku or "").strip()
        if ku.upper().startswith("KU_"):
            ku = "KU_" + ku[3:]
        old = self.lookup_ku(name)
        async with self._lock:
            replaced = self._assign_ku(name, ku)
            self._write_player_txt()
            now = _now_iso()
            row = None
            for existing in self.players.values():
                names = [
                    str(existing.get("name") or ""),
                    *(existing.get("names") or []),
                ]
                if name in names or str(existing.get("userid") or "") == ku:
                    row = existing
                    break
            if not row:
                row = {
                    "key": ku,
                    "name": name,
                    "names": [name],
                    "userid": ku,
                    "netid": "",
                    "prefab": "",
                    "first_seen": now,
                    "last_seen": now,
                    "join_count": 0,
                    "last_action": "",
                }
                self.players[ku] = row
            else:
                old_key = str(row.get("key") or "")
                names = list(row.get("names") or [])
                if name not in names:
                    names.append(name)
                row["name"] = row.get("name") or name
                row["names"] = names
                row["userid"] = ku
                row["key"] = ku
                row["last_seen"] = now
                self.players[ku] = row
                if old_key and old_key != ku:
                    self.players.pop(old_key, None)
            await self._write_json(self._players_path, self.players)
        if old == ku:
            status = "unchanged"
        elif old:
            status = "updated"
        else:
            status = "added"
        return {
            "status": status,
            "name": name,
            "ku": ku,
            "old_ku": old,
            "replaced_names": replaced,
        }

    async def delete_ku_mapping(self, target: str) -> list[tuple[str, str]]:
        """按昵称或 KU_ 删除对照。返回被删掉的 (昵称, KU_) 列表。"""
        target = (target or "").strip()
        if not target:
            return []
        async with self._lock:
            removed: list[tuple[str, str]] = []
            if target.upper().startswith("KU_"):
                ku = "KU_" + target[3:]
                names = [name for name, mapped in self.ku_by_name.items() if mapped == ku]
            else:
                names = [
                    name
                    for name in self.ku_by_name
                    if name == target or name.lower() == target.lower()
                ]
            for name in names:
                removed.append((name, self.ku_by_name.pop(name)))
            if removed:
                self._write_player_txt()
            return removed

    async def delete_all_ku_mappings(self) -> int:
        async with self._lock:
            count = len(self.ku_by_name)
            self.ku_by_name.clear()
            self._write_player_txt()
            return count

    def lookup_ku(self, name: str) -> str:
        key = (name or "").strip()
        if not key:
            return ""
        if key in self.ku_by_name:
            return self.ku_by_name[key]
        lowered = key.lower()
        for mapped_name, ku in self.ku_by_name.items():
            if mapped_name.lower() == lowered:
                return ku
        return ""

    def enrich_players(self, players: list[LobbyPlayer]) -> list[LobbyPlayer]:
        for player in players:
            if player.userid and player.userid.startswith("KU_"):
                if player.name and self._assign_ku(player.name, player.userid):
                    self._write_player_txt()
                continue
            ku = self.lookup_ku(player.name)
            if ku:
                player.userid = ku
        return players

    def known_prefab(self, player: LobbyPlayer) -> str:
        """给刚进服还没读到角色的人兜底显示上次的角色。"""
        row = self._find_row(player)
        if not row:
            return ""
        return str(row.get("prefab") or "").strip()

    def _backfill_ku(self) -> None:
        changed = False
        for row in self.players.values():
            userid = str(row.get("userid") or "")
            if userid.startswith("KU_"):
                name = str(row.get("name") or "")
                if name:
                    self._assign_ku(name, userid)
                    changed = True
                continue
            ku = ""
            for name in [row.get("name"), *(row.get("names") or [])]:
                ku = self.lookup_ku(str(name or ""))
                if ku:
                    break
            if ku:
                row["userid"] = ku
                changed = True
        if changed:
            try:
                self._write_player_txt()
                self._players_path.write_text(
                    json.dumps(self.players, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
            except OSError as exc:
                logger.warning(f"回写玩家 KU_ 失败：{exc}")

    def player_key(self, player: LobbyPlayer) -> str:
        return player.userid or player.netid or player.name

    async def record_players(
        self, players: list[LobbyPlayer], joined: bool | None
    ) -> None:
        if not players:
            return
        async with self._lock:
            now = _now_iso()
            changed = False
            for player in players:
                if not player.userid:
                    player.userid = self.lookup_ku(player.name)
                key = self.player_key(player)
                if not key:
                    continue
                row = self.players.get(key) or self._find_row(player)
                if not row:
                    row = {}
                names = list(row.get("names") or [])
                if player.name and player.name not in names:
                    names.append(player.name)
                if not row:
                    row = {
                        "key": key,
                        "first_seen": now,
                        "join_count": 0 if joined is False else 1,
                        "last_action": "leave" if joined is False else "join",
                    }
                elif joined is True:
                    row["last_action"] = "join"
                    row["join_count"] = int(row.get("join_count") or 0) + 1
                elif joined is False:
                    row["last_action"] = "leave"
                row["name"] = player.name or row.get("name") or ""
                row["names"] = names
                row["userid"] = (
                    player.userid
                    or row.get("userid")
                    or self.lookup_ku(player.name)
                    or ""
                )
                row["netid"] = player.netid or row.get("netid") or ""
                if player.name and str(row.get("userid") or "").startswith("KU_"):
                    if self._assign_ku(player.name, str(row["userid"])):
                        changed = True
                row["prefab"] = player.prefab or row.get("prefab") or ""
                row["last_seen"] = now
                old_key = str(row.get("key") or "")
                row["key"] = key
                self.players[key] = row
                if old_key and old_key != key:
                    self.players.pop(old_key, None)
                changed = True
            if changed:
                self._write_player_txt()
                await self._write_json(self._players_path, self.players)

    def adopt_rename(self, player: LobbyPlayer) -> str:
        """同一网号或 KU_ 换了昵称时，对照改成新名字。返回旧昵称。"""
        row = self._find_row(player)
        if row is None:
            return ""
        ku = str(row.get("userid") or player.userid or "")
        old = str(row.get("name") or "").strip()
        new = (player.name or "").strip()
        if not new or not old or new == old or not ku.startswith("KU_"):
            return ""
        player.userid = ku
        self._assign_ku(new, ku)
        self._write_player_txt()
        return old

    def _find_row(self, player: LobbyPlayer) -> dict[str, Any] | None:
        if player.userid:
            for row in self.players.values():
                if str(row.get("userid") or "") == player.userid:
                    return row
        if player.netid:
            for row in self.players.values():
                if str(row.get("netid") or "") == player.netid:
                    return row
        name = (player.name or "").strip()
        if name:
            for row in self.players.values():
                names = [str(row.get("name") or ""), *(row.get("names") or [])]
                if name in names:
                    return row
        return None

    def list_players(self) -> list[dict[str, Any]]:
        rows = [row for row in self.players.values() if _shown_in_history(row)]
        rows.sort(key=lambda row: str(row.get("last_seen") or ""), reverse=True)
        return rows

    def search_players(self, keyword: str) -> list[dict[str, Any]]:
        from .search import _score_text

        q = keyword.strip()
        if not q:
            return []
        scored: list[tuple[int, dict[str, Any]]] = []
        for row in self.players.values():
            if not _shown_in_history(row):
                continue
            score = _score_text(q, str(row.get("userid") or ""), fuzzy=False)
            for name in [row.get("name"), *(row.get("names") or [])]:
                score = max(score, _score_text(q, str(name or ""), fuzzy=True))
            if score <= 0:
                continue
            score += min(int(row.get("join_count") or 0), 20)
            scored.append((score, row))
        scored.sort(key=lambda x: x[0], reverse=True)
        return [row for _, row in scored]

    def _migrate_subscriptions(self) -> None:
        """隔离会话会把群推送记成「发送者_群号」或只剩发送者。能还原成群号的先折回去。"""
        folded: list[str] = []
        seen: set[str] = set()
        changed = False
        for item in self.subscriptions:
            canon = canonical_umo(item)
            if canon != item:
                changed = True
            if not canon or canon in seen:
                changed = True
                continue
            seen.add(canon)
            folded.append(canon)
        if not changed:
            return
        self.subscriptions = folded
        try:
            self._subs_path.write_text(
                json.dumps({"sessions": folded}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except OSError as exc:
            logger.warning(f"整理订阅会话失败：{exc}")

    def list_subscriptions(self) -> list[str]:
        seen: set[str] = set()
        result: list[str] = []
        for item in self.subscriptions:
            canon = canonical_umo(item)
            if not canon or canon in seen:
                continue
            seen.add(canon)
            result.append(canon)
        return result

    async def bind_subscription(self, target: str, obsolete: str = "") -> str:
        """把推送绑到当前群或私聊。返回 added、rebound、already。"""
        target = canonical_umo(target)
        obsolete = (obsolete or "").strip()
        if not target:
            return "already"
        async with self._lock:
            had_stale = any(
                item != target and canonical_umo(item) != target
                and (
                    item == obsolete
                    or (obsolete and canonical_umo(item) == canonical_umo(obsolete))
                )
                for item in self.subscriptions
            )
            before = list(self.subscriptions)
            before_keys = {canonical_umo(item) for item in before}
            folded: list[str] = []
            seen: set[str] = set()
            for item in before:
                canon = canonical_umo(item)
                drop = canon == target or item == target
                if obsolete and (item == obsolete or canon == canonical_umo(obsolete)):
                    drop = True
                if drop or not canon or canon in seen:
                    continue
                seen.add(canon)
                folded.append(canon)
            if target not in seen:
                folded.append(target)
            if folded != before:
                self.subscriptions = folded
                await self._write_json(
                    self._subs_path, {"sessions": self.subscriptions}
                )
            after_keys = set(folded)
            if target not in before_keys:
                return "rebound" if had_stale or (before_keys - after_keys) else "added"
            if had_stale or before_keys != after_keys:
                return "rebound"
            return "already"

    async def remove_subscription(self, target: str, obsolete: str = "") -> bool:
        target = canonical_umo(target)
        obsolete = canonical_umo(obsolete) if obsolete else ""
        keys = {item for item in (target, obsolete) if item}
        if not keys:
            return False
        async with self._lock:
            kept = [
                item
                for item in self.subscriptions
                if item not in keys and canonical_umo(item) not in keys
            ]
            if len(kept) == len(self.subscriptions):
                return False
            self.subscriptions = kept
            await self._write_json(
                self._subs_path, {"sessions": self.subscriptions}
            )
            return True
