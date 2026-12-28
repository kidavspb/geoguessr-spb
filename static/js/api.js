/**
 * Надёжные обёртки над игровым API.
 *
 * Каждый запрос имеет конечный таймаут. Безопасные GET и идемпотентные POST,
 * привязанные к round_id, один раз повторяются после короткой паузы.
 */
import { delay } from './utils.js';
import { state } from './state.js';

const DEFAULT_TIMEOUT_MS = 10000;
// Во время обновления старые workers могут уже отдавать новые шаблоны и JS.
// Только сервер с /resume сообщает его URL и гарантирует токены вкладок.
const RESUME_URL = document.getElementById('resume-game')?.dataset.resumeUrl;

async function request(url, options = {}, config = {}) {
    const timeoutMs = config.timeoutMs || DEFAULT_TIMEOUT_MS;
    const retries = config.retries || 0;
    // Фиксируем доступ один раз на все попытки. Cookie браузера другая
    // вкладка может сменить между отправкой и повтором.
    const headers = { ...options.headers };
    if (config.token != null) headers['X-Game-Token'] = config.token;

    for (let attempt = 0; attempt <= retries; attempt++) {
        const controller = new AbortController();
        const timeout = setTimeout(() => controller.abort(), timeoutMs);
        try {
            const response = await fetch(url, {
                credentials: 'same-origin',
                ...options,
                headers,
                signal: controller.signal
            });
            let data = null;
            if (response.status !== 204) {
                try {
                    data = await response.json();
                } catch (error) {
                    if (error.name === 'AbortError') throw error;
                    // У ошибок прокси тела в JSON может не быть. Для успешного
                    // статуса ниже проверим контракт и повторим безопасный запрос.
                }
            }

            const invalid = response.ok && !config.empty &&
                (!data || typeof data !== 'object' || Array.isArray(data) ||
                    (config.validate && !config.validate(data)));
            const retryableStatus = [429, 502, 503, 504].includes(response.status);
            if ((invalid || retryableStatus) && attempt < retries) {
                await delay(250 * (attempt + 1));
                continue;
            }
            if (invalid) {
                return {
                    ok: false, status: response.status, networkError: 'incomplete',
                    data: { error: 'Сервер прислал неполный ответ' }
                };
            }
            return { ok: response.ok, status: response.status, data };
        } catch (error) {
            if (attempt < retries) {
                await delay(250 * (attempt + 1));
                continue;
            }
            const timedOut = error && error.name === 'AbortError';
            return {
                ok: false,
                status: 0,
                data: { error: timedOut ? 'Сервер отвечает слишком долго' : 'Нет соединения с сервером' },
                networkError: timedOut ? 'timeout' : 'network'
            };
        } finally {
            clearTimeout(timeout);
        }
    }
}

function post(url, body, config = {}) {
    return request(url, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body)
    }, config);
}

function validPoint(point) {
    return Number.isFinite(point?.latitude) && Math.abs(point.latitude) <= 90 &&
        Number.isFinite(point?.longitude) && Math.abs(point.longitude) <= 180;
}

function validLocation(data) {
    return validPoint(data) && Number.isInteger(data.round_id) &&
        Number.isInteger(data.round) && Number.isInteger(data.location_version);
}

function validGame(data) {
    return Number.isInteger(data.game_id) && Number.isSafeInteger(data.total_rounds) && data.total_rounds > 0 &&
        (!RESUME_URL || (typeof data.game_token === 'string' && data.game_token.length > 0 &&
            typeof data.player_name === 'string' && Number.isInteger(data.total_score) &&
            typeof data.daily === 'boolean' && typeof data.daily_unranked === 'boolean' &&
            typeof data.no_move === 'boolean' && typeof data.game_over === 'boolean')) &&
        ['center', 'medium', 'hard', 'district'].includes(data.difficulty) &&
        (data.difficulty !== 'district' || (typeof data.district_id === 'string' && data.district_id)) &&
        (data.time_limit === null || Number.isInteger(data.time_limit)) &&
        (!data.location || (validLocation(data.location) &&
            data.location.round > 0 && data.location.round <= data.total_rounds));
}

function validResult(round) {
    return Number.isInteger(round?.round) && Number.isInteger(round.score) &&
        typeof round.timed_out === 'boolean' &&
        (round.guess === null ? round.distance_m === null
            : validPoint(round.guess) && Number.isInteger(round.distance_m));
}

function validGuess(data, roundId) {
    return data.round_id === roundId && validResult(data) && validPoint(data.correct_location) &&
        Number.isInteger(data.total_score) && typeof data.is_game_over === 'boolean' &&
        (!data.next_location || validLocation(data.next_location));
}

function validResults(data) {
    const sameGame = data.game_id === state.game.id || (!state.game.token && data.game_id == null);
    return sameGame && Number.isInteger(data.total_score) && typeof data.player_name === 'string' &&
        Array.isArray(data.rounds) && data.rounds.length === state.game.totalRounds &&
        data.rounds.every((round, index) => validResult(round) &&
            round.round === index + 1 && validPoint(round.actual));
}

function gameRequest(validate, retries = 1) {
    return { token: state.game.token, retries, validate };
}

export const api = {
    startGame: body => post('/api/game/start', {
        ...body,
        client_panorama_rules_version: 1,
    }, { timeoutMs: 15000, validate: validGame }),

    // В новой вкладке последним действием в общей cookie мог быть вызов дня.
    resume: token => request(token ? RESUME_URL : `${RESUME_URL}?mode=regular`, {}, {
        token, retries: 1,
        validate: data => data.available === false ||
            (data.available === true && data.resumed === true && validGame(data) &&
                (data.game_over || validLocation(data.location)))
    }),

    getLocation: () => request('/api/game/location', {}, gameRequest(validLocation)),

    skipLocation: (roundId, reason, locationVersion) =>
        post('/api/game/skip_location', {
            round_id: roundId,
            reason,
            location_version: locationVersion
        }, gameRequest(data => validLocation(data) && data.round_id === roundId)),

    roundReady: (roundId, locationVersion) =>
        post('/api/game/ready', {
            round_id: roundId, location_version: locationVersion
        }, gameRequest(data => data.success && data.round_id === roundId)),

    continueSearch: location =>
        post('/api/game/continue_search', {
            round_id: location.round_id,
            location_version: location.location_version,
            search_batch: location.search_batch
        }, gameRequest(data => validLocation(data) && data.round_id === location.round_id)),

    validatePanorama: (roundId, latitude, longitude, locationVersion) =>
        post('/api/game/validate_panorama', {
            round_id: roundId,
            latitude,
            longitude,
            location_version: locationVersion
        }, gameRequest(data => data.valid === true || (data.valid === false &&
            ['panorama_moved', 'too_far', 'outside_city', 'outside_district',
                'duplicate_panorama'].includes(data.reason)))),

    guess: payload => post('/api/game/guess', payload, {
        timeoutMs: 12000, ...gameRequest(data => validGuess(data, payload.round_id))
    }),

    setRoundAddress: (roundId, address) =>
        post('/api/game/set_address', { round_id: roundId, address }, gameRequest()),

    panoramaMetric: payload =>
        post('/api/game/panorama_metric', payload, gameRequest(null, 0)),

    reportSdkUnavailable: sdk =>
        post('/api/client/sdk_unavailable', { sdk }, { empty: true }),

    results: () => request('/api/game/results', {}, gameRequest(validResults)),

    challengeInfo: token =>
        request(`/api/challenge/${encodeURIComponent(token)}`, {}, { retries: 1 }),

    dailyInfo: () => request('/api/daily', {}, { retries: 1 }),

    dailyLeaderboard: () => request('/api/daily/leaderboard', {}, { retries: 1 }),

    playerStats: name =>
        request(`/api/player/stats?name=${encodeURIComponent(name)}`, {}, { retries: 1 }),

    leaderboard: params => {
        const qs = params.toString();
        return request(qs ? `/api/leaderboard?${qs}` : '/api/leaderboard', {}, { retries: 1 });
    }
};
