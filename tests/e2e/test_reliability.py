"""Возобновление, потерянные ответы и независимые партии в одном браузере."""
import json
import re
from pathlib import Path

import pytest
from playwright.sync_api import expect


def _wait_round(page, number=1):
    expect(page.locator('#current-round')).to_have_text(str(number))
    expect(page.locator('#panorama-player .stub-pano')).to_be_visible(timeout=10000)
    expect(page.locator('#photo-overlay')).to_be_hidden(timeout=10000)
    # На прогретом раунде оверлей не успевает появиться, а Player добавлен
    # в DOM до первого кадра. Только после кадра включаются ввод и таймер.
    # wait_for_function проверяет истинность результата синхронно. Если
    # импортировать модуль внутри условия, Promise пройдёт с первой попытки.
    state = page.evaluate_handle("async () => (await import('/static/js/state.js')).state")
    try:
        page.wait_for_function("""({state, number}) =>
            state.currentLocation?.round === number &&
            state.roundInteractive && !state.roundLoading &&
            (!state.game.timeLimit || Number.isFinite(state.roundDeadline))
        """, arg={'state': state, 'number': number}, timeout=10000)
    finally:
        state.dispose()


def _answer(page):
    page.locator('#map').click(position={'x': 100, 'y': 100})
    page.locator('#guess-btn').click()


def _result(page):
    expect(page.locator('#result-screen')).to_have_class(re.compile('active'), timeout=10000)


def _stub_second_tab(page):
    other = page.context.new_page()
    stub = Path(__file__).with_name('ymaps_stub.js').read_text()
    other.route('**/api-maps.yandex.ru/**', lambda route: route.fulfill(
        status=200, content_type='application/javascript', body=stub))
    return other


@pytest.mark.parametrize('bad_body', ['{"score":', '{}', 'null', '[]', '{"round_id":-2}'])
def test_damaged_success_replays_saved_guess(page, server, bad_body):
    requests = []

    def damaged(route):
        requests.append(route.request.post_data_json)
        response = route.fetch()
        assert response.status == 200
        if len(requests) == 1:
            route.fulfill(status=200, content_type='application/json', body=bad_body)
        else:
            assert response.json()['replayed']
            route.fulfill(response=response)

    page.route('**/api/game/guess', damaged)
    page.goto(server)
    page.locator('#start-btn').click()
    _wait_round(page)
    _answer(page)
    _result(page)
    assert len(requests) == 2 and requests[0] == requests[1]
    page.locator('#next-round-btn').click()
    _wait_round(page, 2)
    assert page.evaluate('window.__ymapsStats.panoramaPlayersActive') == 1


def test_repeated_bad_response_allows_retrying_only_original_answer(page, server):
    sent = []

    def broken(route):
        sent.append(route.request.post_data_json)
        route.fetch()
        route.fulfill(status=200, content_type='application/json', body='{"ok":')

    page.route('**/api/game/guess', broken)
    page.goto(server)
    page.locator('#start-btn').click()
    _wait_round(page)
    _answer(page)
    expect(page.locator('#retry-guess-btn')).to_be_visible()
    assert len(sent) == 2
    assert page.evaluate('window.__ymapsStats.panoramaPlayersActive') == 1
    expect(page.locator('#guess-btn')).to_be_disabled()
    page.unroute('**/api/game/guess')
    with page.expect_response('**/api/game/guess') as response:
        page.locator('#retry-guess-btn').click()
    assert response.value.request.post_data_json == sent[0]
    assert response.value.json()['replayed']
    _result(page)


def _short_ready(route):
    response = route.fetch()
    data = response.json()
    data['remaining_ms'] = 1800
    route.fulfill(response=response, json=data)


@pytest.mark.parametrize('marked', [True, False])
def test_timeout_freezes_the_submission_until_recovery(page, server, marked):
    sent = []

    def lose(route):
        sent.append(route.request.post_data_json)
        if len(sent) < 3:
            route.abort()
        else:
            route.continue_()

    page.route('**/api/game/ready', _short_ready)
    page.route('**/api/game/guess', lose)
    page.goto(server)
    page.locator('label[for="timer-60"]').click()
    page.locator('#start-btn').click()
    _wait_round(page)
    if marked:
        page.locator('#map').click(position={'x': 100, 'y': 100})
    expect(page.locator('#retry-guess-btn')).to_be_visible(timeout=8000)
    expect(page.locator('#timer-value')).to_have_text('0:00')
    expect(page.locator('#guess-btn')).to_be_disabled()
    # Поздний click SDK не должен сдвинуть ни маркер, ни отправляемую точку.
    page.locator('#map').dispatch_event('click', {'clientX': 123, 'clientY': 456})
    coords = page.evaluate("async () => (await import('/static/js/state.js')).state.guessCoords")
    if marked:
        assert coords == {key: sent[0][key] for key in ('latitude', 'longitude')}
        assert not sent[0].get('timed_out')
    else:
        assert coords is None and sent[0]['timed_out']
    _result(page)
    assert len(sent) == 3 and sent[0] == sent[1] == sent[2]


def test_two_tabs_and_reload_keep_first_game_and_score(page, server):
    starts = []
    page.on('request', lambda req: starts.append(req) if req.url.endswith('/api/game/start') else None)
    page.goto(server)
    page.locator('#player-name').fill('Первая вкладка')
    page.locator('#district-picker-btn').click()
    page.locator('#district-list').select_option('petrogradsky')
    page.locator('#district-confirm-btn').click()
    page.locator('label[for=timer-180]').click()
    page.get_by_role('switch').click()
    page.locator('#start-btn').click()
    _wait_round(page)
    _answer(page)
    _result(page)
    score = page.locator('#result-score').inner_text()
    other = _stub_second_tab(page)
    other.goto(server)
    other.locator('#player-name').fill('Вторая вкладка')
    other.locator('#start-btn').click()
    other.locator('#confirm-new-game').click()
    _wait_round(other)

    page.reload()
    expect(page.locator('#resume-btn')).to_be_visible()
    page.locator('#resume-btn').click()
    _wait_round(page, 2)
    expect(page.locator('#total-score')).to_have_text(score)
    expect(page.locator('#pano-home')).to_be_hidden()
    expect(page.locator('#timer-chip')).to_be_visible()
    assert page.evaluate("async () => (await import('/static/js/state.js')).state.game.districtId") == 'petrogradsky'
    assert len(starts) == 1
    for n in range(2, 6):
        _wait_round(page, n)
        _answer(page)
        _result(page)
        page.locator('#next-round-btn').click()
    expect(page.locator('#rounds-summary .round-item')).to_have_count(5)
    assert page.evaluate("async () => (await import('/static/js/state.js')).state.finalResults.player_name") == 'Первая вкладка'
    page.locator('#home-btn').click()
    expect(page.locator('#resume-btn')).to_be_hidden()

    _answer(other)
    _result(other)
    other.locator('#next-round-btn').click()
    _wait_round(other, 2)
    other.close()


def test_reload_after_expiry_cannot_grant_another_minute(page, server):
    page.goto(server)
    page.locator('label[for=timer-60]').click()
    page.locator('#start-btn').click()
    _wait_round(page)
    page.reload()

    def expired(route):
        response = route.fetch()
        data = response.json()
        data['location']['remaining_ms'] = 0
        route.fulfill(response=response, json=data)

    page.route('**/api/game/resume', expired)
    page.route('**/api/game/ready', lambda route: route.abort())
    with page.expect_request('**/api/game/guess') as guess:
        page.locator('#resume-btn').click()
    assert guess.value.post_data_json['timed_out']
    _result(page)
    expect(page.locator('#result-score')).to_have_text('0')


def test_saved_marker_and_failed_submission_survive_reload(page, server):
    page.goto(server)
    page.locator('#start-btn').click()
    _wait_round(page)
    page.locator('#map').click(position={'x': 100, 'y': 100})
    read_marker = "async () => (await import('/static/js/state.js')).state.guessCoords"
    original = page.evaluate(read_marker)
    page.reload()
    page.locator('#resume-btn').click()
    _wait_round(page)
    assert page.evaluate(read_marker) == original
    expect(page.locator('#map .stub-marker')).to_have_count(1)
    sent = []

    def interrupted(route):
        sent.append(route.request.post_data_json)
        route.abort()

    page.route('**/api/game/guess', interrupted)
    page.locator('#guess-btn').click()
    expect(page.locator('#retry-guess-btn')).to_be_visible(timeout=10000)
    # Отправка уже выбранного ответа не требует доступа к панорамам.
    page.route('**/api-maps.yandex.ru/2.1/**', lambda route: route.abort())
    page.reload()
    expect(page.locator('.api-warning')).to_contain_text('Панорамы Яндекса')
    page.unroute('**/api/game/guess')
    with page.expect_request('**/api/game/guess') as request:
        page.locator('#resume-btn').click()
    assert request.value.post_data_json == sent[0] == sent[1]
    _result(page)
    # Сбой фоновой подготовки не должен пережить восстановление связи.
    state = page.evaluate_handle("async () => (await import('/static/js/state.js')).state")
    try:
        page.wait_for_function("s => s.preloaded?.prepared?.status === 'sdk_unavailable'", arg=state)
    finally:
        state.dispose()
    page.unroute('**/api-maps.yandex.ru/2.1/**')
    page.locator('#next-round-btn').click()
    _wait_round(page, 2)
    expect(page.locator('.api-warning')).to_have_class(re.compile('hidden'))
    assert page.evaluate('window.__ymapsStats.locateCalls') == 1
    expect(page.locator('#guess-btn')).to_be_disabled()
    assert page.evaluate(read_marker) is None
    _answer(page)
    _result(page)


def test_lost_last_result_after_new_tab_can_be_reopened(page, server):
    page.goto(server)
    page.locator('#player-name').fill('Лоцман')
    page.locator('#start-btn').click()
    for n in range(1, 5):
        _wait_round(page, n)
        _answer(page)
        _result(page)
        page.locator('#next-round-btn').click()

    def commit_but_lose(route):
        response = route.fetch()
        assert response.status == 200 and response.json()['is_game_over']
        route.abort()

    page.route('**/api/game/guess', commit_but_lose)
    _wait_round(page, 5)
    _answer(page)
    expect(page.locator('#retry-guess-btn')).to_be_visible(timeout=10000)
    b = _stub_second_tab(page)
    b.goto(server)
    b.locator('#start-btn').click()
    _wait_round(b)
    # Завершённую партию можно открыть и при недоступности панорам.
    page.route('**/api-maps.yandex.ru/2.1/**', lambda route: route.abort())
    page.reload()
    expect(page.locator('.api-warning')).to_contain_text('Панорамы Яндекса')
    expect(page.locator('#resume-btn')).to_have_text('Посмотреть результаты')
    page.locator('#resume-btn').click()
    expect(page.locator('#rounds-summary .round-item')).to_have_count(5)
    assert page.evaluate("async () => (await import('/static/js/state.js')).state.finalResults.player_name") == 'Лоцман'
    assert page.evaluate('window.__ymapsStats.panoramaPlayersCreated') == 0
    b.close()


def test_session_storage_disabled_can_resume_from_cookie(page, server):
    page.add_init_script("""Object.defineProperty(window, 'sessionStorage', {
        get() { throw new Error('Storage disabled'); }
    })""")
    page.goto(server)
    page.locator('#start-btn').click()
    _wait_round(page)
    _answer(page)
    _result(page)
    page.reload()
    page.locator('#resume-btn').click()
    _wait_round(page, 2)


def test_daily_button_resumes_same_round_once_without_confirmation(page, server):
    page.goto(server)
    page.locator('#daily-btn').click()
    for number in (1, 2):
        _wait_round(page, number)
        _answer(page)
        _result(page)
        page.locator('#next-round-btn').click()
    _wait_round(page, 3)
    page.reload()
    button = page.locator('#daily-btn')
    expect(button).to_have_accessible_name('Вызов дня Раунд 3 из 5')
    expect(button.locator('.daily-play')).to_be_visible()
    expect(page.locator('#resume-btn')).to_be_hidden()
    expect(page.locator('#start-btn')).to_have_text('Начать игру')
    starts = []
    page.on('request', lambda r: starts.append(r) if r.url.endswith('/api/game/start') else None)
    button.evaluate('button => { button.click(); button.click() }')
    _wait_round(page, 3)
    assert len(starts) == 1 and starts[0].post_data_json['daily']
    expect(page.locator('#new-game-dialog')).to_be_hidden()


def test_legacy_daily_pin_moves_to_daily_button_only(page, server):
    page.goto(server)
    page.locator('#daily-btn').click()
    _wait_round(page)
    page.locator('#map').click(position={'x': 100, 'y': 110})
    page.evaluate("""() => {
        sessionStorage.setItem('spb-game', sessionStorage.getItem('spb-daily-game'));
        sessionStorage.removeItem('spb-daily-game');
    }""")
    page.reload()
    expect(page.locator('#daily-status')).to_have_text('Раунд 1 из 5')
    expect(page.locator('#resume-btn')).to_be_hidden()
    assert page.evaluate("sessionStorage.getItem('spb-game')") is None
    page.locator('#daily-btn').click()
    _wait_round(page)
    expect(page.locator('#map .stub-marker')).to_have_count(1)


@pytest.mark.parametrize('storage', [True, False])
def test_daily_and_regular_keep_separate_rounds_settings_and_pins(page, server, storage):
    if not storage:
        page.add_init_script("""Object.defineProperty(window, 'sessionStorage', {
            get() { throw new Error('Storage disabled'); }
        })""")
    page.goto(server)
    page.get_by_role('button', name='Центр', exact=True).click()
    page.get_by_role('switch').click()
    page.locator('#start-btn').click()
    _wait_round(page)
    _answer(page)
    _result(page)
    score = page.locator('#result-score').inner_text()
    page.locator('#next-round-btn').click()
    _wait_round(page, 2)
    read_pin = "async () => (await import('/static/js/state.js')).state.guessCoords"
    page.locator('#map').click(position={'x': 85, 'y': 80})
    regular_pin = page.evaluate(read_pin)
    page.reload()
    page.locator('#daily-btn').click()
    for n in (1, 2):
        _wait_round(page, n)
        assert page.evaluate(read_pin) is None
        _answer(page)
        _result(page)
        page.locator('#next-round-btn').click()
    _wait_round(page, 3)
    page.locator('#map').click(position={'x': 140, 'y': 90})
    daily_pin = page.evaluate(read_pin)
    assert daily_pin and regular_pin and daily_pin != regular_pin

    page.reload()
    expect(page.locator('#daily-status')).to_have_text('Раунд 3 из 5')
    expect(page.locator('#resume-btn')).to_have_accessible_description('Раунд 2 из 5')
    expect(page.locator('#territory-value')).to_have_text('Центр')
    expect(page.get_by_role('switch')).not_to_be_checked()
    page.locator('#resume-btn').click()
    _wait_round(page, 2)
    expect(page.locator('#total-score')).to_have_text(score)
    assert page.evaluate(read_pin) == (regular_pin if storage else None)
    page.reload()
    page.locator('#daily-btn').click()
    _wait_round(page, 3)
    assert page.evaluate(read_pin) == (daily_pin if storage else None)
    for n in (3, 4, 5):
        _wait_round(page, n)
        _answer(page)
        _result(page)
        page.locator('#next-round-btn').click()
    page.locator('#home-btn').click()
    expect(page.locator('.daily-check')).to_be_visible()
    expect(page.locator('#resume-btn')).to_have_accessible_description('Раунд 2 из 5')
    page.locator('#resume-btn').click()
    _wait_round(page, 2)
    assert page.evaluate(read_pin) == (regular_pin if storage else None)
    expect(page.locator('#total-score')).to_have_text(score)


@pytest.mark.parametrize('daily', [False, True])
def test_switching_modes_preserves_unconfirmed_answer(page, server, daily):
    page.goto(server)
    page.locator('#daily-btn' if daily else '#start-btn').click()
    _wait_round(page)
    sent = []

    def interrupted(route):
        sent.append(route.request.post_data_json)
        route.abort()

    page.route('**/api/game/guess', interrupted)
    _answer(page)
    expect(page.locator('#retry-guess-btn')).to_be_visible(timeout=10000)
    page.locator('#guess-back-btn').click()
    page.unroute('**/api/game/guess')
    page.locator('#start-btn' if daily else '#daily-btn').click()
    _wait_round(page)
    expect(page.locator('#guess-btn')).to_be_disabled()
    # В обоих режимах сохранённый ответ можно отправить и при сбое панорам.
    page.route('**/api-maps.yandex.ru/2.1/**', lambda route: route.abort())
    page.reload()
    expect(page.locator('#launch-note')).to_contain_text('Панорамы Яндекса')
    with page.expect_request('**/api/game/guess') as replay:
        page.locator('#daily-btn' if daily else '#resume-btn').click()
    assert replay.value.post_data_json == sent[0]
    _result(page)


@pytest.mark.parametrize('ready', [True, False])
def test_daily_warns_about_active_timer_and_keeps_original_deadline(page, server, ready):
    if not ready:
        page.route('**/api/game/ready', lambda route: route.abort())
    page.goto(server)
    page.locator('label[for=timer-60]').click()
    page.locator('#start-btn').click()
    _wait_round(page)
    read_deadline = "async () => (await import('/static/js/state.js')).state.roundDeadline"
    deadline = page.evaluate(read_deadline)
    page.reload()
    daily = page.locator('#daily-btn')
    daily.click()
    dialog = page.locator('#new-game-dialog')
    expect(dialog).to_have_accessible_name('Перейти к вызову дня?')
    expect(dialog).to_contain_text('таймер раунда продолжит идти')
    expect(dialog).not_to_contain_text('потерян')
    page.locator('#cancel-new-game').click()
    page.locator('#start-btn').click()
    expect(dialog).to_have_accessible_name('Начать новую игру?')
    expect(dialog).to_contain_text('прогресс будет потерян')
    page.keyboard.press('Escape')
    daily.click()
    page.locator('#confirm-new-game').click()
    _wait_round(page)
    expect(page.locator('#timer-chip')).to_be_hidden()
    page.reload()
    page.locator('#resume-btn').click()
    _wait_round(page)
    assert page.evaluate(read_deadline) <= deadline


def test_daily_skips_timer_warning_between_rounds_and_after_expiry(page, server):
    page.clock.install()
    page.goto(server)
    page.locator('label[for=timer-60]').click()
    page.locator('#start-btn').click()
    _wait_round(page)
    _answer(page)
    _result(page)
    page.reload()
    page.locator('#daily-btn').click()
    _wait_round(page)
    page.reload()
    page.locator('#resume-btn').click()
    _wait_round(page, 2)
    page.reload()
    expect(page.locator('#daily-status')).to_have_text('Раунд 1 из 5')
    page.clock.fast_forward(65000)
    page.locator('#daily-btn').click()
    _wait_round(page)
    expect(page.locator('#timer-chip')).to_be_hidden()


def test_first_daily_with_regular_save_does_not_wait_for_stats(page, server):
    page.goto(server)
    page.locator('#start-btn').click()
    _wait_round(page)
    saved = page.evaluate("sessionStorage.getItem('spb-game')")
    pending = []
    page.route('**/api/daily', lambda route: pending.append(route))
    with page.expect_request('**/api/daily'):
        page.reload()
    expect(page.locator('#resume-btn')).to_be_visible()
    with page.expect_response('**/api/game/start', timeout=5000) as response:
        page.locator('#daily-btn').click()
    assert response.value.json()['daily']
    pending[0].fulfill(status=500, json={})
    _wait_round(page)
    assert page.evaluate("sessionStorage.getItem('spb-game')") == saved


def test_daily_completed_in_another_tab_takes_priority_over_timer_warning(page, server):
    page.goto(server)
    page.locator('label[for=timer-180]').click()
    page.locator('#start-btn').click()
    _wait_round(page)
    page.reload()
    expect(page.locator('#daily-status')).not_to_be_empty()
    expect(page.locator('#daily-btn')).not_to_have_attribute('data-attempt', re.compile('.*'))
    # В другой вкладке успели и начать, и завершить вызов.
    page.route('**/api/daily', lambda route: route.fulfill(json={
        'played': True, 'your_score': 18420, 'players_today': 42,
    }))
    with page.expect_response('**/api/daily'):
        page.evaluate("""() => {
            document.dispatchEvent(new Event('visibilitychange'));
            document.getElementById('daily-btn').click();
        }""")
    expect(page.locator('#new-game-dialog')).to_be_hidden()
    expect(page.locator('[data-period="daily"]')).to_have_attribute('aria-pressed', 'true')


def test_completed_daily_opens_board_and_preserves_ordinary_game(page, server):
    page.goto(server)
    page.locator('#start-btn').click()
    _wait_round(page)
    _answer(page)
    _result(page)
    starts = []
    page.route('**/api/daily', lambda route: route.fulfill(json={
        'played': False, 'current_round': 3, 'total_rounds': 5,
    }), times=1)
    page.on('request', lambda r: starts.append(r) if r.url.endswith('/api/game/start') else None)
    page.reload()
    expect(page.locator('#daily-status')).to_have_text('Раунд 3 из 5')
    page.locator('label[for=timer-60]').click()
    expect(page.locator('#resume-game')).to_have_class(re.compile('prefer-new'))
    saved = page.evaluate("sessionStorage.getItem('spb-game')")
    # В другой вкладке доиграли вызов. Возврат и клик в одном такте JS
    # гарантируют, что клик произойдёт до получения обновлённой сводки.
    page.route('**/api/daily', lambda route: route.fulfill(json={
        'played': True, 'your_score': 18420, 'players_today': 42,
    }), times=1)
    with page.expect_response('**/api/daily'):
        page.evaluate("""() => {
            document.dispatchEvent(new Event('visibilitychange'));
            document.getElementById('daily-btn').click();
        }""")
    expect(page.locator('#new-game-dialog')).to_be_hidden()
    period = page.locator('.lb-period-btn[data-period="daily"]')
    expect(period).to_be_visible()
    expect(period).to_have_attribute('aria-pressed', 'true')
    page.locator('#back-btn').click()
    expect(page.locator('#daily-btn')).to_have_accessible_name('Вызов дня 18 420 очков')
    expect(page.locator('#resume-game')).to_have_class(re.compile('prefer-new'))
    page.locator('.daily-check').click()
    expect(period).to_be_visible()
    page.locator('#back-btn').click()
    assert page.evaluate("sessionStorage.getItem('spb-game')") == saved
    page.locator('#resume-btn').click()
    _wait_round(page, 2)
    assert not starts


def test_daily_replacement_after_show_explains_unranked_game(page, server):
    page.goto(server)
    with page.expect_response('**/api/game/ready'):
        page.locator('#daily-btn').click()
    _wait_round(page)
    with page.context.browser.new_context(viewport={'width': 375, 'height': 720}) as context:
        other = context.new_page()
        stub = Path(__file__).with_name('ymaps_stub.js').read_text()
        other.route('**/api-maps.yandex.ru/**', lambda route: route.fulfill(
            status=200, content_type='application/javascript', body=stub))
        other.add_init_script('window.__ymapsEmptyLocateCount = 1')
        other.goto(server)
        other.locator('#player-name').fill('Вне зачёта')
        other.locator('#daily-btn').click()
        for n in range(1, 6):
            _wait_round(other, n)
            other.locator('#map-handle').click()
            _answer(other)
            _result(other)
            expect(other.locator('#round-unranked')).to_be_visible()
            expect(other.locator('#next-round-btn')).to_be_in_viewport()
            other.locator('#next-round-btn').click()
        expect(other.locator('#final-unranked')).to_be_visible()
        expect(other.locator('#rounds-summary .round-item')).to_have_count(5)
        other.locator('#home-btn').click()
        expect(other.locator('#daily-status')).to_have_text('Вне зачёта')
        score = int(other.locator('#final-score').text_content())
        starts = []
        other.on('request', lambda r: starts.append(r) if r.url.endswith('/api/game/start') else None)
        other.locator('#daily-btn').click()
        notice = other.locator('#lb-unranked')
        expect(notice).to_be_visible()
        expect(notice).to_contain_text('Одна из панорам отличалась от общего набора')
        assert str(score) in ''.join(notice.inner_text().split())
        expect(other.locator('#leaderboard-table')).to_have_attribute('aria-busy', 'false')
        expect(other.locator('#leaderboard-table')).not_to_contain_text('Вне зачёта')
        other.locator('[data-period="all"]').click()
        expect(notice).to_be_hidden()
        assert not starts


def test_challenge_with_replacement_does_not_declare_a_winner(page, server):
    from test_settings import _author_challenge_token
    token = _author_challenge_token(server, difficulty='center')
    page.add_init_script('window.__ymapsEmptyLocateCount = 1')
    page.goto(server + '/?challenge=' + token)
    expect(page.locator('#challenge-banner')).to_contain_text('Автор')
    page.locator('#start-btn').click()
    for n in range(1, 6):
        _wait_round(page, n)
        _answer(page)
        _result(page)
        page.locator('#next-round-btn').click()
    expect(page.locator('#challenge-compare')).to_contain_text('победителя не определяем')
    expect(page.locator('#challenge-compare')).to_contain_text('Автор')


def test_daily_point_changes_between_validation_and_ready(page, server):
    """Запоздалый /ready старой версии не оставляет игрока на ней."""
    acknowledgments = []
    locations = []
    page.on('request', lambda req: locations.append(req) if req.url.endswith('/api/game/location') else None)

    def change_during_first_paint(route):
        body = route.request.post_data_json
        if not acknowledgments:
            # Имитируем смену версии в БД между открытием Player и /ready.
            replaced = route.fetch(url=server + '/api/game/skip_location',
                                   post_data=json.dumps({**body, 'reason': 'no_coverage'}))
            assert replaced.status == 200 and replaced.json()['location_version'] == 1
        response = route.fetch()
        acknowledgments.append((body['location_version'], response.status))
        route.fulfill(response=response)

    page.route('**/api/game/ready', change_during_first_paint)
    page.goto(server)
    with page.expect_response(lambda r: r.url.endswith('/api/game/ready') and r.status == 200):
        page.locator('#daily-btn').click()
    _wait_round(page)
    assert acknowledgments == [(0, 409), (1, 200)]
    assert len(locations) == 1
    assert page.evaluate('window.__ymapsStats.panoramaPlayersActive') == 1
    with page.expect_request('**/api/game/guess') as guess:
        _answer(page)
    assert guess.value.post_data_json['location_version'] == 1
    _result(page)


def test_incomplete_validation_does_not_replace_daily_point(page, server):
    skips = []
    page.on('request', lambda req: skips.append(req) if req.url.endswith('/api/game/skip_location') else None)
    page.route('**/api/game/validate_panorama', lambda route: route.fulfill(json={'valid': False}))
    page.goto(server)
    page.locator('#daily-btn').click()
    expect(page.locator('#retry-panorama-btn')).to_be_visible(timeout=8000)
    assert not skips
    page.unroute('**/api/game/validate_panorama')
    page.locator('#retry-panorama-btn').click()
    _wait_round(page)
    _answer(page)
    _result(page)
    assert not skips


def test_missing_ready_does_not_restart_the_provisional_timer_on_reload(page, server):
    page.route('**/api/game/ready', lambda route: route.abort())
    page.goto(server)
    page.locator('label[for=timer-60]').click()
    page.locator('#start-btn').click()
    _wait_round(page)
    deadline = "async () => (await import('/static/js/state.js')).state.roundDeadline"
    first = page.evaluate(deadline)
    assert first
    page.reload()
    page.locator('#resume-btn').click()
    _wait_round(page)
    assert page.evaluate(deadline) == first
    page.unroute('**/api/game/ready')
    _answer(page)
    _result(page)
    page.locator('#next-round-btn').click()
    _wait_round(page, 2)
    assert page.evaluate(deadline) > first


def test_resume_chase_unlocks_audio_only_on_click(page, halloween_server):
    from test_chase import _open_chase, _start_chase_round
    from test_chase_sound import _with_audio
    _with_audio(page)
    _open_chase(page, halloween_server)
    _start_chase_round(page)
    page.reload()
    expect(page.locator('#resume-btn')).to_be_visible()
    assert page.evaluate('window.__audio.contexts') == 0
    page.locator('#resume-btn').click()
    _wait_round(page)
    expect(page.locator('#chase-layer')).to_be_visible()
    page.wait_for_function("() => window.__audio.started.some(s => s.name === 'gallop')")
    assert page.evaluate('window.__audio.contexts') == 1


def test_damaged_start_uses_cookie_recovery_instead_of_second_post(page, server):
    starts = []

    def broken(route):
        response = route.fetch()
        starts.append(response.json()['game_id'])
        route.fulfill(response=response, body='{"game_id":')

    page.route('**/api/game/start', broken)
    page.goto(server)
    page.locator('#start-btn').click()
    expect(page.locator('#resume-btn')).to_be_visible()
    page.locator('#resume-btn').click()
    _wait_round(page)
    current = page.evaluate("async () => (await import('/static/js/state.js')).state.game.id")
    assert starts == [current]


def test_old_worker_can_serve_new_templates_until_restart(page, server):
    """Шаблон обновляется на диске раньше, чем рестартует Gunicorn."""
    def previous_index(route):
        response = route.fetch()
        route.fulfill(response=response, body=response.text().replace(
            'data-resume-url="/api/game/resume"', 'data-resume-url=""'))

    def previous_api(route):
        response = route.fetch()
        data = response.json()
        if route.request.url.endswith('/start'):
            for key in ('game_token', 'game_over', 'player_name', 'total_score'):
                data.pop(key)
        else:
            data.pop('game_id')
        route.fulfill(response=response, json=data)

    page.route(server + '/', previous_index)
    page.route('**/api/game/start', previous_api)
    page.route('**/api/game/results', previous_api)
    page.goto(server)
    page.locator('#start-btn').click()
    for n in range(1, 6):
        _wait_round(page, n)
        _answer(page)
        _result(page)
        page.locator('#next-round-btn').click()
    expect(page.locator('#rounds-summary .round-item')).to_have_count(5)


def test_invalid_sdk_response_does_not_turn_into_no_coverage(page, server):
    skips = []
    page.on('request', lambda req: skips.append(req) if req.url.endswith('/api/game/skip_location') else None)
    page.goto(server)
    page.evaluate("""() => {
        const locate = ymaps.panorama.locate;
        const damaged = [null, [{getPosition: () => [NaN, null]}]];
        ymaps.panorama.locate = point => damaged.length
            ? Promise.resolve(damaged.shift()) : locate(point);
    }""")
    page.locator('#daily-btn').click()
    expect(page.locator('#retry-panorama-btn')).to_be_visible(timeout=8000)
    page.locator('#retry-panorama-btn').click()
    _wait_round(page)
    assert not skips


def test_incomplete_or_wrong_summary_keeps_final_round_retryable(page, server):
    results = []

    def broken(route):
        response = route.fetch()
        data = response.json()
        results.append(data['game_id'])
        if len(results) == 1:
            data['game_id'] += 1
        else:
            del data['rounds'][3]['score']
        route.fulfill(response=response, json=data)

    page.route('**/api/game/results', broken)
    page.goto(server)
    page.locator('#start-btn').click()
    for n in range(1, 6):
        _wait_round(page, n)
        _answer(page)
        _result(page)
        page.locator('#next-round-btn').click()
    expect(page.locator('#toast')).to_contain_text('неполный ответ')
    assert len(results) == 2
    _result(page)
    expect(page.locator('#next-round-btn')).to_be_enabled()
    page.unroute('**/api/game/results')
    page.locator('#next-round-btn').click()
    expect(page.locator('#rounds-summary .round-item')).to_have_count(5)


def test_online_resends_pending_guess_once_and_ignores_late_reply_after_back(page, server):
    page.add_init_script("""const realFetch = window.fetch;
        window.guessAttempts = 0;
        window.fetch = async (url, opts) => {
            if (!url.endsWith('/api/game/guess')) return realFetch(url, opts);
            if (++window.guessAttempts <= 2) throw new Error('offline');
            const response = await realFetch(url, opts);
            await new Promise(resolve => { window.releaseGuess = resolve; });
            return response;
        };""")
    page.goto(server)
    page.locator('#start-btn').click()
    _wait_round(page)
    _answer(page)
    expect(page.locator('#retry-guess-btn')).to_be_visible(timeout=8000)
    page.evaluate("""() => {
        window.dispatchEvent(new Event('online'));
        window.dispatchEvent(new Event('online'));
    }""")
    page.wait_for_function("() => typeof window.releaseGuess === 'function'")
    expect(page.locator('#retry-guess-btn')).to_be_disabled()
    assert page.evaluate('window.guessAttempts') == 3
    page.locator('#guess-back-btn').click()
    expect(page.locator('#resume-btn')).to_have_accessible_description('Раунд 2 из 5')
    page.evaluate('window.releaseGuess()')
    page.locator('#resume-btn').click()
    _wait_round(page, 2)
    expect(page.locator('#result-screen')).not_to_have_class(re.compile('active'))


def test_resume_visible_before_scripts_and_verified_on_click(page, server):
    from test_settings import _expect_settings

    page.goto(server)
    page.get_by_role('button', name='Центр', exact=True).click()
    page.locator('label[for=timer-60]').click()
    page.get_by_role('switch').click()
    page.locator('#start-btn').click()
    _wait_round(page)
    _answer(page)
    _result(page)

    requests = []
    page.on('request', lambda r: requests.append(r) if r.url.endswith('/game/resume') else None)
    # Удерживаем входной модуль до проверки первого кадра.
    pending = []
    page.route('**/static/js/main.js*', lambda route: pending.append(route))
    page.reload(wait_until='commit')
    resume = page.locator('#resume-btn')
    expect(resume).to_be_visible()
    expect(resume).to_have_accessible_description('Раунд 2 из 5')
    expect(resume.locator('.current:nth-child(2)')).to_have_count(1)
    expect(page.locator('#start-btn')).to_have_text('Новая игра')
    _expect_settings(page, 'Центр', '60', can_move=False)
    pending[0].continue_()
    page.wait_for_load_state('load')
    assert not requests
    _expect_settings(page, 'Центр', '60', can_move=False)
    resume.click()
    _wait_round(page, 2)
    assert len(requests) == 1


def test_resume_priority_uses_active_settings_and_preserves_saved_round(page, server):
    from test_settings import _expect_settings

    page.goto(server)
    page.locator('#district-picker-btn').click()
    page.locator('#district-list').select_option('nevsky')
    page.locator('#district-confirm-btn').click()
    page.locator('label[for=timer-180]').click()
    page.get_by_role('switch').click()
    page.locator('#start-btn').click()
    _wait_round(page)
    _answer(page)
    _result(page)
    score = page.locator('#result-score').inner_text()
    page.reload()

    resume = page.get_by_role('button', name='Продолжить', exact=True)
    expect(resume).to_have_accessible_description('Раунд 2 из 5')
    expect(resume.locator('.resume-progress > span')).to_have_count(5)
    expect(resume.locator('.current:nth-child(2)')).to_have_count(1)
    _expect_settings(page, 'Невский район', '180', can_move=False)
    actions = page.locator('#resume-game')
    prefer_new = re.compile('prefer-new')
    page.locator('#player-name').fill('Новый игрок')
    expect(actions).not_to_have_class(prefer_new)

    for district, action, changed in [('primorsky', 'cancel', False),
                                      ('primorsky', 'confirm', True),
                                      ('nevsky', 'confirm', False)]:
        page.locator('#district-picker-btn').click()
        page.locator('#district-list').select_option(district)
        page.locator(f'#district-{action}-btn').click()
        assert ('prefer-new' in actions.get_attribute('class')) == changed

    page.locator('label[for=timer-60]').click()
    expect(actions).to_have_class(prefer_new)
    page.get_by_role('switch').click()
    page.locator('label[for=timer-180]').click()
    expect(actions).to_have_class(prefer_new)
    page.get_by_role('switch').click()
    expect(actions).not_to_have_class(prefer_new)

    page.get_by_role('button', name='Центр', exact=True).click()
    expect(actions).to_have_class(prefer_new)
    page.locator('label[for=timer-unlimited]').click()
    page.get_by_role('switch').click()
    page.locator('#start-btn').click()
    expect(page.locator('#resume-settings')).to_have_text('Невский район · 3 мин · Без перемещения')
    assert re.sub(r'\D', '', page.locator('#resume-score').inner_text()) == score
    page.locator('#cancel-new-game').click()
    _expect_settings(page, 'Центр', '0', can_move=True)
    expect(actions).to_have_class(prefer_new)
    resume.click()
    _wait_round(page, 2)
    expect(page.locator('#total-score')).to_have_text(score)
    expect(page.locator('#timer-chip')).to_be_visible()
    expect(page.locator('#pano-home')).to_be_hidden()
    assert page.evaluate("async () => (await import('/static/js/state.js')).state.game.districtId") == 'nevsky'


def test_new_game_confirmation_enter_cancel_and_single_start(page, server):
    page.goto(server)
    start = page.locator('#start-btn')
    expect(start).to_have_text('Начать игру')
    page.locator('#player-name').press('Enter')
    _wait_round(page)
    page.reload()
    expect(start).to_have_text('Новая игра')
    starts = []
    page.on('request', lambda r: starts.append(r.post_data_json) if r.url.endswith('/game/start') else None)
    dialog = page.get_by_role('dialog', name='Начать новую игру?')
    cancel = page.locator('#cancel-new-game')
    page.locator('#player-name').press('Enter')
    expect(cancel).to_be_focused()
    expect(cancel).not_to_have_css('outline-style', 'none')
    expect(dialog).to_contain_text('Раунд 1 из 5')
    expect(dialog).to_contain_text('0 очков')
    expect(dialog).to_contain_text('Средняя · Без лимита · С перемещением')
    page.keyboard.press('Escape')
    expect(dialog).to_be_hidden()
    expect(page.locator('#player-name')).to_be_focused()
    start.click()
    expect(cancel).to_be_focused()
    expect(cancel).to_have_css('outline-style', 'none')
    page.keyboard.press('Tab')
    expect(page.locator('#confirm-new-game')).to_be_focused()
    page.keyboard.press('Shift+Tab')
    expect(cancel).to_be_focused()
    expect(cancel).not_to_have_css('outline-style', 'none')
    page.mouse.click(5, 5)
    expect(dialog).to_be_hidden()
    expect(start).to_be_focused()
    assert not starts

    page.locator('label[for=timer-60]').click()
    page.get_by_role('switch').click()
    start.click()
    page.locator('#confirm-new-game').evaluate('button => { button.click(); button.click(); }')
    _wait_round(page)
    assert len(starts) == 1
    assert starts[0]['time_limit'] == 60 and starts[0]['no_move']
    page.reload()
    expect(page.locator('#resume-btn')).to_be_visible()
    expect(page.get_by_role('radio', name='1 мин')).to_be_checked()
    expect(page.get_by_role('switch')).not_to_be_checked()


def test_failed_replacement_preserves_tab_even_if_server_changed_cookie(page, server):
    page.goto(server)
    page.locator('#start-btn').click()
    _wait_round(page)
    page.locator('#map').click(position={'x': 100, 'y': 100})
    saved = page.evaluate("sessionStorage.getItem('spb-game')")
    page.reload()
    expect(page.locator('#resume-btn')).to_be_visible()

    def incomplete(route):
        response = route.fetch()
        route.fulfill(response=response, body='{}')

    page.route('**/api/game/start', incomplete)
    page.locator('#start-btn').click()
    page.locator('#confirm-new-game').click()
    expect(page.locator('#resume-btn')).to_be_enabled()
    assert page.evaluate("sessionStorage.getItem('spb-game')") == saved
    page.reload()
    page.locator('#resume-btn').click()
    _wait_round(page)
    expect(page.locator('#guess-btn')).to_be_enabled()
    assert page.evaluate("JSON.parse(sessionStorage.getItem('spb-game')).id") == json.loads(saved)['id']


def test_stale_resume_offer_disappears_on_rejection(page, server):
    page.goto(server)
    page.locator('#start-btn').click()
    _wait_round(page)
    page.reload()
    resume = page.locator('#resume-btn')
    expect(resume).to_be_visible()
    page.route('**/api/game/resume', lambda route: route.fulfill(status=409, json={'reason': 'game_unavailable'}))
    resume.click()
    expect(resume).to_be_hidden()
    expect(page.locator('#start-btn')).to_have_text('Начать игру')
    assert page.evaluate("sessionStorage.getItem('spb-game')") is None


@pytest.mark.parametrize('width', [320, 375, 390, 430, 768, 1440])
def test_start_group_keeps_size_and_waits_for_slider_release(page, server, width):
    page.set_viewport_size({'width': width, 'height': 844})
    page.emulate_media(reduced_motion='reduce')
    page.goto(server)
    page.evaluate('document.fonts.ready')
    start = page.locator('#start-btn')
    resume = page.locator('#resume-btn')
    single = start.bounding_box()
    start.click()
    _wait_round(page)
    page.reload()
    expect(resume).to_be_visible()
    page.evaluate('document.fonts.ready')
    left, right = resume.bounding_box(), start.bounding_box()
    assert left['height'] == right['height'] == single['height']
    assert left['y'] == right['y'] == single['y']
    assert left['x'] == single['x']
    assert right['x'] - left['x'] - left['width'] == 4
    assert left['width'] == pytest.approx((single['width'] - 4) * 0.56, abs=0.02)
    assert left['width'] + 4 + right['width'] == pytest.approx(single['width'], abs=0.02)
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')

    slider = page.get_by_role('slider')
    box = slider.bounding_box()
    y = box['y'] + box['height'] / 2
    page.mouse.move(box['x'] + box['width'] / 2, y)
    page.mouse.down()
    page.mouse.move(box['x'] + 10, y)
    expect(slider).to_have_value('0')
    actions = page.locator('#resume-game')
    expect(actions).not_to_have_class(re.compile('prefer-new'))
    page.mouse.up()
    expect(actions).to_have_class(re.compile('prefer-new'))
    assert (resume.bounding_box(), start.bounding_box()) == (left, right)
    slider.press('ArrowRight')
    expect(actions).not_to_have_class(re.compile('prefer-new'))
