"""Оркестровка: обновление игрока из OpenDota и сборка сводок/лидерборда.

Зависит от storage (данные), opendota-клиента (сеть) и stats (чистые расчёты).
Клиент передаётся аргументом — в тестах подставляется фейковый (без сети).
"""
from __future__ import annotations

import json
import logging
import statistics
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from collections import OrderedDict
from dataclasses import astuple, dataclass, field
from typing import Optional, Protocol

from mmrbot import party, records, stats
from mmrbot.presence import advance
from mmrbot.awards import compute_period_awards, compute_standings, contest_points, current_leaders, leader_changes
from mmrbot.health import ProviderUnavailable, log_network_error
from mmrbot.health import provider_down as _provider_down
from mmrbot.opendota import lineup_of
from mmrbot.ranks import mmr_rank_mismatch, rank_emoji, rank_label
from mmrbot.storage import Chat, Player, Storage, fill_build_gaps

log = logging.getLogger(__name__)


ENRICH_DAYS = 90  # детали (perf/benchmarks) по умолчанию догружаем за столько дней; настройка — client.enrich_days
EMPTY_RECHECK_SEC = 6 * 3600  # сек: игроку без единого матча всю историю перезапрашиваем не чаще
ENRICH_CAP = 3  # матчей на refresh в запросе пользователя (~1с на матч); остальное — фоном, backfill_opendota
RECENT_GAME_SEC = 3 * 3600  # о матче старше этого окна не оповещаем (история при /add, простой бота)
GAME_REFRESH_COOLDOWN = 120  # сек: фоновая проверка новых игр не дёргает OpenDota чаще
GAME_IDLE_COOLDOWN = 600  # сек: то же, когда пати давно не играла и ключа OpenDota нет (бережём лимит запросов)
ACTIVE_WINDOW = 3 * 3600  # сек после последней игры, пока пати считается «в сессии» (опрос частый)
PROFILE_TTL = 6 * 3600  # сек: ранг без новых игр перечитываем не чаще
DEEP_SYNC_SEC = 6 * 3600  # сек: раз в столько сверяем историю глубоко (200 матчей), между — лёгкий список
REFRESH_WORKERS = 4  # игроков обновляем параллельно (частоту запросов держит троттлинг клиента)
REFRESH_COOLDOWN = 180  # сек: не ходить в OpenDota, если игрок обновлён недавно (скорость /stats)
FRESH_ENOUGH = 600  # сек: данные моложе — команда отвечает из БД, сеть не трогает (фон и так обновляет каждые 2–10 мин)
SINGLE_FLIGHT_WAIT = 30.0  # сек: столько присоединившийся вызов ждёт чужое обновление того же игрока


class OpenDotaClient(Protocol):
    def refresh(self, account_id: int) -> bool: ...
    def get_profile(self, account_id: int) -> dict: ...
    def get_matches(self, account_id: int, limit: Optional[int] = 200) -> list[dict]: ...
    # get_recent_matches(account_id) -> list[dict] — необязателен: есть у настоящего клиента, лёгкая сверка
    def get_match_player_stats(
        self, match_id: int, account_id: int, player_slot: Optional[int] = None
    ) -> Optional[dict]: ...


@dataclass
class PlayerSummary:
    display_name: str
    account_id: int
    rank: str
    anchor_mmr: Optional[int]
    current_mmr: Optional[int]
    mmr_delta: int
    games_total: int
    wins_total: int
    losses_total: int
    winrate: float
    kda_ratio: float
    avg_kills: float
    avg_deaths: float
    avg_assists: float
    games_today: int
    wins_today: int
    losses_today: int
    delta_today: int
    # расширенная статистика (пакеты A/C/D)
    rank_emoji: str = ""
    sum_kills: int = 0
    sum_deaths: int = 0
    sum_assists: int = 0
    streak_type: str = ""
    streak_len: int = 0
    top_heroes: list = field(default_factory=list)
    avg_duration_min: float = 0.0
    max_duration_min: float = 0.0
    solo: tuple = (0, 0)
    party: tuple = (0, 0)
    party_unknown: tuple = (0, 0)  # игры, где размер пати неизвестен
    best_hour: Optional[tuple] = None
    worst_hour: Optional[tuple] = None
    recent_form: list = field(default_factory=list)
    last_game: Optional[dict] = None
    longest_win_streak: int = 0
    avg_perf: Optional[float] = None
    enriched_games: int = 0
    detail_games: int = 0  # игр, по которым известны GPM/нетворс/урон (средние считаются только по ним)
    avg_gpm_window: Optional[float] = None
    avg_hero_damage_window: Optional[float] = None
    avg_net_worth_window: Optional[float] = None
    avg_last_hits_window: Optional[float] = None
    avg_hero_healing_window: Optional[float] = None
    skill: dict = field(default_factory=dict)
    rank_tier: Optional[int] = None  # числовой ранг — для нарисованного значка
    avatar: Optional[str] = None  # адрес аватара Steam (players.steam_avatar)
    form_long: list = field(default_factory=list)  # последние 10 исходов (True = победа), новые справа
    role_style: str = ""
    main_position: Optional[tuple] = None  # (позиция 1–5, игр на ней, игр с известной позицией) — по данным Stratz
    lobby_rank: Optional[int] = None
    hero_pool: int = 0
    wins_losses: dict = field(default_factory=dict)
    steam_name: Optional[str] = None
    anchor_games: int = 0  # игр, по которым считается ±MMR (с первого задания MMR)
    mmr_corrections: int = 0  # сумма правок /setmmr: anchor_mmr + mmr_delta + mmr_corrections == current_mmr
    mmr_log: list = field(default_factory=list)  # журнал заданий MMR: [{ts, mmr, drift, games}]
    mmr_drift: bool = False  # оценка MMR разошлась с медалью — стоит обновить /setmmr
    history_closed: bool = False  # история матчей закрыта у OpenDota — цифры могут быть неполными
    damage_games: Optional[int] = None  # игр с известным уроном по героям (None — как detail_games)
    net_worth_games: Optional[int] = None  # игр с известным нетворсом (None — как detail_games)
    recent_games: list = field(default_factory=list)  # последние игры, новые первыми (stats.recent_games)


def _normalize(raw: dict) -> dict:
    return {
        "match_id": raw["match_id"],
        "start_time": raw["start_time"],
        "player_slot": raw["player_slot"],
        "radiant_win": raw["radiant_win"],
        "lobby_type": raw.get("lobby_type"),
        "kills": raw.get("kills", 0) or 0,
        "deaths": raw.get("deaths", 0) or 0,
        "assists": raw.get("assists", 0) or 0,
        "hero_id": raw.get("hero_id"),
        "duration": raw.get("duration"),
        "party_size": raw.get("party_size"),
        "average_rank": raw.get("average_rank"),
        # Есть только в /recentMatches: статистика матча без отдельного запроса на матч.
        "gpm": raw.get("gold_per_min"),
        "xpm": raw.get("xp_per_min"),
        "last_hits": raw.get("last_hits"),
        "hero_damage": raw.get("hero_damage"),
        "tower_damage": raw.get("tower_damage"),
        "hero_healing": raw.get("hero_healing"),
        "leaver_status": raw.get("leaver_status"),
        # Есть только в списке матчей (project=heroes): герои обеих команд — составы без запроса на матч.
        "lineup": lineup_of(raw.get("heroes")),
    }


class StratzClient(Protocol):
    def get_matches(
        self, account_id: int, match_ids: list[int], hints: Optional[dict] = None
    ) -> dict[int, dict]: ...


HISTORY_LIMIT_FIRST = None  # первая загрузка — вся ранкед-история игрока
HISTORY_LIMIT_REFRESH = 200  # дальше хватает свежих матчей
STRATZ_CAP = 50  # сколько матчей дозаполнять у Stratz за один refresh (пачкой, 1–2 запроса)


_enriching: set[tuple] = set()
_enriching_lock = threading.Lock()


@contextmanager
def _enrichment_slot(storage: Storage, player: Player, provider: str):
    """Не дублировать фоновую догрузку при пересечении опроса, бэкфилла и команды — даже в разных чатах.

    Занят только этот источник и аккаунт. Догрузка необязательная: команде не нужно ждать весь бэкфилл.
    """
    key = (storage.db_path, player.account_id, provider)
    with _enriching_lock:
        owner = key not in _enriching
        if owner:
            _enriching.add(key)
    try:
        yield owner
    finally:
        if owner:
            with _enriching_lock:
                _enriching.remove(key)


def _enrich_from_stratz(
    storage: Storage, stratz: StratzClient, player: Player, now: Optional[int] = None
) -> int:
    """Дозаполнить позицию/роль/лейн/IMP. Нет недостающих матчей — нет и запроса.

    Промах (Stratz ещё не разобрал матч) откладывает повтор с растущей паузой, а не сжигает попытки подряд.
    """
    with _enrichment_slot(storage, player, "stratz") as owner:
        if not owner:
            return 0
        now = int(time.time()) if now is None else now
        pending = storage.get_match_ids_without_stratz(player.id, 0, STRATZ_CAP, now=now)
        if not pending or _provider_down(stratz):  # Stratz лежит: попытку не жжём, дозаполним после восстановления
            return 0
        try:
            data = stratz.get_matches(player.account_id, pending, hints=storage.get_match_hints(player.id, pending))
        except Exception as exc:
            log_network_error(log, f"Stratz недоступен для игрока {player.account_id}, пропускаю", exc,
                              health=getattr(stratz, "health", None))
            return 0
        # Ошибка отдельного запроса/алиаса — не «матч не найден». Не сжигаем попытки на них.
        deferred = getattr(data, "deferred", set())
        pending = [mid for mid in pending if mid not in deferred]
        # Очередь идёт от новых матчей к старым. При записи наоборот: оценке XP доступна предыдущая игра той же пачки.
        updates = {mid: data[mid] for mid in reversed(pending) if mid in data}
        # Матч без ответа, без размера пати или без опыта Dota Plus считаем промахом — повтор с паузой, а не вечная очередь.
        missed = [m for m in pending if (data.get(m) or {}).get("party_size") is None or (data.get(m) or {}).get("plus_xp") is None]
        storage.apply_stratz_batch(player.id, updates, missed, now)
        return len(pending)


def backfill_stratz(storage: Storage, stratz: StratzClient, rounds: int = 6) -> int:
    """Фоновое дозаполнение позиций/IMP/статы по всем игрокам (rounds пачек по STRATZ_CAP на игрока)."""
    done = 0
    seen: set[int] = set()
    for chat in storage.list_chats():
        for player in storage.list_players(chat.chat_id):
            if player.account_id in seen:
                continue
            seen.add(player.account_id)
            if _provider_down(stratz):
                return done
            for _ in range(rounds):
                processed = _enrich_from_stratz(storage, stratz, player)
                done += processed
                if processed < STRATZ_CAP:  # конец очереди или сбой; не повторяем ошибку шесть раз подряд
                    break
    return done


def background_allowed(client) -> bool:
    """Можно ли сейчас делать необязательные запросы к OpenDota (остаток дневного лимита выше резерва)."""
    return _background_allowed(client)


def _background_allowed(client) -> bool:
    """Разрешает ли клиент необязательные запросы (у фейковых клиентов метода нет — можно)."""
    check = getattr(client, "background_allowed", None)
    return True if check is None else bool(check())


def _enrich_since(now: Optional[int] = None, days: Optional[int] = None, client=None) -> int:
    """Граница start_time для догрузки деталей: глубже enrich_days клиента (OPENDOTA_ENRICH_DAYS) историю не обогащаем.

    Вся ранкед-история — это тысячи матчей, а детали стоят запроса на каждый: без границы бэкфилл
    одного игрока-ветерана съедал суточный лимит OpenDota. days=0 — без границы.
    """
    if days is None:
        days = getattr(client, "enrich_days", ENRICH_DAYS)
    if days <= 0:
        return 0
    return (int(time.time()) if now is None else now) - days * 86_400


def _enrich_from_opendota(
    storage: Storage, client: OpenDotaClient, player: Player, cap: int, since_ts: Optional[int] = None,
    background: bool = False,
) -> int:
    """Пер-матч поля + role-normalized perf из benchmarks (по 1 GET на матч). Вернуть число запросов.

    background=True — необязательная фоновая догрузка: перед каждым запросом сверяемся с остатком
    суточного лимита клиента и останавливаемся, когда пора беречь его для опроса игр и команд.
    """
    with _enrichment_slot(storage, player, "opendota") as owner:
        if not owner:
            return 0
        ids = storage.get_unenriched_match_ids(
            player.id, _enrich_since(client=client) if since_ts is None else since_ts, cap)
        done = 0
        for match_id in ids:
            if background and not _background_allowed(client):
                break
            if _provider_down(client):
                break
            done += 1
            try:
                details = client.get_match_player_stats(
                    match_id, player.account_id, storage.get_match_slot(player.id, match_id)
                )
            except Exception as exc:  # сбой/лимит — не «нет данных»: попытку не тратим и остальные матчи не дёргаем
                log_network_error(log, f"OpenDota не ответил по матчу {match_id}, остановка прогона", exc,
                                  health=getattr(client, "health", None))
                break
            if not storage.has_match_details(details):
                storage.mark_enrich_miss(player.id, match_id)
                continue
            ps = stats.perf_score(details.get("benchmarks") or {})
            storage.update_match_details(player.id, match_id, details, ps)
        return done


def backfill_opendota(
    storage: Storage, client: OpenDotaClient, per_player: int = 30, now: Optional[int] = None,
    days: Optional[int] = None,
) -> int:
    """Фоновое обогащение бэклога матчей (perf/benchmarks) — не в пути пользовательской команды.

    Берём только матчи за последние `days` дней (по умолчанию client.enrich_days) и только пока клиент
    разрешает фоновые запросы (остаток суточного лимита OpenDota выше резерва).
    """
    done = 0
    since = None  # считаем при первом игроке: без игроков клиент не трогаем вовсе
    seen: set[int] = set()
    for chat in storage.list_chats():
        for player in storage.list_players(chat.chat_id):
            if player.account_id in seen:
                continue
            seen.add(player.account_id)
            if not _background_allowed(client) or _provider_down(client):
                return done
            if since is None:
                since = _enrich_since(now, days, client)
            done += _enrich_from_opendota(storage, client, player, per_player, since, background=True)
    return done


def _store_profile(storage: Storage, player: Player, profile: dict, now: int) -> None:
    """Сохранить ранг из профиля. Пустой профиль (сбой/скрытый аккаунт) известный ранг не затирает."""
    tier, board = profile.get("rank_tier"), profile.get("leaderboard_rank")
    closed = profile.get("fh_unavailable")
    if tier is None and not profile.get("personaname"):
        if closed is None:
            return  # пустой профиль не подтверждает ни ранг, ни свежесть
        current = storage.get_player_by_id(player.id)
        if current is None:
            return
        tier, board = current.last_rank_tier, current.last_leaderboard_rank
    storage.set_player_rank(player.id, tier, board, now, None if closed is None else bool(closed))


def finish_refresh(
    storage: Storage, client: OpenDotaClient, chat_id: int, per_player: int = ENRICH_CAP,
    now: Optional[int] = None, days: Optional[int] = None,
) -> int:
    """Вторая, необязательная для ответа половина обновления чата — выполняется фоном после команды.

    Быстрое обновление (refresh_player(fast=True)) забирает матчи, ранг и позиции Stratz. Здесь
    догоняем медленное у OpenDota: пинок перечитать историю и perf/benchmarks свежих матчей.
    (Карьерные средние GPM/XPM, линии и медиану GPM больше не запрашиваем: бот их нигде не показывает.) Нечего догонять — запросов нет. Вернуть число запросов деталей матчей.
    """
    done = 0
    for player in storage.list_players(chat_id):
        if _provider_down(client):
            break
        try:
            client.refresh(player.account_id)
        except Exception:
            pass
        done += _enrich_from_opendota(storage, client, player, per_player, _enrich_since(now, days, client), background=True)
    return done


def refresh_heroes(client: OpenDotaClient) -> int:
    """Подтянуть справочник героев с OpenDota (новый герой — не «hero 156»). Вернуть число новых героев."""
    from mmrbot.heroes import update_heroes
    return update_heroes(client.get_heroes())


def refresh_talents(client: OpenDotaClient) -> int:
    """Подтянуть справочник талантов с OpenDota (таланты в матчах). Вернуть число новых талантов."""
    from mmrbot import talents
    added = talents.update_talents(talents.build_talents(*client.get_talent_constants()))
    if added and talents.CACHE_PATH:
        talents.save_talents(talents.CACHE_PATH)
    return added


def refresh_items(client: OpenDotaClient) -> int:
    """Подтянуть справочник предметов с OpenDota (для иконок билда). Вернуть число новых предметов."""
    from mmrbot import items
    added = items.update_items(client.get_item_ids())
    if added and items.CACHE_PATH:
        items.save_items(items.CACHE_PATH)
    return added


_ALERT_FIELDS = (
    "net_worth", "last_hits", "denies", "hero_healing", "tower_damage", "stacks", "level",
)


def enrich_alert_items(client: OpenDotaClient, event: dict, stratz=None) -> None:
    """Дополнить строки оповещения билдом и фармом из /matches/{id} (матч общий на пати — один запрос).

    Best-effort: предохранитель закрыт или сеть отказала — строки остаются как были, оповещение не задерживается.
    Уже заполненные поля строки не затираются. Заодно кладёт в событие счёт матча (`score`): убийства сторон и их
    золото — из того же кэшируемого матча, без нового запроса.
    """
    _add_match_score(client, event)
    _enrich_rows_from_opendota(client, event)
    fill_alert_times_from_stratz(event, stratz)
    if any(r.get("items") and not any(t is not None for t in r.get("item_times") or []) for r in event.get("rows") or []):
        _request_parse(client, event.get("match_id"))  # матч не разобран нигде — времён покупок пока нет


def alert_untimed(event: dict) -> bool:
    """В оповещении есть билд, но ни одного времени покупки — картинку стоит обновить позже, когда матч разберут."""
    rows = [r for r in event.get("rows") or [] if r.get("items")]
    return bool(rows) and not any(isinstance(t, (int, float)) and not isinstance(t, bool)
                                  for r in rows for t in r.get("item_times") or [])


def _readable_match(client, match_id: int) -> bool:
    """Пауза на сетевые запросы не мешает читать уже загруженный свежий матч."""
    if client is None:
        return False
    if not _provider_down(client):
        return True
    cached = getattr(client, "cached_match", None)
    return cached is not None and cached(match_id) is not None


def _identified(row: dict) -> bool:
    account = row.get("account_id")
    return type(account) is int and 0 < account < 0xFFFFFFFF


def _enrich_rows_from_opendota(client, event: dict) -> None:
    for row in event.get("rows") or []:
        if not _readable_match(client, event.get("match_id")):
            return
        if not _identified(row):
            continue
        try:
            slot = row.get("player_slot")
            if type(slot) is int:
                found = client.get_match_player_stats(event["match_id"], row["account_id"], slot)
            else:
                found = client.get_match_player_stats(event["match_id"], row["account_id"])
        except Exception as exc:
            log_network_error(log, f"Билд матча {event.get('match_id')} не получен", exc,
                              health=getattr(client, "health", None))
            return
        if found:
            fill_build_gaps(row, found)
            for key in _ALERT_FIELDS:
                if found.get(key) is not None and row.get(key) is None:
                    row[key] = found[key]


def fill_alert_times_from_stratz(event: dict, stratz) -> None:
    """Времена покупок строк оповещения, которых нет у OpenDota (матч не разобран), — из журнала Stratz. Best-effort."""
    rows = [r for r in event.get("rows") or []
            if _identified(r) and r.get("items")
            and (any(t is None for t in _times_of(r)) or _bear_missing(r))]
    if not rows or stratz is None or _provider_down(stratz):
        return
    try:
        match = stratz.get_match(event["match_id"])
    except Exception as exc:
        log_network_error(log, f"Stratz: времена покупок матча {event.get('match_id')} не получены", exc,
                          health=getattr(stratz, "health", None))
        return
    by_account = {}
    for player in (match or {}).get("players") or []:
        if not _identified(player):
            continue
        account = player["account_id"]
        by_account[account] = player if account not in by_account else None  # не угадываем по дубликату
    for row in rows:
        source = by_account.get(row.get("account_id"))
        if source and source.get("bear_items") and not row.get("bear_items"):  # OpenDota медведя не знает
            row["bear_items"] = list(source["bear_items"])
            if source.get("bear_item_slots"):
                row["bear_item_slots"] = list(source["bear_item_slots"])
            row["bear_neutral"] = row.get("bear_neutral") or source.get("bear_neutral")
        if source and source.get("purchases"):
            row["purchases"] = source["purchases"]
            _fill_times_from_purchases(row)


LONE_DRUID_ID = 80


def _bear_missing(row: dict) -> bool:
    """У Лон Друида нет предметов медведя или их времён — их стоит добрать из Stratz."""
    if row.get("hero_id") != LONE_DRUID_ID:
        return False
    return not row.get("bear_items") or any(t is None for t in row.get("bear_item_times") or [None])


def _times_of(row: dict) -> list:
    return list(row.get("item_times") or []) + [None] * (len(row.get("items") or []) - len(row.get("item_times") or []))


def _add_match_score(client: OpenDotaClient, event: dict) -> None:
    """Счёт матча в событие оповещения; best-effort, как и билд."""
    getter = getattr(client, "get_match_score", None)
    if getter is None or event.get("score") or not _readable_match(client, event.get("match_id")):
        return
    try:
        score = getter(event["match_id"])
    except Exception as exc:
        log_network_error(log, f"Счёт матча {event.get('match_id')} не получен", exc,
                          health=getattr(client, "health", None))
        return
    if score:
        event["score"] = score


from mmrbot.items import item_slug  # noqa: E402

EXTRA_FIELDS = ("level", "rank_tier")  # на иконке героя: уровень и ранг игрока
BUILD_FIELDS = ("items", "item_times", "item_slots", "neutral_item", "shard", "shard_time", "scepter", "scepter_time", "talents")
BEAR_FIELDS = ("bear_items", "bear_item_times", "bear_item_slots", "bear_neutral")


def enrich_match_builds(client: OpenDotaClient, match: dict) -> None:
    """Дописать каждому игроку матча (формат Stratz.get_match) билд из OpenDota: предметы, времена, шард, скипетр.

    Один запрос на весь матч. Best-effort: сеть или предохранитель отказали — таблица остаётся без билда.
    Матч не разобран (времён покупок нет) — просим OpenDota разобрать, времена появятся в следующих показах.
    """
    players = match.get("players") or []
    if not players:
        return
    builds = {}
    if hasattr(client, "get_match_builds") and _readable_match(client, match.get("match_id")):
        try:
            builds = client.get_match_builds(match["match_id"]) or {}
        except Exception as exc:
            log_network_error(log, f"Билды матча {match.get('match_id')} не получены", exc,
                              health=getattr(client, "health", None))
    for player in players:
        build = builds.get(player.get("hero_id"))
        if build:
            for key in EXTRA_FIELDS:
                if player.get(key) is None and build.get(key) is not None:
                    player[key] = build[key]
            fill_build_gaps(player, build)
            if player.get("bear_items") and build.get("bought"):
                # Журнал OpenDota общий на героя и медведя. Датируем только реальные предметы, не чужие слоты.
                ids = player["bear_items"]
                times = [build["bought"].get(item_slug(i)) for i in ids]
                fill_build_gaps(player, {"bear_items": ids, "bear_item_times": times})
        # Журнал Stratz может остаться единственным источником при недоступном OpenDota.
        _fill_times_from_purchases(player)
    if builds and not any(t is not None for p in players for t in p.get("item_times") or []):
        _request_parse(client, match.get("match_id"))


SHARD_ID, SCEPTER_ID = 609, 108  # id Aghanim's Shard и Aghanim's Scepter в Dota 2


def _fill_times_from_purchases(player: dict) -> None:
    """Пустые времена покупок добить из журнала Stratz (`purchases`): он есть и у неразобранного в OpenDota матча."""
    bought = player.pop("purchases", None)
    if not bought:
        return
    for prefix in ("", "bear_"):
        ids = player.get(prefix + "items") or []
        have = player.get(prefix + "item_times") or []
        if ids:
            player[prefix + "item_times"] = [
                have[i] if i < len(have) and have[i] is not None else bought.get(item)
                for i, item in enumerate(ids)
            ]
    for upgrade, item in (("shard", SHARD_ID), ("scepter", SCEPTER_ID)):
        if item in bought:
            player[upgrade] = True
            key = upgrade + "_time"
            if player.get(key) is None:
                player[key] = bought[item]


def _request_parse(client: OpenDotaClient, match_id) -> None:
    """Просим OpenDota разобрать матч: тайминги появятся в следующих показах (best-effort)."""
    request = getattr(client, "request_parse", None)
    if request is None or match_id is None:
        return
    try:
        request(match_id)
    except Exception:
        log.debug("Запрос разбора матча %s не удался", match_id, exc_info=True)


def detect_steam_changes(storage: Storage, client: OpenDotaClient, now: Optional[int] = None) -> list[dict]:
    """Обойти всех игроков, обновить сохранённые ник/аватарку Steam и вернуть смены для оповещений.

    Профиль аккаунта запрашивается один раз, даже если он добавлен в несколько чатов. Базовые значения
    обновляются и в чатах с выключенными оповещениями — чтобы при включении не пришла «пачка» старых смен.
    Из того же ответа сохраняется ранг — отдельный запрос профиля при обновлении матчей не нужен.
    """
    now = int(time.time()) if now is None else now
    events: list[dict] = []
    profiles: dict[int, Optional[dict]] = {}
    changed: dict[int, dict] = {}  # ник и аватарка общие для аккаунта: смену считаем один раз, сообщаем каждому чату
    for chat in storage.list_chats():
        for player in storage.list_players(chat.chat_id):
            if player.account_id not in profiles:
                if _provider_down(client):  # OpenDota лежит — профили не опрашиваем (и не пишем про каждого в лог)
                    profiles[player.account_id] = None
                    continue
                try:
                    profiles[player.account_id] = client.get_profile(player.account_id)
                except Exception as exc:
                    log_network_error(log, f"Не удалось получить Steam-профиль {player.account_id}", exc,
                                      health=getattr(client, "health", None))
                    profiles[player.account_id] = None
                profile = profiles[player.account_id]
                if profile:
                    _store_profile(storage, player, profile, now)
                    changed[player.account_id] = storage.update_player_steam(
                        player.id, profile.get("personaname"), profile.get("avatarfull"), profile_ts=now)
            profile = profiles[player.account_id]
            changes = changed.get(player.account_id)
            if profile and changes and chat.notify_steam:
                events.append({"chat_id": chat.chat_id, "player": player, "changes": changes, "profile": profile})
    return events


def shared_games_since(storage: Storage, chat_id: int, since_ts: int) -> dict:
    """Совместные игры пати (≥2 игрока на одной стороне) начиная с since_ts: games/wins/losses."""
    named = [(p.display_name, storage.get_match_sides(p.id, since_ts=since_ts)) for p in storage.list_players(chat_id)]
    return party.together_summary(named)


def detect_new_games(
    storage: Storage, client: OpenDotaClient, chat: Chat, now: int, stratz: Optional[StratzClient] = None,
    mark: bool = True,
) -> list[dict]:
    """Фоновая проверка чата: события «новая игра» (по матчам, вместе игравшие — одним) и «достижение».

    Оповещаем только о матчах не старше RECENT_GAME_SEC; всё остальное молча помечается обработанным.

    mark=False — матчи из событий остаются неоповещёнными, а событие несёт их список в `pending`
    ([(player_id, match_id)]): вызывающий код помечает их (storage.mark_notified_matches) после
    успешной отправки, и сбой Telegram не теряет оповещение — оно уйдёт в следующем опросе.
    """
    if not chat.notify_games:
        return []
    by_match: dict[int, dict] = {}
    events: list[dict] = []
    cooldown = GAME_REFRESH_COOLDOWN
    keyless = hasattr(client, "api_key") and not client.api_key
    if keyless:
        # Без ключа лимит запросов OpenDota мал: пока пати не играет, опрашиваем реже —
        # иначе лимит кончается, и данные перестают обновляться совсем.
        last = storage.last_activity(chat.chat_id)
        if last is None or now - last >= ACTIVE_WINDOW:
            cooldown = GAME_IDLE_COOLDOWN
    for player in storage.list_players(chat.chat_id):
        # Игрок без единого матча (закрытый профиль) новых игр почти наверняка не даст — тоже опрашиваем реже.
        wait = GAME_IDLE_COOLDOWN if keyless and player.updated_ts and not storage.has_matches(player.id) else cooldown
        stale = player.updated_ts is None or (now - player.updated_ts) >= wait
        if stale:
            try:
                refresh_player(storage, client, player, now, stratz=stratz)
            except Exception as exc:
                log_network_error(log, f"Фоновое обновление игрока {player.display_name} не удалось", exc,
                                  health=getattr(client, "health", None))
            player = storage.get_player_by_account_id(chat.chat_id, player.account_id) or player
        cutoff = now - RECENT_GAME_SEC
        fresh = storage.get_unnotified_matches(player.id, cutoff)
        # Матч, о котором чату уже сообщили (OpenDota отдал его напарнику на опрос раньше), второй раз не объявляем.
        snapshot = [m["match_id"] for m in fresh]
        announced = storage.announced_match_ids(chat.chat_id, snapshot) - by_match.keys()
        fresh = [m for m in fresh if m["match_id"] not in announced]
        storage.finish_notice_scan(player.id, cutoff, snapshot if mark else list(announced))
        if not fresh:
            continue
        summary = build_player_summary(storage, chat, player, now)
        for match in fresh:
            entry = by_match.setdefault(match["match_id"], {
                "kind": "match", "chat_id": chat.chat_id, "match_id": match["match_id"],
                "start_time": match["start_time"], "duration": match.get("duration"), "rows": [], "shared": None,
                "average_rank": match.get("average_rank"), "pending": [],
            })
            entry["pending"].append((player.id, match["match_id"]))
            entry["rows"].append({
                "name": player.display_name, "account_id": player.account_id, "avatar": player.steam_avatar,
                "hero_id": match.get("hero_id"),
                "kills": match.get("kills") or 0, "deaths": match.get("deaths") or 0,
                "assists": match.get("assists") or 0,
                "won": stats.is_win(match["player_slot"], match["radiant_win"]),
                "step": chat.mmr_step, "delta": stats.match_mmr_delta(match, chat.mmr_step),
                "double": bool(match.get("double_down")), "current_mmr": summary.current_mmr,
                "streak_type": summary.streak_type, "streak_len": summary.streak_len,
                "gpm": match.get("gpm"), "hero_damage": match.get("hero_damage"), "position": match.get("position"),
                "imp": match.get("imp"), "leaver_status": match.get("leaver_status"),
                "rank_tier": player.last_rank_tier, "is_radiant": match["player_slot"] < 128,
                "player_slot": match["player_slot"],
                "lane_result": match.get("lane_result"), "wards": match.get("wards"), "stacks": match.get("stacks"),
                "hero_healing": match.get("hero_healing"), "level": match.get("level"),
                "plus_xp": match.get("plus_xp"),
            })
    matches_events = sorted(by_match.values(), key=lambda e: e["start_time"])
    for entry in matches_events:
        if len(entry["rows"]) >= 2:
            day_start = stats.local_day_start(now, chat.tz)
            entry["shared"] = shared_games_since(storage, chat.chat_id, day_start)
    return matches_events + events


def detect_presence(storage: Storage, steam, now: int) -> list[dict]:
    """Кто из игроков зашёл в Dota 2 (по Steam): события «start» по чатам, одним на всех зашедших за опрос.

    Статус запрашивается одним батчем на все аккаунты. Игроки с закрытым статусом пропускаются.
    Состояние (ingame_since/ingame_misses) хранится у игрока; конец сессии — после MISS_LIMIT опросов без Dota.
    """
    chats = [c for c in storage.list_chats() if c.notify_start]
    players_by_chat = {c.chat_id: storage.list_players(c.chat_id) for c in chats}
    ids = sorted({p.account_id for players in players_by_chat.values() for p in players})
    if not ids:
        return []
    states = steam.get_in_dota(ids)
    events: list[dict] = []
    for chat in chats:
        players = players_by_chat[chat.chat_id]
        started: list[str] = []
        in_game = 0
        for player in players:
            since, misses, event = advance(player.ingame_since, player.ingame_misses, states.get(player.account_id), now)
            if (since, misses) != (player.ingame_since, player.ingame_misses):
                storage.set_player_presence(player.id, since, misses)
            if event == "start":
                started.append(player.display_name)
            if since is not None:
                in_game += 1
        if started:
            events.append({"kind": "start", "chat_id": chat.chat_id, "names": started,
                           "in_game": in_game, "total": len(players)})
    return events


def build_records(storage: Storage, chat_id: int, since_ts: Optional[int]) -> dict:
    """Рекорды пати за период (из кэша БД, вся сохранённая история); since_ts=None — за всё время."""
    named = [(p.display_name, storage.get_matches(p.id, since_ts=since_ts)) for p in storage.list_players(chat_id)]
    return records.compute_records(named)


def _with_shard_times(storage: Storage, player, matches: list[dict]) -> list[dict]:
    """Матчи игрока + `shard_time` из сохранённых билдов (копии строк: словари кэша общие, их менять нельзя)."""
    try:
        builds = storage.get_builds(player.account_id, [m["match_id"] for m in matches])
    except Exception:
        log.debug("Билды игрока %s не прочитаны", player.display_name, exc_info=True)
        return matches
    if not builds:
        return matches
    return [dict(m, shard_time=builds[m["match_id"]]["shard_time"])
            if (builds.get(m["match_id"]) or {}).get("shard_time") is not None else m for m in matches]


def build_period_awards(storage: Storage, chat_id: int, since_ts: int, min_games: int = 3) -> list[dict]:
    """Отличия участников за период (матчи с since_ts, из кэша БД). Без ≥2 участников сравнивать не с кем."""
    players = storage.list_players(chat_id)
    if len(players) < 2:
        return []
    chat = storage.get_or_create_chat(chat_id)
    named = [(p.display_name, _with_shard_times(storage, p, storage.get_matches(p.id, since_ts=since_ts)))
             for p in players]
    return compute_period_awards(named, chat.mmr_step, min_games)


def build_contest(storage: Storage, chat_id: int, since_ts: Optional[int], min_games: int = 3) -> dict:
    """Соревнование чата за период (из кэша БД; since_ts=None — за всё время): номинации с топ-3 и общий зачёт."""
    players = storage.list_players(chat_id)
    if len(players) < 2:
        return {"standings": [], "points": []}
    chat = storage.get_or_create_chat(chat_id)
    named = [(p.display_name, _with_shard_times(storage, p, storage.get_matches(p.id, since_ts=since_ts)))
             for p in players]
    standings = compute_standings(named, chat.mmr_step, min_games)
    return {"standings": standings, "points": contest_points(standings)}


CONTEST_ANNOUNCE_PERIODS = ("week", "month")  # за сутки лидеры меняются слишком часто — не спамим


def check_contest_leaders(storage: Storage, chat_id: int, now: int) -> list[dict]:
    """Смена лидеров номинаций за неделю и месяц: [{period, changes}] — только новое с прошлой проверки.

    Первая проверка периода только запоминает лидеров (без объявлений). Лидеры хранятся в БД, поэтому
    одну и ту же смену чат услышит один раз; при дележе первого места прежний лидер остаётся прежним.
    """
    events = []
    for period in CONTEST_ANNOUNCE_PERIODS:
        data = build_contest(storage, chat_id, stats.period_since(period, now))
        previous = storage.get_contest_leaders(chat_id, period)
        leaders = current_leaders(data["standings"])
        if previous:
            changes = leader_changes(data["standings"], previous)
            if changes:
                events.append({"period": period, "changes": changes})
        # дележ первого места не стирает прежнего лидера, а исчезнувшая номинация — забывается
        keep = {k: v for k, v in previous.items() if k not in leaders and k in {s["key"] for s in data["standings"]}}
        storage.set_contest_leaders(chat_id, period, {**keep, **leaders})
    return events


def contest_champion(points: list[dict]) -> Optional[dict]:
    """Чемпион периода — единственный лидер общего зачёта (при равенстве очков и первых мест — никого)."""
    if not points or points[0]["points"] <= 0:
        return None
    if len(points) > 1 and (points[0]["points"], points[0]["golds"]) == (points[1]["points"], points[1]["golds"]):
        return None
    return points[0]


def close_season(storage: Storage, chat_id: int, season, now: int, renew: bool) -> Optional[dict]:
    """Закрыть сезон: подсчитать итоги по играм с его начала, записать чемпиона и таблицу, начать следующий (renew).

    → {season (закрытый), champion, table, standings, points, next}; None — сезон уже закрыт (повторно не объявляем).
    """
    from dataclasses import replace

    from mmrbot import seasons

    data = build_contest(storage, chat_id, season.start_ts)
    champion = contest_champion(data["points"])
    table = seasons.table_of(data["points"])
    finished, nxt = storage.finish_season(season.id, now, champion["player"] if champion else None, table, renew)
    if not finished:
        return None
    return {
        "season": replace(season, end_ts=now, champion=champion["player"] if champion else None, table=table),
        "champion": champion, "table": table, "standings": data["standings"], "points": data["points"], "next": nxt,
    }


def build_weekly_report(storage: Storage, chat_id: int, now: int) -> dict:
    """Итоги недели чата из кэша БД: таблица периода, герой недели, лучшая серия, совместные игры."""
    chat = storage.get_or_create_chat(chat_id)
    since = now - 7 * 86_400
    rows = build_period_leaderboard(storage, chat_id, since)
    players = storage.list_players(chat_id)
    named = [(p.display_name, storage.get_matches(p.id, since_ts=since)) for p in players]
    hero, streak = _period_highlights(named)
    return {
        "rows": rows,
        "champion": contest_champion(build_contest(storage, chat_id, since)["points"]),
        "hero": hero,
        "streak": streak,
        "shared": party.together_summary(named),
        "step": chat.mmr_step,
        "awards": build_period_awards(storage, chat_id, since),
    }


def _period_highlights(named: list[tuple[str, list[dict]]]) -> tuple[Optional[dict], Optional[tuple[str, int]]]:
    """Герой периода (по числу игр пати, затем побед) и лучшая серия побед (имя, длина ≥ 2) среди игроков."""
    by_hero: dict[int, list[int]] = {}
    best_streak = ("", 0)
    for name, matches in named:
        for m in matches:
            if m.get("hero_id") is not None:
                stat = by_hero.setdefault(m["hero_id"], [0, 0])
                stat[0] += 1
                stat[1] += 1 if stats.is_win(m["player_slot"], m["radiant_win"]) else 0
        streak = stats.longest_win_streak(matches)
        if streak > best_streak[1]:
            best_streak = (name, streak)
    hero = None
    if by_hero:
        hero_id, (games, wins) = max(by_hero.items(), key=lambda kv: (kv[1][0], kv[1][1]))
        hero = {"hero_id": hero_id, "games": games, "wins": wins}
    return hero, (best_streak if best_streak[1] >= 2 else None)


DAY_SEC = 86_400
DEFAULT_GAME_SEC = 2400  # на таймлайне суток игра без известной длительности рисуется такой длины (40 мин)


def daily_best_game(named: list[tuple[str, list[dict]]]) -> Optional[dict]:
    """Лучшая игра окна среди всех игроков: максимум KDA при k+a >= порога, при равенстве — больше нетворс.

    {player, match (строка из БД), kills, deaths, assists, kda, won}; нет содержательных игр — None. Билда здесь нет:
    его дописывает сервис из OpenDota (best-effort), чистая сборка отчёта остаётся без сети.
    """
    best, best_key = None, None
    for name, matches in named:
        for match in matches:
            kills, deaths, assists = match.get("kills") or 0, match.get("deaths") or 0, match.get("assists") or 0
            if kills + assists < stats.BEST_GAME_MIN_KA:
                continue
            kda = (kills + assists) / max(deaths, 1)
            key = (kda, match.get("net_worth") or 0, match.get("start_time") or 0)
            if best_key is None or key > best_key:
                best_key = key
                best = {"player": name, "match": match, "kills": kills, "deaths": deaths, "assists": assists,
                        "kda": kda, "won": stats.is_win(match["player_slot"], match["radiant_win"])}
    return best


def build_daily_report(storage: Storage, chat_id: int, now: int) -> dict:
    """Итоги скользящих 24 часов до момента `now` — для ежедневной сводки (из кэша БД, сети нет).

    Окно — [now − 24 ч, now]: сводка показывает сутки, предшествующие самому сообщению, а не календарное
    «сегодня» и тем более не неделю. Всё внутри (таблица, герой, серия, рекорды, лучшая игра) считается только по этим играм.
    """
    chat = storage.get_or_create_chat(chat_id)
    since = now - DAY_SEC
    named: list[tuple[str, list[dict]]] = []
    rows: list[dict] = []
    timed_games = 0  # игр с известной длительностью: средняя длина считается только по ним
    for player in storage.list_players(chat_id):
        matches = storage.get_matches(player.id, since_ts=since)  # по возрастанию start_time
        named.append((player.display_name, matches))
        agg = stats.aggregate(matches)
        top = stats.top_heroes(matches, 1)
        timed_games += sum(1 for m in matches if m.get("duration"))
        rows.append({
            "name": player.display_name,
            "games": agg.games,
            "wins": agg.wins,
            "losses": agg.losses,
            "delta": stats.mmr_delta(matches, chat.mmr_step),
            "winrate": agg.winrate,
            "kda": agg.kda_ratio,
            "kills": agg.sum_kills,
            "deaths": agg.sum_deaths,
            "assists": agg.sum_assists,
            "series": [total for _, total in stats.mmr_series(matches, chat.mmr_step)],
            "hero": top[0] if top else None,
            "minutes": sum(m.get("duration") or 0 for m in matches) / 60,
            "timeline": [{
                "start": m["start_time"], "end": m["start_time"] + (m.get("duration") or DEFAULT_GAME_SEC),
                "won": stats.is_win(m["player_slot"], m["radiant_win"]), "hero_id": m.get("hero_id"),
            } for m in matches],
        })
    rows.sort(key=lambda r: (r["games"] > 0, r["delta"], r["games"]), reverse=True)

    minutes = sum(r["minutes"] for r in rows)
    totals = {
        "games": sum(r["games"] for r in rows),
        "wins": sum(r["wins"] for r in rows),
        "losses": sum(r["losses"] for r in rows),
        "delta": sum(r["delta"] for r in rows),
        "kills": sum(r["kills"] for r in rows),
        "deaths": sum(r["deaths"] for r in rows),
        "assists": sum(r["assists"] for r in rows),
        "minutes": minutes,
        "avg_minutes": minutes / timed_games if timed_games else 0,
    }
    hero, streak = _period_highlights(named)
    games = [g for r in rows for g in r["timeline"]]
    return {
        "since": since,
        "until": now,
        "tz": chat.tz,
        "step": chat.mmr_step,
        "rows": rows,
        "totals": totals,
        "hero": hero,
        "streak": streak,
        "shared": party.together_summary(named),
        "records": records.compute_records(named)["records"],
        "best_game": daily_best_game(named),
        "first_start": min((g["start"] for g in games), default=None),
        "last_end": max((g["end"] for g in games), default=None),
    }


def build_mmr_series(storage: Storage, chat_id: int, since_ts: Optional[int]) -> dict[str, list[tuple[int, int]]]:
    """Динамика оценки MMR (накопленное ±) по игрокам чата: {имя: [(время, Δ)]}; без игр — игрок пропущен.

    since_ts — граница периода (игры берутся из всей сохранённой истории); None («всё») — вся история.
    """
    chat = storage.get_or_create_chat(chat_id)
    result: dict[str, list[tuple[int, int]]] = {}
    for player in storage.list_players(chat_id):
        start = since_ts if since_ts is not None else 0
        points = stats.mmr_series(storage.get_outcomes(player.id, since_ts=start), chat.mmr_step)
        if points:
            result[player.display_name] = points
    return result


_MATCH_METRICS = (
    "hero_id", "duration", "kills", "deaths", "assists", "party_size", "average_rank",
    "gold_per_min", "xp_per_min", "last_hits", "hero_damage", "tower_damage", "hero_healing", "leaver_status",
)


def _valid_ranked_row(row: dict) -> bool:
    """Не сохранять мусор в SQLite: строка вместо числа испортит все последующие сводки, даже офлайн."""
    return (type(row.get("match_id")) is int and 0 <= row["match_id"] < (1 << 63)
            and type(row.get("start_time")) is int and 0 <= row["start_time"] < (1 << 34)
            and type(row.get("player_slot")) is int and row["player_slot"] in (0, 1, 2, 3, 4, 128, 129, 130, 131, 132)
            and type(row.get("radiant_win")) in (bool, int) and row["radiant_win"] in (0, 1)
            and all(row.get(k) is None or (type(row[k]) is int and 0 <= row[k] < (1 << 32)) for k in _MATCH_METRICS))


def _recent_or_none(client, account_id: int) -> Optional[list[dict]]:
    """Лёгкий путь — оптимизация; при частичном сбое пробуем основной список, но не обходим паузу API."""
    try:
        rows = client.get_recent_matches(account_id)
    except Exception as exc:
        if _provider_down(client):
            raise
        log_network_error(log, f"OpenDota: нет последних матчей {account_id}, сверяю список", exc,
                          health=getattr(client, "health", None))
        return None
    if not isinstance(rows, list):
        return None
    for row in rows:
        if not isinstance(row, dict) or type(row.get("start_time")) is not int or type(row.get("lobby_type")) is not int:
            return None
        if stats.is_ranked_lobby(row["lobby_type"]) and row.get("radiant_win") is not None and not _valid_ranked_row(row):
            return None
    return rows


def _fetch_matches(
    storage: Storage, client: OpenDotaClient, player: Player, now: int, fast: bool = False,
) -> tuple[list[dict], bool, bool]:
    """Сырые матчи для сверки и признаки «сверяли глубоко» и «выгружена вся история».

    Первая загрузка — вся ранкед-история. Дальше — лёгкий список последних матчей (один запрос,
    сразу с GPM/уроном), если он достаёт до нашего последнего матча. Иначе, и раз в DEEP_SYNC_SEC
    для самопроверки, — 200 ранкед-матчей; если и они все новые (бот долго стоял) — вся история.

    Составы команд приходят только со списком матчей. Аккаунту, чья история сохранена до появления составов
    (lineups_ts пуст), всю историю один раз перечитывает фоновое обновление (не команда пользователя: fast).
    """
    recent_fn = getattr(client, "get_recent_matches", None)
    if not storage.has_matches(player.id):
        # Матчей нет (профиль закрыт или ранкед не играл). Всю историю уже спрашивали недавно —
        # хватит лёгкого списка последних игр: полная выгрузка на каждом опросе жгла лимит впустую.
        checked = player.history_ts is not None and 0 <= now - player.history_ts < EMPTY_RECHECK_SEC
        if recent_fn is not None and checked:
            recent = _recent_or_none(client, player.account_id)
            if recent is not None and not any(stats.is_ranked_lobby(m.get("lobby_type")) for m in recent):
                return recent, False, False
        return client.get_matches(player.account_id, limit=HISTORY_LIMIT_FIRST), True, True
    if not fast and player.lineups_ts is None and storage.lineups_synced_ts(player.id) is None:
        return client.get_matches(player.account_id, limit=HISTORY_LIMIT_FIRST), True, True
    last = storage.latest_match_time(player.id)
    deep_due = player.history_ts is None or now - player.history_ts >= DEEP_SYNC_SEC
    if recent_fn is not None and not deep_due:
        recent = _recent_or_none(client, player.account_id)
        times = [m["start_time"] for m in recent or []]
        if times and last is not None and min(times) <= last <= max(times):  # ответ не старее последней сохранённой игры
            return recent, False, False
    raw = client.get_matches(player.account_id, limit=HISTORY_LIMIT_REFRESH)
    times = [m["start_time"] for m in raw if isinstance(m, dict) and type(m.get("start_time")) is int]
    if len(raw) >= HISTORY_LIMIT_REFRESH and last is not None and min(times, default=0) > last:
        return client.get_matches(player.account_id, limit=HISTORY_LIMIT_FIRST), True, True  # разрыв больше 200 игр
    return raw, True, False


class _Flight:
    """Идущее обновление игрока: присоединившиеся вызовы ждут его результат вместо своих запросов."""

    def __init__(self) -> None:
        self.done = threading.Event()
        self.result = 0
        self.error: Optional[BaseException] = None


_flights: dict[tuple, _Flight] = {}
_flights_lock = threading.Lock()


def refresh_player(
    storage: Storage, client: OpenDotaClient, player: Player, now: int,
    stratz: Optional[StratzClient] = None, enrich_cap: int = ENRICH_CAP, fast: bool = False,
) -> int:
    """Подтянуть ранкед-историю и текущий ранг. Вернуть число новых матчей.

    Single-flight: один аккаунт обновляется одним вызовом за раз (опрос игр, команда, тот же игрок в двух
    чатах). Второй вызов не идёт в сеть — ждёт первый не дольше SINGLE_FLIGHT_WAIT и получает его результат
    (или его ошибку); не дождался — берёт БД (0 новых). Сам вызов — _refresh_player_impl.
    """
    key = (storage.db_path, player.account_id)
    with _flights_lock:
        flight = _flights.get(key)
        owner = flight is None
        if owner:
            flight = _flights[key] = _Flight()
    if not owner:
        if not flight.done.wait(SINGLE_FLIGHT_WAIT):
            return 0
        if flight.error is not None:
            raise flight.error
        return flight.result
    try:
        flight.result = _refresh_player_impl(storage, client, player, now, stratz, enrich_cap, fast)
        return flight.result
    except BaseException as exc:
        flight.error = exc
        raise
    finally:
        with _flights_lock:
            _flights.pop(key, None)
        flight.done.set()


def _refresh_player_impl(
    storage: Storage, client: OpenDotaClient, player: Player, now: int,
    stratz: Optional[StratzClient] = None, enrich_cap: int = ENRICH_CAP, fast: bool = False,
) -> int:
    """Подтянуть ранкед-историю и текущий ранг. Вернуть число новых матчей.

    Матчи — главное: сбой профиля или доп. статистики их не блокирует, а «обновлён» (updated_ts)
    ставится только после успешной сверки матчей — иначе кулдаун выдавал бы устаревшие данные за свежие.

    fast=True — путь команды пользователя: у OpenDota берём только матчи (и ранг, если были новые
    игры) — один-два запроса на игрока; позиции Stratz — одной пачкой. Медленное (пинок OpenDota,
    средние/линии, детали матчей) помечается и доделывается в finish_refresh фоном, уже после ответа.
    """
    if _provider_down(client):
        # OpenDota лежит: сверки матчей не было, «обновлён» не ставим. Позиции Stratz для уже сохранённых матчей — можно.
        if stratz is not None:
            _enrich_from_stratz(storage, stratz, player, now)
        return 0

    if not fast:
        # Пнуть OpenDota перечитать историю — свежие игры доедут быстрее (best-effort). Игрок в сессии
        # (играл в последние ACTIVE_WINDOW) получает пинок на каждом опросе: следующая игра вот-вот закончится.
        last = storage.latest_match_time(player.id)
        try:
            if last is not None and 0 <= now - last < ACTIVE_WINDOW:
                client.refresh(player.account_id, hot=True)
            else:
                client.refresh(player.account_id)
        except Exception:
            pass

    # Храним ВСЮ ранкед-историю (для героев/позиций/матчей за любой период). Окно «с момента
    # добавления» применяется только в лидерборде (build_player_summary).
    raw_matches, deep, full = _fetch_matches(storage, client, player, now, fast)
    fresh = []
    incomplete = False
    for row in raw_matches:
        if not isinstance(row, dict) or type(row.get("lobby_type")) is not int:
            incomplete = True
            continue
        if not stats.is_ranked_lobby(row["lobby_type"]) or row.get("radiant_win") is None:
            continue  # игра ещё не закончилась или не ранкед
        if not _valid_ranked_row(row):
            incomplete = True
            continue
        fresh.append(_normalize(row))
    inserted = storage.add_matches(player.id, fresh)
    if incomplete:
        # Валидные матчи сохраняем, но дату успешной сверки не сдвигаем: на следующем опросе нужна повторная попытка.
        raise ProviderUnavailable("OpenDota: неполная история матчей")
    storage.touch_player(player.id, now, deep=deep)
    if full:  # вся история пришла списком матчей — вместе с составами команд; повторять выгрузку не нужно
        storage.mark_lineups_synced(player.id, now)

    # Ранг меняется только после игр: без новых матчей перечитываем профиль изредка
    # (его же раз в полчаса обновляет проверка Steam-профилей).
    if inserted or player.profile_ts is None or now - player.profile_ts >= PROFILE_TTL:
        try:
            profile = client.get_profile(player.account_id)
            if profile is not None:
                _store_profile(storage, player, profile, now)
        except Exception as exc:
            log_network_error(log, f"Не удалось получить профиль игрока {player.account_id}", exc,
                              health=getattr(client, "health", None))

    if not fast and enrich_cap > 0:
        # Свежесыгранные матчи обогащаем сразу; без новых игр это разбор старого бэклога — он ждёт, если лимит на исходе.
        _enrich_from_opendota(storage, client, player, enrich_cap, _enrich_since(now, client=client), background=not inserted)

    if stratz is not None:
        _enrich_from_stratz(storage, stratz, player, now)

    return inserted


_counts_for_mmr = stats.counts_after  # прежнее имя: матч влияет на оценку MMR, если закончился после её задания


SUMMARY_CACHE_LIMIT = 256
_SUMMARIES: "OrderedDict[tuple, PlayerSummary]" = OrderedDict()  # сводки игроков (B3): общий для потоков, под _SUMMARIES_LOCK
_SUMMARIES_LOCK = threading.Lock()


def build_player_summary(storage: Storage, chat: Chat, player: Player, now: int) -> PlayerSummary:
    """Сводка игрока. Кэшируется по версии его данных, всем полям игрока, шагу/поясу чата и локальной дате:
    `now` влияет только на границу «сегодня». Результат общий — менять его нельзя."""
    day_start = stats.local_day_start(now, chat.tz)
    key = (storage.db_path, storage.player_data_ver(player.id), astuple(player), chat.mmr_step, chat.tz, day_start)
    with _SUMMARIES_LOCK:
        cached = _SUMMARIES.get(key)
        if cached is not None:
            _SUMMARIES.move_to_end(key)
            return cached
    summary = _build_player_summary(storage, chat, player, now)
    with _SUMMARIES_LOCK:
        _SUMMARIES[key] = summary
        while len(_SUMMARIES) > SUMMARY_CACHE_LIMIT:
            _SUMMARIES.popitem(last=False)
    return summary


def _build_player_summary(storage: Storage, chat: Chat, player: Player, now: int) -> PlayerSummary:
    step = chat.mmr_step

    all_matches = storage.get_matches(player.id)  # вся ранкед-история; MMR-оценка — от якоря ниже
    # Матчи отсортированы по start_time: окна — срезы той же выборки, без лишних запросов к БД.
    # Оценка MMR — по журналу заданий MMR: «старт», заработанное игрой и правки /setmmr считаются раздельно.
    ledger = stats.mmr_ledger(all_matches, storage.get_anchors(player.id), step, player.anchor_ts)
    day_start = stats.local_day_start(now, chat.tz)
    today_matches = [m for m in all_matches if m["start_time"] >= day_start]

    agg_all = stats.aggregate(all_matches)
    agg_today = stats.aggregate(today_matches)

    mmr_delta, current_mmr = ledger["earned"], ledger["current"]
    delta_today = stats.mmr_delta(today_matches, step)

    streak_type, streak_len = stats.current_streak(all_matches)
    top = stats.top_heroes(all_matches, k=3)
    duration = stats.duration_stats(all_matches)
    split = stats.solo_party_split(all_matches)
    best_hour, worst_hour = _best_worst_hour(stats.winrate_by_hour(all_matches, chat.tz))

    enriched = [m for m in all_matches if m.get("perf_score") is not None]
    avg_perf = sum(m["perf_score"] for m in enriched) / len(enriched) if enriched else None

    def _mean_field(field: str) -> Optional[float]:
        values = [m[field] for m in all_matches if m.get(field) is not None]
        return sum(values) / len(values) if values else None

    bench_list = []
    for match in all_matches:
        raw = match.get("bench_json")
        if raw:
            try:
                bench_list.append(json.loads(raw))
            except (ValueError, TypeError):
                pass
    skill = stats.aggregate_skill(bench_list)
    avg_last_hits_window = _mean_field("last_hits")
    avg_hero_healing_window = _mean_field("hero_healing")
    role_style = stats.infer_role_style(avg_last_hits_window, avg_hero_healing_window)

    by_position = stats.role_stats(all_matches)
    main_position = None
    if by_position:
        main = max(by_position, key=lambda r: (r["games"], -r["position"]))
        main_position = (main["position"], main["games"], sum(r["games"] for r in by_position))

    lobby_ranks = [m["average_rank"] for m in all_matches if m.get("average_rank")]
    lobby_rank = median_rank_tier(lobby_ranks)
    wins_losses = stats.wins_losses_split(all_matches)
    pool = stats.hero_pool(all_matches)

    return PlayerSummary(
        display_name=player.display_name,
        steam_name=player.steam_name,
        account_id=player.account_id,
        rank=rank_label(player.last_rank_tier, player.last_leaderboard_rank),
        rank_emoji=rank_emoji(player.last_rank_tier),
        anchor_mmr=ledger["start"],
        current_mmr=current_mmr,
        mmr_delta=mmr_delta,
        games_total=agg_all.games,
        wins_total=agg_all.wins,
        losses_total=agg_all.losses,
        winrate=agg_all.winrate,
        kda_ratio=agg_all.kda_ratio,
        avg_kills=agg_all.avg_kills,
        avg_deaths=agg_all.avg_deaths,
        avg_assists=agg_all.avg_assists,
        games_today=agg_today.games,
        wins_today=agg_today.wins,
        losses_today=agg_today.losses,
        delta_today=delta_today,
        sum_kills=agg_all.sum_kills,
        sum_deaths=agg_all.sum_deaths,
        sum_assists=agg_all.sum_assists,
        streak_type=streak_type,
        streak_len=streak_len,
        top_heroes=top,
        avg_duration_min=duration["avg_minutes"],
        max_duration_min=duration["max_minutes"],
        solo=split["solo"],
        party=split["party"],
        party_unknown=split["unknown"],
        best_hour=best_hour,
        worst_hour=worst_hour,
        recent_form=stats.recent_form(all_matches, 5),
        form_long=stats.recent_form(all_matches, 10),
        rank_tier=player.last_rank_tier,
        avatar=player.steam_avatar,
        last_game=stats.last_game(all_matches),
        longest_win_streak=stats.longest_win_streak(all_matches),
        avg_perf=avg_perf,
        enriched_games=len(enriched),
        detail_games=sum(1 for m in all_matches if m.get("gpm") is not None),
        damage_games=sum(1 for m in all_matches if m.get("hero_damage") is not None),
        net_worth_games=sum(1 for m in all_matches if m.get("net_worth") is not None),
        recent_games=stats.recent_games(all_matches, step),
        avg_gpm_window=_mean_field("gpm"),
        avg_hero_damage_window=_mean_field("hero_damage"),
        avg_net_worth_window=_mean_field("net_worth"),
        avg_last_hits_window=avg_last_hits_window,
        avg_hero_healing_window=avg_hero_healing_window,
        skill=skill,
        role_style=role_style,
        main_position=main_position,
        lobby_rank=lobby_rank,
        hero_pool=pool,
        wins_losses=wins_losses,
        history_closed=player.fh_unavailable,
        anchor_games=ledger["games"],
        mmr_corrections=ledger["corrections"],
        mmr_log=ledger["entries"],
        mmr_drift=mmr_rank_mismatch(current_mmr, player.last_rank_tier),
    )


def set_player_mmr(storage: Storage, chat_id: int, player: Player, mmr: int, now: int) -> tuple:
    """Задать MMR игрока (запись в журнал правок). Вернуть сводки до и после — по ним видно расхождение с оценкой."""
    chat = storage.get_or_create_chat(chat_id)
    before = build_player_summary(storage, chat, player, now)
    storage.set_player_anchor(player.id, mmr, now)
    fresh = storage.get_player_by_id(player.id) or player
    return before, build_player_summary(storage, chat, fresh, now)


def refresh_chat(
    storage: Storage, client: OpenDotaClient, chat_id: int, now: int,
    stratz: Optional[StratzClient] = None, players: Optional[list[Player]] = None,
    fast: bool = False, max_age: Optional[int] = None,
) -> list[Player]:
    """Обновить устаревших игроков чата (параллельно) и вернуть актуальный список игроков.

    Без сборки сводок — этого достаточно, когда нужны только свежие матчи (например, для графика).
    fast=True — матчи, ранг и позиции Stratz (быстрый ответ на команду); остальное догоняет finish_refresh.
    max_age — «свежее» не обновляем (по умолчанию REFRESH_COOLDOWN; команды передают FRESH_ENOUGH).
    """
    players = players if players is not None else storage.list_players(chat_id)
    if _provider_down(client):  # OpenDota лежит — отвечаем из БД, не создавая пул потоков и не ловя таймауты
        return players
    # Кулдаун: если обновляли недавно — берём кэш из БД, не дёргаем OpenDota (скорость).
    age = REFRESH_COOLDOWN if max_age is None else max_age
    stale = [p for p in players if p.updated_ts is None or (now - p.updated_ts) >= age]
    if not stale:
        return players

    def _refresh_safe(player: Player) -> None:
        try:
            refresh_player(storage, client, player, now, stratz=stratz, fast=fast)
        except Exception as exc:  # ошибка по одному игроку не должна рушить весь чат
            log_network_error(log, f"Не удалось обновить игрока {player.display_name} (id {player.account_id}), беру кэш",
                              exc, health=getattr(client, "health", None))

    if len(stale) > 1:  # игроки независимы: сетевые ожидания перекрываются
        with ThreadPoolExecutor(max_workers=min(REFRESH_WORKERS, len(stale))) as pool:
            list(pool.map(_refresh_safe, stale))
    else:
        _refresh_safe(stale[0])
    fresh = {p.account_id: p for p in storage.list_players(chat_id)}  # точная перечитка по account_id
    return [fresh.get(p.account_id, p) for p in players]


def build_leaderboard(
    storage: Storage,
    client: OpenDotaClient,
    chat_id: int,
    now: int,
    refresh: bool = True,
    stratz: Optional[StratzClient] = None,
    fast: bool = False,
) -> list[PlayerSummary]:
    chat = storage.get_or_create_chat(chat_id)
    players = storage.list_players(chat_id)

    if refresh:
        players = refresh_chat(storage, client, chat_id, now, stratz, players, fast)

    summaries = [build_player_summary(storage, chat, player, now) for player in players]

    # По убыванию текущего MMR; игроки без оценки MMR — в конце.
    summaries.sort(key=lambda s: (s.current_mmr is not None, s.current_mmr or 0), reverse=True)
    return summaries


def build_period_leaderboard(storage: Storage, chat_id: int, since_ts: Optional[int]) -> list[dict]:
    """Итоги игроков чата за период (из кэша БД): игры, победы, оценка MMR-дельты, KDA.

    Сначала те, кто играл (по дельте, затем по числу игр); без игр — в конце.
    """
    chat = storage.get_or_create_chat(chat_id)
    rows: list[dict] = []
    for player in storage.list_players(chat_id):
        matches = storage.get_matches(player.id, since_ts=since_ts)
        agg = stats.aggregate(matches)
        rows.append({
            "name": player.display_name,
            "games": agg.games,
            "wins": agg.wins,
            "losses": agg.losses,
            "delta": stats.mmr_delta(matches, chat.mmr_step),
            "winrate": agg.winrate,
            "kda": agg.kda_ratio,
        })
    rows.sort(key=lambda r: (r["games"] > 0, r["delta"], r["games"]), reverse=True)
    return rows


def build_match_view(
    storage: Storage, chat_id: int, name: Optional[str], match_id: Optional[int]
) -> Optional[dict]:
    """Данные для карточки матча из кэша БД.

    name/match_id опциональны: без имени берём игрока с самым свежим матчем (в чате),
    без match_id — его последний матч.
    """
    if name:
        target = storage.get_player(chat_id, name)
        if target is None:
            return None
        candidates = [target]
    else:
        candidates = storage.list_players(chat_id)

    by_id = {player.id: player for player in candidates}
    row = storage.get_latest_match(list(by_id), match_id)  # один запрос вместо выгрузки всей истории
    if row is None:
        return None
    return {"player": by_id[row["player_id"]], "match": row}


def build_player_heroes(
    storage: Storage, chat_id: int, name: str, since_ts: Optional[int]
) -> Optional[tuple[Player, list[dict]]]:
    player = storage.get_player(chat_id, name)
    if player is None:
        return None
    return player, stats.hero_stats(storage.get_matches(player.id), since_ts=since_ts)


def build_player_roles(
    storage: Storage, chat_id: int, name: str, since_ts: Optional[int]
) -> Optional[tuple[Player, list[dict]]]:
    player = storage.get_player(chat_id, name)
    if player is None:
        return None
    return player, stats.role_stats(storage.get_matches(player.id), since_ts=since_ts)


def build_hero_view(
    storage: Storage, chat_id: int, hero_id: int, since_ts: Optional[int]
) -> list[tuple[Player, dict]]:
    """Кто из пати играл на герое: [(игрок, статистика)] по убыванию числа игр."""
    entries = []
    for player in storage.list_players(chat_id):
        rows = stats.hero_stats(storage.get_matches(player.id), since_ts=since_ts, hero_id=hero_id)
        if rows:
            entries.append((player, rows[0]))
    entries.sort(key=lambda e: (e[1]["games"], e[1]["winrate"]), reverse=True)
    return entries


def build_hero_item_timings(storage: Storage, chat_id: int, hero_id: int, since_ts: Optional[int]) -> list[dict]:
    """Средние тайминги предметов пати на герое по сохранённым билдам (stats.item_timings). Нет билдов — пусто."""
    builds: list[dict] = []
    for player in storage.list_players(chat_id):
        matches = [m for m in storage.get_matches(player.id, since_ts=since_ts) if m.get("hero_id") == hero_id]
        try:
            builds.extend(storage.get_builds(player.account_id, [m["match_id"] for m in matches]).values())
        except Exception:
            log.debug("Билды героя %s не прочитаны", hero_id, exc_info=True)
    return stats.item_timings(builds)


def build_matchups(
    storage: Storage, chat_id: int, name: Optional[str], since_ts: Optional[int], min_games: Optional[int] = None,
) -> Optional[tuple[Optional[str], dict]]:
    """Соперники и союзники по героям (из кэша БД): игрока `name` или, без имени, всей пати.

    → (ник игрока | None для пати, отчёт matchups.player_matchups / party_matchups); None — игрока с таким ником нет.
    """
    from mmrbot import matchups

    kwargs = {} if min_games is None else {"min_games": min_games}
    if name:
        player = storage.get_player(chat_id, name)
        if player is None:
            return None
        report = matchups.player_matchups(
            storage.get_matches(player.id, since_ts=since_ts), storage.get_lineups(player.id, since_ts), **kwargs)
        return player.display_name, report
    named, lineups = [], {}
    for player in storage.list_players(chat_id):
        named.append((player.display_name, storage.get_matches(player.id, since_ts=since_ts)))
        lineups.update(storage.get_lineups(player.id, since_ts))
    return None, matchups.party_matchups(named, lineups, **kwargs)


def median_rank_tier(tiers: list[int]) -> Optional[int]:
    """Медиана rank_tier, всегда существующее значение набора (среднее 45 и 52 дало бы невозможный «Archon 8»)."""
    return statistics.median_low(tiers) if tiers else None


def _best_worst_hour(by_hour: dict, min_games: int = 3):
    """Из {час: (игр, побед)} выбрать лучший/худший час (по винрейту, порог по играм).

    Нужны минимум два часа с разным винрейтом: иначе один и тот же час был бы и лучшим, и худшим.
    """
    qualified = [(hour, wins / games, games) for hour, (games, wins) in by_hour.items() if games >= min_games]
    if len(qualified) < 2:
        return (None, None)
    best = max(qualified, key=lambda x: x[1])
    worst = min(qualified, key=lambda x: x[1])
    if best[1] == worst[1]:
        return (None, None)
    return ((best[0], best[1]), (worst[0], worst[1]))


# Метрики для сравнения игроков внутри чата (все — «выше = лучше»).
MIN_COMPARE_GAMES = 5  # перф/GPM сравниваем, только если они посчитаны хотя бы по стольким играм (иначе это шум)

_COMPARE_METRICS = {
    "perf": lambda s: s.avg_perf if s.enriched_games >= MIN_COMPARE_GAMES else None,
    "winrate": lambda s: s.winrate if s.games_total else None,
    "kda": lambda s: s.kda_ratio if s.games_total else None,
    "gpm": lambda s: s.avg_gpm_window if s.detail_games >= MIN_COMPARE_GAMES else None,
}


def build_chat_comparison(summaries: list[PlayerSummary]) -> dict:
    """Ранги игроков внутри чата по метрикам + композитная «сила в чате».

    Для каждой метрики ранжируем (1 = лучший). power = среднее нормированной позиции
    (1=лучший…0=худший) по метрикам, где значение есть. power_rank — итоговое место.
    """
    players: dict = {s.display_name: {"ranks": {}, "leads": [], "_pos": []} for s in summaries}
    averages: dict = {}

    for key, getter in _COMPARE_METRICS.items():
        valued = [(s.display_name, getter(s)) for s in summaries if getter(s) is not None]
        present = [value for _, value in valued]
        averages[key] = sum(present) / len(present) if present else None
        ordered = sorted(valued, key=lambda kv: kv[1], reverse=True)
        n = len(ordered)
        for rank, (name, _value) in enumerate(ordered, start=1):
            players[name]["ranks"][key] = rank
            if rank == 1 and n > 1:
                players[name]["leads"].append(key)
            players[name]["_pos"].append((n - rank) / (n - 1) if n > 1 else 1.0)

    ranking = []
    for name, data in players.items():
        positions = data.pop("_pos")
        data["power"] = sum(positions) / len(positions) if positions else None
        ranking.append((name, data["power"]))
    ranking.sort(key=lambda kv: (kv[1] is not None, kv[1] or 0), reverse=True)
    for rank, (name, _power) in enumerate(ranking, start=1):
        players[name]["power_rank"] = rank

    return {"size": len(summaries), "players": players, "averages": averages}


def build_together(storage: Storage, chat_id: int) -> dict:
    """Статистика совместной игры пати (пакет B)."""
    players = storage.list_players(chat_id)
    named_matches = [(p.display_name, storage.get_match_sides(p.id)) for p in players]  # стороны и исходы — этого достаточно
    return {
        "player_count": len(players),
        "summary": party.together_summary(named_matches),
        "duo": party.best_duo(named_matches),
        "players": [{"name": p.display_name, "avatar": p.steam_avatar} for p in players],
        "pairs": party.pair_stats(named_matches),
    }


def persist_builds(storage, match_id, rows: list) -> None:
    """Сохранить билды игроков (строки с account_id и items) в БД. Best-effort: сбой БД не ломает показ."""
    if storage is None:
        return
    for row in rows or []:
        if _identified(row) and row.get("items"):
            try:
                storage.save_build(row["account_id"], match_id, row)
            except Exception:
                log.debug("Билд матча %s не сохранён", match_id, exc_info=True)


def restore_builds(storage, match_id, rows: list) -> None:
    """Добить строки сохранённым билдом: пустые времена берём из БД, строку без предметов — целиком.

    Билд с другими предметами не трогаем: чужие времена были бы ложью. Best-effort, как и сохранение.
    """
    if storage is None:
        return
    for row in rows or []:
        if not _identified(row):
            continue
        try:
            saved = storage.get_builds(row["account_id"], [match_id]).get(match_id)
        except Exception:
            log.debug("Билд матча %s не прочитан", match_id, exc_info=True)
            continue
        if not saved or (row.get("items") and row["items"] != saved.get("items")):
            continue
        fill_build_gaps(row, saved)
