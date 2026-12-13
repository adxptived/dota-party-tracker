"""Клиент OpenDota API (без ключа работает; ключ повышает лимиты).

Синхронный (requests) с троттлингом и ретраями. В async-коде вызывается через
asyncio.to_thread, чтобы не блокировать event loop. Сессию можно подставить (тесты).
"""
from __future__ import annotations

import logging
import threading
import time
from collections import Counter, OrderedDict
from typing import Optional

import requests

from .health import ProviderHealth, ProviderUnavailable
from .items import item_slug, remember_slots
from .provider_utils import DEFAULT_BLOCK, INLINE_WAIT, MAX_BLOCK, SingleFlight, retry_after
from .ranks import average_rank_tier
from .talents import talent_tree

BASE_URL = "https://api.opendota.com/api"
_RETRY_STATUSES = {429, 500, 502, 503, 504}
RANKED_LOBBY = 7

log = logging.getLogger(__name__)


_ITEM_SLOTS = tuple(f"item_{i}" for i in range(6))  # основные слоты; рюкзак и нейтралка — отдельно
_MAX_RETRY_AFTER = 30.0


class RateLimited(ProviderUnavailable):
    """OpenDota ответил 429: до конца паузы запросы не отправляются (вызывающий код берёт кэш)."""


def _purchase_times(player: dict) -> dict:
    """Ключ предмета → время (сек) его последней покупки по purchase_log. Матч без разбора (лога нет) → пусто."""
    bought: dict = {}
    purchases = player.get("purchase_log")
    for entry in purchases if isinstance(purchases, list) else ():
        if not isinstance(entry, dict) or not isinstance(entry.get("key"), str):
            continue
        when = entry.get("time")
        if type(when) in (int, float) and -(1 << 31) < when < (1 << 31):
            bought[entry["key"]] = max(bought.get(entry["key"], when), when)
    return bought


def _bear_unit(player: dict) -> Optional[dict]:
    """Медведь Лон Друида из additional_units OpenDota (второй инвентарь); у остальных героев — None."""
    raw = player.get("additional_units")
    units = [u for u in raw if isinstance(u, dict)] if isinstance(raw, list) else []
    return next((u for u in units if "bear" in str(u.get("unitname") or "")), units[0] if units else None)


def _player_build(player: dict) -> dict:
    """Билд игрока из матча OpenDota: предметы, время их покупки, нейтралка, шард и скипетр (с временем).

    У Лон Друида ещё и инвентарь медведя (bear_items, bear_item_times, bear_neutral): лог покупок у них общий.
    """
    bought = _purchase_times(player)
    def slots(row):
        return [n if type(n) is int and n > 0 else None for n in (row.get(k) for k in _ITEM_SLOTS)]

    inventory = slots(player)
    items = [item for item in inventory if item]
    build = {
        "items": items,
        "item_times": [bought.get(item_slug(item_id)) for item_id in items],  # None — время неизвестно
        "neutral_item": player.get("item_neutral") or None,
        "shard": bool(player.get("aghanims_shard")) or "aghanims_shard" in bought,
        "shard_time": bought.get("aghanims_shard"),
        "scepter": bool(player.get("aghanims_scepter")) or "ultimate_scepter" in bought,
        "scepter_time": bought.get("ultimate_scepter"),
        "bought": bought,  # {предмет: время последней покупки} — для предметов медведя Лон Друида
        "talents": talent_tree(player.get("ability_upgrades_arr")),  # дерево талантов: 4 ступени и выбранная сторона
        "level": player.get("level"),
        "rank_tier": player.get("rank_tier"),
    }
    remember_slots(build, inventory)
    bear = _bear_unit(player)
    if bear:
        inventory = slots(bear)
        bear_items = [item for item in inventory if item]
        if bear_items:
            build["bear_items"] = bear_items
            build["bear_item_times"] = [bought.get(item_slug(item_id)) for item_id in bear_items]
            remember_slots(build, inventory, "bear_")
        if bear_items or bear.get("item_neutral"):
            build["bear_neutral"] = bear.get("item_neutral") or None
    return build


def lineup_of(players) -> Optional[tuple[list, list]]:
    """Составы команд (герои света, герои тьмы) из игроков матча; игроки — список или {слот: игрок} из списка матчей.

    None — состава нет (героев не прислали). Сторона — по player_slot (0–4 свет, 128–132 тьма) или isRadiant.
    """
    if isinstance(players, dict):
        players = [dict(value, player_slot=int(slot)) for slot, value in players.items()
                   if isinstance(value, dict) and len(str(slot)) <= 3 and str(slot).isdecimal()]
    if not isinstance(players, (list, tuple)):
        return None
    radiant, dire = [], []
    for player in players:
        if not isinstance(player, dict):
            continue
        hero = player.get("hero_id")
        slot = player.get("player_slot")
        if not isinstance(hero, int) or isinstance(hero, bool) or hero <= 0:
            continue
        if type(slot) is not int or slot not in (0, 1, 2, 3, 4, 128, 129, 130, 131, 132):
            slot = None
        if slot is None and not isinstance(player.get("isRadiant"), bool):
            continue
        (radiant if (slot < 128 if slot is not None else player["isRadiant"]) else dire).append(hero)
    return (radiant, dire) if radiant and dire else None


def match_from_opendota(raw: dict) -> Optional[dict]:
    """Матч OpenDota (`/matches/{id}`) → формат `Stratz.get_match`: запасной вариант, когда Stratz матча не знает.

    None — игроков нет (пустой ответ). Позиции/роли/IMP у OpenDota другие — их не заполняем.
    """
    players = []
    for row in (raw or {}).get("players") or []:
        if not isinstance(row, dict):
            continue
        slot = row.get("player_slot")
        if not isinstance(slot, int) and not isinstance(row.get("isRadiant"), bool):
            continue
        players.append({
            "account_id": row.get("account_id"), "name": row.get("personaname") or row.get("name"),
            "is_radiant": row["isRadiant"] if isinstance(row.get("isRadiant"), bool) else slot < 128,
            "hero_id": row.get("hero_id"), "kills": row.get("kills"), "deaths": row.get("deaths"),
            "assists": row.get("assists"), "gpm": row.get("gold_per_min"), "xpm": row.get("xp_per_min"),
            "net_worth": row.get("net_worth"), "hero_damage": row.get("hero_damage"),
            "tower_damage": row.get("tower_damage"), "hero_healing": row.get("hero_healing"),
            "last_hits": row.get("last_hits"), "denies": row.get("denies"), "level": row.get("level"),
            "rank_tier": row.get("rank_tier"),
        })
    if not players:
        return None
    return {"match_id": raw.get("match_id"), "start_time": raw.get("start_time"), "duration": raw.get("duration"),
            "radiant_win": raw.get("radiant_win"), "players": players,
            "radiant_score": raw.get("radiant_score"), "dire_score": raw.get("dire_score")}


def _party_size(players: list, me: dict) -> Optional[int]:
    """Размер пати игрока из состава матча: party_size от OpenDota, иначе союзники с тем же party_id."""
    size = me.get("party_size")
    if type(size) is int and 1 <= size <= 5:
        return size
    party_id = me.get("party_id")
    if not party_id or type(me.get("player_slot")) is not int:  # 0 — «нет пати» у одиночек: по нему группу не собрать
        return None
    side = me["player_slot"] < 128
    same = sum(
        1 for p in players
        if p.get("party_id") == party_id and type(p.get("player_slot")) is int and (p["player_slot"] < 128) == side
    )
    return same or None


class OpenDota:
    HISTORY_PAGE = 1000  # размер страницы при полной загрузке истории
    MATCH_CACHE_SIZE = 64  # сколько последних матчей держим в памяти
    UNPARSED_MATCH_TTL = 60  # сек: матч без разбора (нет purchase_log) перезапрашиваем чаще — ждём тайминги покупок
    MATCH_CACHE_TTL = 600  # сек: свежий матч может дополниться — долго не держим
    REFRESH_GAP = 600  # сек: POST /refresh одного игрока не чаще (обновление у OpenDota всё равно асинхронное)
    REFRESH_GAP_NO_KEY = 1800  # без ключа каждый запрос на счету — пинаем реже
    # Игрок в сессии (см. tracker.ACTIVE_WINDOW): свежий матч попадает в выдачу OpenDota после пинка, а общая очередь
    # вставки у них отстаёт на десятки минут — пинаем на каждом опросе игр (раз в 4 мин), иначе оповещение ждёт пинка.
    HOT_REFRESH_GAP = 180
    BACKGROUND_RESERVE = 800  # столько запросов из суточного лимита оставляем опросу игр и командам

    def __init__(
        self,
        api_key: Optional[str] = None,
        min_interval: float = 1.1,
        timeout=(5, 25),  # (соединение, чтение): недоступный сервер отваливается за 5 с, а не за 30
        max_retries: int = 3,
        session=None,
        burst: int = 1,
        background_reserve: Optional[int] = None,
        health: Optional[ProviderHealth] = None,
        proxy: Optional[str] = None,
        enrich_days: int = 90,
        command_wait: float = 4.0,
    ):
        self.api_key = api_key
        # Политика расхода запросов (из .env): за сколько дней догружать детали матчей (0 — вся история)
        # и сколько секунд команда пользователя ждёт обновление, прежде чем ответить из БД.
        self.enrich_days = enrich_days
        self.command_wait = command_wait
        # Прокси только для OpenDota (в нём может быть пароль — нигде не логируем и не выводим в repr).
        self._proxies = {"http": proxy, "https": proxy} if proxy else None
        # Предохранитель: недоступность по сети и 429 — одна логика «не ходить в сеть» (команды берут кэш БД).
        self.health = health or ProviderHealth("OpenDota")
        self.refresh_gap = self.REFRESH_GAP if api_key else self.REFRESH_GAP_NO_KEY
        self.hot_refresh_gap = self.HOT_REFRESH_GAP if api_key else self.REFRESH_GAP_NO_KEY
        self.background_reserve = self.BACKGROUND_RESERVE if background_reserve is None else background_reserve
        # Остаток бесплатного суточного лимита — из заголовка ответа OpenDota (без ключа); None — ещё неизвестен.
        self.remaining_day: Optional[int] = None
        self._quota_day = int(time.time() // 86_400)
        self.min_interval = min_interval
        # Сколько запросов можно отправить подряд без паузы (дальше — по одному в min_interval).
        # Лимит OpenDota считается за минуту, поэтому короткая пачка в него укладывается, а
        # /stats на несколько игроков не ждёт по секунде на каждого.
        self.burst = max(1, int(burst))
        self.timeout = timeout
        self.max_retries = max_retries
        if session is None:
            session = requests.Session()
            # Игроки обновляются параллельно: пул по умолчанию (10) рвал бы лишние соединения.
            adapter = requests.adapters.HTTPAdapter(pool_connections=4, pool_maxsize=16)
            session.mount("https://", adapter)
        self._session = session
        self._last_call = 0.0
        self._match_cache: "OrderedDict[int, tuple[float, dict]]" = OrderedDict()
        self._match_flights = SingleFlight()
        self._refresh_at: OrderedDict[int, float] = OrderedDict()
        self._parse_requested: OrderedDict[int, float] = OrderedDict()
        self._posting: set[str] = set()
        self._project_matches = True  # просить список матчей с выбором колонок (составы команд); см. get_matches
        # Лок защищает только резервирование «слота» запроса (троттлинг): сами HTTP-запросы идут
        # параллельно — ожидание сети перекрывается между потоками, частота остаётся в лимите.
        self._lock = threading.Lock()

    def _throttle(self) -> None:
        """Резервируем слот под локом, спим вне лока — потоки не стоят в очереди целиком.

        Ведро с жетонами (GCRA): средняя частота — один запрос в min_interval, но первые burst
        запросов после простоя уходят сразу. _last_call — «теоретическое время» следующего слота.
        """
        if self.min_interval <= 0:
            return
        with self._lock:
            now = time.monotonic()
            slot = max(now, self._last_call)
            wait = slot - (self.burst - 1) * self.min_interval - now
            self._last_call = slot + self.min_interval
        if wait > 0:
            time.sleep(wait)

    def _net(self) -> dict:
        """Аргументы запроса про сеть: proxies — только если задан OPENDOTA_PROXY. Явный аргумент, а не session.proxies:
        переменные окружения (HTTPS_PROXY) в requests перебивают прокси сессии."""
        return {"proxies": self._proxies} if self._proxies else {}

    def _auth(self) -> dict:
        """Ключ — только в заголовке: URL (а с ним и query-параметры) попадает в тексты ошибок requests и в логи."""
        return {"headers": {"Authorization": f"Bearer {self.api_key}"}} if self.api_key else {}

    def _note_quota(self, resp) -> None:
        """Запомнить остаток суточного лимита из заголовка X-Rate-Limit-Remaining-Day (его шлют запросам без ключа)."""
        try:
            remaining = int((getattr(resp, "headers", None) or {}).get("X-Rate-Limit-Remaining-Day"))
        except (TypeError, ValueError, OverflowError):
            return
        day = int(time.time() // 86_400)
        with self._lock:
            # Параллельные запросы могут завершиться в обратном порядке; не тратим резерв повторно.
            if self.remaining_day is None or self._quota_day != day or remaining < self.remaining_day:
                self.remaining_day = remaining
                self._quota_day = day

    def background_allowed(self) -> bool:
        """Можно ли тратить запросы на необязательную фоновую работу (детали старых матчей).

        С ключом суточного потолка нет. Без ключа останавливаемся, когда до конца лимита осталось меньше
        резерва: иначе бэкфилл выбирал бы квоту целиком, и до полуночи UTC бот показывал бы старые данные.
        """
        if self.api_key:
            return True
        with self._lock:
            return (self.remaining_day is None or self.remaining_day > self.background_reserve
                    or self._quota_day != int(time.time() // 86_400))

    def _refusal(self) -> ProviderUnavailable:
        """Исключение для отказа предохранителя: лимит (429) или недоступность — по состоянию."""
        if self.health.status()["state"] == "limited":
            return RateLimited("OpenDota: пауза после лимита ещё не истекла")
        return ProviderUnavailable("OpenDota недоступен: пауза ещё не истекла")

    def _get(self, path: str, params: Optional[dict] = None):
        if not self.health.allow():
            raise self._refusal()
        try:
            return self._get_with_retries(path, params)
        finally:
            self.health.release()  # проба не должна «зависнуть», если запрос ушёл нестандартным исключением

    def _get_with_retries(self, path: str, params: Optional[dict] = None):
        params = dict(params or {})
        url = f"{BASE_URL}{path}"

        last_exc: Optional[Exception] = None
        limited = False
        for attempt in range(self.max_retries):
            if attempt and self.health.paused():  # пока ретраили, другой поток уже объявил паузу
                raise self._refusal()
            self._throttle()
            if self.health.paused():  # за время ожидания слота лимит мог сработать в соседнем потоке
                raise self._refusal()
            delay = 1.5 * (attempt + 1)
            limited = False
            try:
                resp = self._session.get(url, params=params, timeout=self.timeout, **self._auth(), **self._net())
                self._note_quota(resp)
                if resp.status_code in _RETRY_STATUSES:
                    last_exc = RuntimeError(f"OpenDota HTTP {resp.status_code}")
                    limited = resp.status_code == 429
                    asked = retry_after(resp)
                    if resp.status_code == 503 and asked is not None and asked > INLINE_WAIT:
                        self.health.failure(last_exc, retry_after=asked)
                        raise ProviderUnavailable("OpenDota HTTP 503: сервер запросил паузу")
                    if limited and asked is not None and asked > INLINE_WAIT:
                        # Долгая пауза (дневной лимит и т.п.): не висим и не шлём запросы впустую.
                        self.health.limit(min(asked, MAX_BLOCK))
                        raise RateLimited(f"OpenDota HTTP 429, повтор через {asked:.0f} с")
                    if asked is not None:
                        delay = min(asked, _MAX_RETRY_AFTER)
                else:
                    try:
                        resp.raise_for_status()  # 4xx — не ретраим, сразу наверх
                    except requests.HTTPError:
                        self.health.success()  # сервер ответил — он жив
                        raise
                    data = resp.json()
                    self.health.success()
                    return data
            except requests.HTTPError:
                raise
            except requests.ConnectionError as exc:  # не достучались (connect timeout, DNS): ретраи — только лишнее ожидание
                self.health.failure(exc)
                raise
            except (requests.RequestException, ValueError) as exc:  # сеть / битый JSON
                last_exc = exc
            if attempt < self.max_retries - 1:  # после последней попытки не спим зря
                time.sleep(delay)
        if limited:  # лимит не отпустил за все попытки — остальные запросы этой волны не тратим
            self.health.limit(asked or DEFAULT_BLOCK)
        elif last_exc is not None:  # 5xx / read timeout / битый ответ на всех попытках
            self.health.failure(last_exc)
        raise last_exc or RuntimeError("OpenDota: не удалось получить ответ")

    def refresh(self, account_id: int, hot: bool = False) -> bool:
        """Попросить OpenDota перечитать историю матчей игрока (POST /refresh).

        Обновление у OpenDota асинхронное: свежие матчи появятся не мгновенно, а
        через некоторое время — зато следующий опрос будет актуальнее. Best-effort.
        Повторный вызов раньше refresh_gap ничего не шлёт (False): пинок уже в очереди,
        а слот троттлинга и лимит запросов нужнее самим данным. hot=True — игрок сейчас играет:
        пауза короче (hot_refresh_gap), чтобы только что сыгранный матч не ждал следующего пинка.
        """
        gap = self.hot_refresh_gap if hot else self.refresh_gap
        return self._post_once(f"/players/{account_id}/refresh", self._refresh_at, account_id, gap)

    def request_parse(self, match_id: int) -> bool:
        """Запрашиваем разбор реплея один раз на матч; не держим историю запросов без границ."""
        return self._post_once(f"/request/{match_id}", self._parse_requested, match_id, None)

    POST_HISTORY = 4096

    def _post_once(self, path: str, history: OrderedDict, key: int, gap: Optional[float]) -> bool:
        """Не дублируем POST в полёте. В кулдаун попадают только подтверждённые запросы 2xx."""
        with self._lock:
            last = history.get(key)
            if path in self._posting or (last is not None and (gap is None or time.monotonic() - last < gap)):
                return False
            self._posting.add(path)
        try:
            if not self.health.allow():
                return False
            try:
                self._throttle()
                if self.health.paused():
                    return False
                resp = self._session.post(f"{BASE_URL}{path}", timeout=self.timeout, **self._auth(), **self._net())
                self._note_quota(resp)
                status = getattr(resp, "status_code", 200)
                if status == 429:
                    self.health.limit(min(retry_after(resp) or DEFAULT_BLOCK, MAX_BLOCK))
                    return False
                if status >= 500:
                    # Ошибка необязательного POST не блокирует GET матчей. Неудачная проба — исключение.
                    if self.health.status()["state"] == "probing":
                        self.health.failure()
                    return False
                self.health.success()
                if not 200 <= status < 300:
                    return False
                with self._lock:
                    history[key] = time.monotonic()
                    history.move_to_end(key)
                    while len(history) > self.POST_HISTORY:
                        history.popitem(last=False)
                return True
            except requests.ConnectionError as exc:
                self.health.failure(exc)
                return False
            except Exception:
                return False
            finally:
                self.health.release()
        finally:
            with self._lock:
                self._posting.discard(path)

    def get_heroes(self) -> list[dict]:
        """Справочник героев /heroes: [{id, localized_name, ...}] (пусто при сбое формата)."""
        data = self._get("/heroes")
        return data if isinstance(data, list) else []

    def get_item_ids(self) -> dict:
        """Справочник предметов /constants/item_ids: {"1": "blink", ...} (пусто при сбое формата)."""
        data = self._get("/constants/item_ids")
        return data if isinstance(data, dict) else {}

    def get_talent_constants(self) -> tuple[dict, dict, dict]:
        """Константы для справочника талантов: ability_ids, abilities (≈2 МБ), hero_abilities. Раз в сутки."""
        parts = [self._get(f"/constants/{name}") for name in ("ability_ids", "abilities", "hero_abilities")]
        return tuple(part if isinstance(part, dict) else {} for part in parts)

    def get_profile(self, account_id: int) -> dict:
        data = self._get(f"/players/{account_id}") or {}
        if not isinstance(data, dict) or (data.get("profile") is not None and not isinstance(data["profile"], dict)):
            raise ProviderUnavailable("OpenDota: некорректный профиль")
        profile = data.get("profile") or {}
        if (profile.get("account_id") not in (None, account_id)
                or any(data.get(k) is not None and (type(data[k]) is not int or not 0 <= data[k] < (1 << 32))
                       for k in ("rank_tier", "leaderboard_rank"))
                or any(profile.get(k) is not None and not isinstance(profile[k], str)
                       for k in ("personaname", "avatarfull", "profileurl", "loccountrycode"))):
            raise ProviderUnavailable("OpenDota: некорректные данные профиля")
        return {
            "rank_tier": data.get("rank_tier"),
            "leaderboard_rank": data.get("leaderboard_rank"),
            "personaname": profile.get("personaname"),
            "avatarfull": profile.get("avatarfull"),
            "profileurl": profile.get("profileurl"),
            "steamid": profile.get("steamid"),
            "loccountrycode": profile.get("loccountrycode"),
            "plus": bool(profile.get("plus")),
            "last_login": profile.get("last_login"),
            "fh_unavailable": profile.get("fh_unavailable"),  # None — признака нет в ответе
        }

    # Колонки списка матчей. С параметром project OpenDota отдаёт только перечисленное (плюс match_id, player_slot,
    # radiant_win), поэтому свой набор по умолчанию перечисляем сами и добавляем heroes — героев всех десяти
    # игроков ({слот: {hero_id, account_id}}): составы команд без отдельного запроса на каждый матч.
    MATCH_LIST_COLUMNS = (
        "hero_id", "start_time", "duration", "lobby_type", "kills", "deaths", "assists",
        "average_rank", "leaver_status", "party_size", "heroes",
    )

    def get_matches(self, account_id: int, limit: Optional[int] = 200, lobby_type: Optional[int] = 7) -> list[dict]:
        """Матчи игрока. По умолчанию только ранкед (lobby_type=7) — фильтр на стороне OpenDota,
        иначе лимит забивается обычными играми. limit=None — вся история."""
        base: dict = {"significant": 0}
        if self._project_matches:
            base["project"] = list(self.MATCH_LIST_COLUMNS)
        if lobby_type is not None:
            base["lobby_type"] = lobby_type
        path = f"/players/{account_id}/matches"
        # Вся история — постранично: один огромный ответ OpenDota иногда рвёт (HTTP 500).
        page_size = limit if limit is not None else self.HISTORY_PAGE
        result: list[dict] = []
        seen: set[int] = set()
        offset = 0
        while True:
            params = dict(base, limit=page_size)
            if limit is None:
                params["offset"] = offset
            page = self._get(path, params=params)
            if not isinstance(page, list) or any(not isinstance(m, dict) or type(m.get("match_id")) is not int for m in page):
                # Нельзя помечать неполную выгрузку как завершённую: иначе хвост истории уже не перечитается.
                raise ProviderUnavailable("OpenDota: некорректная страница истории")
            if "project" in params and page and all("start_time" not in row for row in page):
                # Выбор колонок сработал не так, как ожидалось (в ответе нет обязательного поля): дальше просим
                # список без project — составов не будет, зато обновление игроков не ломается.
                log.warning("OpenDota вернул список матчей без start_time при выборе колонок — отключаю project")
                self._project_matches = False
                return self.get_matches(account_id, limit, lobby_type)
            # Между страницами пришла новая игра — соседние страницы могут пересекаться.
            before = len(result)
            for row in page:
                if row["match_id"] not in seen:
                    seen.add(row["match_id"])
                    result.append(row)
            if limit is None and len(page) >= self.HISTORY_PAGE and len(result) == before:
                raise ProviderUnavailable("OpenDota: сервер повторил страницу истории")
            if limit is not None or len(page) < self.HISTORY_PAGE:
                break
            offset += self.HISTORY_PAGE
        return result

    def get_recent_matches(self, account_id: int) -> list[dict]:
        """Последние ~20 матчей игрока (все лобби) сразу с GPM/XPM/уроном/лечением/добиваниями.

        Один лёгкий запрос вместо списка на 200 матчей + отдельного запроса на каждый матч.
        Ранкед отбирает вызывающий код; порядок — от новых к старым.
        """
        data = self._get(f"/players/{account_id}/recentMatches")
        if not isinstance(data, list) or any(not isinstance(m, dict) for m in data):
            raise ProviderUnavailable("OpenDota: некорректный список последних матчей")
        return data

    _MATCH_FIELDS = {
        "gold_per_min": "gpm", "xp_per_min": "xpm", "last_hits": "last_hits", "denies": "denies",
        "hero_damage": "hero_damage", "tower_damage": "tower_damage", "hero_healing": "hero_healing",
        "net_worth": "net_worth", "level": "level", "leaver_status": "leaver_status",
    }

    def _match_ttl(self, match: dict) -> float:
        parsed = any(p.get("purchase_log") for p in match.get("players") or [])
        return self.MATCH_CACHE_TTL if parsed else min(self.UNPARSED_MATCH_TTL, self.MATCH_CACHE_TTL)

    def get_match(self, match_id: int) -> dict:
        """Полный матч /matches/{id} с короткоживущим кэшем в памяти.

        Одновременные запросы одного матча (участники пати обновляются параллельно) ждут
        первый ответ, а не идут в сеть каждый сам.
        """
        return self._match_flights.run(int(match_id), self._load_match)

    def cached_match(self, match_id: int) -> Optional[dict]:
        """Только актуальный кэш. Не занимает пробу сети во время паузы."""
        with self._lock:
            hit = self._match_cache.get(match_id)
            if hit and time.monotonic() - hit[0] < self._match_ttl(hit[1]):
                self._match_cache.move_to_end(match_id)
                return hit[1]
        return None

    def _load_match(self, match_id: int) -> dict:
        hit = self.cached_match(match_id)
        if hit is not None:
            return hit
        match = self._get(f"/matches/{match_id}") or {}
        if not isinstance(match, dict) or match.get("match_id", match_id) != match_id:
            raise ProviderUnavailable("OpenDota: некорректный ответ по матчу")
        rows = match.get("players")
        if not rows:
            return match
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ProviderUnavailable("OpenDota: некорректные данные игроков")
        with self._lock:
            self._match_cache[match_id] = (time.monotonic(), match)
            self._match_cache.move_to_end(match_id)
            while len(self._match_cache) > self.MATCH_CACHE_SIZE:
                self._match_cache.popitem(last=False)
        return match

    def get_match_builds(self, match_id: int) -> dict:
        """Билды всех игроков матча {hero_id: билд} из того же (кэшируемого) /matches/{id}.

        Игроков сопоставляем по герою: он уникален в матче, а у скрытых профилей account_id обнулён.
        """
        players = self.get_match(match_id).get("players") or []
        ids = Counter(p["hero_id"] for p in players if type(p.get("hero_id")) is int and p["hero_id"] > 0)
        # В нестандартных лобби возможны дубли героев: чужой инвентарь хуже отсутствующего.
        return {p["hero_id"]: _player_build(p) for p in players
                if type(p.get("hero_id")) is int and ids[p["hero_id"]] == 1}

    def get_match_score(self, match_id: int) -> Optional[dict]:
        """Счёт матча из того же (кэшируемого) /matches/{id}: {"radiant", "dire", "gold"}.

        radiant/dire — убийства сторон; gold — (нетворс Radiant, нетворс Dire) или None, если он известен не у всех
        десяти: неполная сумма обманывает. None целиком — матч ещё не доехал.
        """
        match = self.get_match(match_id)
        players = match.get("players") or []
        if not players:
            return None
        sides = {True: [], False: []}
        for p in players:
            if isinstance(p.get("player_slot"), int):
                sides[p["player_slot"] < 128].append(p)
        radiant, dire = match.get("radiant_score"), match.get("dire_score")
        if not all(type(score) is int and score >= 0 for score in (radiant, dire)):
            if (not all(sides.values()) or sum(map(len, sides.values())) != len(players)
                    or any(type(p.get("kills")) is not int or p["kills"] < 0 for p in players)):
                return None  # неизвестное число убийств — не ноль
            radiant, dire = (sum(p["kills"] for p in sides[side]) for side in (True, False))
        worth = [p.get("net_worth") for p in players]
        slots = {p["player_slot"] for team in sides.values() for p in team}
        known = (len(players) == 10 and slots == {0, 1, 2, 3, 4, 128, 129, 130, 131, 132}
                 and all(isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 for v in worth))
        gold = tuple(sum(p["net_worth"] for p in sides[side]) for side in (True, False)) if known else None
        return {"radiant": radiant, "dire": dire, "gold": gold}

    def get_match_player_stats(
        self, match_id: int, account_id: int, player_slot: Optional[int] = None
    ) -> Optional[dict]:
        """Пер-матч статистика игрока из /matches/{id} + benchmarks (перцентиль vs тот же герой).

        GPM/урон/хил/нетворс и benchmarks приходят БЕЗ парса (из сводки Valve).
        Матч берётся из кэша: совместная игра пати — один запрос на всех её участников.
        """
        match = self.get_match(match_id)
        players = match.get("players") or []
        candidates = [p for p in players if p.get("account_id") == account_id]
        if len(candidates) > 1:
            return None
        player = candidates[0] if candidates else None
        if player is None and player_slot is not None:  # скрытый профиль: account_id в матче обнулён — ищем по слоту
            candidates = [p for p in players if p.get("player_slot") == player_slot]
            if len(candidates) == 1 and candidates[0].get("account_id") in (None, 0, 0xFFFFFFFF):
                player = candidates[0]  # не подменяем игрока открытым профилем другого участника
        if player is None:
            return None
        result = {out: player.get(src) for src, out in self._MATCH_FIELDS.items()}
        result.update(_player_build(player))
        result["party_size"] = _party_size(players, player)
        result["lineup"] = lineup_of(players)
        # Стаки есть только в разобранном матче (version): в неразобранном OpenDota отдаёт пустой счётчик, и нулём
        # его считать нельзя — «0 стаков» вытеснило бы настоящее значение.
        result["stacks"] = player.get("camps_stacked") if match.get("version") else None
        # average_rank из OpenDota врёт на высоких лобби (Immortal-лобби → Divine 5), считаем сами по игрокам.
        result["average_rank"] = average_rank_tier([p["rank_tier"] for p in players if type(p.get("rank_tier")) is int])
        benchmarks = {}
        raw = player.get("benchmarks")
        for metric, value in raw.items() if isinstance(raw, dict) else ():
            pct = value.get("pct") if isinstance(value, dict) else value
            if type(pct) in (int, float) and 0 <= pct <= 1:
                benchmarks[metric] = pct
        result["benchmarks"] = benchmarks
        for key in (*self._MATCH_FIELDS.values(), "stacks", "rank_tier"):
            value = result.get(key)
            if value is not None and not (type(value) in (int, float) and 0 <= value < (1 << 32)):
                result[key] = None
        return result
