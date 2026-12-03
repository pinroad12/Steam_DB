/* PAGE 02: 나의 게임 입력 화면 (게임 검색, 보유 게임 관리, 체험 데이터, 세션 복원) */
import {
  MAX_GAMES, MAX_NICKNAME, RECOMMENDED_PLAYED,
  clearAll, emptyState, evaluate, evaluateGame, isEmptyState, loadInput, sanitizeImage,
  saveInput, saveRequest, stateFromDemo, takeFlash, toPayload, validateNickname,
} from "./state.js";
import { confirmDialog, formatHours, formatNumber } from "./ui.js";

const $ = (id) => document.getElementById(id);
const root = document.querySelector("[data-match]");

const PAGE_SIZE = 20;
const DEBOUNCE_MS = 300;
const placeholder = document.body.dataset.placeholder;

const el = {
  nickname: $("nickname"), nicknameCounter: $("nickname-counter"), nicknameMsg: $("nickname-msg"),
  searchInput: $("game-search"), searchBody: $("search-body"), searchStatus: $("search-status"),
  guide: $("search-guide"), loading: $("search-loading"), empty: $("search-empty"), emptyTitle: $("search-empty-title"),
  error: $("search-error"), errorText: $("search-error-text"), retry: $("search-retry"),
  resultList: $("search-list"), more: $("search-more"), moreError: $("more-error"), moreBtn: $("more-btn"),
  selectedList: $("selected-list"), selectedEmpty: $("selected-empty"), selectedCount: $("selected-count"), selectedMsg: $("selected-msg"),
  demoBtn: $("demo-btn"), resetBtn: $("reset-btn"),
  sumOwned: $("sum-owned"), sumPlayed: $("sum-played"), sumTime: $("sum-time"),
  conditions: $("sum-conditions"), warning: $("sum-warning"),
  startBtn: $("start-btn"), startHint: $("start-hint"),
  tplResult: $("tpl-result-row"), tplSelected: $("tpl-selected-row"),
};

let state = loadInput();
const selectedRows = new Map(); // game_id -> <li>

// ---------- 공통 ----------
function thumbSource(url) {
  return sanitizeImage(url) ?? placeholder;
}

function persist() {
  saveInput(state);
}

let messageTimer = null;
function showSelectedMessage(text) {
  el.selectedMsg.textContent = text;
  el.selectedMsg.hidden = false;
  clearTimeout(messageTimer);
  messageTimer = setTimeout(() => { el.selectedMsg.hidden = true; }, 6000);
}

function selectedIds() {
  return new Set(state.games.map((game) => game.game_id));
}

// ---------- 게임 검색 (W3 API) ----------
const search = { query: "", page: 0, ids: new Set(), count: 0, hasMore: false, status: "idle", loadingMore: false, moreError: false, errorText: "" };
let controller = null;
let requestSeq = 0;
let debounceTimer = null;

function renderSearch() {
  const hasResults = search.count > 0;
  el.guide.hidden = search.status !== "idle";
  el.loading.hidden = !(search.status === "loading" && !search.loadingMore);
  el.empty.hidden = !(search.status === "done" && !hasResults);
  el.error.hidden = search.status !== "error";
  el.resultList.hidden = !hasResults;
  el.more.hidden = !(hasResults && (search.hasMore || search.moreError));
  el.moreError.hidden = !search.moreError;
  el.moreBtn.disabled = search.loadingMore;
  el.moreBtn.textContent = search.loadingMore ? "불러오는 중..." : search.moreError ? "다시 시도" : "더 보기";
  el.searchBody.setAttribute("aria-busy", String(search.status === "loading"));
  if (search.status === "error") el.errorText.textContent = search.errorText;
  if (search.status === "done" && !hasResults) el.emptyTitle.textContent = `'${search.query}'에 대한 검색 결과가 없습니다.`;
}

function clearResults() {
  el.resultList.replaceChildren();
  search.ids.clear();
  search.count = 0;
  search.hasMore = false;
  search.page = 0;
}

function resetSearch() {
  controller?.abort();
  requestSeq += 1; // 진행 중이던 요청의 응답을 무효화
  clearTimeout(debounceTimer);
  clearResults();
  Object.assign(search, { query: "", status: "idle", loadingMore: false, moreError: false });
  el.searchStatus.textContent = "";
  renderSearch();
}

function buildResultRow(game) {
  const row = el.tplResult.content.firstElementChild.cloneNode(true);
  row.dataset.gameId = String(game.game_id);
  row.querySelector(".row-thumb").src = thumbSource(game.header_image);
  row.querySelector(".game-row__name").textContent = game.game_name;
  row._game = game;
  return row;
}

function updateResultButton(row) {
  const selected = selectedIds().has(Number(row.dataset.gameId));
  const button = row.querySelector(".row-add");
  const name = row._game.game_name;
  button.classList.toggle("is-selected", selected);
  // disabled 대신 aria-disabled 를 사용해 키보드 포커스가 사라지지 않게 한다
  button.setAttribute("aria-disabled", String(selected));
  button.setAttribute("aria-label", selected ? `${name} 선택 완료` : `${name} 보유 게임에 추가`);
  button.querySelector(".row-add__label").textContent = selected ? "선택됨" : "추가";
}

function updateAllResultButtons() {
  el.resultList.querySelectorAll(".game-row").forEach(updateResultButton);
}

class SearchError extends Error {
  constructor(status, code) {
    super("search failed");
    this.status = status;
    this.code = code;
  }
}

async function fetchPage(query, page, append) {
  controller?.abort();
  controller = new AbortController();
  const seq = ++requestSeq;

  if (!append) {
    clearResults();
    search.query = query;
  }
  search.status = "loading";
  search.loadingMore = append;
  search.moreError = false;
  renderSearch();

  try {
    const params = new URLSearchParams({ q: query, page: String(page), limit: String(PAGE_SIZE) });
    const response = await fetch(`/api/games/search?${params}`, { signal: controller.signal, headers: { Accept: "application/json" } });
    const body = await response.json().catch(() => null);
    if (seq !== requestSeq) return; // 더 최근 요청이 있으면 이 응답은 버린다
    if (!response.ok || !body || !Array.isArray(body.games)) throw new SearchError(response.status, body?.error?.code);

    const fragment = document.createDocumentFragment();
    for (const game of body.games) {
      if (!Number.isInteger(game?.game_id) || typeof game?.game_name !== "string") continue;
      if (search.ids.has(game.game_id)) continue; // 페이지 사이 중복 방지
      search.ids.add(game.game_id);
      const row = buildResultRow(game);
      updateResultButton(row);
      fragment.append(row);
    }
    el.resultList.append(fragment);
    search.count = search.ids.size;
    search.page = page;
    search.hasMore = body.has_more === true;
    search.status = "done";
    search.loadingMore = false;
    el.searchStatus.textContent = `'${query}' 검색 결과 ${search.count}개${search.hasMore ? " 이상" : ""}`;
  } catch (error) {
    if (error?.name === "AbortError" || seq !== requestSeq) return;
    search.loadingMore = false;
    if (append) {
      search.status = "done";
      search.moreError = true;
    } else {
      search.status = "error";
      search.errorText = error instanceof SearchError && error.code === "empty_query"
        ? "검색할 수 있는 문자가 포함된 검색어를 입력해 주세요."
        : "검색 중 문제가 발생했습니다. 잠시 후 다시 시도해 주세요.";
    }
  }
  renderSearch();
}

function runSearch() {
  clearTimeout(debounceTimer);
  const query = el.searchInput.value.trim();
  if (!query) {
    resetSearch();
    return;
  }
  // Enter 와 디바운스가 겹쳐도 같은 검색어를 다시 요청하지 않는다
  if (query === search.query && (search.status === "loading" || search.status === "done")) return;
  fetchPage(query, 1, false);
}

el.searchInput.addEventListener("input", () => {
  clearTimeout(debounceTimer);
  if (!el.searchInput.value.trim()) {
    resetSearch();
    return;
  }
  debounceTimer = setTimeout(runSearch, DEBOUNCE_MS);
});

el.searchInput.addEventListener("keydown", (event) => {
  if (event.key === "Enter") {
    event.preventDefault();
    runSearch();
  }
});

el.retry.addEventListener("click", () => fetchPage(search.query, 1, false));
el.moreBtn.addEventListener("click", () => {
  if (!search.loadingMore) fetchPage(search.query, search.page + 1, true);
});

el.resultList.addEventListener("click", (event) => {
  const button = event.target.closest(".row-add");
  if (!button || button.getAttribute("aria-disabled") === "true") return;
  addGame(button.closest(".game-row")._game);
});

// ---------- 보유 게임 목록 ----------
function addGame(game) {
  if (selectedIds().has(game.game_id)) return;
  if (state.games.length >= MAX_GAMES) {
    showSelectedMessage(`보유 게임은 최대 ${formatNumber(MAX_GAMES)}개까지 추가할 수 있습니다.`);
    return;
  }
  const item = {
    game_id: game.game_id,
    game_name: game.game_name,
    header_image: sanitizeImage(game.header_image),
    played: false,
    hours: "",
  };
  state.games.push(item);
  persist();
  const row = appendSelectedRow(item);
  row.scrollIntoView({ block: "nearest" });
  updateAllResultButtons();
  updateSummary();
}

function findGame(gameId) {
  return state.games.find((game) => game.game_id === gameId);
}

function appendSelectedRow(game) {
  const row = el.tplSelected.content.firstElementChild.cloneNode(true);
  row.dataset.gameId = String(game.game_id);
  row.querySelector(".sel-item__thumb").src = thumbSource(game.header_image);
  row.querySelector(".sel-item__name").textContent = game.game_name;
  row.querySelector('[data-role="hours"]').setAttribute("aria-label", `${game.game_name} 플레이 시간 (시간 단위)`);
  row.querySelector('[data-role="played"]').setAttribute("aria-label", `${game.game_name} 플레이함`);
  row.querySelector('[data-role="remove"]').setAttribute("aria-label", `${game.game_name} 삭제`);
  row.querySelector('[data-role="played"]').checked = game.played;
  row.querySelector('[data-role="hours"]').value = game.hours;
  selectedRows.set(game.game_id, row);
  el.selectedList.append(row);
  updateRow(row, game);
  return row;
}

// 플레이 여부에 따른 입력창 활성화와 시간 오류 표시를 갱신한다 (입력창 값은 건드리지 않는다)
function updateRow(row, game) {
  const hoursInput = row.querySelector('[data-role="hours"]');
  const message = row.querySelector('[data-role="msg"]');
  const result = evaluateGame(game);

  hoursInput.disabled = !game.played;
  row.querySelector('[data-role="zero"]').hidden = game.played;
  row.classList.toggle("is-played", game.played);

  const showError = game.played && !result.ok;
  hoursInput.setAttribute("aria-invalid", String(showError && result.kind === "invalid"));
  message.hidden = !showError;
  message.textContent = showError ? result.message : "";
  message.classList.toggle("field-msg--info", showError && result.kind === "empty");
}

function renderSelectedList() {
  el.selectedList.replaceChildren();
  selectedRows.clear();
  state.games.forEach(appendSelectedRow);
}

el.selectedList.addEventListener("input", (event) => {
  if (!event.target.matches('[data-role="hours"]')) return;
  const row = event.target.closest(".sel-item");
  const game = findGame(Number(row.dataset.gameId));
  if (!game) return;
  game.hours = event.target.value;
  persist();
  updateRow(row, game);
  updateSummary();
});

el.selectedList.addEventListener("change", (event) => {
  if (!event.target.matches('[data-role="played"]')) return;
  const row = event.target.closest(".sel-item");
  const game = findGame(Number(row.dataset.gameId));
  if (!game) return;
  game.played = event.target.checked;
  persist();
  updateRow(row, game);
  updateSummary();
  if (game.played) row.querySelector('[data-role="hours"]').focus();
});

el.selectedList.addEventListener("click", (event) => {
  const button = event.target.closest('[data-role="remove"]');
  if (!button) return;
  const row = button.closest(".sel-item");
  const gameId = Number(row.dataset.gameId);
  const index = state.games.findIndex((game) => game.game_id === gameId);
  if (index === -1) return;

  // 삭제 후 포커스를 이웃 항목(없으면 검색창)으로 옮긴다
  const neighbor = row.nextElementSibling ?? row.previousElementSibling;
  state.games.splice(index, 1);
  selectedRows.delete(gameId);
  row.remove();
  persist();
  updateAllResultButtons();
  updateSummary();
  (neighbor?.querySelector('[data-role="remove"]') ?? el.searchInput).focus();
});

// ---------- 닉네임 ----------
el.nickname.addEventListener("input", () => {
  state.nickname = el.nickname.value;
  persist();
  updateNickname();
  updateSummary();
});

function updateNickname() {
  const result = validateNickname(state.nickname);
  el.nicknameCounter.textContent = `${[...state.nickname].length} / ${MAX_NICKNAME}`;
  const showError = !result.ok && result.kind === "invalid";
  el.nickname.setAttribute("aria-invalid", String(showError));
  el.nicknameMsg.hidden = !showError;
  el.nicknameMsg.textContent = showError ? result.message : "";
}

// ---------- 입력 현황 ----------
function updateSummary() {
  const result = evaluate(state);
  el.selectedCount.textContent = String(result.owned);
  el.selectedEmpty.hidden = result.owned > 0;
  el.selectedList.hidden = result.owned === 0;

  el.sumOwned.textContent = `${formatNumber(result.owned)}개`;
  el.sumPlayed.textContent = `${formatNumber(result.played)}개`;
  el.sumTime.textContent = result.totalMinutes > 0
    ? `${formatHours(result.totalMinutes)} (${formatNumber(result.totalMinutes)}분)`
    : "0시간";

  el.conditions.replaceChildren(...result.conditions.map((condition) => {
    const li = document.createElement("li");
    li.className = `checklist__item${condition.ok ? " is-ok" : ""}`;
    const mark = document.createElement("span");
    mark.className = "checklist__mark";
    mark.setAttribute("aria-hidden", "true");
    mark.textContent = condition.ok ? "✓" : "○";
    const text = document.createElement("span");
    text.textContent = condition.label;
    const status = document.createElement("span");
    status.className = "visually-hidden";
    status.textContent = condition.ok ? " (충족)" : " (미충족)";
    li.append(mark, text, status);
    return li;
  }));

  if (result.invalid > 0) {
    // 오류 상태를 목록 위에서도 알려 준다
    const li = document.createElement("li");
    li.className = "checklist__item is-error";
    li.textContent = `플레이 시간 확인이 필요한 게임 ${result.invalid}개`;
    el.conditions.append(li);
  }

  const showWarning = result.owned > 0 && result.played < RECOMMENDED_PLAYED;
  el.warning.hidden = !showWarning;
  if (showWarning) {
    const parts = [
      `보다 정확한 메이트 추천을 위해 실제 플레이한 게임을 ${RECOMMENDED_PLAYED}개 이상 입력하는 것을 권장합니다.`,
      "공통으로 플레이한 게임이 3개 미만이면 플레이 시간 유사도가 0점이 될 수 있습니다.",
    ];
    if (result.played === 0) parts.push("플레이한 게임이 없으면 장르 유사도도 계산되지 않습니다.");
    el.warning.textContent = parts.join(" ");
  }

  el.startBtn.disabled = !result.canStart || navigating;
  const unmet = result.conditions.filter((c) => !c.ok).map((c) => c.label);
  el.startHint.textContent = result.canStart
    ? "입력한 내용으로 메이트 분석을 시작할 수 있습니다."
    : `시작하려면 다음 조건이 필요합니다: ${unmet.join(", ")}`;
}

// ---------- 전체 화면 갱신 / 복원 ----------
function hydrate() {
  el.nickname.value = state.nickname;
  renderSelectedList();
  updateNickname();
  updateAllResultButtons();
  updateSummary();
}

// ---------- 체험 데이터 ----------
function readDemo() {
  try {
    const demo = JSON.parse($("demo-data").textContent);
    return stateFromDemo(demo);
  } catch {
    return null;
  }
}

async function loadDemo() {
  const demoState = readDemo();
  if (!demoState) {
    showSelectedMessage("체험 데이터를 불러오지 못했습니다.");
    return;
  }
  const same = JSON.stringify(state) === JSON.stringify(demoState);
  if (!isEmptyState(state) && !same) {
    const ok = await confirmDialog({
      title: "체험 데이터로 덮어쓸까요?",
      message: "현재 입력한 닉네임과 보유 게임 목록이 체험 데이터로 대체됩니다. 이 작업은 되돌릴 수 없습니다.",
      confirmLabel: "덮어쓰기",
    });
    if (!ok) return;
  }
  state = demoState;
  persist();
  hydrate();
  showSelectedMessage("체험 데이터를 불러왔습니다. 닉네임과 게임 목록은 자유롭게 수정하거나 삭제할 수 있습니다.");
}

el.demoBtn.addEventListener("click", loadDemo);

// ---------- 전체 초기화 ----------
async function resetAll() {
  if (!isEmptyState(state)) {
    const ok = await confirmDialog({
      title: "입력을 모두 초기화할까요?",
      message: "닉네임, 선택한 게임, 플레이 여부와 시간, 이전 분석 결과가 모두 삭제됩니다.",
      confirmLabel: "초기화",
    });
    if (!ok) return;
  }
  clearAll(); // SteamMate 저장소 키만 삭제
  state = emptyState();
  el.searchInput.value = "";
  resetSearch();
  hydrate();
  showSelectedMessage("입력을 모두 초기화했습니다.");
}

el.resetBtn.addEventListener("click", resetAll);

// ---------- 분석 시작: 요청 데이터를 저장하고 메이트 추천 결과 화면(W1 분석)으로 이동 ----------
const RESULTS_URL = "/match/results";
let navigating = false;

el.startBtn.addEventListener("click", () => {
  if (navigating) return; // 중복 클릭 방지
  const payload = toPayload(state);
  if (!payload) {
    updateSummary();
    return;
  }
  persist();
  saveRequest(payload);
  navigating = true;
  el.startBtn.setAttribute("aria-busy", "true");
  updateSummary();
  location.assign(RESULTS_URL);
});

// ---------- 초기화 ----------
hydrate();
renderSearch();

// 결과 화면에서 입력 화면으로 되돌려 보낸 경우의 안내를 한 번만 표시한다
const flash = takeFlash();
if (flash) showSelectedMessage(flash);

// 뒤로 가기(bfcache 복원) 시 저장된 입력으로 다시 맞추고, 이동 중이던 버튼 상태를 풀어 준다
window.addEventListener("pageshow", (event) => {
  if (event.persisted) {
    navigating = false;
    el.startBtn.removeAttribute("aria-busy");
    state = loadInput();
    hydrate();
  }
});

// ?demo=1 은 한 번만 적용한다. 새로고침 때 수정한 값이 덮어써지지 않도록 URL 을 먼저 정리한다.
if (root.dataset.demoRequested === "1") {
  history.replaceState(null, "", location.pathname);
  loadDemo();
}
