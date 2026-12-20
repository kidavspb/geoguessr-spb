/** Вкладка хранит доступ к своей игре и ввод, который сервер ещё не подтвердил.
 * Раунд, счёт и остаток времени при продолжении всегда перечитываем с сервера.
 */
import { state } from './state.js';
import { api } from './api.js';
import { plural } from './utils.js';

const KEY = 'spb-game';
const actions = document.getElementById('resume-game');
let saved = readSavedGame();
let loadId = 0;
let offered = null;

function readSavedGame() {
    try {
        const data = JSON.parse(sessionStorage.getItem(KEY));
        if (typeof data?.token === 'string' && /^[\w.-]+$/.test(data.token)) return data;
    } catch (error) {
        // Без sessionStorage продолжить последнюю игру позволит cookie.
    }
    return null;
}

function writeSavedGame(data) {
    saved = data;
    try {
        if (data) sessionStorage.setItem(KEY, JSON.stringify(data));
        else sessionStorage.removeItem(KEY);
    } catch (error) {
        // Пока вкладка открыта, достаточно памяти.
    }
}

export function rememberGame(draft = null) {
    const { id, token, chase } = state.game;
    if (!token) return;
    const clock = saved?.id === id && !state.pendingGuess ? saved.clock : null;
    writeSavedGame({ id, token, chase, draft, pending: state.pendingGuess, clock });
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

export function savedDeadline() {
    const clock = saved?.clock;
    return matchesRound(clock, state.currentLocation) && Number.isFinite(clock.deadline)
        ? clock.deadline : null;
}

export function savedMarker() {
    const draft = saved?.draft;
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
    progress.replaceChildren();
    for (let i = 1; i <= data.total_rounds; i++) {
        const segment = document.createElement('span');
        if (i === round) segment.className = 'current';
        progress.append(segment);
    }
    document.getElementById('resume-round').textContent = `Раунд ${round} из ${data.total_rounds}`;
    resume.setAttribute('aria-describedby', 'resume-round');

    const score = data.total_score;
    document.getElementById('resume-score').textContent =
        score.toLocaleString('ru-RU') + ' ' + plural(score, ['очко', 'очка', 'очков']);
    const seconds = data.time_limit;
    const time = !seconds ? 'Без лимита' : seconds % 60 ? `${seconds} с` : `${seconds / 60} мин`;
    document.getElementById('resume-settings').textContent = [
        data.daily ? 'Вызов дня' : data.district_name || data.difficulty_name,
        time, data.no_move ? 'Без\u00a0перемещения' : 'С\u00a0перемещением'
    ].filter(Boolean).join(' · ');
}

export function hideResumeButton() {
    loadId++;
    offered = null;
    actions.removeAttribute('aria-busy');
    renderOffer();
}

export function forgetGame() {
    hideResumeButton();
    writeSavedGame(null);
}

export function isGameUnavailable({ ok, status, data }) {
    return ok ? !data.available : [401, 403, 404, 409, 410].includes(status);
}

/** Без игры в этой вкладке можно предложить последнюю партию из cookie.
 * Запоминаем токен: соседняя вкладка может начать другую партию до клика.
 */
export async function offerResume(checkCookie = false) {
    if (!actions.dataset.resumeUrl) return;
    if (!saved && !offered && !actions.hasAttribute('aria-busy') && !checkCookie) return;
    const generation = ++loadId;
    actions.setAttribute('aria-busy', 'true');
    const response = await api.resume(saved?.token);
    if (loadId !== generation) return;
    if (isGameUnavailable(response)) {
        forgetGame();
        return;
    }
    const data = response.ok ? response.data : null;
    // При сбое связи доступен повтор, но неизвестный прогресс не рисуем.
    offered = {
        token: data?.game_token || saved?.token,
        chase: data ? !data.game_over && restoreInput(data).chase : saved?.chase,
        data
    };
    renderOffer();
    actions.removeAttribute('aria-busy');
    return data;
}

export function resumeOffer() {
    return offered;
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
    if (!data.resumed || saved?.id !== data.game_id) return {};
    return {
        chase: saved.chase && Boolean(document.getElementById('chase-layer')),
        draft: matchesRound(saved.draft, data.location) ? saved.draft : null,
        pending: matchesRound(saved.pending, data.location) ? saved.pending : null
    };
}
