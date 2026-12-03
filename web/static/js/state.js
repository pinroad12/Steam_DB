/* SteamMate 공통 상태 모듈: 게임 입력 데이터의 sessionStorage 저장/복원, 검증, W1 요청 데이터 생성.
 * 5차~7차(매칭 결과, 프로필, 추천)에서도 같은 입력 상태를 읽어 쓴다.
 * SteamMate 전용 키(steammate:)만 다루며 다른 서비스의 저장소 값은 건드리지 않는다. */

export const MAX_UINT = 4294967295; // API/DB 의 INT UNSIGNED 상한
export const MIN_GAMES = 3;
export const MAX_GAMES = 1000;
export const MAX_NICKNAME = 100;
export const RECOMMENDED_PLAYED = 3;

const PREFIX = "steammate:";
const INPUT_KEY = `${PREFIX}v1:input`;
// 입력에서 파생된 모든 결과(요청 데이터, 매칭 결과, 선택한 메이트, 추천 캐시)는 이 접두어 아래에 저장한다.
// 입력이 바뀌면 접두어 전체를 삭제해 이전 결과가 남지 않게 한다.
export const DERIVED_PREFIX = `${PREFIX}v1:analysis:`;
const REQUEST_KEY = `${DERIVED_PREFIX}request`;

// ---------- 저장소 접근 (사용 불가 시 메모리로 대체) ----------
const memory = new Map();

function storage() {
  try {
    return window.sessionStorage;
  } catch {
    return null;
  }
}

function readRaw(key) {
  const store = storage();
  try {
    return store ? store.getItem(key) : (memory.get(key) ?? null);
  } catch {
    return memory.get(key) ?? null;
  }
}

function writeRaw(key, value) {
  const store = storage();
  try {
    if (store) store.setItem(key, value);
    else memory.set(key, value);
  } catch {
    memory.set(key, value);
  }
}

function removeRaw(key) {
  memory.delete(key);
  try {
    storage()?.removeItem(key);
  } catch { /* 무시 */ }
}

function keysWithPrefix(prefix) {
  const keys = new Set([...memory.keys()].filter((k) => k.startsWith(prefix)));
  try {
    const store = storage();
    for (let i = 0; store && i < store.length; i += 1) {
      const key = store.key(i);
      if (key && key.startsWith(prefix)) keys.add(key);
    }
  } catch { /* 무시 */ }
  return [...keys];
}

// ---------- 입력 상태 ----------
export function emptyState() {
  return { nickname: "", games: [] };
}

export function isEmptyState(state) {
  return state.nickname.trim() === "" && state.games.length === 0;
}

export function sanitizeImage(url) {
  return typeof url === "string" && /^https?:\/\//i.test(url) && url.length <= 2048 ? url : null;
}

// 저장된 데이터를 검증하며 복원한다. 형식이 잘못된 항목은 버리고, 전체가 손상되면 빈 상태를 반환한다.
function sanitizeState(raw) {
  if (!raw || typeof raw !== "object" || raw.version !== 1 || !Array.isArray(raw.games)) return null;
  const seen = new Set();
  const games = [];
  for (const item of raw.games) {
    if (games.length >= MAX_GAMES) break;
    if (!item || typeof item !== "object") continue;
    const id = item.game_id;
    if (!Number.isInteger(id) || id < 1 || id > MAX_UINT || seen.has(id)) continue;
    if (typeof item.game_name !== "string" || item.game_name === "") continue;
    seen.add(id);
    games.push({
      game_id: id,
      game_name: item.game_name.slice(0, 500),
      header_image: sanitizeImage(item.header_image),
      played: item.played === true,
      hours: typeof item.hours === "string" ? item.hours.slice(0, 32) : "",
    });
  }
  return {
    nickname: typeof raw.nickname === "string" ? [...raw.nickname].slice(0, MAX_NICKNAME).join("") : "",
    games,
  };
}

export function loadInput() {
  const raw = readRaw(INPUT_KEY);
  if (raw === null) return emptyState();
  try {
    return sanitizeState(JSON.parse(raw)) ?? (removeRaw(INPUT_KEY), emptyState());
  } catch {
    removeRaw(INPUT_KEY);
    return emptyState();
  }
}

// 입력을 저장한다. 내용이 바뀌었다면 이전 분석 결과를 무효화한다.
export function saveInput(state) {
  const serialized = JSON.stringify({
    version: 1,
    nickname: state.nickname,
    games: state.games.map(({ game_id, game_name, header_image, played, hours }) => ({
      game_id, game_name, header_image, played, hours,
    })),
  });
  if (readRaw(INPUT_KEY) !== serialized) {
    writeRaw(INPUT_KEY, serialized);
    invalidateResults();
  }
}

export function invalidateResults() {
  keysWithPrefix(DERIVED_PREFIX).forEach(removeRaw);
}

// 입력과 모든 파생 결과를 삭제한다 (SteamMate 키만).
export function clearAll() {
  keysWithPrefix(PREFIX).forEach(removeRaw);
}

// ---------- 플레이 시간 변환 및 검증 ----------
const HOURS_PATTERN = /^(\d+(\.\d*)?|\.\d+)$/;

// 시간(문자열) -> 정수 분. 소수 입력은 분 단위로 반올림한다.
export function hoursToMinutes(raw) {
  const text = String(raw ?? "").trim();
  if (text === "") return { ok: false, kind: "empty", message: "플레이 시간을 입력해 주세요." };
  if (!HOURS_PATTERN.test(text)) {
    return { ok: false, kind: "invalid", message: "0 이상의 숫자만 입력할 수 있습니다. (예: 12, 1.5)" };
  }
  const hours = Number(text);
  if (!Number.isFinite(hours)) return { ok: false, kind: "invalid", message: "너무 큰 값입니다." };
  const minutes = Math.round(hours * 60);
  if (minutes < 1) {
    return { ok: false, kind: "invalid", message: "반올림 후 1분 이상이어야 합니다. 플레이하지 않았다면 체크를 해제해 주세요." };
  }
  if (minutes > MAX_UINT) return { ok: false, kind: "invalid", message: "너무 큰 값입니다." };
  return { ok: true, minutes };
}

// 정수 분 -> 입력창에 채울 시간 문자열 (예: 11880 -> "198", 90 -> "1.5")
export function minutesToHours(minutes) {
  return String(Number((minutes / 60).toFixed(6)));
}

export function validateNickname(nickname) {
  if (nickname === "") return { ok: false, kind: "empty", message: "닉네임을 입력해 주세요." };
  if (nickname.trim() === "") return { ok: false, kind: "invalid", message: "공백만으로는 닉네임을 만들 수 없습니다." };
  if ([...nickname.trim()].length > MAX_NICKNAME) {
    return { ok: false, kind: "invalid", message: `닉네임은 ${MAX_NICKNAME}자 이하여야 합니다.` };
  }
  return { ok: true };
}

export function evaluateGame(game) {
  if (!game.played) return { ok: true, minutes: 0 };
  return hoursToMinutes(game.hours);
}

// 현재 입력의 전체 검증/집계 결과
export function evaluate(state) {
  const nickname = validateNickname(state.nickname);
  const items = state.games.map(evaluateGame);
  const owned = state.games.length;
  const played = items.filter((item, i) => state.games[i].played && item.ok).length;
  const totalMinutes = items.reduce((sum, item) => sum + (item.ok ? item.minutes : 0), 0);
  const invalid = items.filter((item) => !item.ok).length;
  const duplicates = new Set(state.games.map((g) => g.game_id)).size !== owned;

  const conditions = [
    { key: "nickname", label: "닉네임 입력", ok: nickname.ok },
    { key: "min", label: `보유 게임 ${MIN_GAMES}개 이상 (현재 ${owned}개)`, ok: owned >= MIN_GAMES },
    { key: "max", label: `보유 게임 ${MAX_GAMES.toLocaleString("ko-KR")}개 이하`, ok: owned <= MAX_GAMES },
    { key: "times", label: "모든 플레이 시간이 올바르게 입력됨", ok: invalid === 0 },
    { key: "duplicate", label: "중복된 게임 없음", ok: !duplicates },
  ];

  return {
    nickname, items, owned, played, totalMinutes, invalid,
    conditions,
    canStart: conditions.every((c) => c.ok),
  };
}

// W1(POST /api/match) 요청 형식. 입력이 유효하지 않으면 null.
export function toPayload(state) {
  const result = evaluate(state);
  if (!result.canStart) return null;
  return {
    nickname: state.nickname.trim(),
    games: state.games.map((game, i) => ({ game_id: game.game_id, playtime_minutes: result.items[i].minutes })),
  };
}

// ---------- 분석 요청 준비 상태 (5차에서 W1 호출에 사용) ----------
export function saveRequest(payload) {
  writeRaw(REQUEST_KEY, JSON.stringify({ payload, savedAt: Date.now() }));
}

export function loadRequest() {
  try {
    const parsed = JSON.parse(readRaw(REQUEST_KEY) ?? "null");
    return parsed && parsed.payload ? parsed : null;
  } catch {
    removeRaw(REQUEST_KEY);
    return null;
  }
}

// ---------- 매칭 결과 (W1 응답) 캐시 ----------
// 결과는 '요청 데이터(signature)'와 함께 저장하고, 현재 입력의 요청과 다르면 사용하지 않는다.
const MATCHES_KEY = `${DERIVED_PREFIX}matches`;
const MATE_KEY = `${DERIVED_PREFIX}selected-mate`;
const MAX_MATCHES = 50;
export const SCORE_FIELDS = ["ownership_score", "playtime_score", "genre_score", "similarity"];

export function requestSignature(payload) {
  return JSON.stringify(payload);
}

function sanitizeScore(value) {
  return typeof value === "number" && Number.isFinite(value) && value >= 0 && value <= 100 ? value : null;
}

// W1 응답의 matches 를 검증해 필요한 필드만 복사한다. API 순서를 유지하며, 하나라도 잘못되면 null.
export function sanitizeMatches(matches) {
  if (!Array.isArray(matches) || matches.length > MAX_MATCHES) return null;
  const seen = new Set();
  const clean = [];
  for (const item of matches) {
    if (!item || typeof item !== "object") return null;
    const id = item.user_id;
    if (!Number.isInteger(id) || id < 1 || id > MAX_UINT || seen.has(id)) return null;
    if (typeof item.nickname !== "string" || item.nickname === "" || [...item.nickname].length > MAX_NICKNAME) return null;
    const entry = { user_id: id, nickname: item.nickname };
    for (const field of SCORE_FIELDS) {
      const score = sanitizeScore(item[field]);
      if (score === null) return null;
      entry[field] = score;
    }
    seen.add(id);
    clean.push(entry);
  }
  return clean;
}

export function saveMatches(payload, matches) {
  writeRaw(MATCHES_KEY, JSON.stringify({ signature: requestSignature(payload), matches, savedAt: Date.now() }));
}

// 현재 요청(payload)에 대해 저장된 결과를 반환한다. 없거나 다른 입력의 결과/손상된 데이터면 null.
export function loadMatches(payload) {
  const raw = readRaw(MATCHES_KEY);
  if (raw === null) return null;
  try {
    const parsed = JSON.parse(raw);
    const matches = parsed && parsed.signature === requestSignature(payload) ? sanitizeMatches(parsed.matches) : null;
    if (matches) return matches;
  } catch { /* 아래에서 삭제 */ }
  removeRaw(MATCHES_KEY);
  return null;
}

// ---------- 선택한 메이트 (6차 상세 프로필, 7차 게임 추천에서 사용) ----------
export function saveSelectedMate(userId, payload) {
  writeRaw(MATE_KEY, JSON.stringify({ user_id: userId, signature: requestSignature(payload) }));
}

export function loadSelectedMate(payload) {
  try {
    const parsed = JSON.parse(readRaw(MATE_KEY) ?? "null");
    if (parsed && Number.isInteger(parsed.user_id) && parsed.signature === requestSignature(payload)) return parsed.user_id;
  } catch { /* 아래에서 삭제 */ }
  removeRaw(MATE_KEY);
  return null;
}

// ---------- 메이트 프로필 (W2 응답) 캐시 ----------
const MAX_PROFILE_GAMES = 5000;
const PROFILE_KEY_PREFIX = `${DERIVED_PREFIX}profile:`;

function finiteNonNegative(value) {
  return typeof value === "number" && Number.isFinite(value) && value >= 0;
}

function sanitizeRanked(list, nameField, hoursField, max) {
  if (!Array.isArray(list) || list.length > max) return null;
  const clean = [];
  for (const item of list) {
    if (!item || typeof item[nameField] !== "string" || item[nameField] === "" || !finiteNonNegative(item[hoursField])) return null;
    clean.push({ name: item[nameField], hours: item[hoursField] });
  }
  return clean;
}

// W2(GET /api/users/{id}) 응답을 검증하고 필요한 필드만 복사한다. 형식이 맞지 않으면 null.
// 시간은 W2 의 단위(시간, 소수 둘째 자리)를 그대로 유지한다.
export function sanitizeProfile(body, userId) {
  const user = body?.user;
  if (!user || user.user_id !== userId || typeof user.nickname !== "string") return null;
  if (!Number.isInteger(user.owned_games) || user.owned_games < 0) return null;
  if (!Number.isInteger(user.played_games) || user.played_games < 0) return null;
  if (!finiteNonNegative(user.total_hours)) return null;
  if (!Array.isArray(body.games) || body.games.length > MAX_PROFILE_GAMES) return null;

  const seen = new Set();
  const games = [];
  for (const game of body.games) {
    if (!game || !Number.isInteger(game.game_id) || game.game_id < 1 || seen.has(game.game_id)) return null;
    if (typeof game.game_name !== "string" || !finiteNonNegative(game.playtime_hours)) return null;
    seen.add(game.game_id);
    games.push({ game_id: game.game_id, game_name: game.game_name, header_image: sanitizeImage(game.header_image), hours: game.playtime_hours });
  }
  const genres = sanitizeRanked(body.top_genres, "genre_name", "genre_hours", 20);
  const tags = sanitizeRanked(body.top_tags, "tag_name", "tag_hours", 50);
  if (!genres || !tags) return null;

  return {
    user: { user_id: user.user_id, nickname: user.nickname, owned: user.owned_games, played: user.played_games, totalHours: user.total_hours },
    games, genres, tags,
  };
}

export function saveProfile(userId, profile) {
  writeRaw(`${PROFILE_KEY_PREFIX}${userId}`, JSON.stringify({ profile }));
}

// 저장된 프로필을 반환한다. 없거나 손상되었거나 다른 메이트의 데이터면 null (손상 시 삭제).
export function loadProfile(userId) {
  const key = `${PROFILE_KEY_PREFIX}${userId}`;
  const raw = readRaw(key);
  if (raw === null) return null;
  try {
    const parsed = JSON.parse(raw);
    // 저장 형식(games 의 hours 등)을 sanitizeProfile 이 읽는 API 형식으로 되돌려 같은 검증을 적용한다
    const p = parsed?.profile;
    const asApi = p && {
      user: { user_id: p.user?.user_id, nickname: p.user?.nickname, owned_games: p.user?.owned, played_games: p.user?.played, total_hours: p.user?.totalHours },
      games: Array.isArray(p.games) ? p.games.map((g) => ({ game_id: g?.game_id, game_name: g?.game_name, header_image: g?.header_image, playtime_hours: g?.hours })) : null,
      top_genres: Array.isArray(p.genres) ? p.genres.map((g) => ({ genre_name: g?.name, genre_hours: g?.hours })) : null,
      top_tags: Array.isArray(p.tags) ? p.tags.map((t) => ({ tag_name: t?.name, tag_hours: t?.hours })) : null,
    };
    const clean = asApi && sanitizeProfile(asApi, userId);
    if (clean) return clean;
  } catch { /* 아래에서 삭제 */ }
  removeRaw(key);
  return null;
}

// ---------- 게임 추천 (W4~W6 응답) 캐시 ----------
export const RECO_TYPES = ["common", "one-owned", "new"];
const RECO_PREFIX = `${DERIVED_PREFIX}reco:`;
const MAX_RECO_GAMES = 2000;

function recoGameBase(item) {
  if (!item || !Number.isInteger(item.game_id) || item.game_id < 1 || item.game_id > MAX_UINT) return null;
  if (typeof item.game_name !== "string" || item.game_name === "") return null;
  return { game_id: item.game_id, game_name: item.game_name, header_image: sanitizeImage(item.header_image) };
}

function mapAll(list, max, convert) {
  if (!Array.isArray(list) || list.length > max) return null;
  const seen = new Set();
  const clean = [];
  for (const item of list) {
    const converted = convert(item);
    if (!converted || seen.has(converted.game_id)) return null;
    seen.add(converted.game_id);
    clean.push(converted);
  }
  return clean;
}

const convertCommon = (item) => {
  const base = recoGameBase(item);
  if (!base || !finiteNonNegative(item.my_hours) || !finiteNonNegative(item.mate_hours) || typeof item.play_type !== "string") return null;
  return { ...base, my_hours: item.my_hours, mate_hours: item.mate_hours, play_type: item.play_type };
};

const convertOneOwned = (item) => {
  const base = recoGameBase(item);
  if (!base || !finiteNonNegative(item.owner_hours) || !Number.isInteger(item.matching_tags) || item.matching_tags < 0) return null;
  const scores = ["tag_score", "playtime_score", "total_score"].map((field) => sanitizeScore(item[field]));
  if (scores.includes(null)) return null;
  return { ...base, owner_hours: item.owner_hours, matching_tags: item.matching_tags, tag_score: scores[0], playtime_score: scores[1], total_score: scores[2] };
};

const convertNew = (item) => {
  const base = recoGameBase(item);
  if (!base) return null;
  for (const field of ["my_matching_tags", "mate_matching_tags"]) {
    if (!Number.isInteger(item[field]) || item[field] < 0) return null;
  }
  const scores = ["my_score", "mate_score", "total_score"].map((field) => sanitizeScore(item[field]));
  if (scores.includes(null)) return null;
  return {
    ...base, my_matching_tags: item.my_matching_tags, mate_matching_tags: item.mate_matching_tags,
    my_score: scores[0], mate_score: scores[1], total_score: scores[2],
  };
};

// W4/W5/W6 응답을 검증해 필요한 필드만 복사한다 (API 순서 유지). 같은 형식의 객체를 반환하므로
// 저장된 결과도 이 함수로 다시 검증한다. 형식이 맞지 않거나 다른 메이트의 응답이면 null.
export function sanitizeReco(type, body, mateId) {
  if (!body || body.mate_user_id !== mateId) return null;
  if (type === "common") {
    const games = mapAll(body.games, MAX_RECO_GAMES, convertCommon);
    return games && { mate_user_id: mateId, games };
  }
  if (type === "new") {
    const games = mapAll(body.games, 20, convertNew);
    return games && { mate_user_id: mateId, games };
  }
  if (type === "one-owned") {
    const toMe = mapAll(body.to_me, 20, convertOneOwned);
    const toMate = mapAll(body.to_mate, 20, convertOneOwned);
    return toMe && toMate && { mate_user_id: mateId, to_me: toMe, to_mate: toMate };
  }
  return null;
}

export function saveReco(type, mateId, payload, clean) {
  writeRaw(`${RECO_PREFIX}${type}:${mateId}`, JSON.stringify({ signature: requestSignature(payload), body: clean }));
}

// 현재 요청과 메이트에 대해 저장된 추천을 반환한다. 없거나 다른 요청/손상된 데이터면 null (폐기).
export function loadReco(type, mateId, payload) {
  const key = `${RECO_PREFIX}${type}:${mateId}`;
  const raw = readRaw(key);
  if (raw === null) return null;
  try {
    const parsed = JSON.parse(raw);
    const clean = parsed && parsed.signature === requestSignature(payload) ? sanitizeReco(type, parsed.body, mateId) : null;
    if (clean) return clean;
  } catch { /* 아래에서 삭제 */ }
  removeRaw(key);
  return null;
}

// ---------- 화면 이동 시 한 번만 보여 줄 안내 ----------
const FLASH_KEY = `${PREFIX}v1:flash`;

export function setFlash(message) {
  writeRaw(FLASH_KEY, String(message).slice(0, 200));
}

export function takeFlash() {
  const message = readRaw(FLASH_KEY);
  removeRaw(FLASH_KEY);
  return message;
}

// ---------- 체험 데이터 ----------
// 서버가 전달한 검증 데이터({nickname, games:[{game_id, game_name, header_image, playtime_minutes}]}) -> 입력 상태
export function stateFromDemo(demo) {
  return {
    nickname: demo.nickname,
    games: demo.games.map((game) => ({
      game_id: game.game_id,
      game_name: game.game_name,
      header_image: sanitizeImage(game.header_image),
      played: game.playtime_minutes > 0,
      hours: game.playtime_minutes > 0 ? minutesToHours(game.playtime_minutes) : "",
    })),
  };
}
