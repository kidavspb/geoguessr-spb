/**
 * Общее состояние игры и константы.
 * Единственный источник правды для всех модулей.
 */

// Координаты центра СПб и стартовый зум карты выбора
export const SPB_CENTER = [59.9311, 30.3609];
export const DEFAULT_ZOOM = 11;

// Фирменные пины (из логотипа): красный — реальная точка, синий — догадка игрока
export const PIN_RED = '/static/img/pin.svg';
export const PIN_NAVY = '/static/img/pin-navy.svg';

// Мутабельное состояние. Модули меняют поля напрямую — приложение маленькое,
// и это проще, чем шина событий.
export const state = {
    map: null,             // карта выбора (v3)
    resultMap: null,       // карта результата раунда (v3)
    finalMap: null,        // карта всех раундов на финальном экране (v3)
    panoramaPlayer: null,  // основной плеер панорамы (v2)
    lastPanorama: null,    // панорама текущего раунда — для просмотра результата
    currentMarker: null,   // маркер догадки на карте выбора
    guessCoords: null,     // текущая догадка {latitude, longitude}
    panoStartPoint: null,  // стартовая точка панорамы (кнопка «к началу», no-move)
    preloaded: null,       // единая задача подготовки следующего раунда
    currentLocation: null, // данные текущего раунда, включая server round_id
    currentRoundId: null,
    roundLoadId: 0,        // поколение загрузки: старые async-ответы игнорируются
    mainMapLoadId: 0,      // поколения карт не дают поздним Promise ожить на другом экране
    resultMapLoadId: 0,
    finalMapLoadId: 0,
    modalLoadId: 0,
    actualPoint: null,     // точные координаты открытой съёмки для атомарного /guess
    noMoveWatchdog: null,  // интервал-страховка режима «без перемещения»
    modalPlayer: null,     // плеер полноэкранного просмотра панорамы
    roundTimerInterval: null,
    roundDeadline: null,   // момент окончания времени раунда (ms)
    guessSubmitting: false,// защита от двойной отправки (клик + таймер)
    pendingGuess: null,    // зафиксированный ответ до подтверждения сервера
    guessRetryTimer: null,
    gameStarting: false,   // защита от двойного POST /start
    finalLoading: false,   // один запрос финальной сводки за раз
    roundLoading: false,   // защита от параллельной загрузки раунда
    roundInteractive: false,// ответ активен только после первого кадра панорамы
    overlayTimer: null,    // отложенный показ оверлея «Загрузка…»
    noMoveWarned: false,   // тост «без перемещения» показан в этом раунде
    lastTimerSecond: null, // не трогаем DOM четыре раза за одну секунду
    resultRoundId: null,   // защита результата от запоздавшего геокодера
    leaderboardLoadId: 0, // быстрые фильтры не дают старому ответу перерисовать топ

    // Выбор игрока на стартовом экране; уходит в /start обычной игры.
    // Вызов дня и челлендж его не меняют: их правила фиксированы сервером.
    settings: {
        // Tagged union территории: districtId непустой только при district.
        difficulty: 'medium', // center, medium, hard, district
        standardDifficulty: 'medium', // позиция приглушённой шкалы при district
        districtId: null,
        districtName: null,
        timeLimit: 0,         // секунд на раунд, 0 — без лимита
        noMove: false,        // режим «без перемещения»
    },

    // Параметры текущей игры — из ответа /start.
    game: {
        id: null,
        token: null,       // подписанный доступ этой вкладки к одной партии
        totalRounds: 5,
        totalScore: 0,
        difficulty: 'medium',
        districtId: null,
        timeLimit: 0,
        noMove: false,
        daily: false,
        dailyUnranked: false,
        chase: false,         // хэллоуинская погоня: оформление таймера
    },

    challengeToken: null, // токен челленджа из ссылки-вызова
    finalResults: null,   // итоги последней игры: к ним возвращается «Назад» из топа
    leaderboardFromFinal: false,

    // Фильтры таблицы лидеров
    // Район сохраняется при смене режима/периода только внутри таблицы лидеров.
    lbState: { difficulty: 'all', period: 'all', districtId: null }
};
