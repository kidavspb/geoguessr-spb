"""Миграции: сохранение данных и восстановление после частичного DDL."""
import importlib
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
import pytest
import sqlalchemy as sa

import districts


PROJECT_ROOT = Path(__file__).resolve().parents[1]
PRIOR_REVISION = 'a49c7d8e2f10'
DISTRICT_REVISION = 'c82f4b10a6d1'
SEARCH_REVISION = '972e240b1d4d'
RULES_REVISION = '7cc7dd2165af'
HEAD_REVISION = ScriptDirectory(str(PROJECT_ROOT / 'migrations')).get_current_head()
MIGRATION_MODULE = (
    'migrations.versions.c82f4b10a6d1_административные_районы'
)


def _upgrade(database_path, revision, *, auto_migrate=False):
    env = os.environ.copy()
    env.update({
        'DATABASE_URL': f'sqlite:///{database_path}',
        'AUTO_MIGRATE': 'true' if auto_migrate else 'false',
        'RATELIMIT_ENABLED': 'false',
        'SESSION_COOKIE_SECURE': 'false',
        'SECRET_KEY': 'district-migration-test',
        'YANDEX_MAPS_API_KEY': '',
    })
    subprocess.run(
        [
            sys.executable, '-m', 'flask', '--app', 'app.py',
            'db', 'upgrade', revision,
        ],
        cwd=PROJECT_ROOT,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )


def _seed_verified_points(connection):
    point = districts.district_map()['tsentralny'].geometry.representative_point()
    latitude, longitude = point.y, point.x
    connection.executemany(
        """
        INSERT INTO verified_points
            (id, latitude, longitude, lat_key, lon_key, dist_from_center_km)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        [
            (1, latitude, longitude, 1, 1, 0.1),
            (2, latitude, longitude, 2, 2, 0.1),
        ],
    )


@pytest.mark.parametrize(
    'partial_state',
    ['game_column', 'first_table', 'both_columns', 'schema_complete'],
)
def test_upgrade_recovers_from_partially_applied_sqlite_ddl(
        tmp_path, partial_state):
    database_path = tmp_path / f'{partial_state}.db'
    _upgrade(database_path, PRIOR_REVISION)

    with sqlite3.connect(database_path) as connection:
        _seed_verified_points(connection)
        # Имитируем обрыв после DDL, но до обновления
        # alembic_version, на нескольких возможных границах шага.
        connection.execute(
            'ALTER TABLE game_sessions ADD COLUMN district_id VARCHAR(32)'
        )
        if partial_state != 'game_column':
            connection.execute(
                'CREATE INDEX ix_game_sessions_district_id '
                'ON game_sessions (district_id)'
            )
        if partial_state in ('both_columns', 'schema_complete'):
            # Более поздний обрыв: вторая колонка есть,
            # её индекса ещё нет, а часть строк уже заполнена.
            connection.execute(
                'ALTER TABLE verified_points '
                'ADD COLUMN district_id VARCHAR(32)'
            )
            connection.execute(
                "UPDATE verified_points SET district_id = 'kurortny' WHERE id = 2"
            )
            if partial_state == 'schema_complete':
                connection.execute(
                    'CREATE INDEX ix_verified_points_district_id '
                    'ON verified_points (district_id)'
                )

    _upgrade(database_path, DISTRICT_REVISION)

    engine = sa.create_engine(f'sqlite:///{database_path}')
    inspector = sa.inspect(engine)
    for table_name in ('game_sessions', 'verified_points'):
        assert 'district_id' in {
            column['name'] for column in inspector.get_columns(table_name)
        }
        assert f'ix_{table_name}_district_id' in {
            index['name'] for index in inspector.get_indexes(table_name)
        }

    with engine.connect() as connection:
        assert connection.execute(
            sa.text('SELECT version_num FROM alembic_version')
        ).scalar_one() == DISTRICT_REVISION
        district_ids = connection.execute(
            sa.text('SELECT id, district_id FROM verified_points ORDER BY id')
        ).all()

    assert district_ids[0] == (1, 'tsentralny')
    if partial_state in ('both_columns', 'schema_complete'):
        # Backfill не переклассифицирует уже обработанную строку.
        assert district_ids[1] == (2, 'kurortny')
    else:
        assert district_ids[1] == (2, 'tsentralny')
    engine.dispose()


def test_dataset_is_validated_before_any_ddl(tmp_path, monkeypatch):
    database_path = tmp_path / 'invalid-dataset.db'
    _upgrade(database_path, PRIOR_REVISION)
    engine = sa.create_engine(f'sqlite:///{database_path}')

    def reject_dataset():
        raise districts.DistrictDataError('test: invalid canonical dataset')

    monkeypatch.setattr(districts, 'load_districts', reject_dataset)
    migration = importlib.import_module(MIGRATION_MODULE)

    with engine.begin() as connection:
        context = MigrationContext.configure(connection)
        with Operations.context(context):
            with pytest.raises(districts.DistrictDataError):
                migration.upgrade()

    inspector = sa.inspect(engine)
    for table_name in ('game_sessions', 'verified_points'):
        assert 'district_id' not in {
            column['name'] for column in inspector.get_columns(table_name)
        }
        assert f'ix_{table_name}_district_id' not in {
            index['name'] for index in inspector.get_indexes(table_name)
        }
    with engine.connect() as connection:
        assert connection.execute(
            sa.text('SELECT version_num FROM alembic_version')
        ).scalar_one() == PRIOR_REVISION
    engine.dispose()


def test_legacy_database_without_alembic_is_stamped_and_upgraded(tmp_path):
    database_path = tmp_path / 'legacy.db'
    _upgrade(database_path, '5f7875fb0c81')
    with sqlite3.connect(database_path) as connection:
        connection.execute('DROP TABLE alembic_version')
        connection.execute("INSERT INTO game_sessions (id, player_name) VALUES (1, 'Legacy')")

    _upgrade(database_path, 'head', auto_migrate=True)
    with sqlite3.connect(database_path) as connection:
        assert connection.execute('SELECT version_num FROM alembic_version').fetchone() == (
            HEAD_REVISION,
        )
        assert connection.execute('SELECT player_name FROM game_sessions').fetchone() == ('Legacy',)
        assert connection.execute('PRAGMA foreign_key_check').fetchall() == []


@pytest.mark.parametrize('prior_revision,partial_ddl', [
    (PRIOR_REVISION, False), (SEARCH_REVISION, False), (SEARCH_REVISION, True),
])
def test_rules_migration_preserves_games_and_old_worker_default(
        tmp_path, prior_revision, partial_ddl):
    database_path = tmp_path / 'rules.db'
    _upgrade(database_path, prior_revision)
    with sqlite3.connect(database_path) as connection:
        connection.execute("INSERT INTO game_sessions "
                           "(id, player_name, difficulty, total_score, current_round) "
                           "VALUES (1, 'Legacy', 'hard', 5000, 1)")
        connection.execute("INSERT INTO game_rounds "
                           "(id, session_id, round_number, score, started_at) "
                           "VALUES (1, 1, 2, 0, '2026-09-30 10:00:00')")
        if partial_ddl:
            connection.execute('ALTER TABLE game_sessions ADD COLUMN '
                               'panorama_rules_version INTEGER NOT NULL DEFAULT 0')
            connection.execute("INSERT INTO game_sessions "
                               "(id, player_name, panorama_rules_version) "
                               "VALUES (2, 'New', 1)")
    _upgrade(database_path, 'head')
    _upgrade(database_path, 'head')
    with sqlite3.connect(database_path) as connection:
        assert connection.execute('SELECT player_name, difficulty, total_score, '
                                  'current_round, panorama_rules_version '
                                  'FROM game_sessions WHERE id = 1').fetchone() == (
            'Legacy', 'hard', 5000, 1, 0,
        )
        assert connection.execute('SELECT round_number, score, started_at '
                                  'FROM game_rounds WHERE id = 1').fetchone() == (
            2, 0, '2026-09-30 10:00:00',
        )
        if partial_ddl:
            assert connection.execute('SELECT panorama_rules_version '
                                      'FROM game_sessions WHERE id = 2').fetchone() == (1,)
        connection.execute("INSERT INTO game_sessions (id, player_name) VALUES (3, 'Old worker')")
        assert connection.execute('SELECT panorama_rules_version '
                                  'FROM game_sessions WHERE id = 3').fetchone() == (0,)
        assert connection.execute('SELECT version_num FROM alembic_version').fetchone() == (HEAD_REVISION,)
        assert connection.execute('PRAGMA foreign_key_check').fetchall() == []


@pytest.mark.parametrize('partial_ddl', [False, True])
def test_search_batch_migration_preserves_rounds(tmp_path, partial_ddl):
    database_path = tmp_path / 'search.db'
    _upgrade(database_path, DISTRICT_REVISION)
    with sqlite3.connect(database_path) as connection:
        connection.execute("INSERT INTO game_sessions (id, total_score) VALUES (1, 5000)")
        connection.execute('''INSERT INTO game_rounds
            (id, session_id, round_number, skips, score, started_at)
            VALUES (1, 1, 1, 10, 5000, '2026-09-25 12:00:00'),
                   (2, 1, 2, 10, 0, NULL)''')
        if partial_ddl:
            connection.execute('ALTER TABLE game_rounds ADD COLUMN '
                               'search_batch INTEGER NOT NULL DEFAULT 1')
    _upgrade(database_path, 'head')
    _upgrade(database_path, 'head')
    with sqlite3.connect(database_path) as connection:
        assert connection.execute('SELECT skips, score, started_at, search_batch '
                                  'FROM game_rounds ORDER BY id').fetchall() == [
            (10, 5000, '2026-09-25 12:00:00', 1), (10, 0, None, 1),
        ]
        assert connection.execute('SELECT total_score FROM game_sessions').fetchone() == (5000,)
        assert connection.execute('SELECT version_num FROM alembic_version').fetchone() == (
            HEAD_REVISION,
        )
        assert connection.execute('PRAGMA foreign_key_check').fetchall() == []


@pytest.mark.parametrize('partial_ddl', [False, True])
def test_pool_failure_game_migration_preserves_points(tmp_path, partial_ddl):
    database_path = tmp_path / 'pool.db'
    _upgrade(database_path, RULES_REVISION)
    with sqlite3.connect(database_path) as connection:
        connection.execute("INSERT INTO verified_points "
                           "(id, latitude, longitude, lat_key, lon_key, "
                           "dist_from_center_km, district_id, fail_count) "
                           "VALUES (1, 59.9386, 30.3141, 599386, 303141, 1.0, "
                           "'tsentralny', 2)")
        if partial_ddl:
            connection.execute('ALTER TABLE verified_points '
                               'ADD COLUMN last_failed_game_id INTEGER')
    _upgrade(database_path, 'head')
    _upgrade(database_path, 'head')
    with sqlite3.connect(database_path) as connection:
        assert connection.execute('SELECT latitude, district_id, fail_count, '
                                  'last_failed_game_id FROM verified_points').fetchall() == [
            (59.9386, 'tsentralny', 2, None),
        ]
        # INSERT старого worker без новой колонки остаётся допустимым.
        connection.execute("INSERT INTO verified_points "
                           "(latitude, longitude, lat_key, lon_key, dist_from_center_km) "
                           "VALUES (59.94, 30.32, 599400, 303200, 1.0)")
        assert connection.execute('SELECT version_num FROM alembic_version').fetchone() == (
            HEAD_REVISION,
        )


@pytest.mark.parametrize('partial_ddl', [False, True])
def test_daily_ranking_migration_preserves_existing_games(tmp_path, partial_ddl):
    database_path = tmp_path / 'daily.db'
    _upgrade(database_path, 'eea6d96ce6f6')
    with sqlite3.connect(database_path) as connection:
        connection.execute("""INSERT INTO game_sessions
            (id, player_name, total_score, rounds_played, daily_date)
            VALUES (1, 'Legacy', 12345, 5, '2026-10-25')""")
        if partial_ddl:
            connection.execute('ALTER TABLE game_sessions ADD COLUMN '
                               'daily_unranked BOOLEAN NOT NULL DEFAULT 0')
            connection.execute("INSERT INTO game_sessions (id, daily_unranked) VALUES (2, 1)")
    _upgrade(database_path, 'head')
    with sqlite3.connect(database_path) as connection:
        assert connection.execute("""SELECT total_score, rounds_played, daily_date, daily_unranked
            FROM game_sessions WHERE id=1""").fetchone() == (12345, 5, '2026-10-25', 0)
        if partial_ddl:
            assert connection.execute('SELECT daily_unranked FROM game_sessions '
                                      'WHERE id=2').fetchone() == (1,)
        connection.execute("INSERT INTO game_sessions (id, player_name) VALUES (3, 'Old worker')")
        assert connection.execute('SELECT daily_unranked FROM game_sessions '
                                  'WHERE id=3').fetchone() == (0,)
        assert connection.execute('PRAGMA foreign_key_check').fetchall() == []
