/** Вкладка раздельно хранит ввод и доступ к обычной игре и вызову дня.
 * Раунд, счёт и остаток времени при продолжении всегда перечитываем с сервера.
 */
import { state } from './state.js';
import { api } from './api.js';
import { plural } from './utils.js';

const KEY = 'spb-game';
const DAILY_KEY = 'spb-daily-game';
const actions = document.getElementById('resume-game');
let saved = readSavedGame(KEY);
let savedDaily = readSavedGame(DAILY_KEY);
let loadId = 0;
let offered = null;

function readSavedGame(key) {
    try {
        const data = JSON.parse(sessionStorage.getItem(key));
        if (typeof data?.token === 'string' && /^[\w.-]+$/.test(data.token)) return data;
    } catch (error) {
        // Без sessionStorage продолжить последнюю игру позволит cookie.
    }
    return null;
}

function writeSavedGame(data, daily = false) {
    const key = daily ? DAILY_KEY : KEY;
    if (daily) savedDaily = data;
    else saved = data;
    try {
        if (data) sessionStorage.setItem(key, JSON.stringify(data));
        else sessionStorage.removeItem(key);
    } catch (error) {
        // Пока вкладка открыта, достаточно памяти.
    }
}

export function rememberGame(draft = null) {
    const { id, token, chase, daily } = state.game;
    if (!token) return;
    const clock = !daily && saved?.id === id && !state.pendingGuess ? saved.clock : null;
    writeSavedGame({ id, token, chase, draft, pending: state.pendingGuess, clock }, daily);
}

export function rememberMarker() {
    const location = state.currentLocation;
    if (!location || state.pendingGuess) return;
    rememberGame({
        round_id: location.round_id, location_version: location.location_version,
        ...state.guessCoords
    });
}

function matchesRound(input, location) {
    return input && location && input.round_id === location.round_id &&
        input.location_version === location.location_version;
}

// Если первый /ready так и не дошёл до сервера, перезагрузка вкладки
// не должна выдавать заново всё время уже показанного раунда.
export function rememberDeadline() {
    if (!saved || saved.id !== state.game.id) return;
    const { round_id, location_version } = state.currentLocation;
    const clock = { round_id, location_version, deadline: state.roundDeadline };
    writeSavedGame({ ...saved, clock });
}

export function savedDeadline(location = state.currentLocation) {
    const clock = saved?.clock;
    return matchesRound(clock, location) && Number.isFinite(clock.deadline)
        ? clock.deadline : null;
}

// Настроенный лимит не означает, что панорама уже показана и отсчёт начался.
function runningDeadline(data) {
    if (!data?.time_limit || !data.location) return null;
    const local = savedDeadline(data.location);
    const remaining = data.location.remaining_ms;
    if (!Number.isFinite(remaining)) return local;
    return Math.min(local ?? Infinity, Date.now() + remaining);
}

export function savedMarker() {
    const draft = (state.game.daily ? savedDaily : saved)?.draft;
    return matchesRound(draft, state.currentLocation) &&
        Number.isFinite(draft.latitude) && Number.isFinite(draft.longitude)
        ? [draft.longitude, draft.latitude] : null;
}

function renderOffer() {
    const data = offered?.data;
    const resume = document.getElementById('resume-btn');
    const start = document.getElementById('start-btn');
    const active = !!data && !data.game_over;
    const split = active && !state.challengeToken;
    const chase = document.getElementById('start-screen').classList.contains('is-chase');
    actions.classList.toggle('is-split', split);
    actions.classList.remove('prefer-new');
    start.classList.toggle('btn-primary', !split);
    document.getElementById('start-label').textContent = split ? 'Новая игра' : chase ? 'Бежать' : 'Начать игру';
    resume.classList.toggle('hidden', !offered || !!state.challengeToken);
    resume.classList.toggle('btn-secondary', !split);
    resume.removeAttribute('aria-describedby');
    start.removeAttribute('aria-haspopup');
    if (!offered) return;

    document.getElementById('resume-label').textContent = active ? 'Продолжить'
        : data?.game_over ? 'Посмотреть результаты' : 'Проверить игру';
    if (data?.game_over) return;
    start.setAttribute('aria-haspopup', 'dialog');
    document.getElementById('new-game-intro').textContent = active
        ? 'У тебя осталась незавершённая игра.' : 'Не удалось проверить сохранённую игру.';
    document.getElementById('saved-game-summary').hidden = !active;
    if (active) renderProgress(data, resume);
}

function renderProgress(data, resume) {
    // location.round уже учитывает принятый ответ между раундами.
    const round = data.location.round;
    const progress = resume.querySelector('.resume-progress');
    if (progress.childElementCount !== data.total_rounds) {
        progress.replaceChildren();
        for (let i = 0; i < data.total_rounds; i++) progress.append(document.createElement('span'));
    }
    for (let i = 0; i < progress.childElementCount; i++) {
        progress.children[i].classList.toggle('current', i + 1 === round);
    }
    document.getElementById('resume-round').textContent = `Раунд ${round} из ${data.total_rounds}`;
    resume.setAttribute('aria-describedby', 'resume-round');

    const score = data.total_score;
    document.getElementById('resume-score').textContent =
        score.toLocaleString('ru-RU') + ' ' + plural(score, ['очко', 'очка', 'очков']);
    const seconds = data.time_limit;
    const time = !seconds ? 'Без лимита' : seconds % 60 ? `${seconds} с` : `${seconds / 60} мин`;
    document.getElementById('resume-settings').textContent = [
        data.district_name || data.difficulty_name,
        time, data.no_move ? 'Без\u00a0перемещения' : 'С\u00a0перемещением'
    ].filter(Boolean).join(' · ');
}

export function hideResumeButton() {
    loadId++;
    offered = null;
    actions.removeAttribute('aria-busy');
    actions.inert = false;
    renderOffer();
}

export function forgetGame(daily = false) {
    if (!daily) hideResumeButton();
    writeSavedGame(null, daily);
}

export function isGameUnavailable({ ok, status, data }) {
    return ok ? !data.available : [401, 403, 404, 409, 410].includes(status);
}

/** Cookie общая для всех вкладок, а сохранённая партия вкладки имеет приоритет. */
export function initialResumePreview() {
    // У прежнего клиента была одна запись. Переносим и ещё не отправленный ввод.
    if (saved && saved.id === Number(document.getElementById('daily-btn').dataset.attempt)) {
        writeSavedGame(saved, true);
        writeSavedGame(null);
    }
    if (!actions.dataset.preview || !actions.dataset.resumeUrl) return null;
    const preview = JSON.parse(actions.dataset.preview);
    delete actions.dataset.preview;
    if (!preview.daily && (!saved || saved.id === preview.game_id)) return preview;
    renderOffer();
    return null;
}

export async function offerResume(checkCookie = false, preview = null) {
    if (!actions.dataset.resumeUrl) return;
    if (!preview && !saved && !offered && !actions.hasAttribute('aria-busy') && !checkCookie) return;
    const generation = ++loadId;
    let data = preview;
    // В новой вкладке нужно получить токен до того, как другая игра сменит cookie.
    if (!preview || !saved) {
        actions.setAttribute('aria-busy', 'true');
        actions.inert = true;
        const response = await api.resume(saved?.token);
        if (loadId !== generation) return;
        // В старой вкладке мог остаться токен вчерашнего вызова.
        if (isGameUnavailable(response) || response.data?.daily) {
            const retryRegular = response.data?.daily && saved;
            forgetGame();
            if (retryRegular) return offerResume(true);
            return;
        }
        data = response.ok ? response.data : null;
    }
    // При сбое связи доступен повтор, но неизвестный прогресс не рисуем.
    const restored = data ? restoreInput(data) : {};
    offered = {
        token: data?.game_token || saved?.token,
        chase: data ? !data.game_over && restored.chase : saved?.chase,
        deadline: restored.pending ? null : runningDeadline(data),
        data
    };
    renderOffer();
    actions.removeAttribute('aria-busy');
    actions.inert = false;
    return data;
}

export function resumeOffer() {
    return offered;
}

// Повтор уже выбранного ответа не требует панорамы. Для вчерашней
// попытки или другого набора точек токен вкладки не используем.
export function pendingDailyToken(gameId) {
    return savedDaily?.pending && savedDaily.id === gameId ? savedDaily.token : null;
}

// В новой вкладке единственной ссылкой на партию могла быть cookie.
// /start меняет её даже при потере тела ответа.
export function preserveOfferedGame() {
    const data = offered?.data;
    if (!saved && data && !data.game_over) {
        writeSavedGame({ id: data.game_id, token: data.game_token });
    }
}

export function restoreInput(data) {
    const record = data.daily ? savedDaily : saved;
    if (!data.resumed || record?.id !== data.game_id) return {};
    return {
        chase: record.chase && Boolean(document.getElementById('chase-layer')),
        draft: matchesRound(record.draft, data.location) ? record.draft : null,
        pending: matchesRound(record.pending, data.location) ? record.pending : null
    };
}
