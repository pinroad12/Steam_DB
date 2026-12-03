/* PAGE 05: 함께 즐길 게임 추천 (W4 공통 보유 / W5 서로 추천 / W6 새롭게 즐길 게임) */
import {
  RECO_TYPES, loadInput, loadMatches, loadProfile, loadReco, requestSignature, sanitizeImage, sanitizeProfile, sanitizeReco,
  saveProfile, saveReco, saveSelectedMate, setFlash, toPayload,
} from "./state.js";
import { createGauge, createMetricBar, formatHoursValue, formatNumber } from "./ui.js";

const $ = (id) => document.getElementById(id);
const root = document.querySelector("[data-reco]");
const mateId = Number(root.dataset.userId);
const placeholder = document.body.dataset.placeholder;

const ENDPOINT = { common: "/api/recommend/common", "one-owned": "/api/recommend/one-owned", new: "/api/recommend/new" };
const INITIAL_VISIBLE = 5; // W4 최초 표시 개수

const panels = Object.fromEntries(RECO_TYPES.map((type) => [type, $(`panel-${type}`)]));
const tabButtons = Object.fromEntries(RECO_TYPES.map((type) => [type, $(`tab-${type}`)]));
// 탭마다 상태(idle | loading | done | error)를 따로 관리한다
const tabState = Object.fromEntries(RECO_TYPES.map((type) => [type, { status: "idle" }]));

let ctx = null; // {payload, signature, match, rank, mine}

const storeUrl = (gameId) => `https://store.steampowered.com/app/${gameId}/`;

// ---------- 시작: 입력, 매칭 결과, 선택한 메이트 검증 ----------
function init() {
  const input = loadInput();
  const payload = toPayload(input);
  if (!payload) {
    setFlash("분석할 입력 정보가 없거나 올바르지 않아 입력 화면으로 이동했습니다.");
    location.replace("/match");
    return;
  }
  const matches = loadMatches(payload);
  if (!matches) {
    setFlash("이전 추천 결과를 찾을 수 없어 추천 결과 화면으로 이동했습니다.");
    location.replace("/match/results");
    return;
  }
  const index = matches.findIndex((match) => match.user_id === mateId);
  if (index === -1) {
    setFlash("선택한 메이트가 현재 추천 결과에 없어 추천 결과 화면으로 이동했습니다.");
    location.replace("/match/results");
    return;
  }

  ctx = {
    payload,
    signature: requestSignature(payload),
    match: matches[index],
    rank: index + 1,
    mine: { name: input.nickname.trim(), owned: input.games.length, ids: new Set(input.games.map((game) => game.game_id)) },
  };
  saveSelectedMate(mateId, payload); // URL 의 메이트가 항상 선택한 메이트다

  renderSummary();
  $("view-reco").hidden = false;
  loadMateSummary();
  selectTab("common"); // 최초 진입 시에는 W4 만 호출한다
}

// 응답이 도착했을 때도 같은 입력 상태인지 확인한다 (입력이 바뀌었다면 응답을 버린다)
function stillCurrent() {
  const payload = toPayload(loadInput());
  return payload !== null && requestSignature(payload) === ctx.signature;
}

// ---------- 상단 요약 ----------
function renderSummary() {
  $("pair-me").textContent = ctx.mine.name;
  $("pair-mate").textContent = ctx.match.nickname;
  $("pair-rank").textContent = `추천 ${ctx.rank}위`;
  $("pair-gauge").replaceChildren(createGauge(ctx.match.similarity, { size: "md", label: `${ctx.match.nickname}와의 종합 유사도` }));
  $("tile-me").textContent = `${formatNumber(ctx.mine.owned)}개`;
  $("profile-link").href = `/mates/${mateId}`;
}

function fillMateTiles(profile) {
  // 공통 보유 게임 수는 game_id 교집합이며, W4 추천 목록 개수(이름 중복 제거)와 다를 수 있다
  const common = profile.games.filter((game) => ctx.mine.ids.has(game.game_id)).length;
  $("tile-mate").textContent = `${formatNumber(profile.user.owned)}개`;
  $("tile-common").textContent = `${formatNumber(common)}개`;
  $("tile-note").hidden = true;
}

async function loadMateSummary() {
  const cached = loadProfile(mateId); // 프로필 화면에서 저장한 W2 결과를 우선 사용한다
  if (cached) {
    fillMateTiles(cached);
    return;
  }
  $("tile-mate").textContent = "불러오는 중...";
  $("tile-common").textContent = "불러오는 중...";
  try {
    const response = await fetch(`/api/users/${mateId}`, { headers: { Accept: "application/json" } });
    const body = await response.json().catch(() => null);
    if (!response.ok) throw new Error("profile");
    const profile = sanitizeProfile(body, mateId);
    if (!profile) throw new Error("profile");
    if (!stillCurrent()) return;
    saveProfile(mateId, profile);
    fillMateTiles(profile);
  } catch {
    // 요약 정보 실패는 추천 기능에 영향을 주지 않는다
    $("tile-mate").textContent = "-";
    $("tile-common").textContent = "-";
    $("tile-note").hidden = false;
  }
}
$("tile-retry").addEventListener("click", loadMateSummary);

// ---------- 탭 ----------
function setPanelState(panel, name) {
  for (const element of panel.querySelectorAll("[data-state]")) element.hidden = element.dataset.state !== name;
}

function selectTab(type) {
  for (const key of RECO_TYPES) {
    const active = key === type;
    tabButtons[key].setAttribute("aria-selected", String(active));
    tabButtons[key].tabIndex = active ? 0 : -1;
    panels[key].hidden = !active;
  }
  loadTab(type);
}

for (const type of RECO_TYPES) {
  tabButtons[type].addEventListener("click", () => selectTab(type));
  panels[type].querySelector("[data-retry]")?.addEventListener("click", () => {
    tabState[type].status = "idle";
    loadTab(type);
  });
}

// 키보드: 좌우 화살표, Home/End 로 탭 이동
document.querySelector(".tabs").addEventListener("keydown", (event) => {
  const current = RECO_TYPES.indexOf(RECO_TYPES.find((type) => tabButtons[type] === document.activeElement));
  if (current === -1) return;
  const moves = { ArrowRight: current + 1, ArrowLeft: current - 1, Home: 0, End: RECO_TYPES.length - 1 };
  if (!(event.key in moves)) return;
  event.preventDefault();
  const next = RECO_TYPES[(moves[event.key] + RECO_TYPES.length) % RECO_TYPES.length];
  selectTab(next);
  tabButtons[next].focus();
});

// ---------- W4~W6 조회 ----------
class RecoError extends Error {
  constructor(status) {
    super("reco failed");
    this.status = status;
  }
}

async function loadTab(type) {
  const state = tabState[type];
  if (state.status === "loading" || state.status === "done") return; // 중복 요청 방지, 완료된 탭은 재사용

  const cached = loadReco(type, mateId, ctx.payload);
  if (cached) {
    renderTab(type, cached);
    state.status = "done";
    return;
  }

  state.status = "loading";
  setPanelState(panels[type], "loading");
  try {
    const response = await fetch(ENDPOINT[type], {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "application/json" },
      body: JSON.stringify({ games: ctx.payload.games, mate_user_id: mateId }),
    });
    const body = await response.json().catch(() => null);
    if (!stillCurrent()) return;
    if (!response.ok) throw new RecoError(response.status);
    const clean = sanitizeReco(type, body, mateId);
    if (!clean) throw new RecoError(0);
    saveReco(type, mateId, ctx.payload, clean);
    renderTab(type, clean);
    state.status = "done";
  } catch (error) {
    if (!stillCurrent()) return;
    state.status = "error";
    panels[type].querySelector('[data-slot="error-text"]').textContent = error instanceof RecoError && (error.status === 400 || error.status === 404)
      ? "이 메이트로는 추천을 만들 수 없습니다. 추천 결과 화면에서 메이트를 다시 선택해 주세요."
      : "추천을 불러오는 중 문제가 발생했습니다. 네트워크 상태를 확인하고 잠시 후 다시 시도해 주세요.";
    setPanelState(panels[type], "error");
  }
}

// ---------- 카드 공통 ----------
function cloneTemplate(id) {
  return $(id).content.firstElementChild.cloneNode(true);
}

function fillBase(card, game, rank) {
  card.querySelector(".reco-card__thumb").src = sanitizeImage(game.header_image) ?? placeholder;
  card.querySelector(".reco-card__name").textContent = game.game_name;
  card.querySelector(".rank-badge").textContent = `${rank}위`;
  const store = card.querySelector(".reco-card__store");
  store.href = storeUrl(game.game_id); // 검증된 정수 game_id 로만 만든다
  store.setAttribute("aria-label", `${game.game_name} Steam 상점 (새 탭에서 열림)`);
}

function addGauge(card, game) {
  card.querySelector('[data-slot="gauge"]').append(
    createGauge(game.total_score, { size: "md", label: `${game.game_name}의 종합 적합도` }),
  );
}

// 나 / 메이트 시간 비교 막대: 두 값 중 큰 값을 기준으로 같은 척도를 쓴다 (둘 다 0 이면 빈 막대)
function createDual(mineHours, mateHours) {
  const max = Math.max(mineHours, mateHours);
  const line = (who, cls, value) => {
    const row = document.createElement("div");
    row.className = `dual__line dual__line--${cls}`;
    const name = document.createElement("span");
    name.className = "dual__who";
    name.textContent = who;
    const track = document.createElement("div");
    track.className = "metric__track";
    const fill = document.createElement("div");
    fill.className = "metric__fill";
    fill.style.width = `${max > 0 ? (value / max) * 100 : 0}%`;
    track.append(fill);
    const number = document.createElement("span");
    number.className = "dual__num";
    number.textContent = formatHoursValue(value);
    row.append(name, track, number);
    return row;
  };
  const wrapper = document.createDocumentFragment();
  wrapper.append(line("나", "me", mineHours), line("메이트", "mate", mateHours));
  return wrapper;
}

// ---------- 렌더링 ----------
function renderTab(type, data) {
  if (type === "common") renderCommon(panels.common, data.games);
  else if (type === "one-owned") renderOneOwned(panels["one-owned"], data);
  else renderNew(panels.new, data.games);
}

function buildCommonCard(game, rank) {
  const card = cloneTemplate("tpl-card-common");
  fillBase(card, game, rank);
  const multi = game.play_type === "Multiplayer / Co-op";
  const badge = card.querySelector(".reco-type");
  badge.textContent = multi ? "멀티플레이 / 협동" : "그 외 분류";
  badge.classList.toggle("reco-type--multi", multi);
  if (!multi) badge.title = "협동·멀티플레이 분류가 확인되지 않은 게임이며, 싱글플레이 전용이라는 뜻은 아닙니다.";
  card.querySelector('[data-slot="dual"]').append(createDual(game.my_hours, game.mate_hours));
  card.querySelector('[data-slot="sum"]').textContent = formatHoursValue(game.my_hours + game.mate_hours);
  return card;
}

function renderCommon(panel, games) {
  if (games.length === 0) {
    setPanelState(panel, "empty");
    return;
  }
  const list = panel.querySelector('[data-slot="list"]');
  const more = panel.querySelector('[data-slot="more"]');
  const count = panel.querySelector('[data-slot="count"]');
  // API 순서 그대로 표시하고, 최초 5개 이후는 '전체 보기'로 펼친다
  list.replaceChildren(...games.map((game, i) => {
    const card = buildCommonCard(game, i + 1);
    if (i >= INITIAL_VISIBLE) card.hidden = true;
    return card;
  }));
  const extra = games.length - INITIAL_VISIBLE;
  if (extra > 0) {
    count.textContent = `추천 ${formatNumber(games.length)}개 중 처음 ${INITIAL_VISIBLE}개를 표시합니다.`;
    more.hidden = false;
    const button = more.querySelector("[data-more]");
    button.textContent = `전체 보기 (남은 ${formatNumber(extra)}개)`;
    button.onclick = () => {
      list.querySelectorAll("[hidden]").forEach((card) => { card.hidden = false; });
      count.textContent = `추천 ${formatNumber(games.length)}개를 모두 표시했습니다.`;
      more.hidden = true;
    };
  } else {
    count.textContent = `추천 ${formatNumber(games.length)}개`;
    more.hidden = true;
  }
  setPanelState(panel, "content");
}

function buildOneOwnedCard(game, rank, ownerLabel) {
  const card = cloneTemplate("tpl-card-one");
  fillBase(card, game, rank);
  card.querySelector('[data-slot="owner-label"]').textContent = `${ownerLabel}의 플레이 시간`;
  card.querySelector('[data-slot="owner-hours"]').textContent = formatHoursValue(game.owner_hours);
  card.querySelector('[data-slot="metrics"]').append(
    createMetricBar(`태그 적합도 · 일치 태그 ${game.matching_tags}개`, game.tag_score, "tag"),
    createMetricBar("플레이 경험 점수", game.playtime_score, "experience"),
  );
  addGauge(card, game);
  return card;
}

function renderOneOwned(panel, data) {
  // 방향별로 독립 처리: 한쪽이 비어 있어도 다른 쪽은 그대로 표시한다 (빈 카드를 만들지 않는다)
  for (const [slot, games, owner] of [["to_me", data.to_me, "메이트"], ["to_mate", data.to_mate, "나"]]) {
    panel.querySelector(`[data-slot="${slot}"]`).replaceChildren(...games.map((game, i) => buildOneOwnedCard(game, i + 1, owner)));
    panel.querySelector(`[data-slot="${slot}-empty"]`).hidden = games.length > 0;
  }
  setPanelState(panel, "content");
}

function buildNewCard(game, rank) {
  const card = cloneTemplate("tpl-card-new");
  fillBase(card, game, rank);
  card.querySelector('[data-slot="metrics"]').append(
    createMetricBar(`나의 태그 적합도 · 일치 태그 ${game.my_matching_tags}개`, game.my_score, "me"),
    createMetricBar(`메이트의 태그 적합도 · 일치 태그 ${game.mate_matching_tags}개`, game.mate_score, "mate"),
  );
  addGauge(card, game);
  return card;
}

function renderNew(panel, games) {
  if (games.length === 0) {
    setPanelState(panel, "empty");
    return;
  }
  panel.querySelector('[data-slot="list"]').replaceChildren(...games.map((game, i) => buildNewCard(game, i + 1)));
  setPanelState(panel, "content");
}

// 뒤로 가기(bfcache)로 돌아왔을 때 입력이 바뀌었거나 결과가 사라졌다면 다시 판단한다
window.addEventListener("pageshow", (event) => {
  if (!event.persisted || !ctx) return;
  const payload = toPayload(loadInput());
  if (!payload || requestSignature(payload) !== ctx.signature || !loadMatches(payload)) location.reload();
});

init();
