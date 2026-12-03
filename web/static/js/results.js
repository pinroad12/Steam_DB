/* PAGE 03: 메이트 추천 결과 (W1 API 호출, 로딩, 결과/빈 결과/오류 표시, 재분석) */
import {
  evaluate, invalidateResults, loadInput, loadMatches, loadRequest, requestSignature,
  sanitizeMatches, saveMatches, saveRequest, saveSelectedMate, setFlash, takeFlash, toPayload,
} from "./state.js";
import { createGauge, createMetricBar, formatHours, formatNumber } from "./ui.js";

const $ = (id) => document.getElementById(id);
const MATCH_URL = "/match";
const API_URL = "/api/match";

const views = { loading: $("view-loading"), error: $("view-error"), empty: $("view-empty"), results: $("view-results") };
const el = {
  title: $("results-title"), lead: $("results-lead"),
  tileOwned: $("tile-owned"), tilePlayed: $("tile-played"), tileTime: $("tile-time"),
  bestSlot: $("best-slot"), others: $("others"), othersEmpty: $("others-empty"),
  rerun: $("rerun-btn"), retry: $("retry-btn"), errorText: $("error-text"),
  tplBest: $("tpl-best"), tplOther: $("tpl-other"),
};

let running = false;
let controller = null;
let requestSeq = 0;
let shownSignature = null; // 현재 화면에 표시된 결과의 요청 시그니처

function showView(name) {
  for (const [key, view] of Object.entries(views)) view.hidden = key !== name;
}

// 현재 sessionStorage 입력으로 만든 유효한 W1 요청 데이터. 없으면 null.
function currentPayload() {
  return toPayload(loadInput());
}

function leaveToInput(message) {
  setFlash(message);
  location.replace(MATCH_URL);
}

class AnalysisError extends Error {
  constructor(status) {
    super("analysis failed");
    this.status = status;
  }
}

// ---------- W1 분석 ----------
async function analyze(payload) {
  if (running) return; // 중복 분석 요청 방지
  running = true;
  el.rerun.disabled = true;
  showView("loading");
  controller = new AbortController();
  const seq = ++requestSeq;

  try {
    const response = await fetch(API_URL, {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "application/json" },
      body: JSON.stringify(payload),
      signal: controller.signal,
    });
    const body = await response.json().catch(() => null);
    if (seq !== requestSeq) return;
    if (!response.ok) throw new AnalysisError(response.status);
    const matches = sanitizeMatches(body?.matches); // API 순서와 점수를 그대로 사용한다
    if (!matches) throw new AnalysisError(0);
    saveMatches(payload, matches);
    render(matches, payload);
  } catch (error) {
    if (error?.name === "AbortError" || seq !== requestSeq) return;
    showError(error instanceof AnalysisError ? error.status : 0);
  } finally {
    if (seq === requestSeq) {
      running = false;
      el.rerun.disabled = false;
    }
  }
}

function showError(status) {
  // 서버 내부 메시지는 표시하지 않는다
  el.errorText.textContent = status === 400 || status === 404
    ? "입력한 정보로 분석할 수 없습니다. 입력 화면에서 게임 목록을 확인한 뒤 다시 시도해 주세요."
    : "분석 중 문제가 발생했습니다. 네트워크 상태를 확인하고 잠시 후 다시 시도해 주세요.";
  showView("error");
  el.retry.focus();
}

// ---------- 렌더링 ----------
const BEST_LABELS = ["보유 게임 유사도", "플레이 시간 유사도", "장르 유사도"];
const COMPACT_LABELS = ["보유 게임", "플레이 시간", "장르"];
const METRIC_KEYS = [
  ["ownership_score", "ownership"],
  ["playtime_score", "playtime"],
  ["genre_score", "genre"],
];

function buildCard(template, match, rank, { best }) {
  const card = template.content.firstElementChild.cloneNode(true);
  card.querySelector(".mate-card__name").textContent = match.nickname;

  const rankBadge = card.querySelector(".rank-badge");
  if (rankBadge) rankBadge.textContent = `${rank}위`;

  card.querySelector('[data-slot="gauge"]').append(
    createGauge(match.similarity, { size: best ? "lg" : "sm", label: `${match.nickname}의 종합 유사도` }),
  );

  const labels = best ? BEST_LABELS : COMPACT_LABELS;
  card.querySelector('[data-slot="metrics"]').append(
    ...METRIC_KEYS.map(([field, key], i) => createMetricBar(labels[i], match[field], key)),
  );

  const profile = card.querySelector('[data-link="profile"]');
  const recommendations = card.querySelector('[data-link="recommendations"]');
  profile.href = `/mates/${match.user_id}`;
  recommendations.href = `/mates/${match.user_id}/recommendations`;
  for (const link of [profile, recommendations]) link.dataset.userId = String(match.user_id);
  profile.setAttribute("aria-label", `${match.nickname} 상세 프로필 보기`);
  recommendations.setAttribute("aria-label", `${match.nickname}와 함께할 게임 추천 보기`);
  return card;
}

function render(matches, payload) {
  shownSignature = requestSignature(payload);
  if (matches.length === 0) {
    showView("empty");
    return;
  }

  const input = loadInput();
  const summary = evaluate(input);
  el.title.textContent = `당신의 게임 메이트 TOP ${matches.length}`;
  el.lead.textContent = `${input.nickname.trim()}님과 게임 취향이 비슷한 이용자를 찾았습니다.`;
  el.tileOwned.textContent = `${formatNumber(summary.owned)}개`;
  el.tilePlayed.textContent = `${formatNumber(summary.played)}개`;
  el.tileTime.textContent = summary.totalMinutes > 0
    ? `${formatHours(summary.totalMinutes)} (${formatNumber(summary.totalMinutes)}분)`
    : "0시간";

  el.bestSlot.replaceChildren(buildCard(el.tplBest, matches[0], 1, { best: true }));
  el.others.replaceChildren(
    ...matches.slice(1).map((match, i) => buildCard(el.tplOther, match, i + 2, { best: false })),
  );
  el.othersEmpty.hidden = matches.length > 1; // 빈 카드를 만들지 않고 안내만 표시
  showView("results");
  el.title.setAttribute("tabindex", "-1");
  el.title.focus({ preventScroll: true });
}

// ---------- 이벤트 ----------
// 상세 프로필/게임 추천으로 이동하기 전에 선택한 메이트를 저장한다 (6차, 7차에서 사용)
document.addEventListener("click", (event) => {
  const link = event.target.closest("a[data-user-id]");
  if (!link) return;
  const payload = currentPayload();
  if (payload) saveSelectedMate(Number(link.dataset.userId), payload);
});

// 다시 분석하기: 저장된 결과를 사용하지 않고 실제로 W1 API 를 다시 호출한다
el.rerun.addEventListener("click", () => {
  if (running) return;
  const payload = currentPayload();
  if (!payload) {
    leaveToInput("분석할 입력 정보가 없거나 올바르지 않아 입력 화면으로 이동했습니다.");
    return;
  }
  invalidateResults(); // 이전 결과와 선택한 메이트 등 이후 단계의 파생 상태를 정리
  saveRequest(payload);
  analyze(payload);
});

el.retry.addEventListener("click", () => {
  const payload = currentPayload();
  if (!payload) {
    leaveToInput("분석할 입력 정보가 없거나 올바르지 않아 입력 화면으로 이동했습니다.");
    return;
  }
  saveRequest(payload);
  analyze(payload);
});

// 뒤로 가기(bfcache)로 돌아왔을 때 입력이 바뀌었거나 결과가 사라졌다면 다시 판단한다
window.addEventListener("pageshow", (event) => {
  if (!event.persisted || running) return;
  const payload = currentPayload();
  if (!payload || requestSignature(payload) !== shownSignature || !loadMatches(payload)) location.reload();
});

// ---------- 시작 ----------
function init() {
  // 다른 화면(메이트 프로필 등)에서 되돌려 보내며 남긴 안내를 한 번만 표시한다
  const flash = takeFlash();
  if (flash) {
    $("flash-note").textContent = flash;
    $("flash-note").hidden = false;
  }

  const payload = currentPayload();
  if (!payload) {
    leaveToInput("분석할 입력 정보가 없거나 올바르지 않아 입력 화면으로 이동했습니다.");
    return;
  }

  // 1) 현재 입력과 일치하는 저장 결과가 있으면 API 를 다시 호출하지 않고 복원한다
  const cached = loadMatches(payload);
  if (cached) {
    render(cached, payload);
    return;
  }

  // 2) 분석 시작 버튼으로 저장된 요청이 있으면 W1 분석을 실행한다 (분석 중 새로고침한 경우 포함)
  const request = loadRequest();
  if (request && requestSignature(request.payload) === requestSignature(payload)) {
    analyze(payload);
    return;
  }

  // 3) 시작 요청 없이 직접 접근
  leaveToInput("분석 시작 버튼을 눌러 메이트 분석을 시작해 주세요.");
}

init();
