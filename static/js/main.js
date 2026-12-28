/**
 * Петербургский следопыт — точка входа.
 * Экраны, ход игры, таймер, лидерборд, вызов дня, челленджи.
 */
import { state } from './state.js';
import { plural, escapeHtml, getScoreClass, showScreen, showToast, reachGoal, randomPlayerName } from './utils.js';
import { api } from './api.js';
import {
    initialResumePreview, offerResume, hideResumeButton, resumeOffer, isGameUnavailable, preserveOfferedGame,
    restoreInput, rememberGame, forgetGame, savedDeadline, rememberDeadline, pendingDailyToken
} from './resume.js';
import {
    loadPanorama, prefetchNextRound, discardPreloaded, returnToPanoStart,
    showResultPano, destroyResultPano, destroyPanoramaPlayer,
    openPanoModal, closePanoModal, clientReverseGeocode, ymapsV2Ready,
    scheduleLoadingOverlay, showLoadingOverlay, hideLoadingOverlay
} from './panorama.js';
import {
    initMap, toggleMapPanel, resetMapForNewRound, showResultMap, renderFinalMap,
    destroyMainMap, destroyResultMap, destroyFinalMap, restoreMarker
} from './maps.js';
import {
    initDistrictPicker, openDistrictPicker, closeDistrictPicker,
    districtDisplayName
} from './districts.js';

const { settings, game } = state;
const TERRITORIES = ['center', 'medium', 'hard'];
const TERRITORY_NAMES = ['Центр', 'Средняя', 'Весь город'];
const startActions = document.getElementById('resume-game');
const newGameDialog = document.getElementById('new-game-dialog');
const panoramaDialog = document.getElementById('panorama-dialog');
const dailyButton = document.getElementById('daily-btn');
const dailyCalendar = dailyButton.querySelector('.daily-calendar');
let resumeRequest = null;
let halloween = null;
let districtActionIconLoadId = 0;
let dailyInfo = null;
let dailyRequest = null;
let dailyDay = null;
let dailyTimer;

/** Атомарно обновить tagged-union территории.
 * `districtId` существует только для активного district mode; последняя
 * стандартная позиция хранится отдельно лишь для визуально приглушённой шкалы. */
function setTerritoryState(difficulty, districtId = null, districtName = null) {
    if (difficulty === 'district' && districtId) {
        settings.difficulty = 'district';
        settings.districtId = districtId;
        settings.districtName = districtName || districtDisplayName(districtId) || districtId;
        return;
    }

    const normalized = TERRITORIES.includes(difficulty) ? difficulty : 'medium';
    settings.difficulty = normalized;
    settings.standardDifficulty = normalized;
    settings.districtId = null;
    settings.districtName = null;
}

// Инициализация при загрузке страницы
document.addEventListener('DOMContentLoaded', async () => {
    initPlayerName();
    const peek = document.getElementById('horseman-peek');
    if (peek) {
        try {
            halloween = await import('./halloween.js');
        } catch (error) {
            // Сбой сезонного модуля не должен отключить обычную игру.
            peek.classList.add('hidden');
            console.error('Не удалось загрузить сезонный режим:', error);
        }
    }
    initEventListeners();
    initChallengeFromUrl();
    const preview = initialResumePreview();
    if (preview && !state.challengeToken) applyGameSettings(preview);
    const alreadyEdited = initToggles();
    initStartActions({ restoreSettings: !alreadyEdited, preview });
    initDailyButton();
    for (const id of ['yandex-maps-v2', 'yandex-maps-v3']) {
        document.getElementById(id).addEventListener('error', syncMapsNotice);
    }
    syncMapsNotice();
});

/**
 * Имя игрока: сохранённое, а новому игроку — случайное петербургское.
 * Так результаты разных людей не сливаются в общего «Анонима».
 */
function initPlayerName() {
    const input = document.getElementById('player-name');
    if (input.value || input === document.activeElement) return;
    let name = null;
    try {
        name = localStorage.getItem('playerName');
    } catch (e) {
        // приватный режим без localStorage — просто сгенерируем на раз
    }
    input.value = name || randomPlayerName();
}

/**
 * Обработчики событий всех экранов
 */
function initEventListeners() {
    // Стартовый экран
    document.getElementById('start-btn').addEventListener('click', event => {
        requestStart(event, { chase: halloween?.chaseModeOn() });
    });
    document.getElementById('resume-btn').addEventListener('click', event => requestStart(event, { resume: true }));
    dailyButton.addEventListener('click', openDaily);
    document.addEventListener('visibilitychange', () => {
        if (document.hidden) return;
        // Пока меню было в фоне, в другой вкладке могли доиграть вызов.
        if (dailyInfo?.played === false && document.getElementById('start-screen').classList.contains('active')) {
            initDailyButton();
        } else {
            checkDailyDate();
        }
    });
    window.addEventListener('pageshow', checkDailyDate);
    document.getElementById('cancel-new-game').addEventListener('click', () => newGameDialog.close());
    newGameDialog.addEventListener('keydown', () => newGameDialog.classList.remove('pointer-opened'));
    newGameDialog.addEventListener('click', event => {
        if (event.target === newGameDialog) newGameDialog.close();
    });
    // Хэллоуинская погоня: всадник за логотипом есть только в сезон (см. halloween.py)
    let timeBeforeChase = 0;
    halloween?.initHalloween({
        onModeChange: on => {
            // Без лимита погоне нечего показывать: на время режима — минута,
            // а «Без лимита» возвращается при выходе из него.
            if (on) {
                timeBeforeChase = settings.timeLimit;
                if (!settings.timeLimit) settings.timeLimit = halloween.CHASE_TIME_LIMIT;
            } else if (!timeBeforeChase) {
                settings.timeLimit = 0;
            }
            // Скрытый пункт не должен выбираться и стрелками с клавиатуры.
            document.getElementById('timer-unlimited').disabled = on;
            syncTimeControl();
            syncStartPriority();
        }
    });
    document.getElementById('show-leaderboard-btn').addEventListener('click', () => openLeaderboard());

    // Игровой экран
    document.getElementById('guess-btn').addEventListener('click', submitGuess);
    document.getElementById('retry-guess-btn').addEventListener('click', retryGuess);
    document.getElementById('guess-back-btn').addEventListener('click', returnToSettings);
    window.addEventListener('online', retryGuess);
    document.getElementById('map-handle').addEventListener('click', toggleMapPanel);
    document.getElementById('pano-home').addEventListener('click', returnToPanoStart);
    document.getElementById('retry-panorama-btn').addEventListener('click', retryPanorama);
    document.getElementById('continue-search-btn').addEventListener('click', continuePanoramaSearch);
    document.getElementById('back-to-district-btn').addEventListener(
        'click', returnToSettings
    );

    // Экран результата. ВАЖНО: обработчик кнопки «Продолжить» назначается
    // только через onclick в showRoundResult — addEventListener здесь дал бы
    // ВТОРОЙ вызов nextRound на клик и гонку двух загрузок панорамы.
    document.getElementById('result-pano').addEventListener('click', openPanoModal);
    document.getElementById('pano-modal-close').addEventListener('click', closePanoModal);

    // Финальный экран
    document.getElementById('home-btn').addEventListener('click', () => {
        discardPreloaded(state.preloaded);
        state.preloaded = null;
        state.finalResults = null;
        closePanoModal();
        destroyMainMap();
        destroyFinalMap();
        showScreen('start-screen');
        if (game.daily) initStartActions();
        initDailyButton();
    });
    document.getElementById('final-leaderboard-btn').addEventListener(
        'click', () => openLeaderboard({ fromGame: true })
    );
    document.getElementById('challenge-btn').addEventListener('click', shareChallengeLink);

    // Фильтры таблицы лидеров: период и сложность — независимые оси
    document.querySelectorAll('.lb-period-btn').forEach(btn => {
        btn.addEventListener('click', () => {
            state.lbState.period = btn.dataset.period;
            syncLeaderboardFilters();
            showLeaderboard();
        });
    });
    document.querySelectorAll('#leaderboard-filter .lb-filter-btn').forEach(btn => {
        btn.addEventListener('click', () => {
            state.lbState.difficulty = btn.dataset.difficulty;
            syncLeaderboardFilters();
            showLeaderboard();
        });
    });
    document.getElementById('lb-district-select').addEventListener('change', event => {
        state.lbState.districtId = event.target.value || null;
        syncLeaderboardFilters();
        showLeaderboard();
    });

    document.getElementById('back-btn').addEventListener('click', () => {
        state.leaderboardLoadId++;
        if (state.leaderboardFromFinal && state.finalResults) {
            // Карта итогов освобождалась на время таблицы — рисуем заново.
            showScreen('final-screen');
            renderFinalMap(state.finalResults.rounds || []);
            return;
        }
        destroyFinalMap();
        showScreen('start-screen');
    });

    // Enter для начала игры
    document.getElementById('player-name').addEventListener('keydown', event => {
        if (event.key === 'Enter' && !event.isComposing && !event.repeat) {
            event.preventDefault();
            document.getElementById('start-btn').click();
        }
    });
}

function gameSettings(data) {
    return {
        difficulty: data.difficulty,
        districtId: data.difficulty === 'district' ? data.district_id : null,
        timeLimit: data.time_limit || 0,
        noMove: !!data.no_move
    };
}

function sameSettings(rules) {
    return settings.difficulty === rules.difficulty && settings.districtId === rules.districtId &&
        settings.timeLimit === rules.timeLimit && settings.noMove === rules.noMove;
}

function applyGameSettings(data) {
    const rules = gameSettings(data);
    setTerritoryState(rules.difficulty, rules.districtId, data.district_name);
    settings.timeLimit = rules.timeLimit;
    settings.noMove = rules.noMove;
}

async function initStartActions({ restoreSettings = false, checkCookie = false, preview = null } = {}) {
    const initial = { ...settings };
    resumeRequest = offerResume(checkCookie, preview);
    const data = await resumeRequest;
    if (!data || data.game_over || state.challengeToken) return;

    // Пока шёл запрос, игрок мог уже выбрать настройки новой партии.
    if (restoreSettings && data !== preview && sameSettings(initial) && !halloween?.chaseModeOn()) {
        applyGameSettings(data);
        syncSettingsControls();
    }
    syncStartPriority();
}

function syncStartPriority() {
    const data = resumeOffer()?.data;
    if (!data || data.game_over) return;
    startActions.classList.toggle('prefer-new', !sameSettings(gameSettings(data)));
}

/** Настройки стартового экрана используют нативные controls, а
 * state.settings остаётся единым состоянием, которое уходит на сервер. */
function initToggles() {
    // Нативные поля работают ещё до загрузки модулей. Сохраняем ввод игрока,
    // если он уже изменил исходные значения из HTML.
    const range = document.getElementById('territory-range');
    const timer = document.querySelector('input[name="round-time"]:checked');
    const movement = document.getElementById('movement-toggle');
    const changedRange = range.value !== range.defaultValue;
    const changedTimer = timer && !timer.defaultChecked;
    const changedMovement = movement.checked !== movement.defaultChecked;
    if (changedRange) setTerritoryState(TERRITORIES[range.value]);
    if (changedTimer) settings.timeLimit = Number(timer.value);
    if (changedMovement) settings.noMove = !movement.checked;

    initTerritoryControl();
    initTimeControl();
    initMovementControl();
    syncSettingsControls();
    return changedRange || changedTimer || changedMovement;
}

function initTerritoryControl() {
    const territoryRange = document.getElementById('territory-range');
    const labels = document.querySelectorAll('#difficulty-group .territory-label');

    territoryRange.addEventListener('input', () => {
        const index = Math.max(0, Math.min(TERRITORIES.length - 1,
            Number.parseInt(territoryRange.value, 10) || 0));
        setTerritoryState(TERRITORIES[index]);
        syncTerritoryControl();
    });
    territoryRange.addEventListener('change', syncStartPriority);

    labels.forEach(label => {
        label.addEventListener('click', () => {
            territoryRange.value = label.dataset.territoryIndex;
            territoryRange.dispatchEvent(new Event('input', { bubbles: true }));
            syncStartPriority();
        });
    });

    initDistrictPicker({
        onConfirm: district => {
            setTerritoryState('district', district.id, district.name);
            syncTerritoryControl();
            syncStartPriority();
        }
    });
    document.getElementById('district-picker-btn').addEventListener('click', () => {
        openDistrictPicker(settings.difficulty === 'district'
            ? settings.districtId : null);
    });
}

function initTimeControl() {
    document.querySelectorAll('input[name="round-time"]').forEach(input => {
        input.addEventListener('change', () => {
            if (!input.checked) return;
            settings.timeLimit = Number.parseInt(input.value, 10) || 0;
            syncTimeControl();
            syncStartPriority();
        });
    });
}

function initMovementControl() {
    document.getElementById('movement-toggle').addEventListener('change', event => {
        settings.noMove = !event.target.checked;
        syncMovementControl();
        syncStartPriority();
    });
}

function syncSettingsControls() {
    syncTerritoryControl();
    syncTimeControl();
    syncMovementControl();
}

function syncDistrictActionIcon(districtId) {
    const container = document.getElementById('district-action-icon');
    const emoji = container.querySelector('.district-action-emoji');
    const emblem = container.querySelector('.district-action-emblem');

    const normalizedId = districtId && districtDisplayName(districtId)
        ? districtId : '';
    if (container.dataset.districtId === normalizedId) return;

    container.dataset.districtId = normalizedId;
    const loadId = ++districtActionIconLoadId;
    emblem.onload = null;
    emblem.onerror = null;
    emblem.removeAttribute('src');
    emblem.classList.add('hidden');
    emoji.classList.remove('hidden');

    const template = container.dataset.iconTemplate || '';
    if (!normalizedId || !template.includes('__district__')) return;

    const source = template.replace('__district__', encodeURIComponent(normalizedId));
    emblem.onload = () => {
        if (loadId !== districtActionIconLoadId ||
                container.dataset.districtId !== normalizedId) return;
        emoji.classList.add('hidden');
        emblem.classList.remove('hidden');
    };
    emblem.onerror = () => {
        if (loadId !== districtActionIconLoadId ||
                container.dataset.districtId !== normalizedId) return;
        emblem.onload = null;
        emblem.onerror = null;
        emblem.removeAttribute('src');
        emblem.classList.add('hidden');
        emoji.classList.remove('hidden');
    };
    emblem.src = source;
}

function syncTerritoryControl() {
    const territoryRange = document.getElementById('territory-range');
    const territoryControl = document.getElementById('territory-control');
    const territoryValue = document.getElementById('territory-value');
    const districtActionLabel = document.getElementById('district-action-label');
    const districtPicker = document.getElementById('district-picker-btn');

    const districtActive = settings.difficulty === 'district' && !!settings.districtId;
    const standardDifficulty = TERRITORIES.includes(settings.standardDifficulty)
        ? settings.standardDifficulty : 'medium';
    const territoryIndex = Math.max(0, TERRITORIES.indexOf(
        districtActive ? standardDifficulty : settings.difficulty
    ));
    const activeName = districtActive
        ? (settings.districtName || districtDisplayName(settings.districtId) || 'Выбранный район')
        : TERRITORY_NAMES[territoryIndex];

    territoryRange.value = String(territoryIndex);
    territoryRange.setAttribute('aria-valuetext', districtActive
        ? `${TERRITORY_NAMES[territoryIndex]}. Активен ${activeName}`
        : TERRITORY_NAMES[territoryIndex]);
    territoryValue.textContent = activeName;
    territoryControl.style.setProperty('--territory-position', `${territoryIndex * 50}%`);
    territoryControl.classList.toggle('district-active', districtActive);
    document.querySelectorAll('#difficulty-group .territory-label').forEach((label, index) => {
        label.setAttribute('aria-pressed', String(!districtActive && index === territoryIndex));
    });
    districtActionLabel.textContent = districtActive
        ? activeName : 'Выбрать конкретный район';
    districtPicker.setAttribute('aria-label', districtActive
        ? `Изменить район. Сейчас выбран ${activeName}`
        : 'Выбрать конкретный район');
    syncDistrictActionIcon(districtActive ? settings.districtId : null);
}

function syncTimeControl() {
    const timerValue = String(settings.timeLimit || 0);
    document.querySelectorAll('input[name="round-time"]').forEach(input => {
        input.checked = input.value === timerValue;
    });
}

function syncMovementControl() {
    const movementToggle = document.getElementById('movement-toggle');
    const movementTitle = document.getElementById('movement-title');
    const movementDescription = document.getElementById('movement-description');

    movementToggle.checked = !settings.noMove;
    movementTitle.textContent = settings.noMove
        ? 'Нельзя перемещаться'
        : 'Можно перемещаться';
    movementDescription.textContent = settings.noMove
        ? 'Начальная точка обзора зафиксирована'
        : 'Свободно перемещайтесь по панораме';
}

function dailyScore(score) {
    return `${score.toLocaleString('ru-RU')} ${plural(score, ['очко', 'очка', 'очков'])}`;
}

function renderDailyButton(data) {
    dailyInfo = data;
    if (data) dailyButton.toggleAttribute('data-attempt', !!(data.played || data.current_round));
    if (typeof data?.date === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(data.date)) {
        dailyCalendar.dateTime = data.date;
        dailyCalendar.textContent = String(Number(data.date.slice(-2)));
    }

    const status = dailyButton.querySelector('.daily-status');
    status.classList.toggle('is-complete', !!data?.played);
    status.classList.toggle('in-progress', !!data?.current_round);
    let text = '';
    if (data?.played) {
        text = data.daily_unranked ? 'Вне зачёта' : dailyScore(data.your_score);
    } else if (data?.current_round) {
        text = `Раунд ${data.current_round} из ${data.total_rounds}`;
    } else if (data?.players_today === 0) {
        text = 'Сыграй первым';
    } else if (data?.players_today > 0) {
        const players = data.players_today;
        text = `${players.toLocaleString('ru-RU')} ${plural(players, ['игрок', 'игрока', 'игроков'])}`;
    }
    document.getElementById('daily-status').textContent = text;
    syncDailyResult();
}

// Дата в HTML и API — серверная. Часы браузера нужны только для смены
// дня в открытой вкладке, с тем же фиксированным UTC+3, что и в daily.py.
const MSK_OFFSET = 3 * 60 * 60 * 1000;
const DAY_MS = 24 * 60 * 60 * 1000;

function checkDailyDate() {
    if (dailyDay !== null && Math.floor((Date.now() + MSK_OFFSET) / DAY_MS) !== dailyDay) {
        initDailyButton();
    }
}

async function initDailyButton() {
    const now = Date.now() + MSK_OFFSET;
    const day = Math.floor(now / DAY_MS);
    if (dailyDay !== null && dailyDay !== day) {
        renderDailyButton({ date: new Date(now).toISOString().slice(0, 10) });
    } else if (!dailyInfo?.played) {
        renderDailyButton(null);
    }
    dailyDay = day;
    clearTimeout(dailyTimer);
    dailyTimer = setTimeout(checkDailyDate, DAY_MS - now % DAY_MS + 100);

    const request = api.dailyInfo();
    dailyRequest = request;
    const { ok, data } = await request;
    if (request !== dailyRequest || !ok) return;
    if (data.played && !Number.isInteger(data.your_score)) return;
    if (data.current_round && !Number.isInteger(data.total_rounds)) return;
    renderDailyButton(data);
}

function regularTimerRunning() {
    const deadline = resumeOffer()?.deadline;
    return Number.isFinite(deadline) && deadline > Date.now();
}

async function openDaily(event) {
    checkDailyDate();
    // У итогов приоритет над предупреждением о таймере обычной партии.
    const request = dailyRequest;
    if (!dailyInfo?.played && startActions.hasAttribute('aria-busy')) await resumeRequest;
    if (!dailyInfo && (dailyButton.hasAttribute('data-attempt') || game.daily || regularTimerRunning())) {
        await request;
    }
    if (request !== dailyRequest || dailyButton.disabled || state.gameStarting ||
            newGameDialog.open || panoramaDialog.open ||
            !document.getElementById('start-screen').classList.contains('active')) return;
    if (dailyInfo?.played) {
        openLeaderboard({ daily: true });
        return;
    }
    requestStart(event, { daily: true });
}

/**
 * Заход по ссылке-вызову (?challenge=TOKEN): показываем баннер с данными
 * автора челленджа; параметры игры берутся из его партии.
 */
async function initChallengeFromUrl() {
    const token = new URLSearchParams(window.location.search).get('challenge')?.trim();
    if (!token) return;
    // Токен известен из URL сразу: быстрый клик «Начать» не должен случайно
    // запустить обычную игру, пока декоративный запрос данных соперника летит.
    state.challengeToken = token;

    const banner = document.getElementById('challenge-banner');
    // Сервер уже получил публичные условия вместе с OG-превью. Для старого
    // HTML или неизвестной ссылки остаётся прежняя проверка через API.
    if (!banner.classList.contains('hidden')) return;
    const { ok, status, data } = await api.challengeInfo(token);
    if (state.challengeToken !== token) return;

    if (status === 404) {
        leaveChallengeMode('Челлендж не найден — можно сыграть обычную игру.');
        return;
    }
    if (ok) {
        const extras = [];
        if (data.time_limit) extras.push(`${Math.round(data.time_limit / 60) || 1} мин на раунд`);
        if (data.no_move) extras.push('не сходя с места');
        const extraText = extras.length ? `, ${extras.join(', ')}` : '';
        banner.innerHTML = `⚔️ <strong>${escapeHtml(data.player_name)}</strong> бросает тебе вызов!<br>` +
            `Счёт: <strong>${data.total_score}</strong> ` +
            `(${escapeHtml(data.difficulty_name || '')}${extraText}). Те же точки — сможешь лучше?`;
    } else {
        // Сеть или сервер подвели только с описанием соперника: сам челлендж
        // стартует по токену, точки и правила возьмёт сервер.
        banner.textContent = '⚔️ Не удалось загрузить данные соперника, но точки и правила будут те же.';
    }
    banner.classList.remove('hidden');

    // Параметры фиксированы челленджем — селекторы прячем
    if (document.getElementById('district-screen').classList.contains('active')) {
        closeDistrictPicker({ restoreFocus: false });
    }
    for (const id of ['difficulty-group', 'timer-group', 'move-group']) {
        document.getElementById(id).classList.add('hidden');
    }
    // Погоня — отдельная игра со своими правилами, а не способ сыграть челлендж.
    document.getElementById('horseman-peek')?.classList.add('hidden');
}

/** Вернуть обычный стартовый экран после челленджа или его ошибки. */
function leaveChallengeMode(message = null) {
    state.challengeToken = null;
    const banner = document.getElementById('challenge-banner');
    banner.textContent = message || '';
    banner.classList.toggle('hidden', !message);
    for (const id of ['difficulty-group', 'timer-group', 'move-group']) {
        document.getElementById(id).classList.remove('hidden');
    }
    if (halloween) document.getElementById('horseman-peek').classList.remove('hidden');
    window.history.replaceState(null, '', window.location.pathname);
    if (message) initStartActions({ restoreSettings: true });
}

/** Ошибка загрузки видна рядом с кнопками до следующей успешной попытки. */
function syncMapsNotice() {
    const errors = window.yandexMapsLoadErrors || {};
    const warning = document.getElementById('launch-note');
    const message = errors.v2 ? 'Панорамы Яндекса сейчас недоступны'
        : errors.v3 ? 'Карта Яндекса не загрузилась' : '';
    warning.classList.toggle('hidden', !message);
    if (warning.textContent !== message) warning.textContent = message;
}

/** Сбой до входа в раунд не создаёт игру и не меняет сохранённую партию. */
async function checkStartPanorama(opts, action, resumed = null) {
    try {
        await ymapsV2Ready();
    } catch {
        api.reportSdkUnavailable('v2');
        syncMapsNotice();
        if (!document.getElementById('start-screen').classList.contains('active')) return false;

        let detail = 'Новая игра не началась. Настройки остались на месте.';
        if (resumed) {
            detail = resumed.location?.remaining_ms > 0
                ? 'Прогресс сохранён. Таймер раунда продолжает идти.'
                : 'Прогресс сохранён. Можно вернуться к партии позже.';
        } else if (opts.daily) {
            detail = 'Сбой загрузки не расходует попытку в вызове дня.';
        }
        document.getElementById('panorama-dialog-detail').textContent = detail;
        panoramaDialog.returnValue = '';
        panoramaDialog.onclose = () => {
            panoramaDialog.onclose = null;
            action.focus({ preventScroll: true });
            // Игрок уже подтвердил замену партии. При повторе продолжения
            // заново читаем прогресс и оставшееся время с сервера.
            if (panoramaDialog.returnValue === 'retry') startGame(opts);
        };
        panoramaDialog.showModal();
        return false;
    }
    syncMapsNotice();
    return document.getElementById('start-screen').classList.contains('active');
}

function createGame(opts) {
    const input = document.getElementById('player-name');
    input.value = input.value.trim() || randomPlayerName();
    try {
        localStorage.setItem('playerName', input.value);
    } catch (e) {
        // localStorage недоступен — не страшно
    }
    return api.startGame({
        player_name: input.value,
        difficulty: settings.difficulty,
        district_id: settings.difficulty === 'district' ? settings.districtId : null,
        time_limit: settings.timeLimit || (opts.chase ? halloween.CHASE_TIME_LIMIT : null),
        no_move: settings.noMove,
        challenge_token: opts.chase || opts.daily ? null : state.challengeToken,
        daily: !!opts.daily
    });
}

function requestStart(event, opts) {
    if (state.gameStarting || startActions.hasAttribute('aria-busy') ||
            newGameDialog.open || panoramaDialog.open) return;
    const offer = resumeOffer();
    if (opts.resume || !offer || offer.data?.game_over || (opts.daily && !regularTimerRunning())) {
        startGame(opts);
        return;
    }
    const confirm = document.getElementById('confirm-new-game');
    document.getElementById('new-game-title').textContent = opts.daily
        ? 'Перейти к вызову дня?' : 'Начать новую игру?';
    document.getElementById('new-game-warning').textContent = opts.daily
        ? 'Партия сохранится, но таймер раунда продолжит идти.'
        : 'При начале новой игры текущий прогресс будет потерян.';
    confirm.textContent = opts.daily ? 'К вызову дня' : 'Начать новую игру';
    confirm.onclick = () => {
        if (!newGameDialog.open) return;
        newGameDialog.close();
        startGame(opts);
    };
    // WebKit применяет :focus-visible к autofocus даже после клика или касания.
    newGameDialog.classList.toggle('pointer-opened', event.detail > 0);
    newGameDialog.showModal();
}

/** Начало новой игры или возврат в партию этой вкладки. */
async function startGame(opts) {
    if (state.gameStarting) return;
    const offer = opts.resume ? resumeOffer() : null;
    if (opts.resume && !offer) return;
    const dailyToken = opts.daily ? pendingDailyToken(dailyInfo?.game_id) : null;
    const resuming = !!(offer || dailyToken);
    if (offer?.chase) halloween?.resumeChaseSound();
    state.gameStarting = true;
    stopRoundTimer();
    document.getElementById('start-btn').disabled = true;
    document.getElementById('resume-btn').disabled = true;
    dailyButton.disabled = true;
    // Быстрый старт не должен мигать. Долгое ожидание SDK или сервера
    // обозначаем только на той кнопке, которую выбрал игрок.
    const action = document.getElementById(offer ? 'resume-btn' : opts.daily ? 'daily-btn' : 'start-btn');
    const busyTimer = setTimeout(() => action.setAttribute('aria-busy', 'true'), 350);

    try {
        if (!resuming && !await checkStartPanorama(opts, action)) return;
        if (!offer) preserveOfferedGame();
        const response = resuming ? await api.resume(dailyToken || offer.token) : await createGame(opts);
        const { ok, status, data } = response;
        if (resuming && (!ok || !data.available || data.daily !== !!opts.daily)) {
            if (isGameUnavailable(response) || ok) forgetGame(!!opts.daily);
            if (dailyToken) initDailyButton();
            showToast(data?.error || 'Эту игру больше нельзя продолжить');
            return;
        }

        // Например, вызов успели завершить в другой вкладке после /daily.
        if (status === 409 && data && data.already_played) {
            dailyRequest = null;
            renderDailyButton({ played: true, your_score: data.total_score, daily_unranked: data.daily_unranked });
            showToast(`Сегодня ты уже играл: ${dailyScore(data.total_score)}`);
            openLeaderboard({ daily: true });
            return;
        }

        if (!ok && data?.reason?.startsWith('challenge_')) {
            leaveChallengeMode(`${data.error} — можно сыграть обычную игру.`);
            return;
        }
        if (!ok) {
            alert('Ошибка: ' + (data ? data.error : status));
            // POST /start повторять опасно. Если cookie уже установилась,
            // можно подобрать созданную партию без второго старта.
            if (response.networkError && opts.daily) initDailyButton();
            else if (response.networkError && !resumeOffer()) initStartActions({ checkCookie: true });
            return;
        }
        // Остаток времени актуален на момент ответа /resume. Пока ждём
        // Яндекс, уже начатый раунд продолжает идти.
        const locationReceivedAt = Date.now();
        const restored = restoreInput(data);
        // Отправить уже зафиксированную догадку и получить итоги можно без SDK.
        if (resuming && !data.game_over && !restored.pending &&
                !await checkStartPanorama(opts, action, data)) return;
        state.finalResults = null;

        // Правила игры — из ответа сервера; настройки игрока не трогаем.
        Object.assign(game, {
            id: data.game_id,
            token: data.game_token,
            totalRounds: data.total_rounds,
            totalScore: data.total_score || 0, // >0 при возврате в недоигранный вызов дня
            ...gameSettings(data),
            daily: !!data.daily,
            dailyUnranked: !!data.daily_unranked,
            // Погоня рисует отсчёт таймера: без лимита ей нечего показывать.
            chase: !!halloween && !!(opts.chase || restored.chase) && !!data.time_limit,
        });
        if (data.game_over) {
            // Если загрузка итогов сорвётся, кнопка останется для повтора.
            await showFinalResults();
            return;
        }
        if (!game.daily) hideResumeButton();
        state.pendingGuess = restored.pending || null;
        rememberGame(restored.draft);
        halloween?.setChaseGame(game.chase);
        discardPreloaded(state.preloaded);
        state.preloaded = null;
        state.currentLocation = null;
        state.currentRoundId = null;
        state.actualPoint = null;
        state.lastPanorama = null;
        state.panoStartPoint = null;
        destroyPanoramaPlayer();
        closePanoModal();
        destroyMainMap();
        destroyResultMap();
        destroyFinalMap();

        // Метрика: какие режимы реально играют
        if (!data.resumed) {
            reachGoal(game.daily ? 'daily_start'
                    : state.challengeToken ? 'challenge_accept' : 'game_start');
            if (game.chase) reachGoal('halloween_start');
        }

        // Челлендж одноразовый: следующая игра с этими же точками не имеет
        // смысла — игрок их уже видел. Возвращаем обычный стартовый экран.
        if (state.challengeToken) leaveChallengeMode();

        document.getElementById('total-rounds').textContent = game.totalRounds;
        document.getElementById('total-score').textContent = String(game.totalScore);

        showScreen('game-screen');

        if (state.pendingGuess) {
            // Ответ зафиксирован до перезагрузки. Сервер всё ещё ждёт его
            // в этом же раунде. Не даём поставить новый маркер или начать таймер.
            state.currentLocation = data.location;
            state.currentRoundId = data.location.round_id;
            document.getElementById('current-round').textContent = data.location.round;
            showLoadingOverlay('Отправляем сохранённый ответ…');
            initGuessMapWithRecovery();
            retryGuess();
            return;
        }

        // Панорама — главный контент раунда. Она начинает грузиться сразу, а
        // карта выбора инициализируется параллельно и не держит первый кадр.
        const roundPromise = loadCurrentLocation(data.location || null, locationReceivedAt);
        initGuessMapWithRecovery();
        await roundPromise;
    } catch (error) {
        console.error('Ошибка запуска игры:', error);
        alert('Не удалось начать игру. Проверьте подключение. Детали: ' + error.message);
    } finally {
        clearTimeout(busyTimer);
        action.removeAttribute('aria-busy');
        state.gameStarting = false;
        document.getElementById('start-btn').disabled = false;
        document.getElementById('resume-btn').disabled = false;
        // В режиме погони вызов дня остаётся неактивным.
        dailyButton.disabled = !!halloween?.chaseModeOn();
    }
}

async function initGuessMapWithRecovery() {
    const hint = document.getElementById('map-hint');
    try {
        const initialized = await initMap();
        if (!initialized) return;
        syncMapsNotice();
        resetMapForNewRound();
        if (state.roundInteractive) restoreMarker();
    } catch (mapError) {
        if (!document.getElementById('game-screen').classList.contains('active')) return;
        console.error('Ошибка инициализации карты:', mapError);
        hint.textContent = 'Карта не загрузилась — нажмите, чтобы повторить';
        hint.classList.remove('hidden');
        hint.classList.add('map-retry');
        hint.onclick = () => initGuessMapWithRecovery();
        if (state.roundInteractive) {
            showToast('Панорама работает; карту выбора можно повторно загрузить отдельно');
        }
    }
}

/**
 * Загрузка текущего раунда (панорама + сброс карты + таймер)
 */
async function loadCurrentLocation(locationOverride = null, receivedAt = Date.now()) {
    // Защита от параллельного запуска (двойной клик, поспешный повтор):
    // две одновременные загрузки панорамы оставляют пустой экран
    if (state.roundLoading || state.pendingGuess) return;
    const loadId = ++state.roundLoadId;
    stopRoundTimer();
    state.roundDeadline = null;
    state.roundLoading = true;
    state.roundInteractive = false;
    document.getElementById('guess-btn').disabled = true;
    halloween?.resetChase();

    // Оверлей загрузки появится, только если раунд грузится дольше 300 мс:
    // прогретый раунд подключается мгновенно, без мелькания «Загрузки»
    scheduleLoadingOverlay();

    try {
        let data = locationOverride;
        const preload = state.preloaded;

        // После результата координаты следующего раунда уже лежат в единой
        // preload-задаче. Не делаем второй GET и не запускаем второй locate.
        if (!data && preload && preload.location) data = preload.location;
        if (!data) {
            state.currentLocation = null;
            state.currentRoundId = null;
            const response = await api.getLocation();
            if (loadId !== state.roundLoadId) return;
            data = response.data;
            receivedAt = Date.now();

            if (data && data.game_over) {
                showFinalResults();
                return;
            }
            if (!response.ok) {
                showLoadingOverlay(data && data.error ? data.error : 'Сервер не ответил',
                                   { retry: true });
                return;
            }
        }

        if (!data || !data.round_id) {
            showLoadingOverlay('Сервер вернул неполные данные раунда.', { retry: true });
            return;
        }

        state.currentLocation = data;
        state.currentRoundId = data.round_id;
        const resumeDeadline = Number.isFinite(data.remaining_ms) ? receivedAt + data.remaining_ms : null;
        document.getElementById('current-round').textContent = data.round;

        // «Вернуться к началу» бессмысленна, когда ходить нельзя
        document.getElementById('pano-home').classList.toggle('hidden', game.noMove);

        resetMapForNewRound();
        const matchingPreload = preload && preload.roundId === data.round_id
            ? preload : null;
        if (preload && !matchingPreload) {
            discardPreloaded(preload);
            state.preloaded = null;
        }

        const loaded = await loadPanorama(data, matchingPreload);
        if (loadId !== state.roundLoadId) return;
        syncMapsNotice();
        if (!loaded.ok) {
            if (loaded.location) state.currentLocation = loaded.location;
            return;
        }

        state.currentLocation = loaded.location;
        state.currentRoundId = loaded.location.round_id;
        if (loaded.location.daily_unranked && !game.dailyUnranked) {
            showToast('Панорама заменена. Можно доиграть вне зачёта дня.');
            game.dailyUnranked = true;
        }
        state.roundInteractive = true;
        restoreMarker();
        document.getElementById('guess-btn').disabled = !state.guessCoords;
        // Первый кадр уже нарисован: интерфейс и локальный отсчёт доступны
        // немедленно, даже если подтверждение сервера идёт по плохой сети.
        const deadline = Math.min(...[savedDeadline(), resumeDeadline, loaded.deadlineMs]
            .filter(Number.isFinite));
        startRoundTimer(Number.isFinite(deadline) ? deadline : null);
        if (loaded.readyPromise) {
            loaded.readyPromise.then(ready => {
                if (!state.roundInteractive || state.guessSubmitting ||
                        loaded.loadId !== state.roundLoadId ||
                        state.currentRoundId !== loaded.location.round_id ||
                        !document.getElementById('game-screen').classList.contains('active')) return;
                if (ready.data?.reason === 'stale_location') {
                    resyncChangedLocation();
                    return;
                }
                // Остаток, а не серверный epoch: часы устройства могут
                // отличаться от серверных на минуты.
                const remainingMs = ready && ready.ok && ready.data
                    ? ready.data.remaining_ms : null;
                if (Number.isFinite(remainingMs)) {
                    // Долгая доставка /ready не должна дарить дополнительное время.
                    startRoundTimer(Math.min(state.roundDeadline, Date.now() + remainingMs));
                }
            });
        }
    } catch (error) {
        if (loadId !== state.roundLoadId) return;
        console.error('Ошибка загрузки локации:', error);
        showLoadingOverlay('Ошибка загрузки', { retry: true });
    } finally {
        if (loadId === state.roundLoadId) state.roundLoading = false;
    }
}

function retryPanorama() {
    if (state.roundLoading) return;
    loadCurrentLocation(state.currentLocation);
}

function resyncChangedLocation() {
    // У другого участника до первого /ready пропала общая панорама дня.
    // Сервер отказал старой версии, поэтому старую отметку переносить нельзя.
    state.pendingGuess = null;
    rememberGame();
    destroyPanoramaPlayer();
    showToast('Место раунда изменилось. Загружаем новую панораму.');
    loadCurrentLocation();
}

/** Возврат к прежним настройкам из неудачного поиска панорамы. */
function returnToSettings() {
    stopRoundTimer();
    halloween?.endChase();
    clearTimeout(state.guessRetryTimer);
    state.guessSubmitting = false;
    state.pendingGuess = null;
    state.roundDeadline = null;
    document.getElementById('guess-recovery').classList.add('hidden');
    document.getElementById('guess-btn').textContent = 'Ответ';
    state.roundInteractive = false;
    state.roundLoading = false;
    state.currentLocation = null;
    state.currentRoundId = null;
    state.actualPoint = null;
    state.lastPanorama = null;
    state.panoStartPoint = null;
    state.guessCoords = null;
    state.currentMarker = null;
    discardPreloaded(state.preloaded);
    state.preloaded = null;
    closePanoModal();
    destroyPanoramaPlayer();
    destroyMainMap();
    destroyResultMap();
    destroyFinalMap();
    syncSettingsControls();
    showScreen('start-screen');
    initStartActions();
    if (game.daily) initDailyButton();
    document.getElementById('district-picker-btn').focus();
}

async function continuePanoramaSearch() {
    const location = state.currentLocation;
    if (!location || state.roundLoading || state.roundInteractive) return;
    const loadId = ++state.roundLoadId;
    const isCurrent = () => loadId === state.roundLoadId &&
        state.currentRoundId === location.round_id &&
        document.getElementById('game-screen').classList.contains('active');
    state.roundLoading = true;
    showLoadingOverlay('Продолжаем поиск панорамы…');
    let continued;
    try {
        continued = await api.continueSearch(location);
    } finally {
        if (isCurrent()) state.roundLoading = false;
    }
    if (!isCurrent()) return;
    if (continued?.status === 409 && continued.data?.reason === 'stale_location') {
        // Ответ на одну из замен потерялся: продолжаем с актуальной точки раунда.
        const current = await api.getLocation();
        if (!isCurrent()) return;
        if (current.ok && current.data?.round_id === location.round_id) {
            state.currentLocation = current.data;
            loadCurrentLocation(current.data);
            return;
        }
    }
    if (!continued?.ok || !continued.data) {
        // Сохраняем исходный номер серии: если ответ потерялся, повтор
        // continue_search вернёт уже выданное разрешение без нового лимита.
        const message = continued?.status === 429
            ? 'Поиск временно ограничен. Подождите минуту и продолжите поиск.'
            : continued?.data?.error || 'Не получилось продолжить поиск. Попробуйте ещё раз.';
        showLoadingOverlay(message, {
            continueSearch: true,
            back: true,
        });
        return;
    }
    state.currentLocation = continued.data;
    loadCurrentLocation(continued.data);
}

// --------------------------------------------------------------------------
// Таймер раунда
// --------------------------------------------------------------------------

function startRoundTimer(deadlineMs = null) {
    stopRoundTimer();
    const chip = document.getElementById('timer-chip');
    if (!game.timeLimit) {
        state.roundDeadline = null;
        state.lastTimerSecond = null;
        chip.classList.add('hidden');
        return;
    }

    state.roundDeadline = deadlineMs ?? (Date.now() + game.timeLimit * 1000);
    rememberDeadline();
    state.lastTimerSecond = null;
    chip.classList.remove('hidden', 'timer-low');
    state.roundTimerInterval = setInterval(updateTimerDisplay, 250);
    // Уже истёкший по ответу сервера остаток может синхронно остановить интервал.
    updateTimerDisplay();
}

function updateTimerDisplay() {
    const chip = document.getElementById('timer-chip');
    const remainingMs = state.roundDeadline - Date.now();
    const secondsLeft = Math.max(0, Math.ceil(remainingMs / 1000));

    if (secondsLeft !== state.lastTimerSecond) {
        state.lastTimerSecond = secondsLeft;
        const min = Math.floor(secondsLeft / 60);
        const sec = String(secondsLeft % 60).padStart(2, '0');
        document.getElementById('timer-value').textContent = `${min}:${sec}`;
    }

    if (game.chase) halloween.updateChase(remainingMs, game.timeLimit * 1000);
    if (secondsLeft <= 10) chip.classList.add('timer-low');

    if (secondsLeft <= 0) {
        stopRoundTimer();
        onRoundTimeExpired();
    }
}

function stopRoundTimer() {
    if (state.roundTimerInterval) {
        clearInterval(state.roundTimerInterval);
        state.roundTimerInterval = null;
    }
}

/**
 * Время раунда вышло: отправляем ответ с тем, что есть.
 * Если точка отмечена — обычная догадка, нет — раунд завершается с 0 очков.
 */
function onRoundTimeExpired() {
    if (!state.roundInteractive || state.pendingGuess) return;
    if (game.chase) halloween.chaseCaught();
    sendGuess(state.guessCoords || { timed_out: true }, true);
}

// --------------------------------------------------------------------------
// Отправка ответа и результат раунда
// --------------------------------------------------------------------------

function submitGuess() {
    if (!state.roundInteractive) return;
    if (state.roundDeadline && Date.now() >= state.roundDeadline) {
        onRoundTimeExpired();
        return;
    }
    if (!state.guessCoords) {
        alert('Отметьте точку на карте!');
        return;
    }
    document.getElementById('guess-btn').disabled = true;
    sendGuess(state.guessCoords);
}

/**
 * Единая точка отправки догадки (клик по кнопке или истечение таймера)
 */
function sendGuess(payload, expired = false) {
    if (state.pendingGuess) return;
    state.roundInteractive = false;
    document.getElementById('guess-btn').disabled = true;
    stopRoundTimer();
    if (game.chase) halloween.endChase();

    const request = {
        ...payload, round_id: state.currentRoundId,
        location_version: state.currentLocation.location_version
    };
    if (state.actualPoint) {
        request.panorama_latitude = state.actualPoint[0];
        request.panorama_longitude = state.actualPoint[1];
    }
    state.pendingGuess = request;
    rememberGame();
    deliverGuess(expired);
}

function retryGuess() {
    if (state.pendingGuess && !state.guessSubmitting) deliverGuess(false);
}

/** До подтверждения сервером все попытки отправляют один и тот же снимок.
 * Даже если первый POST успел записаться, повтор вернёт исходный результат.
 */
async function deliverGuess(autoRetry) {
    const payload = state.pendingGuess;
    const loadId = state.roundLoadId;
    const isCurrent = () => state.pendingGuess === payload && state.roundLoadId === loadId;
    state.guessSubmitting = true;
    clearTimeout(state.guessRetryTimer);
    const recovery = document.getElementById('guess-recovery');
    const retry = document.getElementById('retry-guess-btn');
    const guess = document.getElementById('guess-btn');
    guess.textContent = 'Отправляем…';
    retry.disabled = true;
    retry.textContent = 'Отправляем…';
    let response;
    try {
        response = await api.guess(payload);
        if (!isCurrent()) return;
        if (response.status === 409 && response.data?.reason === 'round_not_started') {
            // Фоновый /ready потерялся в сети, а игра с таймером без него
            // ответ не принимает. Отмечаем показ и повторяем тот же ответ.
            const ready = await api.roundReady(payload.round_id, payload.location_version);
            if (!isCurrent()) return;
            response = ready.ok ? await api.guess(payload) : ready;
        }
    } catch (error) {
        console.error('Ошибка отправки ответа:', error);
    } finally {
        if (isCurrent()) state.guessSubmitting = false;
    }
    if (!isCurrent()) return;
    guess.textContent = 'Ответ';
    if (response?.ok) {
        recovery.classList.add('hidden');
        state.pendingGuess = null;
        rememberGame();
        hideLoadingOverlay();
        showRoundResult(response.data);
        return;
    }
    if (response?.data?.reason === 'stale_location') {
        recovery.classList.add('hidden');
        resyncChangedLocation();
        return;
    }
    const message = typeof response?.data?.error === 'string'
        ? response.data.error : 'Нет подтверждения от сервера';
    const unavailable = response?.data?.reason === 'game_unavailable';
    document.getElementById('guess-error').textContent = unavailable
        ? message : message.replace(/[.]$/, '') +
            '. Ответ сохранён в этой вкладке. Попробуй отправить его ещё раз.';
    retry.disabled = false;
    retry.textContent = 'Повторить отправку';
    retry.classList.toggle('hidden', unavailable);
    recovery.classList.remove('hidden');
    (unavailable ? document.getElementById('guess-back-btn') : retry).focus({ preventScroll: true });
    if (autoRetry && (response?.networkError || response?.status >= 500)) {
        state.guessRetryTimer = setTimeout(() => {
            if (isCurrent()) retryGuess();
        }, 1200);
    }
}

/**
 * Показ результата раунда
 */
function showRoundResult(data) {
    // Основной Player на экране результата не нужен: его WebGL-контекст и
    // текстуры — самое тяжёлое, что есть на странице.
    destroyPanoramaPlayer();
    state.panoStartPoint = null;
    state.actualPoint = null;
    state.roundInteractive = false;
    state.resultRoundId = data.round_id;

    game.totalScore = data.total_score;
    document.getElementById('total-score').textContent = data.total_score;
    game.dailyUnranked = !!data.daily_unranked;
    document.getElementById('round-unranked').classList.toggle('hidden', !game.dailyUnranked);

    // Сохранённый адрес или новый запрос через клиентский JS API v2.
    // Сам адрес — ссылка на панораму этого места в Яндекс Картах.
    const locationBlock = document.getElementById('result-location');
    const addressLink = document.getElementById('correct-location-name');
    addressLink.href = 'https://yandex.ru/maps/?panorama%5Bpoint%5D=' +
        `${data.correct_location.longitude},${data.correct_location.latitude}`;
    if (data.address) {
        addressLink.textContent = data.address;
        locationBlock.classList.remove('hidden');
    } else {
        locationBlock.classList.add('hidden');
        clientReverseGeocode(
            data.correct_location.latitude,
            data.correct_location.longitude
        ).then(address => {
            if (address && state.resultRoundId === data.round_id) {
                addressLink.textContent = address;
                locationBlock.classList.remove('hidden');
                // Геокодирование больше не держит ответ /guess, но адрес
                // сохраняется для финальной сводки и следующих посещений.
                api.setRoundAddress(data.round_id, address);
            }
        });
    }

    // Фактическая сложность места (когда по нему уже накоплена статистика)
    const diffBlock = document.getElementById('result-difficulty');
    if (data.difficulty_percentile != null && data.difficulty_percentile >= 40) {
        diffBlock.textContent = `📊 Это место сложнее ${data.difficulty_percentile}% точек города`;
        diffBlock.classList.remove('hidden');
    } else {
        diffBlock.classList.add('hidden');
    }

    // Строка промаха: обычный текст или сообщение о таймауте
    const missBlock = document.getElementById('result-miss');
    if (data.guess && data.distance_m != null) {
        const distanceText = data.distance_m < 1000
            ? `${data.distance_m} ${plural(data.distance_m, ['метр', 'метра', 'метров'])}`
            : `${data.distance_km} км`;
        missBlock.innerHTML = 'Ты промахнулся на <span class="miss-distance" id="result-distance"></span> от точки съёмки';
        document.getElementById('result-distance').textContent = distanceText;
        if (data.timed_out) {
            // Сервер не засчитал ответ, пришедший после лимита и запаса.
            missBlock.append(', но ответ пришёл после окончания времени');
        }
    } else {
        missBlock.textContent = game.chase
            ? 'Всадник догнал тебя раньше, чем ты отметил точку'
            : 'Время вышло — точка так и не была отмечена';
    }

    // Очки за раунд
    document.getElementById('result-score').textContent = data.score;
    document.getElementById('result-score-word').textContent =
        plural(data.score, ['очко', 'очка', 'очков']);

    // Заголовок результата
    const title = document.getElementById('result-title');
    if (game.chase && (data.timed_out || halloween.wasCaught())) {
        // Отмеченная к сроку точка засчитана, но погоня всё равно проиграна.
        title.textContent = 'Всадник догнал!';
    } else if (data.timed_out) {
        title.textContent = 'Время вышло!';
    } else if (data.score >= 4500) {
        title.textContent = 'В яблочко!';
    } else if (data.score >= 3000) {
        title.textContent = 'Отлично!';
    } else if (data.score >= 1000) {
        title.textContent = 'Неплохо';
    } else {
        title.textContent = 'Далековато…';
    }

    // Кнопка следующего раунда
    const nextBtn = document.getElementById('next-round-btn');
    nextBtn.disabled = false;
    if (data.is_game_over) {
        reachGoal('game_complete');
        nextBtn.textContent = 'Посмотреть результаты';
        nextBtn.onclick = showFinalResults;
    } else {
        nextBtn.textContent = 'Продолжить';
        nextBtn.onclick = nextRound;
    }

    showScreen('result-screen');

    // Лёгкая кнопка возврата к панораме + карта с результатом.
    showResultPano();
    // Первый paint результата важнее фоновой сети. Сразу после него начинаем
    // единственную подготовку следующего раунда и низкоприоритетный warm-up.
    if (!data.is_game_over && data.next_location) {
        requestAnimationFrame(() => {
            if (state.resultRoundId === data.round_id &&
                    document.getElementById('result-screen').classList.contains('active')) {
                prefetchNextRound(data.next_location);
            }
        });
    }
    showResultMap(data).catch(error => {
        console.error('Не удалось показать карту результата:', error);
        if (state.resultRoundId === data.round_id) {
            showToast('Карта результата не загрузилась, но игру можно продолжить');
        }
    });
}

/**
 * Переход к следующему раунду
 */
function nextRound() {
    const button = document.getElementById('next-round-btn');
    if (button.disabled) return;
    button.disabled = true;
    state.resultRoundId = null;
    closePanoModal();
    destroyResultPano();
    destroyResultMap();
    showScreen('game-screen');
    loadCurrentLocation();
}

// --------------------------------------------------------------------------
// Финальный экран
// --------------------------------------------------------------------------

async function showFinalResults() {
    if (state.finalLoading) return;
    state.finalLoading = true;
    const nextButton = document.getElementById('next-round-btn');
    nextButton.disabled = true;
    try {
        const { ok, data } = await api.results();
        if (!ok || !data) throw new Error(data?.error || 'Не удалось загрузить результаты');

        destroyResultPano();
        destroyResultMap();
        destroyPanoramaPlayer();
        state.lastPanorama = null;
        state.panoStartPoint = null;
        state.actualPoint = null;
        closePanoModal();
        destroyMainMap();
        state.resultRoundId = null;
        discardPreloaded(state.preloaded);
        state.preloaded = null;

        state.finalResults = data;
        document.getElementById('final-score').textContent = data.total_score;

        // Список раундов
        const summaryContainer = document.getElementById('rounds-summary');
        summaryContainer.innerHTML = '';
        (data.rounds || []).forEach(round => {
            const item = document.createElement('div');
            item.className = 'round-item';

            const distanceText = round.distance_m == null
                ? '<span class="round-timeout">время вышло</span>'
                : (round.distance_m < 1000
                    ? `${round.distance_m} м`
                    : `${(round.distance_m / 1000).toFixed(1)} км`);

            const roundLabel = round.address
                ? `${round.round}. ${escapeHtml(round.address)}`
                : `Раунд ${round.round}`;

            item.innerHTML = `
                <span class="round-name">${roundLabel}</span>
                <span class="round-distance">${distanceText}</span>
                <span class="round-score ${getScoreClass(round.score)}">${round.score}</span>
            `;
            summaryContainer.appendChild(item);
        });

        showChallengeCompare(data.challenge);
        document.getElementById('final-unranked').classList.toggle('hidden', !data.daily_unranked);
        showChallengeButton(data.challenge_token, data.total_score);
        showScreen('final-screen');
        forgetGame(game.daily);

        // Карта и статистика — после показа экрана (карте нужен размер контейнера)
        renderFinalMap(data.rounds || []);
        loadPlayerStats(data.player_name);
        showDailyTop(data.daily);
    } catch (error) {
        console.error('Ошибка получения результатов:', error);
        showToast(error.message);
        if (document.getElementById('game-screen').classList.contains('active')) {
            showLoadingOverlay(error.message, { retry: true });
        }
    } finally {
        state.finalLoading = false;
        nextButton.disabled = false;
    }
}

function showChallengeCompare(challenge) {
    const block = document.getElementById('challenge-compare');
    if (!challenge) {
        block.classList.add('hidden');
        return;
    }

    let verdict;
    if (challenge.locations_changed) {
        verdict = 'Набор панорам изменился. Условия разные, поэтому победителя не определяем.';
    } else if (challenge.your_score > challenge.opponent_score) {
        verdict = '🏆 Ты победил!';
    } else if (challenge.your_score < challenge.opponent_score) {
        verdict = 'Соперник оказался точнее';
    } else {
        verdict = '🤝 Ничья!';
    }

    block.innerHTML = `
        <div class="cc-verdict">${verdict}</div>
        <div class="cc-scores">
            <span>Ты: <strong>${challenge.your_score}</strong></span>
            <span>${escapeHtml(challenge.opponent_name)}: <strong>${challenge.opponent_score}</strong></span>
        </div>
    `;
    block.classList.remove('hidden');
}

/**
 * Топ сегодняшнего вызова дня на финальном экране (если игра была daily)
 */
async function showDailyTop(isDaily) {
    const results = state.finalResults;
    const block = document.getElementById('daily-top');
    block.classList.add('hidden');
    if (!isDaily) return;

    try {
        const { ok, data } = await api.dailyLeaderboard();
        if (state.finalResults !== results || !ok || !data.leaderboard?.length) return;

        const rows = data.leaderboard.slice(0, 5).map(e =>
            `<div class="dt-row"><span>${e.rank}. ${escapeHtml(e.player_name)}</span><strong>${e.total_score}</strong></div>`
        ).join('');
        block.innerHTML = `<div class="dt-title">🗓 Топ вызова дня</div>${rows}`;
        block.classList.remove('hidden');
    } catch (error) {
        console.error('Ошибка загрузки топа дня:', error);
    }
}

function showChallengeButton(token, totalScore) {
    const btn = document.getElementById('challenge-btn');
    if (!token) {
        btn.classList.add('hidden');
        return;
    }
    btn.dataset.token = token;
    btn.dataset.score = totalScore;
    btn.classList.remove('hidden');
}

async function shareChallengeLink() {
    const btn = document.getElementById('challenge-btn');
    const token = btn.dataset.token;
    if (!token) return;
    const link = `${window.location.origin}/?challenge=${encodeURIComponent(token)}`;
    const text = `Я набрал ${btn.dataset.score} очков в «Петербургском следопыте». Тебе те же 5 панорам — сможешь точнее?`;

    reachGoal('challenge_share');

    // На телефонах — системное меню «Поделиться», на десктопе — буфер обмена
    if (navigator.share) {
        try {
            await navigator.share({ title: 'Петербургский следопыт', text, url: link });
            return;
        } catch (error) {
            if (error.name === 'AbortError') return; // пользователь передумал
        }
    }
    try {
        await navigator.clipboard.writeText(`${text}\n${link}`);
        showToast('Ссылка скопирована — отправь её другу!');
    } catch (error) {
        // Clipboard API недоступен (например, http без localhost) — показываем ссылку
        window.prompt('Скопируй ссылку-вызов:', link);
    }
}

/**
 * Статистика игрока по имени на финальном экране
 */
async function loadPlayerStats(playerName) {
    const results = state.finalResults;
    const block = document.getElementById('player-stats');
    block.classList.add('hidden');
    if (!playerName) return;

    try {
        const { ok, data } = await api.playerStats(playerName);
        if (!ok || state.finalResults !== results) return;
        // Одна игра — статистика ещё ни о чём не говорит
        if (!data.games || data.games < 2) return;

        block.innerHTML = `${escapeHtml(playerName)}: игр — <strong>${data.games}</strong>, ` +
            `лучший счёт — <strong>${data.best_score}</strong>, ` +
            `средний — <strong>${data.avg_score}</strong>`;
        block.classList.remove('hidden');
    } catch (error) {
        console.error('Ошибка загрузки статистики:', error);
    }
}

// --------------------------------------------------------------------------
// Таблица лидеров
// --------------------------------------------------------------------------

function openLeaderboard({ fromGame = false, daily = fromGame && game.daily } = {}) {
    state.leaderboardFromFinal = fromGame;
    destroyFinalMap();
    const source = fromGame ? game : settings;
    const districtId = source.difficulty === 'district' ? source.districtId : null;
    state.lbState = {
        difficulty: fromGame ? game.difficulty : 'all',
        period: daily ? 'daily' : 'all',
        districtId,
    };
    syncLeaderboardFilters();
    showScreen('leaderboard-screen');
    showLeaderboard();
}

function syncDailyResult() {
    const notice = document.getElementById('lb-unranked');
    const visible = state.lbState.period === 'daily' && dailyInfo?.played && dailyInfo.daily_unranked;
    notice.classList.toggle('hidden', !visible);
    if (visible) notice.querySelector('strong').textContent = dailyScore(dailyInfo.your_score) + '.';
}

/**
 * Привести кнопки фильтров в соответствие с состоянием.
 * В режиме «День» фильтр сложности не применим (у вызова дня она одна).
 */
function syncLeaderboardFilters() {
    document.querySelectorAll('.lb-period-btn').forEach(b => {
        const active = b.dataset.period === state.lbState.period;
        b.classList.toggle('active', active);
        b.setAttribute('aria-pressed', String(active));
    });
    document.querySelectorAll('#leaderboard-filter .lb-filter-btn').forEach(b => {
        const active = b.dataset.difficulty === state.lbState.difficulty;
        b.classList.toggle('active', active);
        b.setAttribute('aria-pressed', String(active));
    });
    const daily = state.lbState.period === 'daily';
    syncDailyResult();
    document.getElementById('leaderboard-filter')
        .classList.toggle('hidden', daily);
    document.getElementById('lb-district-filter').classList.toggle(
        'hidden', daily || state.lbState.difficulty !== 'district'
    );
    const districtSelect = document.getElementById('lb-district-select');
    districtSelect.value = state.lbState.districtId || '';
}

/**
 * Показ таблицы лидеров по текущим фильтрам.
 * Период 'daily' — отдельный топ сегодняшнего вызова дня.
 */
async function showLeaderboard() {
    const loadId = ++state.leaderboardLoadId;
    const lbState = { ...state.lbState };
    const tableContainer = document.getElementById('leaderboard-table');
    if (!document.getElementById('leaderboard-screen').classList.contains('active')) {
        showScreen('leaderboard-screen');
    }
    if (lbState.period !== 'daily' && lbState.difficulty === 'district' && !lbState.districtId) {
        tableContainer.setAttribute('aria-busy', 'false');
        tableContainer.innerHTML =
            '<div class="leaderboard-empty">Выберите район, чтобы увидеть его таблицу лидеров.</div>';
        return;
    }
    // Строки прежнего района/периода не должны оставаться под новым фильтром.
    tableContainer.setAttribute('aria-busy', 'true');
    tableContainer.innerHTML = '<div class="leaderboard-empty">Загрузка…</div>';

    try {
        let result;
        if (lbState.period === 'daily') {
            result = await api.dailyLeaderboard();
        } else {
            const params = new URLSearchParams();
            if (lbState.difficulty !== 'all') params.set('difficulty', lbState.difficulty);
            if (lbState.difficulty === 'district') params.set('district_id', lbState.districtId);
            if (lbState.period !== 'all') params.set('period', lbState.period);
            result = await api.leaderboard(params);
        }
        if (loadId !== state.leaderboardLoadId) return;
        if (!result.ok) {
            tableContainer.innerHTML =
                '<div class="leaderboard-empty">Не удалось загрузить таблицу</div>';
            return;
        }
        const data = result.data;

        tableContainer.innerHTML = '';

        const showBadge = (lbState.difficulty === 'all' && lbState.period !== 'daily');

        if (data && data.leaderboard && data.leaderboard.length > 0) {
            const header = document.createElement('div');
            header.className = 'leaderboard-row header';
            header.innerHTML = `
                <span class="leaderboard-rank">#</span>
                <span class="leaderboard-name">Игрок</span>
                <span class="leaderboard-score">Очки</span>
                <span class="leaderboard-date">Дата</span>
            `;
            tableContainer.appendChild(header);

            data.leaderboard.forEach(entry => {
                const row = document.createElement('div');
                row.className = 'leaderboard-row';

                let rankClass = '';
                if (entry.rank === 1) rankClass = 'gold';
                else if (entry.rank === 2) rankClass = 'silver';
                else if (entry.rank === 3) rankClass = 'bronze';

                const badge = showBadge && entry.difficulty_name
                    ? `<span class="lb-badge lb-badge-${escapeHtml(entry.difficulty || '')}">${escapeHtml(entry.difficulty_name)}</span>`
                    : '';

                // Усложнённые режимы помечаем: их счёт «дороже»
                const timerBadge = entry.time_limit
                    ? `<span class="lb-badge lb-badge-timer">⏱ ${entry.time_limit >= 60
                        ? Math.round(entry.time_limit / 60) + ' мин'
                        : entry.time_limit + ' с'}</span>`
                    : '';
                const noMoveBadge = entry.no_move
                    ? '<span class="lb-badge lb-badge-nomove">🚷 без шагов</span>'
                    : '';

                row.innerHTML = `
                    <span class="leaderboard-rank ${rankClass}">${entry.rank}</span>
                    <span class="leaderboard-name">${escapeHtml(entry.player_name)}${badge}${timerBadge}${noMoveBadge}</span>
                    <span class="leaderboard-score">${entry.total_score}</span>
                    <span class="leaderboard-date">${entry.date || ''}</span>
                `;
                tableContainer.appendChild(row);
            });
        } else {
            const emptyMessage = lbState.difficulty === 'district' && lbState.period !== 'daily'
                ? 'За выбранный период в этом районе пока нет результатов.'
                : 'Пока нет результатов';
            tableContainer.innerHTML = `<div class="leaderboard-empty">${emptyMessage}</div>`;
        }
    } catch (error) {
        console.error('Ошибка загрузки таблицы лидеров:', error);
        if (loadId === state.leaderboardLoadId) {
            tableContainer.innerHTML =
                '<div class="leaderboard-empty">Не удалось загрузить таблицу</div>';
        }
    } finally {
        if (loadId === state.leaderboardLoadId) tableContainer.setAttribute('aria-busy', 'false');
    }
}
