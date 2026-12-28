"""Игра вкладки, возобновление и отсутствие повторного старта таймера."""
from datetime import timedelta
import time

from itsdangerous import TimestampSigner
from helpers import guess_at_target, round_body
from models import GameRound, GameSession, db


def _headers(game):
    return {'X-Game-Token': game['game_token']}


def test_index_only_includes_public_summary_of_playable_round(client, app):
    assert 'data-preview=' not in client.get('/').text
    started = client.post('/api/game/start', json={'player_name': 'Лоцман'}).get_json()
    current = guess_at_target(client, started['location'])['next_location']
    response = client.get('/')
    assert response.cache_control.private and response.cache_control.no_store
    assert 'class="start-actions is-split"' in response.text
    assert 'Раунд 2 из 5' in response.text
    assert 'Лоцман' not in response.text and started['game_token'] not in response.text
    assert 'game_token' not in response.text and 'latitude' not in response.text

    with app.app_context():
        rnd = db.session.get(GameRound, current['round_id'])
        assert rnd.started_at is None
        db.session.delete(rnd)
        db.session.commit()
    assert 'data-preview=' not in client.get('/').text


def test_daily_does_not_replace_regular_preview_or_cookie_resume(client):
    regular = client.post('/api/game/start', json={'difficulty': 'center', 'no_move': True}).get_json()
    location = guess_at_target(client, regular['location'])['next_location']
    daily = client.post('/api/game/start', json={'daily': True}).get_json()
    assert client.get('/api/game/resume').get_json()['game_id'] == daily['game_id']
    assert client.get('/api/game/location', headers=_headers(regular)).get_json() == location
    for _ in range(5):
        guess_at_target(client, client.get('/api/game/location').get_json())

    assert client.get('/api/daily').get_json()['played']
    assert client.get('/api/game/resume').get_json() == {'available': False}
    resumed = client.get('/api/game/resume?mode=regular').get_json()
    assert resumed['game_id'] == regular['game_id'] and not resumed['daily']
    assert resumed['difficulty'] == 'center' and resumed['no_move']
    assert resumed['location'] == location and resumed['total_score'] == 5000
    page = client.get('/')
    assert 'Раунд 2 из 5' in page.text and 'class="start-actions is-split"' in page.text
    assert 'game_token' not in page.text and 'latitude' not in page.text
    assert client.post('/api/game/start', json={'daily': True}).status_code == 409
    assert client.get('/api/game/resume?mode=regular').get_json()['game_id'] == regular['game_id']


def test_daily_only_has_no_regular_resume_including_legacy_cookie(client):
    daily = client.post('/api/game/start', json={'daily': True}).get_json()
    for legacy in (False, True):
        if legacy:
            with client.session_transaction() as cookie:
                marker = cookie['daily_game']
                cookie['game_id'] = marker['game_id']
                cookie['daily_game'] = {'date': marker['date'], 'game_id': marker['game_id']}
        page = client.get('/')
        assert page.cache_control.private and page.cache_control.no_store
        assert 'data-preview=' not in page.text and 'class="start-actions is-split"' not in page.text
        assert client.get('/api/game/resume?mode=regular').get_json() == {'available': False}
        assert client.get('/api/game/resume').get_json()['game_id'] == daily['game_id']
        assert client.get('/api/daily').get_json()['current_round'] == 1


def test_new_regular_game_and_resumed_daily_select_the_correct_round(client):
    daily = client.post('/api/game/start', json={'daily': True}).get_json()
    second = guess_at_target(client, daily['location'])['next_location']
    first = client.post('/api/game/start', json={}).get_json()
    assert client.get('/api/game/location').get_json() == first['location']
    again = client.post('/api/game/start', json={'daily': True}).get_json()
    assert again['resumed'] and again['location'] == second
    assert client.get('/api/game/location').get_json() == second
    assert client.get('/api/game/resume?mode=regular').get_json()['game_id'] == first['game_id']
    new = client.post('/api/game/start', json={}).get_json()
    assert client.get('/api/game/resume').get_json()['game_id'] == new['game_id']
    assert client.get('/api/game/resume?mode=regular').get_json()['game_id'] == new['game_id']
    assert client.get('/api/game/location', headers=_headers(daily)).get_json() == second
    assert client.get('/api/daily').get_json()['current_round'] == 2


def test_tabs_keep_their_own_rounds_and_results_after_another_start(client, app):
    one = client.post('/api/game/start', json={'player_name': 'Один'}).get_json()
    two = client.post('/api/game/start', json={'player_name': 'Два'}).get_json()
    headers = _headers(one)
    first = one['location']
    assert client.get('/api/game/location', headers=headers).get_json() == first

    # Мутации тоже адресуются по токену, включая фоновую статистику и адрес.
    replacement = client.post('/api/game/skip_location', headers=headers,
                              json=round_body(first, reason='no_coverage')).get_json()
    assert replacement['location_version'] == 1
    assert client.post('/api/game/validate_panorama', headers=headers,
                       json=replacement).get_json()['valid']
    assert client.post('/api/game/ready', headers=headers, json=replacement).status_code == 200
    assert client.post('/api/game/panorama_metric', headers=headers,
                       json=round_body(replacement, status='ready')).status_code == 200
    assert client.post('/api/game/guess', headers=headers, json=two['location']).status_code == 409
    assert client.post('/api/game/guess', headers=headers, json=replacement).get_json()['score'] == 5000
    assert client.post('/api/game/set_address', headers=headers,
                       json=round_body(replacement, address='Невский')).status_code == 200

    result = client.get('/api/game/results', headers=headers).get_json()
    assert result['game_id'] == one['game_id']
    assert result['rounds'][0]['address'] == 'Невский'
    assert result['total_score'] == 5000
    # Последняя cookie сессии по-прежнему указывает на вторую партию.
    assert client.get('/api/game/location').get_json() == two['location']
    assert client.get('/api/game/results', headers=_headers(two)).get_json()['rounds'] == []
    with app.app_context():
        assert db.session.get(GameRound, first['round_id']).panorama_status == 'ready'


def test_invalid_tab_credentials_never_fall_back_to_cookie(client):
    started = client.post('/api/game/start', json={}).get_json()
    for bad in ('', str(started['game_id']), started['game_token'] + 'broken', 'not-a-token'):
        headers = {'X-Game-Token': bad}
        for path in ('location', 'results', 'resume'):
            response = client.get('/api/game/' + path, headers=headers)
            assert response.status_code == 409
            assert response.get_json()['reason'] == 'game_unavailable'
        assert client.post('/api/game/guess', headers=headers, json=started['location']).status_code == 409
    assert client.get('/api/game/results').get_json()['rounds'] == []


def test_expired_tab_token_does_not_select_another_game(client, app, monkeypatch):
    expired = client.post('/api/game/start', json={}).get_json()
    future = int(time.time() + app.permanent_session_lifetime.total_seconds()) + 1
    monkeypatch.setattr(TimestampSigner, 'get_timestamp', lambda self: future)
    latest = client.post('/api/game/start', json={}).get_json()
    response = client.get('/api/game/resume', headers=_headers(expired))
    assert response.status_code == 409 and response.get_json()['reason'] == 'game_unavailable'
    assert client.get('/api/game/resume').get_json()['game_id'] == latest['game_id']


def test_resume_keeps_settings_score_candidate_and_remaining_time(client, app):
    assert client.get('/api/game/resume').get_json() == {'available': False}
    started = client.post('/api/game/start', json={
        'player_name': 'Фонарщик', 'difficulty': 'district', 'district_id': 'nevsky',
        'time_limit': 60, 'no_move': True,
    }).get_json()
    first = started['location']
    assert client.post('/api/game/validate_panorama', json=first).get_json()['valid']
    second = guess_at_target(client, first)['next_location']
    current = client.post('/api/game/skip_location', json=second).get_json()
    assert client.post('/api/game/validate_panorama', json=current).get_json()['valid']
    assert client.post('/api/game/ready', json=current).status_code == 200
    with app.app_context():
        rnd = db.session.get(GameRound, current['round_id'])
        rnd.started_at -= timedelta(seconds=30)
        initial = rnd.started_at
        db.session.commit()

    for headers in ({}, _headers(started)):
        response = client.get('/api/game/resume', headers=headers)
        assert response.status_code == 200
        assert 'no-store' in response.headers['Cache-Control']
        resumed = response.get_json()
        assert resumed['available'] and resumed['resumed'] and not resumed['game_over']
        assert resumed['game_id'] == started['game_id']
        assert resumed['player_name'] == 'Фонарщик'
        assert resumed['difficulty'] == 'district' and resumed['district_id'] == 'nevsky'
        assert resumed['time_limit'] == 60 and resumed['no_move']
        assert resumed['total_score'] == 5000
        assert resumed['location']['round_id'] == current['round_id']
        assert resumed['location']['location_version'] == 1
        assert 27000 <= resumed['location']['remaining_ms'] <= 30000
    with app.app_context():
        assert GameSession.query.count() == 1
        assert db.session.get(GameRound, current['round_id']).started_at == initial


def test_expired_round_resume_does_not_restart_the_clock(client, app):
    started = client.post('/api/game/start', json={'time_limit': 60}).get_json()
    location = started['location']
    assert client.post('/api/game/ready', json=location).status_code == 200
    with app.app_context():
        db.session.get(GameRound, location['round_id']).started_at -= timedelta(seconds=100)
        db.session.commit()
    assert client.get('/api/game/resume').get_json()['location']['remaining_ms'] == 0
    assert client.post('/api/game/ready', json=location).get_json()['remaining_ms'] == 0
    assert client.post('/api/game/guess', json=location).get_json()['score'] == 0


def test_resume_completed_game_only_recovers_its_summary(client):
    started = client.post('/api/game/start', json={}).get_json()
    location = started['location']
    for _ in range(5):
        location = guess_at_target(client, location).get('next_location')
    # На чистом старте не предлагаем доиграть уже завершённую партию.
    assert client.get('/api/game/resume').get_json() == {'available': False}
    assert 'data-preview=' not in client.get('/').text
    # Вкладка могла потерять ответ на последнее нажатие.
    finished = client.get('/api/game/resume', headers=_headers(started)).get_json()
    assert finished['game_over'] and 'location' not in finished
    assert finished['total_score'] == 25000
    token = client.get('/api/game/results').get_json()['challenge_token']
    assert client.get('/api/game/resume', headers={'X-Game-Token': token}).status_code == 409
