"""Ежедневный вызов: один общий набор точек на день для всех игроков.

День считается по петербургскому времени (МСК, UTC+3). Набор создаётся
лениво при первом обращении; гонка двух воркеров разрешается unique-индексом
по дате.
"""
import json
from datetime import datetime, timedelta, timezone

from sqlalchemy.exc import IntegrityError

from models import db, DailyChallenge, GameRound, GameSession
from game_logic import ROUNDS_PER_GAME
from pool import choose_round_candidates

MSK = timezone(timedelta(hours=3))

# Ежедневный вызов играется в фиксированном режиме, чтобы результаты
# всех игроков дня были сравнимы.
DAILY_DIFFICULTY = 'medium'


def today_msk():
    """Текущая дата по Петербургу — граница дня для ежедневного вызова."""
    return datetime.now(MSK).date()


def get_or_create_daily():
    """Набор точек сегодняшнего дня (создаётся при первом обращении)."""
    date = today_msk()
    challenge = DailyChallenge.query.filter_by(date=date).first()
    if challenge is not None:
        return challenge

    # Общий набор не должен расходиться после индивидуальных skip у игроков.
    # Когда в пуле есть хотя бы пять точек, берём только подтверждённые. В
    # самом начале жизни проекта сохраняется безопасный случайный фолбэк.
    points = [(lat, lon) for lat, lon, _source in choose_round_candidates(
        DAILY_DIFFICULTY, ROUNDS_PER_GAME, pool_only=True,
    )]
    challenge = DailyChallenge(date=date, points_json=json.dumps(points))
    try:
        db.session.add(challenge)
        db.session.commit()
    except IntegrityError:
        # Гонка воркеров на unique(date): набор уже создал кто-то другой
        db.session.rollback()
        challenge = DailyChallenge.query.filter_by(date=date).first()
        if challenge is None:
            raise
    return challenge


def daily_points(challenge):
    """Точки раундов вызова: [(lat, lon), ...]."""
    return [tuple(p) for p in json.loads(challenge.points_json)]


def lock_daily(date):
    """Общая блокировка дня перед чтением раунда в изменяющем запросе.

    PostgreSQL блокирует строку дня. SQLite уже держит writer lock после
    UPDATE игры либо INSERT новой сессии. После ожидания перечитываем набор.
    """
    return (DailyChallenge.query.filter_by(date=date)
            .populate_existing().with_for_update().one_or_none())


def _other_ranked_rounds(game, rnd):
    """Доигрывающие вне зачёта больше не определяют набор и места зачёта."""
    return (GameRound.query.join(GameSession)
            .filter(GameSession.daily_date == game.daily_date,
                    GameSession.id != game.id,
                    GameSession.daily_unranked.is_(False),
                    GameRound.round_number == rnd.round_number))


def replace_daily_point(challenge, game, rnd):
    """До первого показа обновить общее место и все его выданные копии.

    Вызывается под блокировкой дня после выбора нового места. Весь переход,
    включая fail точки пула, коммитит обработчик skip_location.
    """
    if game.daily_unranked:
        return
    shown = _other_ranked_rounds(game, rnd).filter(
        db.or_(GameRound.started_at.isnot(None), GameRound.answered_at.isnot(None)),
    ).first()
    if shown is not None or challenge is None:
        game.daily_unranked = True
        return

    points = daily_points(challenge)
    points[rnd.round_number - 1] = (rnd.gen_latitude, rnd.gen_longitude)
    challenge.points_json = json.dumps(points)
    # У других игроков свой round_id и свой счётчик замен. Старый locate
    # должен получить stale_location, повтор skip — уже выбранную замену.
    others = db.select(GameSession.id).where(
        GameSession.daily_date == game.daily_date, GameSession.id != game.id,
        GameSession.daily_unranked.is_(False),
    )
    db.session.execute(
        db.update(GameRound).where(
            GameRound.session_id.in_(others), GameRound.round_number == rnd.round_number,
            GameRound.started_at.is_(None), GameRound.answered_at.is_(None),
        ).values(
            gen_latitude=rnd.gen_latitude, gen_longitude=rnd.gen_longitude,
            actual_latitude=rnd.actual_latitude, actual_longitude=rnd.actual_longitude,
            skips=db.func.coalesce(GameRound.skips, 0) + 1, location_source='daily_recovery',
            panorama_lookup_ms=None, panorama_ready_ms=None,
            panorama_attempts=None, panorama_status=None,
        ).execution_options(synchronize_session=False)
    )


def check_daily_target(game, rnd, target):
    """При малом пуле один и тот же кандидат может дать разные места съёмки."""
    if game.daily_unranked:
        return
    other = _other_ranked_rounds(game, rnd).filter(
        GameRound.answered_at.isnot(None),
    ).first()
    if other is not None:
        previous = ((other.actual_latitude, other.actual_longitude)
                    if other.actual_latitude is not None
                    else (other.gen_latitude, other.gen_longitude))
        if target != previous:
            game.daily_unranked = True
