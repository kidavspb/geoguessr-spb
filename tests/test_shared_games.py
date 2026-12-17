"""Общий набор вызова дня и сопоставимость дружеского челленджа."""
from concurrent.futures import ThreadPoolExecutor

import pytest

from helpers import guess_at_target, round_body
from models import GameRound, GameSession, db
from pool import add_verified_point


def _start(client, name):
    return client.post('/api/game/start', json={'daily': True, 'player_name': name}).get_json()


def _point(location):
    return location['latitude'], location['longitude']


def _skip(client, location, reason='no_coverage'):
    response = client.post('/api/game/skip_location', json=round_body(location, reason=reason))
    assert response.status_code == 200
    return response.get_json()


def _finish(client, location):
    while location:
        result = guess_at_target(client, location)
        assert result['score'] == 5000
        location = result.get('next_location')
    return client.get('/api/game/results').get_json()


@pytest.fixture(params=['explore', 'pool'])
def daily_clients(app, request):
    if request.param == 'pool':
        with app.app_context():
            for i in range(16):
                add_verified_point(59.93 + i * 0.001, 30.31)
    return app.test_client(), app.test_client()


def test_daily_skip_before_show_is_shared_even_with_existing_games(app, daily_clients):
    a, b = daily_clients
    first = _start(a, 'А')['location']
    old = _start(b, 'Б')['location']
    assert _point(first) == _point(old)
    new = _skip(a, first)
    current = b.get('/api/game/location').get_json()
    assert _point(new) == _point(current) != _point(old)
    assert current['round_id'] == old['round_id']
    assert current['location_version'] == old['location_version'] + 1
    assert _skip(b, old)['replayed']
    assert _point(_skip(a, first)) == _point(new)
    for endpoint in ('validate_panorama', 'ready', 'guess'):
        res = b.post('/api/game/' + endpoint, json=old)
        assert res.status_code == 409 and res.get_json()['reason'] == 'stale_location'
    c = app.test_client()
    later = _start(c, 'В')['location']
    assert _point(later) == _point(current)
    assert later['max_panorama_drift_km'] == current['max_panorama_drift_km']
    for client, loc in ((a, new), (b, current), (c, later)):
        assert not _finish(client, loc)['daily_unranked']
    assert len(a.get('/api/daily/leaderboard').get_json()['leaderboard']) == 3


def test_daily_concurrent_skips_only_replace_once(daily_clients):
    a, b = daily_clients
    first = _start(a, 'А')['location']
    other = _start(b, 'Б')['location']
    with ThreadPoolExecutor(2) as workers:
        results = list(workers.map(_skip, (a, b), (first, other)))
    assert _point(results[0]) == _point(results[1]) != _point(first)
    assert [r['location_version'] for r in results] == [1, 1]
    assert sum(bool(r.get('replayed')) for r in results) == 1


def test_daily_skip_after_ready_is_local_and_excluded_from_daily_top(app, daily_clients):
    a, b = daily_clients
    original = _start(a, 'А')['location']
    before = _start(b, 'Б')['location']
    assert a.post('/api/game/ready', json=original).status_code == 200
    alternate = _skip(b, before)
    assert alternate['daily_unranked']
    assert _point(alternate) != _point(original)
    assert _point(a.get('/api/game/location').get_json()) == _point(original)
    assert _point(_start(app.test_client(), 'В')['location']) == _point(original)
    resumed = _start(b, 'Б')
    assert resumed['resumed'] and resumed['daily_unranked']
    assert b.get('/api/game/resume').get_json()['daily_unranked']
    assert _finish(b, alternate)['daily_unranked']
    assert not _finish(a, original)['daily_unranked']
    assert [row['player_name'] for row in b.get('/api/daily/leaderboard').get_json()['leaderboard']] == ['А']
    info = b.get('/api/daily').get_json()
    assert info['played'] and info['daily_unranked'] and info['your_score'] == 25000
    again = b.post('/api/game/start', json={'daily': True})
    assert again.status_code == 409 and again.get_json()['daily_unranked']


def test_daily_answer_without_ready_also_freezes_shared_point(daily_clients):
    a, b = daily_clients
    first = _start(a, 'А')['location']
    other = _start(b, 'Б')['location']
    assert a.post('/api/game/guess', json=first).get_json()['round'] == 1
    assert _skip(b, other)['daily_unranked']


def test_unranked_player_cannot_change_or_freeze_later_ranked_rounds(daily_clients):
    a, b = daily_clients
    first = _start(a, 'А')['location']
    other = _start(b, 'Б')['location']
    second = guess_at_target(a, first)['next_location']
    alternate = _skip(b, other)
    assert alternate['daily_unranked']
    other_second = guess_at_target(b, alternate)['next_location']
    private = _skip(b, other_second)
    assert a.get('/api/game/location').get_json() == second
    assert b.post('/api/game/ready', json=private).status_code == 200
    shared = _skip(a, second)
    assert not shared['daily_unranked']
    assert b.get('/api/game/location').get_json() == private


def test_different_scoring_point_on_same_unverified_candidate_is_unranked(app):
    a, b = app.test_client(), app.test_client()
    first = _start(a, 'А')['location']
    other = _start(b, 'Б')['location']
    assert _point(first) == _point(other)
    answer = guess_at_target(a, first, panorama_latitude=first['latitude'] + 0.002,
                             panorama_longitude=first['longitude'])
    assert not answer['daily_unranked']
    assert guess_at_target(b, other)['daily_unranked']


def test_network_failure_does_not_replace_shared_point(daily_clients):
    a, b = daily_clients
    first = _start(a, 'А')['location']
    other = _start(b, 'Б')['location']
    retry = _skip(a, first, 'network_error')
    assert _point(retry) == _point(first)
    assert retry['location_version'] == 0
    assert b.get('/api/game/location').get_json() == other


def test_late_loss_of_a_future_round_preserves_progress(app, daily_clients):
    a, b = daily_clients
    first = _start(a, 'А')['location']
    second = guess_at_target(a, first)['next_location']
    other = _start(b, 'Б')
    replaced = _skip(a, second)
    assert replaced['round'] == 2
    assert _point(guess_at_target(b, other['location'])['next_location']) == _point(replaced)
    with app.app_context():
        assert db.session.get(GameSession, other['game_id']).total_score == 5000
        assert db.session.get(GameRound, first['round_id']).skips == 0


def test_replaced_challenge_is_marked_as_incomparable(client, app):
    original = client.post('/api/game/start', json={}).get_json()['location']
    token = _finish(client, original)['challenge_token']
    for replace in (False, True):
        other = app.test_client()
        first = other.post('/api/game/start', json={'challenge_token': token}).get_json()['location']
        result = _finish(other, _skip(other, first) if replace else first)
        assert result['challenge']['locations_changed'] is replace
        assert result['challenge']['opponent_score'] == 25000
        assert result['challenge']['your_score'] == 25000
