"""Backend/API integration административных районов."""

import gzip

import pytest


def _start_district(client, district_id='petrogradsky', **extra):
    payload = {'difficulty': 'district', 'district_id': district_id}
    payload.update(extra)
    return client.post('/api/game/start', json=payload)


def _validate_location(client, location):
    return client.post('/api/game/validate_panorama', json={
        'round_id': location['round_id'],
        'location_version': location['location_version'],
        'latitude': location['latitude'],
        'longitude': location['longitude'],
    })


def _finish_district_game(client):
    locations = []
    for _ in range(5):
        location = client.get('/api/game/location').get_json()
        locations.append(location)
        assert _validate_location(client, location).get_json() == {'valid': True}
        result = client.post('/api/game/guess', json={
            'round_id': location['round_id'],
            'location_version': location['location_version'],
            'latitude': location['latitude'],
            'longitude': location['longitude'],
            'panorama_latitude': location['latitude'],
            'panorama_longitude': location['longitude'],
        })
        assert result.status_code == 200
    return locations


def test_district_geometry_route_is_local_and_conditionally_cached(client):
    response = client.get('/api/districts/geometry')

    assert response.status_code == 200
    assert response.mimetype == 'application/geo+json'
    assert len(response.get_json()['features']) == 18
    assert response.headers.get('ETag')
    assert 'no-cache' in response.headers.get('Cache-Control', '')

    cached = client.get('/api/districts/geometry', headers={
        'If-None-Match': response.headers['ETag'],
    })
    assert cached.status_code == 304


def test_picker_map_is_compressed_and_revalidates_per_encoding(client):
    url = '/api/districts/map'
    plain = client.get(url, headers={'Accept-Encoding': 'gzip;q=0'})
    assert plain.status_code == 200 and plain.is_json
    assert 'Content-Encoding' not in plain.headers
    assert len(plain.data) < 70_000
    assert 'Accept-Encoding' in plain.vary
    assert plain.cache_control.no_cache

    headers = {'Accept-Encoding': 'gzip', 'If-None-Match': plain.headers['ETag']}
    packed = client.get(url, headers=headers)
    assert packed.status_code == 200
    assert packed.headers['Content-Encoding'] == 'gzip'
    assert 'Accept-Encoding' in packed.vary
    assert len(packed.data) < 30_000
    assert gzip.decompress(packed.data) == plain.data
    headers['If-None-Match'] = packed.headers['ETag']
    cached = client.get(url, headers=headers)
    assert cached.status_code == 304
    assert 'Accept-Encoding' in cached.vary


def test_start_accepts_valid_district_and_generates_all_rounds_inside(client, app_module):
    from districts import point_in_district
    from models import GameRound, GameSession

    response = _start_district(client)
    assert response.status_code == 200
    body = response.get_json()
    assert body['difficulty'] == 'district'
    assert body['district_id'] == 'petrogradsky'
    assert body['district_name'] == 'Петроградский район'
    assert body['difficulty_name'] == 'Петроградский район'
    assert body['location']['district_id'] == 'petrogradsky'

    with app_module.app.app_context():
        game = GameSession.query.one()
        assert (game.difficulty, game.district_id) == ('district', 'petrogradsky')
        rounds = GameRound.query.order_by(GameRound.round_number).all()
        assert len(rounds) == 5
        assert all(point_in_district(
            rnd.gen_latitude, rnd.gen_longitude, game.district_id
        ) for rnd in rounds)


def test_small_district_pool_does_not_repeat_generated_round_points(
        app, monkeypatch):
    """Даже повторные ответы генератора не создают одинаковые раунды."""
    from models import VerifiedPoint, db
    from pool import choose_round_candidates

    points = [
        (59.947, 30.3159),
        (59.948, 30.3159),
        (59.949, 30.3159),
        (59.950, 30.3159),
        (59.951, 30.3159),
    ]
    generated = iter(point for point in points for _ in range(2))
    monkeypatch.setattr('pool.generate_district_point', lambda _district: next(generated))
    monkeypatch.setattr('pool.random.random', lambda: 0.0)

    with app.app_context():
        db.session.add(VerifiedPoint(
            latitude=points[0][0], longitude=points[0][1],
            lat_key=int(round(points[0][0] * 10000)),
            lon_key=int(round(points[0][1] * 10000)),
            dist_from_center_km=1.0,
            district_id='petrogradsky',
        ))
        db.session.commit()
        candidates = choose_round_candidates(
            'district', 5, district_id='petrogradsky'
        )

    assert [(lat, lon) for lat, lon, _source in candidates] == points
    assert [source for _lat, _lon, source in candidates] == [
        'pool', 'explore', 'explore', 'explore', 'explore'
    ]


@pytest.mark.parametrize('latitude_offset', [0.0, 0.00005])
def test_duplicate_panorama_is_replaced_without_poisoning_pool(
        client, app_module, monkeypatch, latitude_offset):
    """Две близкие исходные точки не должны показать одну съёмку дважды."""
    from models import GameRound, VerifiedPoint

    started = _start_district(client).get_json()
    assert started['location']['round'] == 1
    first_seed = (59.947, 30.3159)
    second_seed = (59.948, 30.3159)
    panorama = (59.9475, 30.3159)
    replacement = (59.952, 30.3159)

    with app_module.app.app_context():
        rounds = GameRound.query.order_by(GameRound.round_number).all()
        rounds[0].gen_latitude, rounds[0].gen_longitude = first_seed
        rounds[1].gen_latitude, rounds[1].gen_longitude = second_seed
        app_module.db.session.commit()

    first = client.get('/api/game/location').get_json()
    validated = client.post('/api/game/validate_panorama', json={
        'round_id': first['round_id'],
        'location_version': first['location_version'],
        'latitude': panorama[0], 'longitude': panorama[1],
    })
    assert validated.status_code == 200
    assert validated.get_json() == {'valid': True}
    assert client.post('/api/game/ready', json={
        'round_id': first['round_id'],
        'location_version': first['location_version'],
    }).status_code == 200
    guessed = client.post('/api/game/guess', json={
        'round_id': first['round_id'],
        'location_version': first['location_version'],
        'latitude': panorama[0], 'longitude': panorama[1],
        'panorama_latitude': panorama[0],
        'panorama_longitude': panorama[1],
    })
    assert guessed.status_code == 200

    second = client.get('/api/game/location').get_json()
    assert (second['latitude'], second['longitude']) == second_seed
    duplicate = client.post('/api/game/validate_panorama', json={
        'round_id': second['round_id'],
        'location_version': second['location_version'],
        'latitude': panorama[0] + latitude_offset,
        'longitude': panorama[1],
    })
    assert duplicate.status_code == 200
    assert duplicate.get_json() == {
        'valid': False, 'reason': 'duplicate_panorama'
    }

    monkeypatch.setattr('pool.generate_district_point', lambda _district: replacement)
    skipped = client.post('/api/game/skip_location', json={
        'round_id': second['round_id'],
        'location_version': second['location_version'],
        'reason': 'duplicate_panorama',
    })
    assert skipped.status_code == 200
    assert (skipped.get_json()['latitude'], skipped.get_json()['longitude']) == replacement
    with app_module.app.app_context():
        assert VerifiedPoint.query.one().fail_count == 0
        assert app_module.db.session.get(GameRound, second['round_id']).actual_latitude is None


def test_duplicate_recovery_prefers_distant_verified_point_in_same_district(
        client, app_module, monkeypatch):
    """После повтора выбираем доступную съёмку подальше от сыгранной."""
    from districts import point_in_district
    from models import GameRound, VerifiedPoint

    started = _start_district(client).get_json()
    played = (59.9475, 30.3159)
    nearby = (59.949, 30.3159)
    distant = (59.965, 30.3159)
    assert all(point_in_district(*point, 'petrogradsky')
               for point in (played, nearby, distant))

    with app_module.app.app_context():
        rounds = GameRound.query.order_by(GameRound.round_number).all()
        for rnd, lat in zip(rounds, (59.9475, 59.948, 59.952, 59.956, 59.960)):
            rnd.gen_latitude, rnd.gen_longitude = lat, 30.3159
        app_module.db.session.commit()

    first = client.get('/api/game/location').get_json()
    assert first['round_id'] == started['location']['round_id']
    assert client.post('/api/game/validate_panorama', json={
        'round_id': first['round_id'],
        'location_version': first['location_version'],
        'latitude': played[0], 'longitude': played[1],
    }).get_json() == {'valid': True}
    assert client.post('/api/game/guess', json={
        'round_id': first['round_id'],
        'location_version': first['location_version'],
        'latitude': played[0], 'longitude': played[1],
        'panorama_latitude': played[0], 'panorama_longitude': played[1],
    }).status_code == 200

    with app_module.app.app_context():
        for latitude, longitude in (nearby, distant):
            app_module.db.session.add(VerifiedPoint(
                latitude=latitude, longitude=longitude,
                lat_key=int(round(latitude * 10000)),
                lon_key=int(round(longitude * 10000)),
                dist_from_center_km=1.0,
                district_id='petrogradsky',
            ))
        app_module.db.session.commit()

    second = client.get('/api/game/location').get_json()
    assert client.post('/api/game/validate_panorama', json={
        'round_id': second['round_id'],
        'location_version': second['location_version'],
        'latitude': played[0], 'longitude': played[1],
    }).get_json() == {'valid': False, 'reason': 'duplicate_panorama'}
    skipped = client.post('/api/game/skip_location', json={
        'round_id': second['round_id'],
        'location_version': second['location_version'],
        'reason': 'duplicate_panorama',
    })

    assert skipped.status_code == 200
    assert (skipped.get_json()['latitude'], skipped.get_json()['longitude']) == distant
    assert point_in_district(*distant, 'petrogradsky')
    with app_module.app.app_context():
        assert all(point.fail_count == 0 for point in VerifiedPoint.query.all())

        # Если все известные точки уже заняты, исследовательская замена тоже
        # должна отдаляться от сыгранной съёмки, когда район это позволяет.
        from pool import choose_round_candidates
        generated = [
            (latitude, 30.3159) for latitude in
            (59.9485, 59.9495, 59.9500, 59.9505, 59.9510, 59.9515,
             59.9525, 59.9530, 59.9535, 59.9540, 59.9545, 59.9700)
        ]
        assert all(point_in_district(*point, 'petrogradsky')
                   for point in generated)
        generated_iter = iter(generated)
        monkeypatch.setattr(
            'pool.generate_district_point', lambda _district: next(generated_iter)
        )
        candidate = choose_round_candidates(
            'district', 1, district_id='petrogradsky', prefer_pool=True,
            exclude=[played, nearby, distant], avoid=[played],
        )[0]
        assert candidate == (*generated[-1], 'explore')


def test_district_recovery_can_use_verified_point_reserved_for_future_round(
        client, app_module, monkeypatch):
    """Текущий раунд не теряет известную съёмку из будущего раунда."""
    from models import GameRound, VerifiedPoint

    _start_district(client)
    played = (59.947, 30.3159)
    future_point = (59.960, 30.3159)
    new_future_point = (59.953, 30.3159)
    with app_module.app.app_context():
        rounds = GameRound.query.order_by(GameRound.round_number).all()
        for rnd, lat in zip(rounds, (59.947, 59.948, 59.960, 59.951, 59.955)):
            rnd.gen_latitude, rnd.gen_longitude = lat, 30.3159
        # Раунд из пула создаётся с известным местом съёмки.
        rounds[2].location_source = 'pool'
        rounds[2].actual_latitude, rounds[2].actual_longitude = future_point
        app_module.db.session.commit()

    first = client.get('/api/game/location').get_json()
    assert client.post('/api/game/validate_panorama', json={
        'round_id': first['round_id'],
        'location_version': first['location_version'],
        'latitude': played[0], 'longitude': played[1],
    }).get_json() == {'valid': True}
    assert client.post('/api/game/guess', json={
        'round_id': first['round_id'],
        'location_version': first['location_version'],
        'latitude': played[0], 'longitude': played[1],
        'panorama_latitude': played[0], 'panorama_longitude': played[1],
    }).status_code == 200

    with app_module.app.app_context():
        app_module.db.session.add(VerifiedPoint(
            latitude=future_point[0], longitude=future_point[1],
            lat_key=int(round(future_point[0] * 10000)),
            lon_key=int(round(future_point[1] * 10000)),
            dist_from_center_km=1.0, district_id='petrogradsky',
        ))
        app_module.db.session.commit()

    monkeypatch.setattr('pool.generate_district_point', lambda _district: new_future_point)
    second = client.get('/api/game/location').get_json()
    skipped = client.post('/api/game/skip_location', json={
        'round_id': second['round_id'],
        'location_version': second['location_version'],
        'reason': 'duplicate_panorama',
    })
    assert skipped.status_code == 200
    assert (skipped.get_json()['latitude'], skipped.get_json()['longitude']) == future_point
    # Известное место переезжает вместе с точкой.
    assert skipped.get_json()['max_panorama_drift_km'] == 0.1
    with app_module.app.app_context():
        current = app_module.db.session.get(GameRound, second['round_id'])
        assert (current.actual_latitude, current.actual_longitude) == future_point
        future = GameRound.query.filter_by(round_number=3).one()
        assert (future.gen_latitude, future.gen_longitude) == new_future_point
        assert future.location_source == 'explore'
        assert future.actual_latitude is None


def test_hard_start_generates_all_rounds_inside_exact_city(client, app_module):
    from districts import point_in_city
    from models import GameRound, GameSession

    response = client.post('/api/game/start', json={'difficulty': 'hard'})

    assert response.status_code == 200
    body = response.get_json()
    assert body['difficulty'] == 'hard'
    assert body['difficulty_name'] == 'Весь город'
    assert body['location']['requires_spatial_validation'] is True
    with app_module.app.app_context():
        game = GameSession.query.one()
        rounds = GameRound.query.order_by(GameRound.round_number).all()
        assert game.district_id is None
        assert len(rounds) == 5
        assert all(point_in_city(
            rnd.gen_latitude, rnd.gen_longitude
        ) for rnd in rounds)


def test_start_rejects_unknown_or_ambiguous_district(client):
    missing = client.post('/api/game/start', json={'difficulty': 'district'})
    unknown = _start_district(client, 'not-a-district')
    ambiguous = client.post('/api/game/start', json={
        'difficulty': 'hard', 'district_id': 'petrogradsky',
    })

    assert missing.status_code == 400
    assert unknown.status_code == 400
    assert ambiguous.status_code == 400

    # Обратная совместимость старого API не изменилась.
    legacy = client.post('/api/game/start', json={'difficulty': 'bogus'})
    assert legacy.status_code == 200
    assert legacy.get_json()['difficulty'] == 'medium'
    assert legacy.get_json()['district_id'] is None


def test_skip_keeps_replacement_inside_same_district(client):
    from districts import point_in_district

    first = _start_district(client, 'kronshtadtsky').get_json()['location']
    skipped = client.post('/api/game/skip_location', json={
        'round_id': first['round_id'],
        'location_version': first['location_version'],
        'reason': 'no_coverage',
    })

    assert skipped.status_code == 200
    location = skipped.get_json()
    assert location['district_id'] == 'kronshtadtsky'
    assert location['location_version'] == 1
    assert point_in_district(
        location['latitude'], location['longitude'], 'kronshtadtsky'
    )


def test_validate_panorama_rejects_neighbouring_district_before_ready(client, app_module):
    from models import GameRound

    location = _start_district(client).get_json()['location']
    # Две точки в 22 м по разные стороны общей границы
    # Петроградского и Василеостровского районов.
    inside = (59.9457, 30.3159)
    outside = (59.9455, 30.3159)
    with app_module.app.app_context():
        rnd = app_module.db.session.get(GameRound, location['round_id'])
        rnd.gen_latitude, rnd.gen_longitude = inside
        app_module.db.session.commit()

    not_ready = client.post('/api/game/ready', json={
        'round_id': location['round_id'], 'location_version': 0,
    })
    assert not_ready.status_code == 409
    assert not_ready.get_json()['reason'] == 'panorama_not_validated'

    rejected = client.post('/api/game/validate_panorama', json={
        'round_id': location['round_id'], 'location_version': 0,
        'latitude': outside[0], 'longitude': outside[1],
    })
    assert rejected.status_code == 200
    assert rejected.get_json() == {'valid': False, 'reason': 'outside_district'}

    accepted = client.post('/api/game/validate_panorama', json={
        'round_id': location['round_id'], 'location_version': 0,
        'latitude': inside[0], 'longitude': inside[1],
    })
    assert accepted.get_json() == {'valid': True}
    assert client.post('/api/game/ready', json={
        'round_id': location['round_id'],
        'location_version': location['location_version'],
    }).status_code == 200


def test_stale_panorama_validation_cannot_mutate_skipped_location(client, app):
    from models import GameRound, VerifiedPoint, db

    first = _start_district(client).get_json()['location']
    skipped = client.post('/api/game/skip_location', json={
        'round_id': first['round_id'], 'location_version': 0,
        'reason': 'outside_district',
    })
    assert skipped.status_code == 200
    replacement = skipped.get_json()

    stale = _validate_location(client, first)
    assert stale.status_code == 409
    with app.app_context():
        rnd = db.session.get(GameRound, first['round_id'])
        assert (rnd.gen_latitude, rnd.gen_longitude) == (
            replacement['latitude'], replacement['longitude'],
        )
        assert rnd.skips == replacement['location_version'] == 1
        assert rnd.actual_latitude is None
        assert rnd.actual_longitude is None
        assert VerifiedPoint.query.count() == 0


def test_guess_rechecks_district_and_keeps_prevalidated_point(client, app_module):
    from models import GameRound, GameSession

    location = _start_district(client).get_json()['location']
    inside = (59.9457, 30.3159)
    outside = (59.9455, 30.3159)
    with app_module.app.app_context():
        rnd = app_module.db.session.get(GameRound, location['round_id'])
        rnd.gen_latitude, rnd.gen_longitude = inside
        app_module.db.session.commit()

    guess_body = {
        'round_id': location['round_id'],
        'location_version': location['location_version'],
        'latitude': inside[0], 'longitude': inside[1],
        'panorama_latitude': outside[0], 'panorama_longitude': outside[1],
    }
    # Без предварительной проверки /guess сам проверяет район панорамы.
    rejected = client.post('/api/game/guess', json=guess_body)
    assert rejected.status_code == 409
    assert rejected.get_json()['reason'] == 'outside_district'
    with app_module.app.app_context():
        rnd = app_module.db.session.get(GameRound, location['round_id'])
        game = GameSession.query.one()
        assert rnd.actual_latitude is None
        assert rnd.answered_at is None
        assert game.current_round == 0

    # Проверенное место зафиксировано: другая позиция в /guess его не сдвигает.
    client.post('/api/game/validate_panorama', json={
        'round_id': location['round_id'], 'location_version': 0,
        'latitude': inside[0], 'longitude': inside[1],
    })
    accepted = client.post('/api/game/guess', json=guess_body)
    assert accepted.status_code == 200
    assert accepted.get_json()['correct_location'] == {
        'latitude': inside[0], 'longitude': inside[1],
    }
    with app_module.app.app_context():
        rnd = app_module.db.session.get(GameRound, location['round_id'])
        assert (rnd.actual_latitude, rnd.actual_longitude) == inside


def test_hard_preflight_ready_and_guess_enforce_exact_city(client, app_module):
    from models import GameRound, GameSession

    location = client.post(
        '/api/game/start', json={'difficulty': 'hard'}
    ).get_json()['location']
    # Две близкие точки у западной границы Кировского района: первая внутри
    # canonical union, вторая примерно в 150 м от неё, но уже снаружи.
    inside = (59.9140, 30.2422)
    outside = (59.915318, 30.242204)
    with app_module.app.app_context():
        rnd = app_module.db.session.get(GameRound, location['round_id'])
        rnd.gen_latitude, rnd.gen_longitude = inside
        app_module.db.session.commit()

    not_ready = client.post('/api/game/ready', json={
        'round_id': location['round_id'], 'location_version': 0,
    })
    assert not_ready.status_code == 409
    assert not_ready.get_json()['reason'] == 'panorama_not_validated'

    guess_body = {
        'round_id': location['round_id'],
        'location_version': location['location_version'],
        'latitude': inside[0], 'longitude': inside[1],
        'panorama_latitude': outside[0], 'panorama_longitude': outside[1],
    }
    rejected_guess = client.post('/api/game/guess', json=guess_body)
    assert rejected_guess.status_code == 409
    assert rejected_guess.get_json()['reason'] == 'outside_city'
    with app_module.app.app_context():
        rnd = app_module.db.session.get(GameRound, location['round_id'])
        game = GameSession.query.one()
        assert rnd.actual_latitude is None
        assert rnd.answered_at is None
        assert game.current_round == 0

    rejected = client.post('/api/game/validate_panorama', json={
        'round_id': location['round_id'], 'location_version': 0,
        'latitude': outside[0], 'longitude': outside[1],
    })
    assert rejected.status_code == 200
    assert rejected.get_json() == {'valid': False, 'reason': 'outside_city'}

    accepted = client.post('/api/game/validate_panorama', json={
        'round_id': location['round_id'], 'location_version': 0,
        'latitude': inside[0], 'longitude': inside[1],
    })
    assert accepted.get_json() == {'valid': True}
    assert client.post('/api/game/ready', json={
        'round_id': location['round_id'],
        'location_version': location['location_version'],
    }).status_code == 200

    accepted = client.post('/api/game/guess', json=guess_body)
    assert accepted.status_code == 200
    assert accepted.get_json()['correct_location'] == {
        'latitude': inside[0], 'longitude': inside[1],
    }


def test_outside_city_skip_does_not_poison_pool(client, app_module):
    from districts import point_in_city
    from models import VerifiedPoint
    from pool import add_verified_point

    location = client.post(
        '/api/game/start', json={'difficulty': 'hard'}
    ).get_json()['location']
    with app_module.app.app_context():
        add_verified_point(location['latitude'], location['longitude'])
        original = VerifiedPoint.query.one()
        original_id = original.id

    skipped = client.post('/api/game/skip_location', json={
        'round_id': location['round_id'],
        'location_version': location['location_version'],
        'reason': 'outside_city',
    })

    assert skipped.status_code == 200
    assert point_in_city(skipped.get_json()['latitude'], skipped.get_json()['longitude'])
    with app_module.app.app_context():
        assert app_module.db.session.get(VerifiedPoint, original_id).fail_count == 0


def test_city_pool_uses_any_inside_district_and_excludes_outside_point(
        app, app_module, monkeypatch):
    from models import VerifiedPoint
    from pool import add_verified_point, choose_round_candidates

    kronstadt = (59.9911, 29.7770)
    outside_city = (59.915318, 30.242204)
    with app.app_context():
        add_verified_point(*kronstadt)
        add_verified_point(*outside_city)
        points = VerifiedPoint.query.order_by(VerifiedPoint.id).all()
        assert [point.district_id for point in points] == ['kronshtadtsky', None]

        monkeypatch.setattr('random.random', lambda: 0.0)
        district_candidate = choose_round_candidates(
            'district', 1, district_id='kronshtadtsky'
        )[0]
        hard_candidate = choose_round_candidates('hard', 1, prefer_pool=True)[0]

    assert district_candidate == (*kronstadt, 'pool')
    assert hard_candidate == (*kronstadt, 'pool_recovery')


def test_district_challenge_results_and_leaderboard_keep_metadata(client, app):
    started = _start_district(client, player_name='Автор').get_json()
    assert started['district_id'] == 'petrogradsky'
    author_locations = _finish_district_game(client)
    results = client.get('/api/game/results').get_json()
    token = results['challenge_token']
    assert results['district_id'] == 'petrogradsky'
    assert results['district_name'] == 'Петроградский район'

    info = client.get(f'/api/challenge/{token}').get_json()
    assert info['difficulty'] == 'district'
    assert info['district_id'] == 'petrogradsky'

    friend = app.test_client()
    friend_start = friend.post('/api/game/start', json={
        'challenge_token': token, 'district_id': 'kurortny',
    }).get_json()
    assert friend_start['difficulty'] == 'district'
    assert friend_start['district_id'] == 'petrogradsky'
    friend_points = []
    for _ in range(5):
        location = friend.get('/api/game/location').get_json()
        friend_points.append((location['latitude'], location['longitude']))
        assert location['district_id'] == 'petrogradsky'
        friend.post('/api/game/guess', json={
            'round_id': location['round_id'],
            'location_version': location['location_version'],
            'latitude': location['latitude'], 'longitude': location['longitude'],
        })
    assert friend_points == [
        (location['latitude'], location['longitude']) for location in author_locations
    ]

    board = client.get(
        '/api/leaderboard?difficulty=district&district_id=petrogradsky'
    ).get_json()
    assert board['district_id'] == 'petrogradsky'
    assert board['leaderboard'][0]['district_name'] == 'Петроградский район'


def test_legacy_hard_challenge_with_stored_outside_point_remains_playable(
        client, app_module):
    from models import GameRound, GameSession, utcnow

    outside_city = (59.915318, 30.242204)
    with app_module.app.app_context():
        source = GameSession(
            player_name='Автор старого челленджа',
            difficulty='hard',
            panorama_rules_version=0,
            total_score=25000,
            current_round=5,
            challenge_token='legacy-hard-challenge',
            completed_at=utcnow(),
        )
        app_module.db.session.add(source)
        app_module.db.session.flush()
        for round_number in range(1, 6):
            app_module.db.session.add(GameRound(
                session_id=source.id,
                round_number=round_number,
                gen_latitude=outside_city[0],
                gen_longitude=outside_city[1],
                actual_latitude=outside_city[0],
                actual_longitude=outside_city[1],
                answered_at=utcnow(),
                score=5000,
            ))
        app_module.db.session.commit()

    started = client.post('/api/game/start', json={
        'challenge_token': 'legacy-hard-challenge',
    })

    assert started.status_code == 200
    location = started.get_json()['location']
    assert (location['latitude'], location['longitude']) == outside_city
    assert location['requires_spatial_validation'] is False
    assert client.post('/api/game/ready', json={
        'round_id': location['round_id'],
        'location_version': location['location_version'],
    }).status_code == 200
    guessed = client.post('/api/game/guess', json={
        'round_id': location['round_id'],
        'location_version': location['location_version'],
        'latitude': outside_city[0], 'longitude': outside_city[1],
        'panorama_latitude': outside_city[0],
        'panorama_longitude': outside_city[1],
    })
    assert guessed.status_code == 200


def test_challenge_of_unavailable_district_is_marked(client, app):
    from models import GameSession, db, utcnow
    with app.app_context():
        db.session.add(GameSession(
            player_name='Автор', difficulty='district', district_id='removed-district',
            current_round=5, completed_at=utcnow(), challenge_token='old-district-token',
        ))
        db.session.commit()

    response = client.post('/api/game/start', json={'challenge_token': 'old-district-token'})
    assert response.status_code == 409
    assert response.get_json()['reason'] == 'challenge_district_unavailable'
