"""Клиент Stratz GraphQL API: позиция/роль/лейн/IMP и пер-матч статистика.

Синхронный (requests), как opendota.py: троттлинг (слоты), ретраи; запросы потоков перекрываются. Лимиты free-ключа
(8/сек, 150/мин, 1500/час) велики для бота пати, но запросы всё равно батчим —
один запрос на игрока забирает пачку матчей сразу.
"""
from __future__ import annotations

import threading
import time
from collections import OrderedDict
from copy import deepcopy
from typing import Optional

import requests

from .items import remember_slots

from .health import ProviderHealth, ProviderUnavailable
from .lanes import lane_result, ward_count
from .opendota import lineup_of
from .provider_utils import DEFAULT_BLOCK, INLINE_WAIT, MAX_BLOCK, SingleFlight, retry_after

URL = "https://api.stratz.com/graphql"
_RETRY_STATUSES = {429, 500, 502, 503, 504}

_PLAYER_FIELDS = """
    id lobbyType topLaneOutcome midLaneOutcome bottomLaneOutcome
    players {
      steamAccountId isRadiant partyId heroId
      position role lane imp
      goldPerMinute experiencePerMinute networth heroDamage towerDamage heroHealing
      numLastHits numDenies level dotaPlusHeroXp
      stats { wards { time } }
    }
"""

_FULL_MATCH_QUERY = """
query {
  match(id: %d) {
    id durationSeconds didRadiantWin startDateTime
    players {
      steamAccountId isRadiant heroId position role lane kills deaths assists imp
      goldPerMinute experiencePerMinute networth heroDamage towerDamage heroHealing
      numLastHits numDenies level dotaPlusHeroXp
      additionalUnit { item0Id item1Id item2Id item3Id item4Id item5Id neutral0Id }
      steamAccount { name }
      stats { itemPurchases { time itemId } }
    }
  }
}
"""

_FIELD_MAP = {
    "goldPerMinute": "gpm", "experiencePerMinute": "xpm", "networth": "net_worth",
    "heroDamage": "hero_damage", "towerDamage": "tower_damage", "heroHealing": "hero_healing",
    "numLastHits": "last_hits", "numDenies": "denies", "level": "level",
    "dotaPlusHeroXp": "plus_xp",  # опыт героя в Dota Plus → тир на иконке героя
}


def _lane_outcomes(match: Optional[dict]) -> dict:
    """{"top", "mid", "bottom"} → исход линии (LaneOutcomeEnums) из ответа Stratz."""
    match = match or {}
    return {"top": match.get("topLaneOutcome"), "mid": match.get("midLaneOutcome"),
            "bottom": match.get("bottomLaneOutcome")}


def _purchase_times(stats) -> dict:
    """{id предмета: время (сек) последней покупки} из stats.itemPurchases; Stratz разбирает матч сам, без «разбора»."""
    times: dict = {}
    purchases = stats.get("itemPurchases") if isinstance(stats, dict) else None
    for entry in purchases if isinstance(purchases, list) else ():
        if not isinstance(entry, dict):
            continue
        item, when = entry.get("itemId"), entry.get("time")
        if type(item) is int and item > 0 and type(when) in (int, float) and -(1 << 31) < when < (1 << 31):
            times[item] = max(times.get(item, when), when)
    return times


def _valid_stats(row: dict, match: dict) -> bool:
    """Чужая структура или нечисловая метрика одного алиаса не должны портить всю пачку и кэш SQLite."""
    fields = (*_FIELD_MAP, "imp")
    return (all(row.get(k) is None or (type(row[k]) in (int, float) and -(1 << 32) < row[k] < (1 << 32))
                for k in fields)
            and all(row.get(k) is None or isinstance(row[k], str) for k in ("role", "lane"))
            and all(v is None or isinstance(v, str) for v in _lane_outcomes(match).values()))


def _position(value) -> Optional[int]:
    """'POSITION_3' → 3; неизвестно → None."""
    try:
        position = int(str(value).rsplit("_", 1)[-1])
        return position if 1 <= position <= 5 else None
    except (TypeError, ValueError):
        return None


def _party_size(rows: list, me: dict) -> Optional[int]:
    """Размер пати игрока: союзники с тем же partyId (нет partyId → играл один)."""
    if not isinstance(me.get("isRadiant"), bool) or "partyId" not in me:
        return None
    party = me.get("partyId")
    if party is None:
        return 1
    return sum(1 for r in rows if r.get("isRadiant") == me["isRadiant"] and r.get("partyId") == party)


class MatchBatch(dict):
    """Данные игроков плюс id, которые не удалось проверить (не путать с «матч пока не разобран»)."""

    def __init__(self):
        super().__init__()
        self.deferred: set[int] = set()


def _query_data(payload: dict) -> dict:
    """При ошибке отдельного алиаса GraphQL не выбрасывать весь пакет, но и не принимать повреждённую строку."""
    data = payload.get("data")
    errors = payload.get("errors")
    if errors:
        data = dict(data) if isinstance(data, dict) else {}
        for error in errors if isinstance(errors, list) else [errors]:
            path = error.get("path") if isinstance(error, dict) else None
            alias = path[0] if isinstance(path, list) and path else None
            if not isinstance(alias, str) or not alias.startswith("m") or not alias[1:].isdigit():
                message = error.get("message") if isinstance(error, dict) else None
                raise RuntimeError(f"Stratz: {message or 'ошибка GraphQL'}")
            data.pop(alias, None)
    if not isinstance(data, dict):
        raise ProviderUnavailable("Stratz: некорректный ответ GraphQL")
    return data


class Stratz:
    MATCH_CACHE_SIZE = 64  # сколько последних полных матчей держим в памяти
    MATCH_CACHE_TTL = 600  # сек: свежий матч у Stratz может дополниться (разбор) — долго не держим
    OLD_MATCH_TTL = 86_400  # сек: матч старше суток уже не меняется
    OLD_MATCH_AGE = 86_400

    def __init__(
        self,
        api_key: str,
        min_interval: float = 0.2,
        timeout=(5, 25),
        max_retries: int = 3,
        retry_sleep: float = 1.5,
        chunk: int = 10,
        session=None,
        health: Optional[ProviderHealth] = None,
    ):
        self.api_key = api_key
        # Предохранитель: при падении Stratz команды не ждут timeout × ретраи, а сразу получают отказ.
        self.health = health or ProviderHealth("Stratz")
        self.min_interval = min_interval
        self.timeout = timeout
        self.max_retries = max_retries
        self.retry_sleep = retry_sleep
        self.chunk = max(1, int(chunk))
        self._match_flights = SingleFlight()
        self._session = session or requests.Session()
        self._last_call = 0.0
        self._lock = threading.Lock()
        self._match_cache: "OrderedDict[int, tuple[float, float, dict]]" = OrderedDict()  # id → (когда, TTL, матч)

    def _throttle(self) -> None:
        """Резервируем слот под локом, спим вне лока (как в opendota.py): запросы идут параллельно."""
        if self.min_interval <= 0:
            return
        with self._lock:
            now = time.monotonic()
            slot = max(now, self._last_call + self.min_interval)
            self._last_call = slot
        wait = slot - now
        if wait > 0:
            time.sleep(wait)

    def _query(self, query: str, variables: dict) -> dict:
        if not self.health.allow():
            raise ProviderUnavailable("Stratz недоступен: пауза ещё не истекла")
        try:
            return self._query_with_retries(query, variables)
        finally:
            self.health.release()  # проба не должна «зависнуть», если запрос ушёл нестандартным исключением

    def _query_with_retries(self, query: str, variables: dict) -> dict:
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "User-Agent": "STRATZ_API",  # без него Stratz отвечает 403
            "Content-Type": "application/json",
        }
        last_exc: Optional[Exception] = None
        limited = False
        for attempt in range(self.max_retries):
            if attempt and self.health.paused():  # пока ретраили, другой поток уже объявил паузу
                raise ProviderUnavailable("Stratz недоступен: пауза ещё не истекла")
            self._throttle()
            if self.health.paused():
                raise ProviderUnavailable("Stratz: пауза ещё не истекла")
            delay = self.retry_sleep * (attempt + 1)
            try:
                resp = self._session.post(
                    URL, json={"query": query, "variables": variables},
                    headers=headers, timeout=self.timeout,
                )
                if resp.status_code not in _RETRY_STATUSES:
                    try:
                        resp.raise_for_status()
                    except requests.HTTPError:
                        self.health.success()  # сервис ответил — он жив
                        raise
                    payload = resp.json()
                    if not isinstance(payload, dict):
                        raise ValueError("Stratz: некорректный ответ")
                    self.health.success()
                    return _query_data(payload)
                last_exc = RuntimeError(f"Stratz HTTP {resp.status_code}")
                limited = resp.status_code == 429
                asked = retry_after(resp)
                if resp.status_code == 503 and asked is not None and asked > INLINE_WAIT:
                    self.health.failure(last_exc, retry_after=asked)
                    raise ProviderUnavailable("Stratz HTTP 503: сервер запросил паузу")
                if limited and asked is not None and asked > INLINE_WAIT:
                    self.health.limit(min(asked, MAX_BLOCK))
                    raise ProviderUnavailable("Stratz: лимит запросов (HTTP 429)")
                if asked is not None:
                    delay = min(asked, 30.0)
            except requests.HTTPError:
                raise  # 4xx — не ретраим
            except requests.ConnectionError as exc:  # не достучались: ретраи — только лишнее ожидание
                self.health.failure(exc)
                raise
            except (requests.RequestException, ValueError) as exc:  # сеть / битый JSON
                last_exc = exc
                limited = False
            if attempt < self.max_retries - 1:  # после последней попытки не спим зря
                time.sleep(delay)
        if limited:
            self.health.limit(asked or DEFAULT_BLOCK)
        elif last_exc is not None:
            self.health.failure(last_exc)
        raise last_exc or RuntimeError("Stratz: не удалось получить ответ")

    def get_matches(
        self, account_id: int, match_ids: list[int], hints: Optional[dict] = None
    ) -> dict[int, dict]:
        """Данные игрока по конкретным матчам → {match_id: поля}.

        История игрока у Stratz отстаёт (и lobbyType там ненадёжен), а запрос по match(id)
        отдаёт свежие матчи — поэтому берём по id, пачками через алиасы GraphQL (один запрос
        на chunk матчей). Матчей, которых у Stratz ещё нет, в результате не будет.

        hints — {match_id: (is_radiant, hero_id)} из сохранённых матчей: у скрытого профиля steamAccountId
        в ответе обнулён, и тогда игрока находим по стороне и герою (если такая строка ровно одна).
        """
        result = MatchBatch()
        match_ids = list(dict.fromkeys(match_ids))
        for i in range(0, len(match_ids), self.chunk):
            ids = match_ids[i:i + self.chunk]
            body = "\n".join(f"  m{n}: match(id: {int(mid)}) {{{_PLAYER_FIELDS}}}" for n, mid in enumerate(ids))
            try:
                data = self._query(f"query {{\n{body}\n}}", {})
            except (requests.RequestException, RuntimeError, ValueError):
                if not i:
                    raise
                # Первые пакеты уже получены. Не тратим попытки по остальным матчам при сбое сервиса.
                result.deferred.update(match_ids[i:])
                break
            for n, mid in enumerate(ids):
                alias = f"m{n}"
                match = data.get(alias)
                if alias not in data or (match is not None and not isinstance(match, dict)):
                    result.deferred.add(mid)
                    continue
                if match is None:
                    continue
                rows = match.get("players")
                if (match.get("id", mid) != mid or not isinstance(rows, list)
                        or any(not isinstance(row, dict) for row in rows)):
                    result.deferred.add(mid)
                    continue
                if not rows:
                    continue
                candidates = [r for r in rows if type(r.get("steamAccountId")) is int and r["steamAccountId"] == account_id]
                if len(candidates) > 1:
                    result.deferred.add(mid)
                    continue
                row = candidates[0] if candidates else None
                if row is None and hints and mid in hints:
                    is_radiant, hero_id = hints[mid]
                    same = [r for r in rows if hero_id and r.get("isRadiant") == is_radiant and r.get("heroId") == hero_id]
                    if len(same) == 1 and same[0].get("steamAccountId") in (None, 0, 0xFFFFFFFF):
                        row = same[0]
                elif row is None and len(rows) == 1 and "steamAccountId" not in rows[0]:
                    row = rows[0]  # старый однострочный ответ без поля id; при нескольких строках не угадываем
                if row is None:
                    continue
                if not _valid_stats(row, match):
                    result.deferred.add(mid)
                    continue
                info = {
                    "party_size": _party_size(rows, row),
                    "position": _position(row.get("position")),
                    "role": row.get("role"),
                    "lane": row.get("lane"),
                    "imp": row.get("imp"),
                    "lineup": lineup_of([{"hero_id": r.get("heroId"), "isRadiant": r.get("isRadiant")} for r in rows]),
                    "lane_result": lane_result(row.get("lane"), row.get("isRadiant"), _lane_outcomes(match)),
                    "wards": ward_count(row.get("stats")) if isinstance(row.get("stats"), dict) else None,
                }
                for src, out in _FIELD_MAP.items():
                    info[out] = row.get(src)
                result[mid] = info
        return result

    def get_match(self, match_id: int):
        """Полный матч (все 10 игроков) по id → dict | None, если Stratz матча не знает.

        Ответ кэшируется в памяти (LRU): /match, «📝 Текстом» и «Весь матч» под оповещением — один запрос.
        None не кэшируем: Stratz мог ещё не разобрать матч.
        """
        # При сборке карточки игрокам дописывают предметы/опыт. Не меняем общий кэш чужого чата.
        return deepcopy(self._match_flights.run(int(match_id), self._load_match))

    def _load_match(self, match_id: int):
        with self._lock:
            hit = self._match_cache.get(match_id)
            if hit and time.monotonic() - hit[0] < hit[1]:
                self._match_cache.move_to_end(match_id)
                return hit[2]
        data = self._query(_FULL_MATCH_QUERY % int(match_id), {})
        raw = data.get("match")
        if not isinstance(raw, dict) or raw.get("id", match_id) != match_id:
            return None
        rows = raw.get("players")
        if not isinstance(rows, list) or not rows or any(not isinstance(row, dict) for row in rows):
            return None
        players = []
        for row in rows:
            player = {
                "account_id": row.get("steamAccountId"),
                "name": row["steamAccount"].get("name") if isinstance(row.get("steamAccount"), dict) else None,
                "is_radiant": row.get("isRadiant") if type(row.get("isRadiant")) is bool else None,
                "hero_id": row.get("heroId"),
                "position": _position(row.get("position")),
                "role": row.get("role"),
                "lane": row.get("lane"),
                "kills": row.get("kills"),
                "deaths": row.get("deaths"),
                "assists": row.get("assists"),
                "imp": row.get("imp"),
            }
            for src, out in _FIELD_MAP.items():
                player[out] = row.get(src)
            purchases = _purchase_times(row.get("stats"))
            if purchases:
                player["purchases"] = purchases
            unit = row.get("additionalUnit")  # второй инвентарь: медведь Лон Друида (у остальных героев null)
            if isinstance(unit, dict):
                bear = [unit.get(f"item{i}Id") for i in range(6)]
                player["bear_items"] = [i for i in bear if i]
                remember_slots(player, bear, "bear_")
                player["bear_neutral"] = unit.get("neutral0Id") or None
            players.append(player)
        match = {
            "match_id": raw.get("id", match_id),
            "start_time": raw.get("startDateTime"),
            "duration": raw.get("durationSeconds"),
            "radiant_win": raw.get("didRadiantWin"),
            "players": players,
        }
        started = match["start_time"]
        old = isinstance(started, (int, float)) and 0 < started < time.time() - self.OLD_MATCH_AGE
        with self._lock:
            self._match_cache[match_id] = (time.monotonic(), self.OLD_MATCH_TTL if old else self.MATCH_CACHE_TTL, match)
            self._match_cache.move_to_end(match_id)
            while len(self._match_cache) > self.MATCH_CACHE_SIZE:
                self._match_cache.popitem(last=False)
        return match
