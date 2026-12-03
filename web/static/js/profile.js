/* PAGE 04: 메이트 상세 프로필 (W1 매칭 결과 + W2 API) */
import {
  evaluate, loadInput, loadMatches, loadProfile, requestSignature, sanitizeImage, sanitizeProfile,
  saveProfile, saveSelectedMate, setFlash, toPayload,
} from "./state.js";
import { createGauge, createMetricBar, formatHours, formatNumber } from "./ui.js";

const $ = (id) => document.getElementById(id);
const root = document.querySelector("[data-profile]");
const userId = Number(root.dataset.userId);
const placeholder = document.body.dataset.placeholder;

const LIB_PAGE_SIZE = 10;

const views = { profile: $("view-profile"), loading: $("dash-loading"), error: $("dash-error"), dash: $("dash") };

let payloadSignature = null;
let mine = null; // 나의 입력 요약 {owned, played, totalMinutes, minutesById}
let radarChart = null;
let controller = null;
let loading = false;

const hoursText = (hours) => (hours > 0 ? `${formatNumber(Number(hours.toFixed(2)))}시간` : "0시간");

function show(...names) {
  views.loading.hidden = !names.includes("loading");
  views.error.hidden = !names.includes("error");
  views.dash.hidden = !names.includes("dash");
}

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
    // 결과가 없으면 추천 결과 화면이 (시작 요청이 있으면) 다시 분석하거나 입력 화면으로 안내한다
    setFlash("이전 추천 결과를 찾을 수 없어 추천 결과 화면으로 이동했습니다.");
    location.replace("/match/results");
    return;
  }
  const index = matches.findIndex((match) => match.user_id === userId);
  if (index === -1) {
    setFlash("선택한 메이트가 현재 추천 결과에 없어 추천 결과 화면으로 이동했습니다.");
    location.replace("/match/results");
    return;
  }

  payloadSignature = requestSignature(payload);
  saveSelectedMate(userId, payload); // URL 의 메이트가 항상 선택한 메이트다
  const evaluation = evaluate(input);
  mine = {
    owned: evaluation.owned,
    played: evaluation.played,
    totalMinutes: evaluation.totalMinutes,
    minutesById: new Map(input.games.map((game, i) => [game.game_id, evaluation.items[i].minutes])),
  };

  renderHeader(matches[index], index + 1);
  views.profile.hidden = false;
  const cached = loadProfile(userId);
  if (cached) renderDashboard(cached, matches[index]);
  else fetchProfile(matches[index]);
}

// ---------- 상단 프로필 (W1 결과) ----------
function renderHeader(match, rank) {
  $("profile-rank").textContent = `추천 ${rank}위`;
  $("profile-name").textContent = match.nickname;
  $("profile-id").textContent = `사용자 ID ${match.user_id}`;
  $("profile-gauge").replaceChildren(createGauge(match.similarity, { size: "md", label: `${match.nickname}와의 종합 유사도` }));
  const recommendationsUrl = `/mates/${match.user_id}/recommendations`;
  $("find-games-link").href = recommendationsUrl;
  $("cta-link").href = recommendationsUrl;
}

// ---------- W2 ----------
class ProfileError extends Error {
  constructor(status) {
    super("profile failed");
    this.status = status;
  }
}

async function fetchProfile(match) {
  if (loading) return;
  loading = true;
  show("loading");
  controller?.abort();
  controller = new AbortController();
  try {
    const response = await fetch(`/api/users/${userId}`, { signal: controller.signal, headers: { Accept: "application/json" } });
    const body = await response.json().catch(() => null);
    if (response.status === 404) throw new ProfileError(404);
    if (!response.ok) throw new ProfileError(response.status);
    const profile = sanitizeProfile(body, userId); // URL 의 메이트와 응답의 사용자가 다르면 거부
    if (!profile) throw new ProfileError(0);
    saveProfile(userId, profile);
    renderDashboard(profile, match);
  } catch (error) {
    if (error?.name === "AbortError") return;
    showError(error instanceof ProfileError ? error.status : 0, match);
  } finally {
    loading = false;
  }
}

function showError(status, match) {
  const notFound = status === 404;
  $("dash-error-title").textContent = notFound ? "존재하지 않는 사용자입니다" : "프로필을 불러오지 못했습니다";
  $("dash-error-text").textContent = notFound
    ? "데이터셋에서 이 메이트를 찾을 수 없습니다. 추천 결과로 돌아가 다른 메이트를 선택해 주세요."
    : "메이트 정보를 불러오는 중 문제가 발생했습니다. 네트워크 상태를 확인하고 잠시 후 다시 시도해 주세요.";
  $("dash-retry").hidden = notFound;
  $("dash-retry").onclick = () => fetchProfile(match);
  show("error");
}

// ---------- 대시보드 ----------
function renderDashboard(profile, match) {
  $("tile-owned").textContent = `${formatNumber(profile.user.owned)}개`;
  $("tile-played").textContent = `${formatNumber(profile.user.played)}개`;
  $("tile-time").textContent = formatHours(Math.round(profile.user.totalHours * 60));

  show("dash"); // 차트는 보이는 상태에서 만들어야 크기가 올바르다
  renderSimilarity(match);
  renderComparison(profile);
  renderGenres(profile.genres);
  renderTags(profile.tags);
  renderLibrary(profile.games);
}

function renderSimilarity(match) {
  const scores = [match.ownership_score, match.playtime_score, match.genre_score];
  $("sim-bars").replaceChildren(
    createMetricBar("보유 게임 유사도", match.ownership_score, "ownership"),
    createMetricBar("플레이 시간 유사도", match.playtime_score, "playtime"),
    createMetricBar("장르 유사도", match.genre_score, "genre"),
  );

  radarChart?.destroy();
  radarChart = null;
  const fallback = () => {
    $("radar-wrap").hidden = true;
    $("radar-fallback").hidden = false;
  };
  $("radar-wrap").hidden = false;
  $("radar-fallback").hidden = true;
  if (typeof window.Chart === "undefined") {
    fallback(); // Chart.js 를 불러오지 못해도 막대그래프로 점수를 확인할 수 있다
    return;
  }
  try {
    const css = getComputedStyle(document.documentElement);
    const color = (name) => css.getPropertyValue(name).trim();
    const reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    window.Chart.defaults.font.family = getComputedStyle(document.body).fontFamily;
    radarChart = new window.Chart($("radar-canvas"), {
      type: "radar",
      data: {
        labels: ["보유 게임", "플레이 시간", "장르"],
        datasets: [{
          label: "나와의 유사도",
          data: scores,
          borderColor: color("--me"),
          backgroundColor: "rgba(102, 192, 244, 0.25)",
          pointBackgroundColor: color("--me"),
          borderWidth: 2,
        }],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        animation: reduceMotion ? false : { duration: 500 },
        plugins: {
          legend: { display: false },
          tooltip: { callbacks: { label: (context) => `${context.label}: ${Number(context.parsed.r.toFixed(2))}점` } },
        },
        scales: {
          r: {
            min: 0, max: 100,
            ticks: { stepSize: 25, color: color("--text-muted"), backdropColor: "transparent" },
            grid: { color: color("--border") },
            angleLines: { color: color("--border") },
            pointLabels: { color: color("--text"), font: { size: 13 } },
          },
        },
      },
    });
    $("radar-canvas").setAttribute(
      "aria-label",
      `나와의 세부 유사도: 보유 게임 ${Number(scores[0].toFixed(2))}점, 플레이 시간 ${Number(scores[1].toFixed(2))}점, 장르 ${Number(scores[2].toFixed(2))}점`,
    );
  } catch {
    fallback();
  }
}

// 비교 막대: 항목마다 두 값 중 큰 값을 100% 로 하는 같은 척도를 쓴다 (둘 다 0 이면 빈 막대)
function createCompareRow(label, mineValue, mateValue, format) {
  const max = Math.max(mineValue, mateValue);
  const line = (who, cls, value) => {
    const row = document.createElement("div");
    row.className = `compare__line compare__line--${cls}`;
    const name = document.createElement("span");
    name.className = "compare__who";
    name.textContent = who;
    const track = document.createElement("div");
    track.className = "metric__track";
    const fill = document.createElement("div");
    fill.className = "metric__fill";
    fill.style.width = `${max > 0 ? (value / max) * 100 : 0}%`;
    track.append(fill);
    const number = document.createElement("span");
    number.className = "compare__num";
    number.textContent = format(value);
    row.append(name, track, number);
    return row;
  };
  const wrapper = document.createElement("div");
  wrapper.className = "compare";
  const title = document.createElement("p");
  title.className = "compare__label";
  title.textContent = label;
  const lines = document.createElement("div");
  lines.className = "compare__lines";
  lines.append(line("나", "me", mineValue), line("메이트", "mate", mateValue));
  wrapper.append(title, lines);
  return wrapper;
}

function renderComparison(profile) {
  const count = (value) => `${formatNumber(value)}개`;
  const hours = (value) => formatHours(Math.round(value * 60));
  $("compare-list").replaceChildren(
    createCompareRow("보유 게임 수", mine.owned, profile.user.owned, count),
    createCompareRow("플레이한 게임 수", mine.played, profile.user.played, count),
    createCompareRow("총 플레이 시간", mine.totalMinutes / 60, profile.user.totalHours, hours),
  );
}

function renderGenres(genres) {
  $("genre-empty").hidden = genres.length > 0;
  const max = Math.max(0, ...genres.map((genre) => genre.hours));
  $("genre-list").replaceChildren(...genres.map((genre, i) => {
    const item = document.createElement("li");
    item.className = "genre";
    const rank = document.createElement("span");
    rank.className = "genre__rank";
    rank.textContent = String(i + 1);
    const body = document.createElement("div");
    const head = document.createElement("div");
    head.className = "genre__head";
    const name = document.createElement("span");
    name.className = "genre__name";
    name.textContent = genre.name;
    const hours = document.createElement("span");
    hours.className = "genre__hours";
    hours.textContent = hoursText(genre.hours);
    head.append(name, hours);
    const metric = document.createElement("div");
    metric.className = "metric";
    const track = document.createElement("div");
    track.className = "metric__track";
    track.setAttribute("role", "meter");
    track.setAttribute("aria-label", `${genre.name} ${hoursText(genre.hours)}`);
    track.setAttribute("aria-valuemin", "0");
    track.setAttribute("aria-valuemax", String(max));
    track.setAttribute("aria-valuenow", String(genre.hours));
    const fill = document.createElement("div");
    fill.className = "metric__fill";
    fill.style.width = `${max > 0 ? (genre.hours / max) * 100 : 0}%`;
    track.append(fill);
    metric.append(track);
    body.append(head, metric);
    item.append(rank, body);
    return item;
  }));
}

function renderTags(tags) {
  $("tag-empty").hidden = tags.length > 0;
  $("tag-chips").replaceChildren(...tags.map((tag, i) => {
    const chip = document.createElement("li");
    chip.className = i < 5 ? "chip chip--top" : "chip";
    chip.textContent = tag.name;
    chip.title = `플레이 시간 ${hoursText(tag.hours)}`;
    return chip;
  }));
}

// ---------- 게임 라이브러리 (필터 + 더 보기, 추가 SQL 없음) ----------
const library = { games: [], filter: "all", shown: 0 };
const FILTERS = {
  all: () => true,
  common: (game) => game.common,
  played: (game) => game.hours > 0,
};
const EMPTY_TEXT = {
  all: "보유한 게임이 없습니다.",
  common: "공통으로 보유한 게임이 없습니다.",
  played: "플레이한 게임이 없습니다.",
};

function renderLibrary(games) {
  // 공통 보유 여부는 내가 입력한 game_id 와 메이트의 game_id 를 비교해 판단한다 (W2 API 의 정렬 순서 유지)
  library.games = games.map((game) => ({ ...game, common: mine.minutesById.has(game.game_id), myMinutes: mine.minutesById.get(game.game_id) ?? 0 }));
  library.filter = "all";
  for (const button of document.querySelectorAll("[data-filter]")) button.setAttribute("aria-pressed", String(button.dataset.filter === "all"));
  for (const key of Object.keys(FILTERS)) {
    document.querySelector(`[data-count="${key}"]`).textContent = formatNumber(library.games.filter(FILTERS[key]).length);
  }
  resetLibraryList();
}

function filteredGames() {
  return library.games.filter(FILTERS[library.filter]);
}

function resetLibraryList() {
  $("lib-list").replaceChildren(); // 필터 변경 시 표시 개수를 10개로 초기화
  library.shown = 0;
  appendLibraryRows();
}

function buildLibraryRow(game) {
  const row = $("tpl-lib-row").content.firstElementChild.cloneNode(true);
  row.querySelector(".lib-row__thumb").src = sanitizeImage(game.header_image) ?? placeholder;
  row.querySelector(".lib-row__name").textContent = game.game_name;
  row.querySelector(".badge--common").hidden = !game.common;

  const mateValue = row.querySelector(".lib-row__time--mate .lib-row__value");
  mateValue.textContent = game.hours > 0 ? hoursText(game.hours) : "미플레이";
  mateValue.classList.toggle("is-zero", game.hours <= 0);

  const meRow = row.querySelector(".lib-row__time--me");
  meRow.hidden = !game.common;
  if (game.common) {
    const meValue = meRow.querySelector(".lib-row__value");
    meValue.textContent = game.myMinutes > 0 ? formatHours(game.myMinutes) : "미플레이";
    meValue.classList.toggle("is-zero", game.myMinutes <= 0);
  }
  return row;
}

function appendLibraryRows() {
  const list = filteredGames();
  const next = list.slice(library.shown, library.shown + LIB_PAGE_SIZE);
  $("lib-list").append(...next.map(buildLibraryRow));
  library.shown += next.length;

  $("lib-empty").hidden = list.length > 0;
  $("lib-empty").textContent = EMPTY_TEXT[library.filter];
  // 모두 표시했으면 더 보기 버튼을 제거한다
  $("lib-more").hidden = list.length === 0 || library.shown >= list.length;
  $("lib-status").textContent = `${formatNumber(list.length)}개 중 ${formatNumber(library.shown)}개 표시`;
}

for (const button of document.querySelectorAll("[data-filter]")) {
  button.addEventListener("click", () => {
    if (library.filter === button.dataset.filter) return;
    library.filter = button.dataset.filter;
    for (const other of document.querySelectorAll("[data-filter]")) other.setAttribute("aria-pressed", String(other === button));
    resetLibraryList();
  });
}
$("lib-more-btn").addEventListener("click", appendLibraryRows);

// 뒤로 가기(bfcache)로 돌아왔을 때 입력이 바뀌었거나 결과가 사라졌다면 다시 판단한다
window.addEventListener("pageshow", (event) => {
  if (!event.persisted) return;
  const payload = toPayload(loadInput());
  if (!payload || requestSignature(payload) !== payloadSignature || !loadMatches(payload)) location.reload();
});

init();
