/** Вкладка хранит доступ к своей игре и ввод, который сервер ещё не подтвердил.
 * Раунд, счёт и остаток времени при продолжении всегда перечитываем с сервера.
 */
import { state } from './state.js';
import { api } from './api.js';

const KEY = 'spb-game';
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

export function hideResumeButton() {
    loadId++;
    offered = null;
    document.getElementById('resume-game').classList.add('hidden');
}

export function forgetGame() {
    hideResumeButton();
    writeSavedGame(null);
}

/** Без игры в этой вкладке можно предложить последнюю партию из cookie.
 * Предложение запоминает её токен: соседняя вкладка может начать другую
 * партию между появлением кнопки и нажатием.
 */
export async function offerResume(checkCookie = false) {
    hideResumeButton();
    const block = document.getElementById('resume-game');
    if (!block.dataset.resumeUrl || state.challengeToken ||
            (!saved && !block.dataset.previous && !checkCookie)) return;
    const generation = loadId;
    const { ok, data, status } = await api.resume(saved?.token);
    if (loadId !== generation || state.challengeToken || state.gameStarting) return;
    if (ok && data.available) {
        offered = { token: data.game_token, chase: !data.game_over && restoreInput(data).chase };
        const mode = data.daily ? 'Вызов дня' : data.difficulty_name;
        const round = data.game_over ? '' : ' · раунд ' + data.location.round + ' из ' + data.total_rounds;
        document.getElementById('resume-hint').textContent = data.player_name + ' · ' + mode + round;
        document.getElementById('resume-btn').textContent = data.game_over
            ? 'Посмотреть результаты' : 'Продолжить игру';
    } else if (ok || status === 409) {
        forgetGame();
        return;
    } else if (saved) {
        // Даже при временной ошибке остаётся ручной повтор.
        offered = saved;
        document.getElementById('resume-hint').textContent = 'Не удалось проверить сохранённую игру';
    } else {
        return;
    }
    block.classList.remove('hidden');
}

export function resumeOffer() {
    return offered;
}

export function restoreInput(data) {
    if (!data.resumed || saved?.id !== data.game_id) return {};
    return {
        chase: saved.chase && Boolean(document.getElementById('chase-layer')),
        draft: matchesRound(saved.draft, data.location) ? saved.draft : null,
        pending: matchesRound(saved.pending, data.location) ? saved.pending : null
    };
}
