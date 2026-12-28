"""GeoGuessr СПб: конфигурация Flask, миграции и HTTP API."""
import gzip
import hmac
import logging
import os
import secrets
import sqlite3
import time
import unicodedata
from datetime import timedelta, timezone
from functools import cache

from flask import (Flask, g, render_template, jsonify, request, session,
                   send_file, send_from_directory, url_for)
from flask.logging import default_handler
from itsdangerous import BadData, URLSafeTimedSerializer
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.exceptions import BadRequest, HTTPException
from dotenv import load_dotenv
from flask_migrate import Migrate, upgrade as _alembic_upgrade, stamp as _alembic_stamp
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from alembic.script import ScriptDirectory
from sqlalchemy import event, text
from sqlalchemy.exc import SQLAlchemyError

from models import (db, GameSession, GameRound, VerifiedPoint, utcnow,
                    CURRENT_PANORAMA_RULES_VERSION)
from game_logic import (
    ROUNDS_PER_GAME, MAX_SCORE_PER_ROUND,
    MAX_SKIPS_PER_SEARCH_BATCH, MAX_ACTUAL_POINT_DRIFT_KM,
    KNOWN_PANORAMA_DRIFT_KM, MIN_ROUND_LOCATION_DISTANCE_KM,
    TIME_LIMIT_GRACE_SECONDS, DIFFICULTY_SETTINGS,
    difficulty_name, haversine_distance,
    calculate_score, parse_coords, parse_time_limit,
)
from pool import (choose_round_candidates, add_verified_point, is_pool_point,
                  mark_point_failed)
from daily import (DAILY_DIFFICULTY, MSK, today_msk, get_or_create_daily, daily_points,
                   lock_daily, replace_daily_point, check_daily_target)
from stats import difficulty_percentile
from halloween import halloween_active
from districts import (
    DISTRICTS_GEOJSON_PATH, DISTRICT_IDS, DISTRICT_NAMES, DistrictDataError, district_map,
    district_name, district_svg_paths, is_valid_district_id, point_in_city, point_in_district,
)

# Загружаем переменные окружения из .env
load_dotenv()


def _env_bool(name, default=False):
    return os.environ.get(name, str(default)).strip().lower() in ('1', 'true', 'yes', 'on')


# Без настройки Flask вне debug пропускает только WARNING+, и INFO-события
# («Игра начата», удаление точек пула) терялись. Приложение и модули пишут
# через один корневой handler (в journald под gunicorn).
logging.basicConfig(
    level=os.environ.get('LOG_LEVEL', 'INFO').upper(),
    format='%(levelname)s %(name)s: %(message)s',
)

app = Flask(__name__)
app.logger.removeHandler(default_handler)  # иначе каждая строка печаталась бы дважды
# game_id в cookie — последовательное число, поэтому известный ключ подписи
# позволил бы подделать cookie и играть за другого игрока. Без настоящего
# ключа стартует только локальная отладка — со случайным ключом на процесс.
_PLACEHOLDER_SECRET_KEYS = {'', 'your-secret-key-here', 'dev-secret-key-change-in-production'}
SECRET_KEY = os.environ.get('SECRET_KEY', '')
if SECRET_KEY.strip() in _PLACEHOLDER_SECRET_KEYS:
    if not _env_bool('FLASK_DEBUG'):
        raise RuntimeError('SECRET_KEY не задан: укажите случайный ключ в .env')
    SECRET_KEY = secrets.token_hex(32)
app.config['SECRET_KEY'] = SECRET_KEY
# Отдельная область подписи. Токен доступа к одной партии нельзя использовать
# как cookie Flask или как публичную ссылку-вызов (и наоборот).
game_tokens = URLSafeTimedSerializer(SECRET_KEY, salt='game-tab-v1')
# Брендинг переключается независимо от debug-режима: dev-сайт получает
# экспериментальные иконки только при явном FAVICON_VARIANT=dev. Любое другое
# значение безопасно оставляет production-набор.
app.config['FAVICON_VARIANT'] = (
    'dev' if os.environ.get('FAVICON_VARIANT', '').strip().lower() == 'dev' else 'prod'
)
# URI базы можно переопределить через DATABASE_URL (12-factor): удобно для
# тестов (отдельная/временная БД) и для смены СУБД, не трогая код.
# По умолчанию — sqlite-файл в папке instance/.
database_uri = os.environ.get('DATABASE_URL', 'sqlite:///geoguessr_spb.db')
app.config['SQLALCHEMY_DATABASE_URI'] = database_uri
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
# Два gunicorn worker'а могут почти одновременно фиксировать догадку,
# метрику и новую точку пула. SQLite ждёт освобождения writer lock вместо
# мгновенного OperationalError; pool_pre_ping полезен и при внешней СУБД.
app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {'pool_pre_ping': True}
if database_uri.startswith('sqlite:'):
    app.config['SQLALCHEMY_ENGINE_OPTIONS']['connect_args'] = {'timeout': 15}
# Фронтенд — ES-модули: импорты не имеют query-версии, поэтому статика
# отдаётся с ревалидацией кэша (условные запросы → дешёвые 304)
app.config['SEND_FILE_MAX_AGE_DEFAULT'] = 0
# Gunicorn workers живут дольше файлов между pull и restart. Без проверки
# mtime один worker мог отдавать закэшированный старый HTML уже с новой
# версией CSS/JS, взятой context processor с диска.
app.config['TEMPLATES_AUTO_RELOAD'] = True
# Все запросы API — короткие JSON; большее тело отклоняется до разбора.
app.config['MAX_CONTENT_LENGTH'] = 16 * 1024

# Безопасность cookie сессии.
# На проде (HTTPS) держим Secure=True; для локальной разработки можно
# выставить SESSION_COOKIE_SECURE=false в .env, иначе cookie не установится по http.
app.config.update(
    SESSION_COOKIE_SECURE=_env_bool('SESSION_COOKIE_SECURE', True),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE='Lax',
)

# Приложение работает за обратным прокси (Apache) — доверяем одному прокси,
# чтобы корректно видеть схему (https) и реальный IP клиента.
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

# API ключ Яндекс Карт (для JS API на странице)
YANDEX_MAPS_API_KEY = os.environ.get('YANDEX_MAPS_API_KEY', '')
# Ключ модератора пула точек (страница /admin). Не задан — админка выключена.
ADMIN_KEY = os.environ.get('ADMIN_KEY', '')
# Номер счётчика Яндекс Метрики; не задан — аналитика выключена.
METRIKA_ID = os.environ.get('METRIKA_ID', '')
# Сезонный режим «Ночь Медного всадника»: on/off, иначе по календарю.
HALLOWEEN_MODE = os.environ.get('HALLOWEEN_MODE', '')

db.init_app(app)
MIGRATIONS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'migrations')
migrate = Migrate(app, db, directory=MIGRATIONS_DIR)
# Ревизия схемы, которую ожидает код этого процесса: миграции читаются при
# импорте вместе с кодом, а не позже, когда deploy уже обновил файлы на диске.
CODE_SCHEMA_REVISION = ScriptDirectory(MIGRATIONS_DIR).get_current_head()


if database_uri.startswith('sqlite:'):
    with app.app_context():
        @event.listens_for(db.engine, 'connect')
        def _configure_sqlite(dbapi_connection, _connection_record):
            """WAL позволяет чтениям не ждать записи; NORMAL безопасен с WAL."""
            if not isinstance(dbapi_connection, sqlite3.Connection):
                return
            cursor = dbapi_connection.cursor()
            try:
                cursor.execute('PRAGMA foreign_keys=ON')
                cursor.execute('PRAGMA busy_timeout=15000')
                cursor.execute('PRAGMA journal_mode=WAL')
                cursor.execute('PRAGMA synchronous=NORMAL')
            finally:
                cursor.close()

# Rate limiting: in-memory (на процесс). Защищает от забивания лидерборда
# мусорными сессиями и от скриптового перебора, а не от распределённых атак.
limiter = Limiter(
    get_remote_address,
    app=app,
    storage_uri='memory://',
    default_limits=[],
    enabled=_env_bool('RATELIMIT_ENABLED', True),
)

# Ревизия, соответствующая схеме последней версии до перехода на Alembic
# (создавалась через db.create_all()).
BASELINE_REVISION = '5f7875fb0c81'


def _run_migrations():
    """Привести БД к актуальной схеме через Alembic.

    Три сценария:
      * пустая БД — миграции создают всё с нуля;
      * БД времён db.create_all() (без alembic_version) — помечаем её нулевой
        ревизией и накатываем остальное;
      * БД уже под Alembic — обычный upgrade (no-op, если она актуальна).
    """
    from sqlalchemy import inspect
    inspector = inspect(db.engine)
    tables = inspector.get_table_names()
    if 'game_sessions' in tables and 'alembic_version' not in tables:
        _alembic_stamp(revision=BASELINE_REVISION)
        app.logger.info('БД без Alembic: помечена ревизией %s', BASELINE_REVISION)
    _alembic_upgrade()


# Автоматически догоняем схему при старте. При multi-worker запуске gunicorn
# используйте --preload либо выключите (AUTO_MIGRATE=false) и запускайте
# `flask db upgrade` отдельным шагом деплоя.
if _env_bool('AUTO_MIGRATE', True):
    with app.app_context():
        _run_migrations()


# --------------------------------------------------------------------------
# Помощники роутов
# --------------------------------------------------------------------------

def _aware_utc(dt):
    """SQLite возвращает naive datetime — считаем, что это UTC."""
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


def _msk_date(dt):
    """Дата для игрока — по Москве: игра в 01:30 МСК относится к новому дню."""
    return _aware_utc(dt).astimezone(MSK).strftime('%d.%m.%Y') if dt else None


# Равный счёт: выше тот, кто набрал его раньше; id делает порядок полным.
LEADERBOARD_ORDER = (
    GameSession.total_score.desc(), GameSession.completed_at.asc(), GameSession.id.asc(),
)


DISTRICT_MODE = 'district'
CITY_MODE = 'hard'


def _territory_payload(difficulty, district_id=None):
    """Единообразно сериализовать территорию игры в API."""
    selected_name = district_name(district_id) if difficulty == DISTRICT_MODE else None
    return {
        'difficulty': difficulty,
        # Старые клиенты уже показывают difficulty_name.
        'difficulty_name': selected_name or difficulty_name(difficulty),
        'district_id': district_id if difficulty == DISTRICT_MODE else None,
        'district_name': selected_name,
    }


def _parse_requested_territory(data):
    """Валидировать tagged union (difficulty, district_id).

    Неизвестный legacy difficulty по-прежнему нормализуется в medium,
    но district mode никогда не получает молчаливый fallback в другой режим.
    """
    difficulty = data.get('difficulty', 'medium')
    if not isinstance(difficulty, str):
        raise BadRequest('difficulty должен быть строкой')
    district_id = data.get('district_id')
    if district_id not in (None, ''):
        district_id = str(district_id).strip()
    else:
        district_id = None

    if difficulty == DISTRICT_MODE:
        if not is_valid_district_id(district_id):
            return None, None, (jsonify({'error': 'Неизвестный административный район'}), 400)
        # Повреждённый/неполный dataset должен дать явную 503,
        # а не стартовать игру из случайно уцелевших точек пула.
        district_map()
        return difficulty, district_id, None

    if district_id is not None:
        return None, None, (jsonify({
            'error': 'district_id допустим только для режима district'
        }), 400)
    if difficulty not in DIFFICULTY_SETTINGS:
        difficulty = 'medium'
    return difficulty, None, None


def _current_game(*, lock=False, regular=False):
    """Токен выбирает игру вкладки. Без него прежние клиенты играют в последнюю."""
    daily = session.get('daily_game', {})
    if 'tab_game_id' in g:
        game_id = g.tab_game_id
    elif not regular and daily.get('active'):
        game_id = daily['game_id']
    else:
        game_id = session.get('game_id')
    if not game_id:
        return None
    if lock:
        # Блокируем запись ДО чтения состояния раунда. SELECT FOR UPDATE
        # игнорируется SQLite; no-op UPDATE берёт writer lock там и row lock
        # в PostgreSQL. Lock живёт до commit/rollback текущего запроса, поэтому
        # guess/skip/ready разных workers не работают с одним старым снимком.
        db.session.execute(
            db.update(GameSession).where(GameSession.id == game_id)
            .values(current_round=GameSession.current_round)
            .execution_options(synchronize_session=False)
        )
    return db.session.get(GameSession, game_id)


def _requires_spatial_validation(game):
    """Нужен ли authoritative PIP preflight перед показом панорамы.

    Версия закреплена за всей игрой: старый hard мог уже показать панораму
    за новой границей, хотя его исходная точка находится внутри города.
    Challenge наследует правила автора. Район всегда проверяется точно.
    """
    if game.difficulty == DISTRICT_MODE:
        return True
    return (game.difficulty == CITY_MODE
            and game.panorama_rules_version >= 1)


def _load_active_round():
    """Игра и строка её текущего раунда, либо (None, None, ответ-ошибка)."""
    game = _current_game()
    if game is None:
        return None, None, (jsonify({'error': 'Игра не начата'}), 400)

    if game.completed_at is not None or (game.current_round or 0) >= ROUNDS_PER_GAME:
        return None, None, (jsonify({'error': 'Игра завершена', 'game_over': True}), 400)

    rnd = GameRound.query.filter_by(
        session_id=game.id, round_number=(game.current_round or 0) + 1
    ).first()
    if rnd is None or rnd.gen_latitude is None:
        return None, None, (jsonify({'error': 'Игра не начата'}), 400)

    return game, rnd, None


def _remaining_ms(deadline):
    return max(0, int((deadline - utcnow()).total_seconds() * 1000))


def _round_timer(game, rnd):
    if not game.time_limit or rnd.started_at is None:
        return {}
    deadline = _aware_utc(rnd.started_at) + timedelta(seconds=game.time_limit)
    return {'remaining_ms': _remaining_ms(deadline)}


def _location_payload(game, rnd):
    """Публичные данные точки, достаточные клиенту для поиска панорамы."""
    payload = {
        'round_id': rnd.id,
        'round': rnd.round_number,
        'total_rounds': ROUNDS_PER_GAME,
        'time_limit': game.time_limit,
        'no_move': bool(game.no_move),
        'latitude': rnd.gen_latitude,
        'longitude': rnd.gen_longitude,
        'source': rnd.location_source or 'legacy',
        'max_panorama_drift_km': (KNOWN_PANORAMA_DRIFT_KM if _has_known_panorama(rnd)
                                  else MAX_ACTUAL_POINT_DRIFT_KM),
        # Версия кандидата внутри того же round_id. Нужна, чтобы безопасно
        # повторить skip после потерянного HTTP-ответа, не перескочив ещё раз.
        'location_version': rnd.skips or 0,
        'search_batch': rnd.search_batch,
        # Абсолютная граница текущей серии; skips при её продлении не сбрасываем.
        'max_location_skips': rnd.search_batch * MAX_SKIPS_PER_SEARCH_BATCH,
        'requires_spatial_validation': _requires_spatial_validation(game),
    }
    if game.difficulty == DISTRICT_MODE:
        payload['district_id'] = game.district_id
    if game.daily_date is not None:
        payload['daily'] = True
        payload['daily_unranked'] = game.daily_unranked
    payload.update(_round_timer(game, rnd))
    return payload


def _game_summary(game):
    """Данные стартового экрана без токена, имени и координат панорамы."""
    return {
        'game_id': game.id,
        'total_rounds': ROUNDS_PER_GAME,
        'total_score': game.total_score or 0,
        'time_limit': game.time_limit,
        'no_move': bool(game.no_move),
        'daily': game.daily_date is not None,
        **_territory_payload(game.difficulty, game.district_id),
    }


def _resume_preview():
    """Зелёная кнопка продолжает только обычную партию, в том числе со старой cookie."""
    game_id = session.get('game_id')
    if not game_id:
        return None
    row = db.session.query(GameSession, GameRound).join(
        GameRound, (GameRound.session_id == GameSession.id) &
        (GameRound.round_number == GameSession.current_round + 1),
    ).filter(
        GameSession.id == game_id, GameSession.completed_at.is_(None),
        GameSession.daily_date.is_(None),
        GameRound.round_number.between(1, ROUNDS_PER_GAME),
        GameRound.answered_at.is_(None),
        GameRound.gen_latitude.between(-90, 90), GameRound.gen_longitude.between(-180, 180),
    ).first()
    if not row:
        return None
    game, rnd = row
    if game.difficulty == DISTRICT_MODE:
        if not is_valid_district_id(game.district_id):
            return None
    elif game.difficulty not in DIFFICULTY_SETTINGS:
        return None
    location = {'round': rnd.round_number}
    if game.time_limit:
        # Сопоставляем с локальным отсчётом вкладки, даже если /ready не дошёл.
        location.update(round_id=rnd.id, location_version=rnd.skips or 0, **_round_timer(game, rnd))
    return {**_game_summary(game), 'resumed': True, 'location': location}


def _game_payload(game, *, resumed=False):
    """Один контракт для новой, возобновлённой и ежедневной игры."""
    payload = {
        **_game_summary(game),
        'game_token': game_tokens.dumps(game.id),
        'player_name': game.player_name,
        'daily_unranked': game.daily_unranked,
        'resumed': resumed,
        'game_over': game.completed_at is not None,
    }
    if not payload['game_over']:
        active = GameRound.query.filter_by(
            session_id=game.id, round_number=(game.current_round or 0) + 1,
        ).first()
        if active is not None:
            payload['location'] = _location_payload(game, active)
    return payload


def _round_from_payload(data, *, allow_answered=False, require_active=True):
    """Раунд из тела запроса с защитой от запоздавших сетевых ответов.

    ``round_id`` обязателен: повтор запроса никогда не изменит другой раунд.
    """
    game = _current_game(lock=True)
    if game is None:
        return None, None, (jsonify({'error': 'Игра не начата'}), 400)

    round_id = _integer_field(data, 'round_id', minimum=1)
    if game.daily_date is not None:
        # Игра и день заблокированы до чтения версии точки. В другой партии
        # могли синхронно заменить ещё не показанное место этого раунда.
        g.daily_challenge = lock_daily(game.daily_date)
    rnd = db.session.get(GameRound, round_id)
    if rnd is None or rnd.session_id != game.id:
        return None, None, (jsonify({'error': 'Раунд устарел или не найден'}), 409)

    if rnd.answered_at is not None and allow_answered:
        return game, rnd, None
    if rnd.answered_at is not None:
        return None, None, (jsonify({'error': 'Раунд уже сыгран'}), 409)

    if require_active:
        active_number = (game.current_round or 0) + 1
        if game.completed_at is not None or rnd.round_number != active_number:
            return None, None, (jsonify({'error': 'Раунд устарел'}), 409)
    return game, rnd, None


def _scoring_point(rnd):
    """Точка, по которой считаются очки: панорама, а если её нет — серверная."""
    if rnd.actual_latitude is not None and rnd.actual_longitude is not None:
        return rnd.actual_latitude, rnd.actual_longitude
    return rnd.gen_latitude, rnd.gen_longitude


def _has_known_panorama(rnd):
    """Место съёмки знает сервер: это точка пула, вызова дня или челленджа.

    Такой раунд с самого начала хранит actual == gen — ранее сыгранную
    панораму. Для нового места actual появляется позже из сообщения клиента
    о найденной поблизости съёмке и с gen практически не совпадает.
    """
    return (rnd.actual_latitude is not None
            and rnd.actual_latitude == rnd.gen_latitude
            and rnd.actual_longitude == rnd.gen_longitude)


def _stale_location_error(message='Версия точки устарела'):
    """Клиент отстал от сервера (например, потерял ответ на замену точки).

    ``reason`` позволяет ему перечитать актуальную точку раунда, а не
    показывать «проверьте соединение» на каждом повторе.
    """
    return jsonify({'error': message, 'reason': 'stale_location'}), 409


def _location_version_error(data, rnd):
    """Защита от запоздавшего locate предыдущей версии того же раунда."""
    expected = _integer_field(data, 'location_version')
    if expected != (rnd.skips or 0):
        return _stale_location_error()
    return None


def _integer_field(data, name, *, minimum=0):
    """Обязательное целое поле запроса (id раунда, версия точки, серия)."""
    value = data.get(name)
    if value in (None, ''):
        raise BadRequest(f'Нужно поле {name}')
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        raise BadRequest(f'Некорректное поле {name}') from None
    if (isinstance(value, bool) or (isinstance(value, float) and value != parsed)
            or not minimum <= parsed <= 2**63 - 1):
        raise BadRequest(f'Некорректное поле {name}')
    return parsed


def _player_name(value):
    """Имя для лидерборда и журнала: одна строка без управляющих символов."""
    name = ' '.join(str(value or '').split())
    return ''.join(ch for ch in name if unicodedata.category(ch) != 'Cc')[:50]


def _json_object():
    try:
        data = request.get_json(silent=True)
    except RecursionError:
        # silent=True глушит только ошибки синтаксиса, а не глубину вложенности.
        data = None
    if not isinstance(data, dict):
        raise BadRequest('Ожидается JSON-объект')
    return data


def _panorama_rejection_reason(game, rnd, latitude, longitude):
    """Причина, по которой фактическую точку панорамы нельзя принять."""
    drift = haversine_distance(
        latitude, longitude, rnd.gen_latitude, rnd.gen_longitude
    )
    if drift > MAX_ACTUAL_POINT_DRIFT_KM:
        return 'too_far', drift
    if game.difficulty == DISTRICT_MODE:
        if not is_valid_district_id(game.district_id):
            return 'district_unavailable', drift
        if not point_in_district(latitude, longitude, game.district_id):
            return 'outside_district', drift
    elif (_requires_spatial_validation(game)
          and not point_in_city(latitude, longitude)):
        return 'outside_city', drift
    # Разные исходные координаты, особенно в небольшом районе, могут привести
    # locate к одной и той же панораме. Сравниваем фактические места съёмки
    # уже сыгранных раундов, а не только сгенерированные точки.
    if game.panorama_rules_version >= 1 and any(
        other.round_number < rnd.round_number
        and other.answered_at is not None
        and haversine_distance(latitude, longitude, *_scoring_point(other))
        < MIN_ROUND_LOCATION_DISTANCE_KM
        for other in game.rounds
    ):
        return 'duplicate_panorama', drift
    return None, drift


def _stored_panorama_is_valid(game, rnd):
    if rnd.actual_latitude is None or rnd.actual_longitude is None:
        return False
    reason, _drift = _panorama_rejection_reason(
        game, rnd, rnd.actual_latitude, rnd.actual_longitude
    )
    return reason is None


def _round_result_payload(game, rnd, *, replayed=False, percentile=None):
    """Единый ответ для первого и повторного POST /guess."""
    actual_lat, actual_lon = _scoring_point(rnd)
    distance = rnd.distance_km
    game_over = game.completed_at is not None or (game.current_round or 0) >= ROUNDS_PER_GAME
    payload = {
        'round_id': rnd.id,
        'correct_location': {'latitude': actual_lat, 'longitude': actual_lon},
        'guess': {
            'latitude': rnd.guess_latitude,
            'longitude': rnd.guess_longitude,
        } if rnd.guess_latitude is not None else None,
        'address': rnd.address,
        'difficulty_percentile': percentile,
        'timed_out': bool(rnd.timed_out),
        'distance_km': round(distance, 2) if distance is not None else None,
        'distance_m': int(distance * 1000) if distance is not None else None,
        'score': rnd.score or 0,
        'total_score': game.total_score or 0,
        'round': rnd.round_number,
        'is_game_over': game_over,
        'daily_unranked': game.daily_unranked,
        'replayed': replayed,
    }
    # Потерянный ответ можно безопасно повторить: если игра всё ещё ровно на
    # границе этого раунда, сразу возвращаем следующую точку для прогрева.
    if not game_over and (game.current_round or 0) == rnd.round_number:
        next_rnd = GameRound.query.filter_by(
            session_id=game.id, round_number=rnd.round_number + 1
        ).first()
        if next_rnd is not None:
            payload['next_location'] = _location_payload(game, next_rnd)
    return payload


@app.errorhandler(429)
def ratelimit_handler(e):
    return jsonify({'error': 'Слишком много запросов. Попробуйте чуть позже.'}), 429


@app.errorhandler(BadRequest)
def bad_request_handler(error):
    return jsonify({'error': error.description}), 400


@app.errorhandler(DistrictDataError)
def district_data_handler(error):
    app.logger.error('Ошибка dataset районов: %s', error)
    return jsonify({'error': 'Выбор района временно недоступен'}), 503


API_ERROR_MESSAGES = {
    404: 'Не найдено',
    405: 'Метод не поддерживается',
    413: 'Слишком большой запрос',
    500: 'Ошибка сервера',
}


@app.errorhandler(HTTPException)
def api_error_handler(error):
    """Клиент API всегда получает JSON, в том числе на ошибки самого Flask.

    Необработанное исключение Flask превращает в 500 и передаёт сюда,
    предварительно записав traceback в журнал.
    """
    if not request.path.startswith('/api/'):
        return error
    message = API_ERROR_MESSAGES.get(error.code, error.description)
    return jsonify({'error': message}), error.code


@app.before_request
def _start_request_timer():
    if request.path.startswith('/api/'):
        g.api_started_at = time.perf_counter()


@app.before_request
def _select_tab_game():
    """Неверный явный токен никогда не переключает вкладку на игру из cookie."""
    if not request.path.startswith('/api/game/') or request.endpoint == 'start_game':
        return
    token = request.headers.get('X-Game-Token')
    if token is None:
        return
    try:
        g.tab_game_id = game_tokens.loads(
            token, max_age=int(app.permanent_session_lifetime.total_seconds()),
        )
    except BadData:
        return jsonify({
            'error': 'Доступ к этой партии истёк. Начните новую игру.',
            'reason': 'game_unavailable',
        }), 409


@app.after_request
def _report_request_timing(response):
    """Отделить медленный сервер от медленного SDK/тайлов в диагностике."""
    if (request.path.startswith('/api/game/') or request.endpoint == 'daily_info'
            or (request.endpoint == 'index' and ('game_id' in session or 'daily_game' in session))):
        # Результаты, координаты текущего раунда и доступ вкладки приватны.
        response.headers['Cache-Control'] = 'private, no-store'
    elif request.path.startswith('/static/') and request.args.get('v'):
        # CSS и entry-модуль имеют версию ассетов в URL: повторный визит не
        # должен даже ревалидировать их. Импорты без версии остаются no-cache.
        response.headers['Cache-Control'] = 'public, max-age=31536000, immutable'
    elif request.endpoint == 'index':
        # HTML связывает конкретную разметку с versioned entry/CSS. Браузер
        # может хранить документ, но перед использованием обязан сверить его.
        response.headers['Cache-Control'] = 'no-cache, max-age=0, must-revalidate'
    started = getattr(g, 'api_started_at', None)
    if started is None:
        return response
    duration_ms = (time.perf_counter() - started) * 1000
    response.headers['Server-Timing'] = f'app;dur={duration_ms:.1f}'
    if duration_ms >= 1000:
        app.logger.warning(
            'Медленный API: %s %s -> %s за %.0f мс',
            request.method, request.path, response.status_code, duration_ms,
        )
    return response


@app.context_processor
def inject_asset_version():
    """Кэш-бастер ассетов: версия — свежайший mtime важных файлов статики.

    Считается на каждый запрос, чтобы правки статики подхватывались
    браузерами и без перезапуска сервиса.
    """
    version = 0
    important_assets = (
        'css/style.css', 'css/halloween.css', 'img/logo-mark.svg',
        'js/main.js', 'js/districts.js',
        'js/panorama.js', 'js/maps.js',
        'js/api.js', 'js/state.js', 'js/utils.js', 'js/sdk.js', 'js/resume.js',
        'js/halloween.js', 'js/halloween-sound.js',
        'img/halloween/horseman-peek.webp', 'img/halloween/horseman-chase.webp',
        'img/halloween/logo-night.svg',
        'audio/halloween/water.mp3', 'audio/halloween/thud.mp3',
        'audio/halloween/gong.mp3', 'audio/halloween/snort.mp3',
        'audio/halloween/gallop.mp3', 'audio/halloween/heartbeat.mp3',
        'manifest.json', 'manifest-dev.json',
        'favicons/prod/favicon.svg', 'favicons/prod/favicon.ico',
        'favicons/dev/favicon.svg', 'favicons/dev/favicon.ico',
    ) + tuple(f'img/district-icons/{district_id}.svg'
              for district_id in DISTRICT_IDS)
    for rel in important_assets:
        path = os.path.join(app.static_folder, rel)
        try:
            version = max(version, os.stat(path).st_mtime_ns)
        except OSError:
            pass
    # Шрифт устанавливают отдельно. В чистом checkout сразу используем
    # системный, а при обновлении JS не заставляем заново скачивать шрифт.
    font = 'fonts/ALS_SPb.woff2'
    try:
        font_version = os.stat(os.path.join(app.static_folder, font)).st_mtime_ns
        font_url = url_for('static', filename=font, v=font_version)
    except OSError:
        font_url = None
    return {'asset_version': version, 'accent_font_url': font_url}


def favicon_asset(filename):
    """Путь к favicon из набора, выбранного для текущего окружения."""
    variant = app.config['FAVICON_VARIANT']
    return f'favicons/{variant}/{filename}'


def manifest_asset():
    """PWA-манифест с иконками выбранного окружения."""
    return 'manifest-dev.json' if app.config['FAVICON_VARIANT'] == 'dev' else 'manifest.json'


app.jinja_env.globals.update(
    favicon_asset=favicon_asset,
    manifest_asset=manifest_asset,
)


# --------------------------------------------------------------------------
# Страницы
# --------------------------------------------------------------------------

@app.route('/')
def index():
    """Главная страница с игрой.

    Для челлендж-ссылок (?challenge=TOKEN) подставляем OG-теги с именем и
    счётом автора: мессенджеры рендерят превью без выполнения JS, поэтому
    это делается на сервере.
    """
    og_title = 'Петербургский следопыт'
    og_description = ('Тебя высаживают в случайной точке Петербурга — осмотрись '
                      'на панораме и угадай на карте, где ты.')

    challenge = None
    token = (request.args.get('challenge') or '').strip()
    if token:
        source = GameSession.query.filter(
            GameSession.challenge_token == token,
            GameSession.completed_at.isnot(None),
        ).first()
        if source is not None:
            challenge = _challenge_summary(source)
            og_title = (f'{source.player_name} набрал {source.total_score} очков '
                        f'в «Петербургском следопыте»')
            og_description = 'Тебе достанутся те же 5 панорам. Сможешь точнее?'

    resume = {}
    try:
        resume['resume_preview'] = _resume_preview()
    except SQLAlchemyError:
        db.session.rollback()
        app.logger.exception('Не удалось проверить партию на стартовом экране')

    return render_template('index.html',
                           yandex_api_key=YANDEX_MAPS_API_KEY,
                           resume_url=url_for('resume_game'),
                           daily_date=today_msk(),
                           metrika_id=METRIKA_ID,
                           halloween=halloween_active(HALLOWEEN_MODE),
                           challenge=challenge,
                           og_title=og_title,
                           og_description=og_description,
                           **resume)


@app.route('/healthz')
def healthz():
    """Проверка для deploy: БД отвечает и её схема совпадает с кодом процесса.

    ``/`` не обращается к БД, поэтому сломанная миграция проходила бы его.
    """
    try:
        db_revision = db.session.execute(
            text('SELECT version_num FROM alembic_version')
        ).scalar()
    except SQLAlchemyError:
        app.logger.exception('Healthcheck: база данных недоступна')
        return jsonify({'status': 'error', 'error': 'database'}), 503
    healthy = db_revision == CODE_SCHEMA_REVISION
    return jsonify({
        'status': 'ok' if healthy else 'error',
        'db_revision': db_revision,
        'code_revision': CODE_SCHEMA_REVISION,
    }), 200 if healthy else 503


@app.route('/favicon.ico')
def favicon():
    """Фавиконка для запросов к корню сайта (браузеры/краулеры идут на /favicon.ico)."""
    return send_from_directory(app.static_folder, favicon_asset('favicon.ico'),
                               mimetype='image/vnd.microsoft.icon')


@app.get('/apple-touch-icon.png')
@app.get('/apple-touch-icon-precomposed.png')
@app.get('/apple-touch-icon-240x240.png')
@app.get('/apple-touch-icon-240x240-precomposed.png')
def apple_touch_icon():
    """Запасные адреса iOS ведут на ту же иконку 180×180, что указана в HTML."""
    return send_from_directory(app.static_folder, favicon_asset('apple-touch-icon.png'),
                               mimetype='image/png')


@app.route('/api/districts/geometry', methods=['GET'])
def district_geometry():
    """Полная локальная GeoJSON-геометрия районов.

    Перед отдачей прогоняем тот же loader, что использует backend-логика.
    ``send_file`` даёт ETag/Last-Modified и условные 304 без runtime GIS API.
    """
    try:
        district_map()
    except DistrictDataError:
        app.logger.exception('Невалидная GeoJSON-геометрия районов')
        return jsonify({'error': 'Карта районов временно недоступна'}), 503
    response = send_file(
        DISTRICTS_GEOJSON_PATH,
        mimetype='application/geo+json',
        conditional=True,
        etag=True,
        # URL стабилен между deploy: браузер обязан ревалидировать ETag,
        # чтобы frontend и backend не разошлись на час после обновления.
        max_age=0,
    )
    response.cache_control.public = True
    response.cache_control.no_cache = True
    return response


@cache
def _district_map_bodies():
    """Подготовить обе версии карты один раз на worker при первом обращении."""
    body = app.json.dumps(district_svg_paths(), separators=(',', ':')).encode()
    return body, gzip.compress(body, compresslevel=6, mtime=0)


@app.get('/api/districts/map')
def district_picker_map():
    """Готовые SVG-контуры без координат WGS84 и метаданных GeoJSON."""
    try:
        plain, compressed = _district_map_bodies()
    except DistrictDataError:
        app.logger.exception('Невалидная геометрия карты районов')
        return jsonify({'error': 'Карта районов временно недоступна'}), 503

    use_gzip = request.accept_encodings['gzip'] > 0
    response = app.response_class(compressed if use_gzip else plain, mimetype='application/json')
    if use_gzip:
        response.headers['Content-Encoding'] = 'gzip'
    response.vary.add('Accept-Encoding')
    response.cache_control.public = True
    response.cache_control.no_cache = True
    response.add_etag()
    return response.make_conditional(request)


# --------------------------------------------------------------------------
# Игровое API
# --------------------------------------------------------------------------

def _select_daily_game(game):
    # game_id остаётся за обычной партией. Флаг нужен запросам без токена,
    # чтобы они по-прежнему относились к только что запущенной игре.
    session['daily_game'] = {
        'date': game.daily_date.isoformat(), 'game_id': game.id, 'active': True,
    }


@app.route('/api/game/start', methods=['POST'])
@limiter.limit('10 per minute')
def start_game():
    """Начать новую игру.

    Всё состояние (точки раундов, прогресс) хранится на сервере. В cookie
    остаются ссылки на обычную игру и вызов дня. При переданном challenge_token игра
    стартует с теми же точками, что у автора челленджа.
    """
    data = _json_object()
    # Старая открытая вкладка не умеет проверять панорамы перед показом.
    # Это подсказка обновить UI, а не защита от прямых запросов к API.
    browser_request = 'Origin' in request.headers or 'Sec-Fetch-Mode' in request.headers
    client_rules_version = data.get('client_panorama_rules_version')
    if browser_request and (
        type(client_rules_version) is not int
        or client_rules_version != CURRENT_PANORAMA_RULES_VERSION
    ):
        return jsonify({
            'error': 'Игра обновилась. Обновите страницу перед началом новой игры',
            'reason': 'client_outdated',
        }), 409
    player_name = _player_name(data.get('player_name')) or 'Аноним'

    source = None
    daily = None
    is_daily = bool(data.get('daily'))
    challenge_token = (str(data.get('challenge_token') or '')).strip()

    if is_daily:
        # Ежедневный вызов: общий набор точек, фиксированный режим.
        # Одна попытка в день (на уровне cookie-сессии браузера).
        previous = session.get('daily_game')
        if previous and previous.get('date') == today_msk().isoformat():
            prev_game = db.session.get(GameSession, previous.get('game_id'))
            if prev_game is not None:
                if prev_game.completed_at is not None:
                    return jsonify({
                        'error': 'Сегодня ты уже играл в вызов дня',
                        'already_played': True,
                        'total_score': prev_game.total_score,
                        'daily_unranked': prev_game.daily_unranked,
                    }), 409
                # Недоигранный вызов — продолжаем его же
                _select_daily_game(prev_game)
                resumed_payload = _game_payload(prev_game, resumed=True)
                resumed_payload['message'] = 'Продолжаем вызов дня!'
                return jsonify(resumed_payload)
        daily = get_or_create_daily()
        difficulty = DAILY_DIFFICULTY
        district_id = None
        time_limit = None
        no_move = False  # вызов дня — в стандартных правилах для всех
    elif challenge_token:
        source = GameSession.query.filter(
            GameSession.challenge_token == challenge_token,
            GameSession.completed_at.isnot(None),
        ).first()
        if source is None:
            return jsonify({
                'error': 'Челлендж не найден или игра ещё не завершена',
                'reason': 'challenge_not_found',
            }), 404
        difficulty = source.difficulty
        district_id = source.district_id if difficulty == DISTRICT_MODE else None
        if difficulty == DISTRICT_MODE and not is_valid_district_id(district_id):
            return jsonify({
                'error': 'Район исходного челленджа больше недоступен',
                'reason': 'challenge_district_unavailable',
            }), 409
        if difficulty == DISTRICT_MODE:
            district_map()
        time_limit = source.time_limit
        no_move = bool(source.no_move)
    else:
        difficulty, district_id, territory_error = _parse_requested_territory(data)
        if territory_error:
            return territory_error
        time_limit = parse_time_limit(data.get('time_limit'))
        no_move = bool(data.get('no_move'))

    game_session = GameSession(
        player_name=player_name,
        difficulty=difficulty,
        district_id=district_id,
        panorama_rules_version=(source.panorama_rules_version if source
                                else CURRENT_PANORAMA_RULES_VERSION),
        time_limit=time_limit,
        no_move=no_move,
        current_round=0,
        challenge_token=secrets.token_urlsafe(12),
        challenged_from_id=source.id if source else None,
        daily_date=daily.date if daily else None,
    )
    db.session.add(game_session)
    db.session.flush()  # получаем id до создания раундов

    if daily is not None:
        # Между чтением набора и INSERT другая игра могла заменить точку.
        daily = lock_daily(daily.date)
        for i, (lat, lon) in enumerate(daily_points(daily), start=1):
            # В молодом проекте набор дня мог быть сгенерирован случайно;
            # подтверждённые точки пула сразу фиксируют место съёмки.
            known = is_pool_point(lat, lon)
            db.session.add(GameRound(
                session_id=game_session.id,
                round_number=i,
                gen_latitude=lat,
                gen_longitude=lon,
                actual_latitude=lat if known else None,
                actual_longitude=lon if known else None,
                location_source='daily',
            ))
    elif source is not None:
        # Копируем точки исходной игры: и серверные, и найденные панорамы,
        # чтобы очки обоих игроков считались по одним и тем же местам.
        source_rounds = sorted(source.rounds, key=lambda r: r.round_number)[:ROUNDS_PER_GAME]
        for r in source_rounds:
            db.session.add(GameRound(
                session_id=game_session.id,
                round_number=r.round_number,
                # У завершённой исходной игры точная позиция панорамы уже
                # известна — не заставляем друга искать её снова вокруг
                # старой сгенерированной координаты.
                gen_latitude=r.actual_latitude if r.actual_latitude is not None else r.gen_latitude,
                gen_longitude=r.actual_longitude if r.actual_longitude is not None else r.gen_longitude,
                actual_latitude=r.actual_latitude,
                actual_longitude=r.actual_longitude,
                location_source='challenge',
            ))
    else:
        candidates = choose_round_candidates(
            difficulty, ROUNDS_PER_GAME, district_id=district_id
        )
        for i, (lat, lon, point_source) in enumerate(candidates, start=1):
            known = point_source == 'pool'
            db.session.add(GameRound(
                session_id=game_session.id,
                round_number=i,
                gen_latitude=lat,
                gen_longitude=lon,
                actual_latitude=lat if known else None,
                actual_longitude=lon if known else None,
                location_source=point_source,
            ))

    db.session.commit()

    if daily is not None:
        _select_daily_game(game_session)
    else:
        session['game_id'] = game_session.id
        if session.get('daily_game', {}).get('active'):
            session['daily_game'] = {**session['daily_game'], 'active': False}

    app.logger.info(
        'Игра начата: game_id=%s, player=%r, difficulty=%s, time_limit=%s, '
        'district_id=%s, daily=%s, challenge=%s',
        game_session.id, player_name, difficulty, time_limit, district_id,
        'да' if daily else 'нет', 'да' if source else 'нет',
    )

    response = _game_payload(game_session)
    response['message'] = 'Игра началась!'
    if source is not None:
        response['challenge'] = {
            'opponent_name': source.player_name,
            'opponent_score': source.total_score,
        }
    return jsonify(response)


@app.get('/api/game/resume')
def resume_game():
    """Восстановление не создаёт игру, не меняет cookie и не запускает таймер."""
    regular = request.args.get('mode') == 'regular'
    game = _current_game(regular=regular)
    if (game is None or (regular and game.daily_date is not None)
            or (game.completed_at is not None and 'tab_game_id' not in g)):
        return jsonify({'available': False})
    # После потери последнего ответа вкладка всё ещё может открыть итоги.
    return jsonify(available=True, **_game_payload(game, resumed=True))


@app.route('/api/game/location', methods=['GET'])
def get_current_location():
    """Получить текущую локацию для угадывания"""
    game, rnd, error = _load_active_round()
    if error:
        return error

    # Выдача координат больше не запускает таймер: медленное соединение не
    # должно съедать игровое время. Клиент вызовет /ready после открытия Player.
    return jsonify(_location_payload(game, rnd))


@app.route('/api/game/ready', methods=['POST'])
def round_ready():
    """Зафиксировать момент, когда панорама действительно появилась на экране."""
    data = _json_object()
    game, rnd, error = _round_from_payload(data)
    if error:
        return error
    version_error = _location_version_error(data, rnd)
    if version_error:
        return version_error

    # В district и новом exact-city hard Player можно открывать только после
    # того, как /validate_panorama подтвердил фактическую точку.
    if (_requires_spatial_validation(game)
            and not _stored_panorama_is_valid(game, rnd)):
        return jsonify({
            'error': 'Панорама не подтверждена для выбранной территории',
            'reason': 'panorama_not_validated',
        }), 409

    if rnd.started_at is None:
        rnd.started_at = utcnow()
        db.session.commit()

    started = _aware_utc(rnd.started_at)
    deadline_ms = remaining_ms = None
    if game.time_limit:
        deadline = started + timedelta(seconds=game.time_limit)
        deadline_ms = int(deadline.timestamp() * 1000)
        # Часы устройства могут расходиться с сервером на минуты: клиент
        # отсчитывает этот остаток от своего времени, а не сравнивает epoch.
        remaining_ms = _remaining_ms(deadline)
    return jsonify({
        'success': True,
        'round_id': rnd.id,
        'started_at_ms': int(started.timestamp() * 1000),
        'deadline_ms': deadline_ms,
        'remaining_ms': remaining_ms,
        'time_limit': game.time_limit,
    })


@app.route('/api/game/skip_location', methods=['POST'])
@limiter.limit('60 per minute')
def skip_location():
    """Перегенерировать точку текущего раунда.

    Поиск ограничен сериями; после появления панорамы менять точку нельзя.
    """
    data = _json_object()
    game, rnd, error = _round_from_payload(data)
    if error:
        return error

    expected_version = _integer_field(data, 'location_version')
    current_version = rnd.skips or 0
    if expected_version < current_version:
        # Первый POST уже сработал, но ответ потерялся: возвращаем тот же
        # новый кандидат и не расходуем ещё один skip.
        payload = _location_payload(game, rnd)
        payload['replayed'] = True
        return jsonify(payload)
    if expected_version > current_version:
        return _stale_location_error()

    if rnd.started_at is not None:
        return jsonify({'error': 'Панорама уже показана', 'reason': 'round_started'}), 409
    if (rnd.skips or 0) >= rnd.search_batch * MAX_SKIPS_PER_SEARCH_BATCH:
        return jsonify({
            'error': 'Серия поиска завершена',
            'reason': 'search_batch_exhausted',
        }), 409

    reason = str(data.get('reason') or 'no_coverage')[:30]
    if (game.daily_date is not None or game.challenged_from_id is not None) and reason not in (
            'no_coverage', 'duplicate_panorama', 'outside_city', 'outside_district'):
        # Сетевые ошибки не меняют общий набор и не лишают игрока зачёта.
        return jsonify(_location_payload(game, rnd))
    excluded_coords = [
        (other.gen_latitude, other.gen_longitude)
        for other in game.rounds
        if other.gen_latitude is not None and other.gen_longitude is not None
    ]
    played_coords = [
        _scoring_point(other) for other in game.rounds
        if other.answered_at is not None
    ]
    excluded_coords.extend(played_coords)
    # Пустой успешный ответ locate означает, что покрытие действительно
    # исчезло. Сетевой сбой не должен отравлять и постепенно удалять весь пул.
    if reason == 'no_coverage':
        # Сигнал пула и смена точки коммитятся вместе: потерянный ответ не
        # должен увеличить fail_count без изменения location_version.
        mark_point_failed(rnd.gen_latitude, rnd.gen_longitude, game.id)

    # Исследовательская попытка уже дала проекту полезный сигнал. После неё
    # восстанавливаем раунд из пула, чтобы не заставлять игрока ждать цепочку
    # новых случайных кандидатов. При маленьком пуле генерация остаётся фолбэком.
    previous_source = rnd.location_source or 'legacy'
    lat, lon, replacement_source = choose_round_candidates(
        game.difficulty or 'medium', 1, district_id=game.district_id,
        prefer_pool=True,
        exclude=excluded_coords,
        avoid=played_coords if reason == 'duplicate_panorama' else None,
    )[0]
    # Точка пула — уже сыгранная панорама: её место известно серверу.
    actual = (lat, lon) if replacement_source.startswith('pool') else (None, None)
    if (game.difficulty == DISTRICT_MODE and game.daily_date is None
            and game.challenged_from_id is None):
        # Малый пул может целиком быть зарезервирован за будущими раундами.
        # Не теряем эти проверенные места: переносим лучшее вперёд, а новый
        # кандидат ставим в освободившийся будущий раунд той же партии.
        future_pool = [
            other for other in game.rounds
            if other.round_number > rnd.round_number
            and other.answered_at is None
            and (other.location_source or '').startswith('pool')
            and all(haversine_distance(
                other.gen_latitude, other.gen_longitude, *point
            ) >= MIN_ROUND_LOCATION_DISTANCE_KM for point in played_coords)
        ]
        if future_pool:
            def distance_from_played(candidate_lat, candidate_lon):
                return min((haversine_distance(
                    candidate_lat, candidate_lon, *point
                ) for point in played_coords), default=float('inf'))

            future = max(future_pool, key=lambda other: distance_from_played(
                other.gen_latitude, other.gen_longitude
            ))
            future_distance = distance_from_played(
                future.gen_latitude, future.gen_longitude
            )
            if (future_distance > distance_from_played(lat, lon)
                    or (replacement_source == 'explore' and future_distance
                        > MAX_ACTUAL_POINT_DRIFT_KM + MIN_ROUND_LOCATION_DISTANCE_KM)):
                future.gen_latitude, lat = lat, future.gen_latitude
                future.gen_longitude, lon = lon, future.gen_longitude
                future_actual = (future.actual_latitude, future.actual_longitude)
                future.actual_latitude, future.actual_longitude = actual
                actual = future_actual
                future.location_source = replacement_source
    rnd.gen_latitude = lat
    rnd.gen_longitude = lon
    rnd.actual_latitude, rnd.actual_longitude = actual
    if previous_source.endswith('_recovery'):
        rnd.location_source = previous_source
    else:
        rnd.location_source = f'{previous_source}_recovery'[:20]
    rnd.skips = (rnd.skips or 0) + 1
    rnd.panorama_lookup_ms = None
    rnd.panorama_ready_ms = None
    rnd.panorama_attempts = None
    rnd.panorama_status = None
    if game.daily_date is not None:
        replace_daily_point(g.daily_challenge, game, rnd)
    db.session.commit()

    return jsonify(_location_payload(game, rnd))


@app.route('/api/game/continue_search', methods=['POST'])
@limiter.limit('10 per minute')
def continue_search():
    """Разрешить следующую серию поиска, сохранив раунд и версию точки."""
    data = _json_object()
    expected_batch = _integer_field(data, 'search_batch', minimum=1)
    expected_version = _integer_field(data, 'location_version')
    game, rnd, error = _round_from_payload(data)
    if error:
        return error
    if rnd.started_at is not None:
        return jsonify({'error': 'Панорама уже показана', 'reason': 'round_started'}), 409

    # Повтор после потерянного ответа или двойной клик не открывает ещё серию.
    # Блокировка игры в _round_from_payload защищает и параллельные workers.
    if expected_batch < rnd.search_batch:
        payload = _location_payload(game, rnd)
        payload['replayed'] = True
        return jsonify(payload)
    if expected_batch != rnd.search_batch or expected_version != (rnd.skips or 0):
        return _stale_location_error('Серия поиска или версия точки устарела')
    if (rnd.skips or 0) < rnd.search_batch * MAX_SKIPS_PER_SEARCH_BATCH:
        return jsonify({'error': 'Текущая серия поиска ещё не завершена'}), 409

    rnd.search_batch += 1
    db.session.commit()
    return jsonify(_location_payload(game, rnd))


@app.route('/api/game/validate_panorama', methods=['POST'])
@limiter.limit('120 per minute')
def validate_panorama():
    """Подтвердить точную точку locate до показа Player.

    Для district mode проверяется выбранный район, для hard — exact union
    административных районов. Ответ на валидный запрос всегда 200:
    ``valid=false`` — продуктовый сигнал для замены локации, а 4xx/5xx —
    ошибка запроса/сервера.
    """
    data = _json_object()
    game, rnd, error = _round_from_payload(data)
    if error:
        return error
    version_error = _location_version_error(data, rnd)
    if version_error:
        return version_error

    coords = parse_coords(data)
    if coords is None:
        return jsonify({'error': 'Некорректные координаты'}), 400
    lat, lon = coords
    if rnd.actual_latitude is not None:
        # Место съёмки этой версии точки уже зафиксировано: известная точка
        # пула, дня или челленджа либо прошлая проверка. Клиент его не меняет.
        moved = haversine_distance(lat, lon, rnd.actual_latitude, rnd.actual_longitude)
        if moved > KNOWN_PANORAMA_DRIFT_KM:
            # Яндекс убрал съёмку из этой точки: клиент заменит её как
            # отсутствие покрытия, и точка пула получит неудачу.
            app.logger.info(
                'Панорама сместилась от зафиксированной на %.2f км '
                '(round=%s, game_id=%s)', moved, rnd.round_number, game.id,
            )
            return jsonify({'valid': False, 'reason': 'panorama_moved'})
        # Очки считаются по зафиксированному месту — его и проверяем.
        lat, lon = rnd.actual_latitude, rnd.actual_longitude
    reason, drift = _panorama_rejection_reason(game, rnd, lat, lon)
    if reason == 'district_unavailable':
        return jsonify({'error': 'Район текущей игры больше недоступен'}), 409
    if reason is not None:
        app.logger.info(
            'Панорама не прошла preflight: reason=%s, drift=%.2f км '
            '(round=%s, game_id=%s)',
            reason, drift, rnd.round_number, game.id,
        )
        return jsonify({'valid': False, 'reason': reason})

    rnd.actual_latitude = lat
    rnd.actual_longitude = lon
    db.session.commit()
    return jsonify({'valid': True})


@app.route('/api/game/set_address', methods=['POST'])
def set_round_address():
    """Best-effort сохранение адреса, найденного клиентом после показа результата."""
    data = _json_object()
    game, rnd, error = _round_from_payload(
        data, allow_answered=True, require_active=False
    )
    if error:
        return error
    address = ' '.join(str(data.get('address') or '').strip().split())[:300]
    if not address:
        return jsonify({'error': 'Пустой адрес'}), 400
    rnd.address = address
    db.session.commit()
    return jsonify({'success': True})


@app.route('/api/client/sdk_unavailable', methods=['POST'])
@limiter.limit('10 per minute')
def client_sdk_unavailable():
    """Браузер не смог загрузить SDK Яндекса (исчерпан лимит ключа, сбой сервиса).

    Сам сервер этого не видит: без отчёта клиента такая авария заметна
    только по жалобам игроков.
    """
    data = _json_object()
    sdk = data.get('sdk') if data.get('sdk') in ('v2', 'v3') else 'unknown'
    app.logger.warning('У клиента не загрузился SDK Яндекса %s (UA=%r)',
                       sdk, request.user_agent.string[:120])
    return '', 204


@app.route('/api/game/panorama_metric', methods=['POST'])
@limiter.limit('120 per minute')
def panorama_metric():
    """Принять безопасные агрегируемые метрики загрузки конкретного раунда."""
    data = _json_object()
    game, rnd, error = _round_from_payload(
        data, allow_answered=True, require_active=False
    )
    if error:
        return error
    version_error = _location_version_error(data, rnd)
    if version_error:
        return version_error

    def bounded_int(name, maximum):
        try:
            return max(0, min(int(data.get(name)), maximum))
        except (TypeError, ValueError, OverflowError):
            return None

    status = str(data.get('status') or '')[:24]
    allowed_statuses = {'ready', 'no_coverage', 'search_exhausted', 'rate_limited',
                        'network_error', 'unsupported', 'api_error', 'cancelled',
                        'sdk_unavailable'}
    rnd.panorama_lookup_ms = bounded_int('lookup_ms', 120_000)
    rnd.panorama_ready_ms = bounded_int('ready_ms', 180_000)
    rnd.panorama_attempts = bounded_int('attempts', 20)
    rnd.panorama_status = status if status in allowed_statuses else None
    db.session.commit()
    return jsonify({'success': True})


@app.route('/api/game/guess', methods=['POST'])
def submit_guess():
    """Отправить угаданные координаты (или таймаут раунда без догадки)."""
    data = _json_object()
    game, rnd, error = _round_from_payload(data, allow_answered=True)
    if error:
        return error
    if rnd.answered_at is not None:
        # POST мог успешно сохраниться, а ответ — потеряться в сети. С round_id
        # повтор безопасен и возвращает тот же результат, не двигая игру снова.
        # Он ничего не пишет, поэтому блокировку записи отпускаем до чтения
        # статистики по всем раундам.
        db.session.rollback()
        percentile = difficulty_percentile(*_scoring_point(rnd))
        return jsonify(_round_result_payload(
            game, rnd, replayed=True, percentile=percentile
        ))
    version_error = _location_version_error(data, rnd)
    if version_error:
        return version_error
    if game.time_limit and rnd.started_at is None:
        # Без отметки показа сервер не может проверить лимит времени. Клиент
        # повторит потерянный /ready и отправит тот же ответ ещё раз.
        return jsonify({
            'error': 'Раунд ещё не начался',
            'reason': 'round_not_started',
        }), 409

    coords = parse_coords(data)
    # Клиент может завершить раунд без догадки, когда время вышло
    client_timed_out = bool(data.get('timed_out'))
    if coords is None and not client_timed_out:
        return jsonify({'error': 'Некорректные координаты'}), 400

    # Точные координаты открытой съёмки приходят вместе с догадкой:
    # результат всегда считается по той панораме, которую видел игрок.
    # Уже зафиксированное место (известная точка или /validate_panorama)
    # клиент не переопределяет.
    panorama_coords = parse_coords({
        'latitude': data.get('panorama_latitude'),
        'longitude': data.get('panorama_longitude'),
    })
    if panorama_coords is not None and rnd.actual_latitude is not None:
        moved = haversine_distance(*panorama_coords, *_scoring_point(rnd))
        if moved > KNOWN_PANORAMA_DRIFT_KM:
            app.logger.info(
                'Позиция панорамы в /guess проигнорирована: %.2f км от '
                'зафиксированной (round=%s, game_id=%s)',
                moved, rnd.round_number, game.id,
            )
    elif panorama_coords is not None:
        pano_lat, pano_lon = panorama_coords
        reason, drift = _panorama_rejection_reason(
            game, rnd, pano_lat, pano_lon
        )
        if reason is None:
            rnd.actual_latitude = pano_lat
            rnd.actual_longitude = pano_lon
        else:
            app.logger.warning(
                'Отклонена panorama point в /guess: reason=%s, drift=%.2f км '
                '(round=%s, game_id=%s)',
                reason, drift, rnd.round_number, game.id,
            )
            if (_requires_spatial_validation(game)
                    or reason == 'duplicate_panorama'):
                return jsonify({
                    'error': ('Эта панорама уже была в текущей игре'
                              if reason == 'duplicate_panorama' else
                              'Панорама не принадлежит выбранной территории'),
                    'reason': reason,
                }), 409

    if (_requires_spatial_validation(game)
            and not _stored_panorama_is_valid(game, rnd)):
        return jsonify({
            'error': 'Панорама не подтверждена для выбранной территории',
            'reason': 'panorama_not_validated',
        }), 409

    actual_lat, actual_lon = _scoring_point(rnd)
    if game.daily_date is not None:
        check_daily_target(game, rnd, (actual_lat, actual_lon))

    # Серверная проверка таймера: опоздавший ответ получает 0 очков
    # (запас — на сетевые задержки и загрузку панорамы).
    forced_timeout = False
    if game.time_limit:
        elapsed = (utcnow() - _aware_utc(rnd.started_at)).total_seconds()
        if elapsed > game.time_limit + TIME_LIMIT_GRACE_SECONDS:
            forced_timeout = True

    if coords is None:
        guess_lat = guess_lon = None
        distance = None
        score = 0
    else:
        guess_lat, guess_lon = coords
        distance = haversine_distance(guess_lat, guess_lon, actual_lat, actual_lon)
        score = 0 if forced_timeout else calculate_score(distance)

    timed_out = client_timed_out or forced_timeout

    rnd.guess_latitude = guess_lat
    rnd.guess_longitude = guess_lon
    rnd.distance_km = distance
    rnd.score = score
    rnd.timed_out = timed_out
    rnd.answered_at = utcnow()

    game.total_score = (game.total_score or 0) + score
    game.current_round = (game.current_round or 0) + 1

    is_game_over = game.current_round >= ROUNDS_PER_GAME
    if is_game_over:
        game.completed_at = utcnow()

    db.session.commit()
    # Пул пополняют только сыгранные раунды: панорама была на экране (/ready)
    # и раунд завершён — одна точка на раунд. Повтор ответа сюда не доходит.
    if rnd.started_at is not None and rnd.actual_latitude is not None:
        add_verified_point(rnd.actual_latitude, rnd.actual_longitude)

    # Фактическая сложность места (None, пока данных мало). Запрос читает все
    # раунды, поэтому выполняется после commit, когда блокировка записи уже
    # отпущена; раунд игрока в ней учтён так же, как при повторе.
    percentile = difficulty_percentile(actual_lat, actual_lon)
    return jsonify(_round_result_payload(game, rnd, percentile=percentile))


@app.route('/api/game/results', methods=['GET'])
def get_results():
    """Результаты текущей игры: раунды с координатами (для итоговой карты),
    челлендж-сравнение и токен для ссылки-вызова."""
    game = _current_game()
    if game is None:
        return jsonify({'error': 'Игра не начата'}), 400

    rounds = (GameRound.query
              .filter(GameRound.session_id == game.id,
                      GameRound.answered_at.isnot(None))
              .order_by(GameRound.round_number)
              .all())
    rounds_data = [{
        'round': r.round_number,
        'address': r.address,
        'distance_m': int(r.distance_km * 1000) if r.distance_km is not None else None,
        'score': r.score,
        'timed_out': bool(r.timed_out),
        'guess': {'latitude': r.guess_latitude, 'longitude': r.guess_longitude}
                 if r.guess_latitude is not None else None,
        'actual': {'latitude': r.actual_latitude, 'longitude': r.actual_longitude}
                  if r.actual_latitude is not None
                  else {'latitude': r.gen_latitude, 'longitude': r.gen_longitude},
    } for r in rounds]

    payload = {
        'game_id': game.id,
        'player_name': game.player_name,
        'total_score': game.total_score,
        'max_possible_score': ROUNDS_PER_GAME * MAX_SCORE_PER_ROUND,
        'time_limit': game.time_limit,
        'no_move': bool(game.no_move),
        'challenge_token': game.challenge_token if game.completed_at else None,
        'daily': game.daily_date is not None,
        'daily_unranked': game.daily_unranked,
        'rounds': rounds_data
    }
    payload.update(_territory_payload(game.difficulty, game.district_id))

    # Сравнение с автором челленджа, если игра начата по ссылке-вызову
    if game.challenged_from_id:
        source = db.session.get(GameSession, game.challenged_from_id)
        if source is not None:
            original = {r.round_number: _scoring_point(r) for r in source.rounds}
            payload['challenge'] = {
                'opponent_name': source.player_name,
                'opponent_score': source.total_score,
                'your_score': game.total_score,
                'locations_changed': any(
                    r.skips or _scoring_point(r) != original.get(r.round_number)
                    for r in rounds
                ),
            }

    return jsonify(payload)


# --------------------------------------------------------------------------
# Ежедневный вызов
# --------------------------------------------------------------------------

@app.route('/api/daily', methods=['GET'])
@limiter.limit('30 per minute')
def daily_info():
    """Информация о вызове дня для стартового экрана.

    Набор точек дня НЕ создаётся здесь (только при старте игры), чтобы
    простое открытие страницы не плодило наборы.
    """
    date = today_msk()
    players = (GameSession.query
               .filter(GameSession.daily_date == date,
                       GameSession.completed_at.isnot(None))
               .count())

    payload = {'date': date.isoformat(), 'players_today': players,
               'played': False, 'your_score': None}

    previous = session.get('daily_game')
    if previous and previous.get('date') == date.isoformat():
        prev_game = db.session.get(GameSession, previous.get('game_id'))
        if prev_game is not None and prev_game.completed_at is None:
            # Вкладка может хранить неподтверждённый ответ вчерашнего вызова.
            # Повторять его можно только для той же самой попытки.
            payload['game_id'] = prev_game.id
            # current_round в БД — число уже принятых ответов.
            payload['current_round'] = (prev_game.current_round or 0) + 1
            payload['total_rounds'] = ROUNDS_PER_GAME
        elif prev_game is not None:
            payload['played'] = True
            payload['your_score'] = prev_game.total_score
            payload['daily_unranked'] = prev_game.daily_unranked

    return jsonify(payload)


@app.route('/api/daily/leaderboard', methods=['GET'])
@limiter.limit('30 per minute')
def daily_leaderboard():
    """Топ сегодняшнего вызова дня."""
    date = today_msk()
    top = (GameSession.query
           .filter(GameSession.daily_date == date,
                   GameSession.daily_unranked.is_(False),
                   GameSession.completed_at.isnot(None))
           .order_by(*LEADERBOARD_ORDER)
           .limit(10)
           .all())
    return jsonify({
        'date': date.isoformat(),
        'leaderboard': [
            {'rank': i + 1, 'player_name': g.player_name, 'total_score': g.total_score}
            for i, g in enumerate(top)
        ]
    })


def _challenge_summary(source):
    """Публичные данные вызова для HTML и API без точек и доступа к игре."""
    return {
        'player_name': source.player_name,
        'total_score': source.total_score,
        'time_limit': source.time_limit,
        'no_move': bool(source.no_move),
        'total_rounds': ROUNDS_PER_GAME,
        **_territory_payload(source.difficulty, source.district_id),
    }


@app.route('/api/challenge/<token>', methods=['GET'])
@limiter.limit('30 per minute')
def challenge_info(token):
    """Информация о челлендже для стартового экрана приглашённого игрока."""
    source = GameSession.query.filter(
        GameSession.challenge_token == token,
        GameSession.completed_at.isnot(None),
    ).first()
    if source is None:
        return jsonify({'error': 'Челлендж не найден'}), 404
    return jsonify(_challenge_summary(source))


@app.route('/api/player/stats', methods=['GET'])
@limiter.limit('30 per minute')
def player_stats():
    """Статистика игрока по имени: сколько игр, лучший и средний счёт."""
    name = _player_name(request.args.get('name'))
    if not name:
        return jsonify({'error': 'Не указано имя'}), 400

    games, best, avg = (db.session.query(
                db.func.count(GameSession.id),
                db.func.max(GameSession.total_score),
                db.func.avg(GameSession.total_score))
           .filter(GameSession.player_name == name,
                   GameSession.completed_at.isnot(None))
           .one())
    return jsonify({
        'player_name': name,
        'games': int(games or 0),
        'best_score': int(best) if best is not None else None,
        'avg_score': int(round(avg)) if avg is not None else None,
    })


# Периоды таблицы лидеров: сколько последних дней учитывать (None — всё время).
# Вечный топ быстро закостеневает — новичкам нужно за что-то бороться.
LEADERBOARD_PERIODS = {'week': 7, 'month': 30, 'all': None}
LEADERBOARD_LIMIT = 50


@app.route('/api/leaderboard', methods=['GET'])
@limiter.limit('30 per minute')
def get_leaderboard():
    """Получить таблицу лидеров.

    Параметры (необязательные):
      ?difficulty=center|medium|hard — фильтр по режиму (режимы не сравнимы
        напрямую, поэтому без фильтра в каждой строке отдаётся режим);
      ?period=week|month|all — за какой срок (по умолчанию всё время).
    """
    query = GameSession.query.filter(GameSession.completed_at.isnot(None))

    difficulty = request.args.get('difficulty')
    valid_difficulty = difficulty in DIFFICULTY_SETTINGS or difficulty == DISTRICT_MODE
    district_id = None
    if valid_difficulty:
        query = query.filter(GameSession.difficulty == difficulty)
    if difficulty == DISTRICT_MODE:
        requested_district = (request.args.get('district_id') or '').strip()
        if not is_valid_district_id(requested_district):
            return jsonify({'error': 'Для топа района нужен валидный district_id'}), 400
        district_id = requested_district
        query = query.filter(GameSession.district_id == district_id)

    period = request.args.get('period')
    if period not in LEADERBOARD_PERIODS:
        period = 'all'
    days = LEADERBOARD_PERIODS[period]
    if days is not None:
        # completed_at в БД naive UTC — сравниваем с naive UTC
        cutoff = utcnow().replace(tzinfo=None) - timedelta(days=days)
        query = query.filter(GameSession.completed_at >= cutoff)

    top_games = query.order_by(*LEADERBOARD_ORDER).limit(LEADERBOARD_LIMIT).all()

    response = {
        'difficulty': difficulty if valid_difficulty else 'all',
        'district_id': district_id,
        'district_name': district_name(district_id),
        'period': period,
        'leaderboard': [
            {
                'rank': i + 1,
                'player_name': game.player_name,
                'total_score': game.total_score,
                **_territory_payload(game.difficulty, game.district_id),
                'time_limit': game.time_limit,
                'no_move': bool(game.no_move),
                'date': _msk_date(game.completed_at),
            }
            for i, game in enumerate(top_games)
        ]
    }
    return jsonify(response)


# --------------------------------------------------------------------------
# Модерация пула точек (владелец)
# --------------------------------------------------------------------------

def _check_admin():
    """Ответ-ошибка, если админ-доступ не разрешён; None — доступ есть.

    Без ADMIN_KEY в окружении админка полностью выключена (404, а не 403 —
    не раскрываем само её существование).
    """
    if not ADMIN_KEY:
        return jsonify({'error': 'Не найдено'}), 404
    provided = request.headers.get('X-Admin-Key', '')
    if not hmac.compare_digest(provided.encode('utf-8'), ADMIN_KEY.encode('utf-8')):
        return jsonify({'error': 'Неверный ключ'}), 403
    return None


@app.route('/admin')
def admin_page():
    """Страница модерации пула точек (карта всех проверенных панорам)."""
    if not ADMIN_KEY:
        return 'Не найдено', 404
    return render_template('admin.html', yandex_api_key=YANDEX_MAPS_API_KEY,
                           district_names=DISTRICT_NAMES)


@app.route('/api/admin/points', methods=['GET'])
@limiter.limit('60 per minute')
def admin_list_points():
    """Все точки пула — для карты модерации."""
    error = _check_admin()
    if error:
        return error
    points = VerifiedPoint.query.order_by(VerifiedPoint.created_at.desc()).all()
    return jsonify({'points': [
        {
            'id': p.id,
            'latitude': p.latitude,
            'longitude': p.longitude,
            'dist_from_center_km': round(p.dist_from_center_km, 2),
            'district_id': p.district_id,
            'fail_count': p.fail_count or 0,
            'created_at': _msk_date(p.created_at),
        }
        for p in points
    ]})


@app.route('/api/admin/stats', methods=['GET'])
@limiter.limit('60 per minute')
def admin_stats():
    """Сводка для владельца: сколько играют и доигрывают ли до конца."""
    error = _check_admin()
    if error:
        return error

    now = utcnow().replace(tzinfo=None)
    week_ago = now - timedelta(days=7)

    total = GameSession.query.count()
    completed_total = GameSession.query.filter(GameSession.completed_at.isnot(None)).count()
    started_7d = GameSession.query.filter(GameSession.created_at >= week_ago).count()
    completed_7d = (GameSession.query
                    .filter(GameSession.completed_at.isnot(None),
                            GameSession.completed_at >= week_ago)
                    .count())
    # Доигрываемость — доля завершённых среди начатых за этот период.
    # Игры прошлой недели, завершённые сегодня, не входят в эту когорту.
    cohort_completed = (GameSession.query
                        .filter(GameSession.created_at >= week_ago,
                                GameSession.completed_at.isnot(None))
                        .count())
    daily_today = (GameSession.query
                   .filter(GameSession.daily_date == today_msk(),
                           GameSession.completed_at.isnot(None))
                   .count())

    metric_rounds = (GameRound.query
                     .filter(GameRound.panorama_status.isnot(None))
                     .order_by(GameRound.id.desc())
                     .limit(1000)
                     .all())
    ready_times = sorted(
        r.panorama_ready_ms for r in metric_rounds
        if r.panorama_status == 'ready' and r.panorama_ready_ms is not None
    )

    def percentile(values, fraction):
        if not values:
            return None
        index = min(len(values) - 1, int(round((len(values) - 1) * fraction)))
        return values[index]

    source_counts = dict(
        db.session.query(GameRound.location_source, db.func.count(GameRound.id))
        .filter(GameRound.started_at.isnot(None))
        .group_by(GameRound.location_source)
        .all()
    )
    district_pool_counts = dict(
        db.session.query(VerifiedPoint.district_id, db.func.count(VerifiedPoint.id))
        .filter(VerifiedPoint.district_id.isnot(None))
        .group_by(VerifiedPoint.district_id)
        .all()
    )
    failed_metrics = sum(
        1 for r in metric_rounds
        if r.panorama_status not in ('ready', 'cancelled')
    )

    # Цена поиска по исходному источнику точки: «explore_recovery» — раунд,
    # начатый с новой точки. Показывает, во что обходится исследование мест.
    by_source = {}
    for r in metric_rounds:
        by_source.setdefault((r.location_source or 'legacy').split('_')[0], []).append(r)

    def search_summary(rows):
        attempts = [r.panorama_attempts for r in rows if r.panorama_attempts is not None]
        return {
            'rounds': len(rows),
            'ready_rate': round(sum(r.panorama_status == 'ready' for r in rows) / len(rows), 3),
            'lookup_p50_ms': percentile(sorted(
                r.panorama_lookup_ms for r in rows
                if r.panorama_status == 'ready' and r.panorama_lookup_ms is not None
            ), 0.50),
            'attempts_avg': round(sum(attempts) / len(attempts), 2) if attempts else None,
        }

    return jsonify({
        'games_total': total,
        'games_completed_total': completed_total,
        'games_started_7d': started_7d,
        'games_completed_7d': completed_7d,
        'completion_rate_7d': round(cohort_completed / started_7d, 2) if started_7d else None,
        'daily_players_today': daily_today,
        'pool_points': VerifiedPoint.query.count(),
        'pool_points_by_district': {
            district_id: district_pool_counts.get(district_id, 0)
            for district_id in DISTRICT_IDS
        },
        'panorama_samples': len(metric_rounds),
        'panorama_ready_p50_ms': percentile(ready_times, 0.50),
        'panorama_ready_p95_ms': percentile(ready_times, 0.95),
        'panorama_failure_rate': (
            round(failed_metrics / len(metric_rounds), 3) if metric_rounds else None
        ),
        'round_sources': {str(key or 'legacy'): value
                          for key, value in source_counts.items()},
        'panorama_by_source': {
            source: search_summary(rows) for source, rows in sorted(by_source.items())
        },
    })


@app.route('/api/admin/points/<int:point_id>', methods=['DELETE'])
@limiter.limit('60 per minute')
def admin_delete_point(point_id):
    """Удалить точку из пула (внутри здания, некрасивое место и т.п.)."""
    error = _check_admin()
    if error:
        return error
    point = db.session.get(VerifiedPoint, point_id)
    if point is None:
        return jsonify({'error': 'Точка не найдена'}), 404
    db.session.delete(point)
    db.session.commit()
    app.logger.info('Модерация: удалена точка пула #%d (%.5f, %.5f)',
                    point_id, point.latitude, point.longitude)
    return jsonify({'success': True})


if __name__ == '__main__':
    # debug управляется переменной окружения, чтобы случайно не запустить
    # интерактивный отладчик в проде. Для локальной разработки: FLASK_DEBUG=true
    app.run(debug=_env_bool('FLASK_DEBUG', False), port=int(os.environ.get('PORT', 5000)))
