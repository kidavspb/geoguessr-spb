"""Первый кадр и выбор района при медленной загрузке ресурсов."""
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect

from test_settings import _author_challenge_token


def _positions(page, selectors):
    return page.locator(selectors).evaluate_all("""elements => elements.map(element => {
        const {x, y, width, height} = element.getBoundingClientRect();
        return [x, y, width, height];
    })""")


START = ('.start-logo, .brand-title, .start-tagline, #player-name, #district-picker-btn, '
         '#start-btn, #daily-btn, .daily-calendar, #daily-label, #show-leaderboard-btn, .start-feedback')


@pytest.mark.parametrize('width,height', [(320, 568), (375, 667), (390, 844), (1280, 800)])
def test_start_stays_in_place_while_assets_and_daily_load(page, server, width, height):
    page.set_viewport_size({'width': width, 'height': height})
    resources = []
    pending = []
    daily = []
    page.on('request', lambda request: resources.append(urlsplit(request.url).path))
    for pattern in ('**/static/img/logo-mark.svg*', '**/static/fonts/ALS_SPb.woff2*',
                    '**/static/js/main.js*'):
        page.route(pattern, lambda route: pending.append(route))
    page.route('**/api/daily', lambda route: daily.append(route))
    page.goto(server, wait_until='commit')

    expect(page.locator('.start-logo')).to_have_css('display', 'block')
    expect(page.locator('.start-card')).to_have_css('animation-name', 'none')
    expect(page.locator('#start-btn')).to_be_visible()
    assert page.locator('.start-logo').bounding_box()['height'] > 0
    button = page.locator('#start-btn').bounding_box()
    assert button['y'] + button['height'] <= height
    first = _positions(page, START)
    assert any('logo-mark.svg' in route.request.url for route in pending)
    assert any('main.js' in route.request.url for route in pending)
    with page.expect_request('**/api/daily'):
        for route in pending:
            route.continue_()
    page.wait_for_load_state('load')
    page.evaluate('document.fonts.ready')
    assert _positions(page, START) == first
    expect(page.locator('#daily-btn')).to_have_accessible_name('Вызов дня')

    daily[0].fulfill(json={'date': '2026-07-01', 'played': True, 'your_score': 23987,
                           'daily_unranked': True, 'players_today': 173})
    expect(page.locator('.daily-calendar')).to_have_text('1')
    expect(page.locator('#daily-btn')).to_have_accessible_name('Вызов дня Вне зачёта')
    assert _positions(page, START) == first

    assert not any('halloween' in path or '/api/districts/' in path for path in resources)
    scripts = [path for path in resources if path.startswith('/static/js/')]
    assert len(scripts) == len(set(scripts))
    assert resources.count('/static/img/logo-mark.svg') == 1


@pytest.mark.parametrize('day,players,text', [
    (1, 0, 'Сыграй первым'), (7, 1, '1 игрок'), (11, 2, '2 игрока'), (20, 5, '5 игроков'),
    (28, 11, '11 игроков'), (31, 21, '21 игрок'), (1, 124, '124 игрока'), (7, 1234, '1 234 игрока'),
])
def test_daily_calendar_and_player_count_fit_small_phone(page, server, day, players, text):
    page.set_viewport_size({'width': 320, 'height': 568})
    page.route('**/api/daily', lambda route: route.fulfill(json={
        'date': f'2026-07-{day:02d}', 'played': False, 'players_today': players,
    }))
    page.goto(server)
    expect(page.locator('#daily-btn')).to_have_accessible_name('Вызов дня ' + text)
    expect(page.locator('.daily-calendar')).to_have_text(str(day))
    button, calendar, title, status = _positions(page, '#daily-btn, .daily-calendar, #daily-label, .daily-status')
    assert calendar[2:] == [23, 22]
    assert calendar[0] - button[0] == 22  # 20 px + рамка
    assert title[0] - calendar[0] - calendar[2] == 10
    assert status[0] - title[0] - title[2] >= 8
    assert button[0] + button[2] - status[0] - status[2] == 22
    assert title[3] < 24 and status[3] < 24


def test_daily_moscow_midnight_and_return_ignore_old_response(page, server):
    requests = []

    def respond(route):
        requests.append(route)
        if len(requests) == 2:
            route.fulfill(json={'date': '2027-01-01', 'played': True, 'your_score': 18421})
        elif len(requests) > 2:
            route.fulfill(status=500, json={'error': 'Нет статистики'})

    page.route('**/api/daily', respond)
    page.clock.install(time='2026-12-31T20:59:40Z')
    # Обе сводки должны остаться в полёте до сетевого таймаута (10 с).
    page.clock.pause_at('2026-12-31T20:59:55Z')
    with page.expect_request('**/api/daily'):
        page.goto(server)
    with page.expect_response('**/api/daily'):
        page.clock.fast_forward(6000)
    calendar = page.locator('.daily-calendar')
    button = page.locator('#daily-btn')
    expect(calendar).to_have_text('1')
    expect(button).to_have_accessible_name('Вызов дня 18 421 очко')
    with page.expect_response('**/api/daily'):
        requests[0].fulfill(json={'date': '2026-12-31', 'played': False, 'players_today': 0})
    expect(button).to_have_accessible_name('Вызов дня 18 421 очко')
    expect(calendar).to_have_text('1')

    # В фоне PWA могла проспать таймер. Даже при ошибке не оставляем вчерашний счёт.
    page.clock.set_system_time('2027-01-02T03:00:00Z')
    with page.expect_response('**/api/daily'):
        page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
    expect(calendar).to_have_text('2')
    expect(button).to_have_accessible_name('Вызов дня')
    expect(button).to_be_enabled()
    expect(page.get_by_role('alert')).to_have_count(0)


def test_first_daily_start_does_not_wait_for_stats_or_use_challenge_rules(page, server):
    token = _author_challenge_token(server, difficulty='center', time_limit=180, no_move=True)
    pending = []
    page.route('**/api/daily', lambda route: pending.append(route))
    page.goto(f'{server}/?challenge={token}')
    expect(page.locator('#challenge-banner')).to_be_visible()
    expect(page.locator('#daily-btn')).to_have_accessible_name('Вызов дня')
    with page.expect_response('**/api/game/start', timeout=5000) as start:
        page.locator('.daily-calendar').click()
    data = start.value.json()
    assert data['daily'] and not data['time_limit'] and not data['no_move']
    assert start.value.request.post_data_json['challenge_token'] is None
    pending[0].fulfill(status=500, json={})
    expect(page.locator('.stub-pano')).to_be_visible()


@pytest.mark.parametrize('fallback', [False, True])
def test_visible_logo_and_title_are_centered_even_on_short_screens(page, server, fallback):
    if fallback:
        page.route('**/static/fonts/ALS_SPb.woff2*', lambda route: route.abort())
    page.goto(server)
    page.evaluate('document.fonts.ready')
    for width, height, stacked in [(320, 568, False), (480, 568, False), (360, 640, False),
                                   (375, 667, True), (390, 740, True), (320, 750, True),
                                   (390, 844, True), (1280, 800, True), (844, 390, False)]:
        page.set_viewport_size({'width': width, 'height': height})
        # Ширина блока h1 может включать пустое место справа от первого слова.
        center, vertical, logo_width = page.evaluate("""() => {
            const logo = document.querySelector('.start-logo').getBoundingClientRect();
            const range = document.createRange();
            range.selectNodeContents(document.querySelector('.brand-title'));
            const text = range.getBoundingClientRect();
            const left = Math.min(logo.left, text.left);
            const right = Math.max(logo.right, text.right);
            return [(left + right) / 2, logo.bottom <= text.top, logo.width];
        }""")
        assert abs(center - width / 2) <= 3, (width, height, center)
        assert vertical == stacked
        if height >= 800:
            assert logo_width == (108 if width <= 480 else 132)
        if height >= 568:
            expect(page.locator('#start-btn')).to_be_in_viewport(ratio=1)
        start = page.locator('#start-btn').bounding_box()
        daily = page.locator('#daily-btn').bounding_box()
        leaders = page.locator('#show-leaderboard-btn').bounding_box()
        assert start['height'] == 48 and daily['height'] == 52 and leaders['height'] >= 44
        assert start['x'] == daily['x'] and start['width'] == daily['width']
        assert 10 <= daily['y'] - start['y'] - start['height'] <= 12
        assert 0 <= leaders['y'] - daily['y'] - daily['height'] < 10


def test_edits_before_javascript_reach_start(page, server):
    pending = []
    page.route('**/static/js/main.js*', lambda route: pending.append(route))
    page.goto(server, wait_until='commit')
    page.locator('#player-name').fill('Лоцман')
    page.locator('#territory-range').press('End')
    page.locator('label[for=timer-60]').click()
    page.get_by_role('switch').click()
    pending[0].continue_()
    page.wait_for_load_state('domcontentloaded')
    expect(page.locator('#territory-value')).to_have_text('Весь город')
    expect(page.locator('#movement-title')).to_have_text('Нельзя перемещаться')
    with page.expect_request('**/api/game/start') as start:
        page.locator('#start-btn').click()
    data = start.value.post_data_json
    assert data['player_name'] == 'Лоцман'
    assert data['difficulty'] == 'hard'
    assert data['no_move'] and data['time_limit'] == 60


@pytest.mark.parametrize('action', ['#start-btn', '#daily-btn'])
def test_slow_sdk_keeps_districts_available_and_shows_progress(page, server, action):
    page.set_viewport_size({'width': 1280, 'height': 1080})
    pending, starts = [], []
    page.route('**/api-maps.yandex.ru/**', lambda route: pending.append(route))
    page.on('request', lambda r: starts.append(r) if r.url.endswith('/api/game/start') else None)
    page.goto(server, wait_until='domcontentloaded')
    page.locator('#district-picker-btn').click()
    expect(page.locator('.district-shape')).to_have_count(18)
    page.locator('#district-cancel-btn').click()
    assert len(pending) == 2
    before = _positions(page, START)
    button = page.locator(action)
    button.press('Enter')
    expect(button).to_have_attribute('aria-busy', 'true')
    expect(page.locator('.btn[aria-busy="true"]')).to_have_count(1)
    if action == '#daily-btn':
        expect(button.locator('.daily-calendar')).to_have_css('opacity', '1')
        expect(button.locator('#daily-label')).to_have_css('opacity', '1')
    assert _positions(page, START) == before
    assert not starts

    for route in pending:
        route.fallback()  # Отдаём локальную заглушку из conftest.py.
    page.wait_for_function('window.__ymapsStats?.panoramaPlayersActive === 1')
    expect(button).to_be_enabled()
    assert button.get_attribute('aria-busy') is None
    assert len(starts) == 1


@pytest.mark.parametrize('sdk,warning', [('2.1', 'Панорамы Яндекса'), ('v3', 'Карта Яндекса')])
def test_late_sdk_warning_keeps_start_visible_and_still(page, server, sdk, warning):
    page.set_viewport_size({'width': 320, 'height': 568})
    pending = []
    page.route(f'**/api-maps.yandex.ru/{sdk}/**', lambda route: pending.append(route))
    page.goto(server, wait_until='domcontentloaded')
    page.evaluate('document.fonts.ready')
    expect(page.get_by_role('alert')).to_have_count(0)
    feedback = page.locator('.start-feedback')
    divider = "el => getComputedStyle(el, '::before').content !== 'none'"
    assert feedback.evaluate(divider)
    expect(page.locator('#show-leaderboard-btn')).to_have_css('font-weight', '600')
    before = _positions(page, START)
    pending[0].abort()
    expect(page.get_by_role('alert')).to_contain_text(warning)
    assert not feedback.evaluate(divider)
    expect(page.locator('.game-intro')).to_be_visible()
    expect(page.locator('#panorama-dialog')).to_be_hidden()
    expect(page.locator('#toast')).to_be_hidden()
    assert _positions(page, START) == before
    expect(page.locator('#start-btn')).to_be_in_viewport(ratio=1)


def test_notice_on_scrolled_phone_uses_available_width(page, server):
    page.set_viewport_size({'width': 320, 'height': 568})
    page.goto(server)
    page.locator('#start-btn').click()
    expect(page.locator('.stub-pano')).to_be_visible()
    page.reload()
    expect(page.locator('#resume-btn')).to_be_enabled()
    page.route('**/api/game/resume', lambda route: route.fulfill(
        status=503, json={'error': 'Сейчас продолжить игру не удалось. Попробуй чуть позже.'}))
    page.evaluate('window.scrollTo(0, document.documentElement.scrollHeight)')
    page.locator('#resume-btn').click()
    toast = page.locator('#toast')
    expect(toast).to_contain_text('продолжить игру не удалось')
    expect(toast).to_be_in_viewport(ratio=1)
    expect(toast).to_have_css('pointer-events', 'none')
    box = toast.bounding_box()
    assert 260 <= box['width'] <= 288
    assert abs(box['x'] + box['width'] / 2 - 160) < 1


def test_challenge_is_complete_before_javascript_without_second_request(page, server):
    token = _author_challenge_token(server, difficulty='center', time_limit=180, no_move=True)
    pending = []
    lookups = []
    page.route('**/static/js/main.js*', lambda route: pending.append(route))
    page.on('request', lambda r: lookups.append(r) if '/api/challenge/' in r.url else None)
    page.goto(f'{server}/?challenge={token}', wait_until='commit')
    banner = page.locator('#challenge-banner')
    expect(banner).to_be_visible()
    expect(banner).to_contain_text('Автор')
    expect(banner).to_contain_text('Центр, 3 мин на раунд, не сходя с места')
    for control in ('#difficulty-group', '#timer-group', '#move-group'):
        expect(page.locator(control)).to_be_hidden()
    first = _positions(page, START)
    pending[0].continue_()
    page.wait_for_load_state('load')
    assert _positions(page, START) == first
    assert not lookups


@pytest.mark.parametrize('width', [390, 1280])
def test_picker_reuses_warmup_and_keeps_list_still(page, server, width):
    page.set_viewport_size({'width': width, 'height': 850})
    pending = []
    page.route('**/api/districts/map', lambda route: pending.append(route))
    page.goto(server)
    picker = page.locator('#district-picker-btn')
    assert not pending
    with page.expect_request('**/api/districts/map'):
        picker.focus()
    picker.press('Enter')
    expect(page.locator('#district-map-loading')).to_be_visible()
    page.locator('#district-list').select_option('kronshtadtsky')
    selectors = '.district-map-frame, #district-list, #district-confirm-btn'
    loading = _positions(page, selectors)
    pending[0].continue_()
    expect(page.locator('#district-map')).to_be_visible()
    expect(page.locator('.district-shape.is-selected')).to_have_attribute(
        'data-district-id', 'kronshtadtsky')
    assert _positions(page, selectors) == loading
    page.locator('#district-cancel-btn').click()
    picker.click()
    expect(page.locator('#district-map')).to_be_visible()
    expect(page.locator('#district-selected-name')).to_have_text('Район не выбран')
    assert len(pending) == 1


def test_data_saver_waits_for_open_and_late_map_respects_cancel(page, server):
    page.add_init_script("Object.defineProperty(navigator, 'connection', {value: {saveData: true}})")
    pending = []
    page.route('**/api/districts/map', lambda route: pending.append(route))
    page.goto(server)
    picker = page.locator('#district-picker-btn')
    picker.hover()
    picker.focus()
    assert not pending
    with page.expect_request('**/api/districts/map'):
        picker.press('Enter')
    page.locator('#district-list').select_option('primorsky')
    page.locator('#district-cancel-btn').click()
    with page.expect_response('**/api/districts/map'):
        pending[0].continue_()
    expect(picker).to_be_focused()
    expect(page.locator('#territory-value')).to_have_text('Средняя')
    picker.click()
    expect(page.locator('#district-map')).to_be_visible()
    expect(page.locator('#district-list')).to_have_value('')
    assert len(pending) == 1
