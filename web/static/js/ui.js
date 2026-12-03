/* 공통 UI 헬퍼 */

// 확인/취소 모달. #confirm-modal(partials/confirm_modal.html)이 있는 페이지에서 사용한다.
// 확인하면 true, 취소/ESC/배경 클릭이면 false 로 resolve 한다.
export function confirmDialog({ title, message, confirmLabel = "확인" }) {
  const dialog = document.getElementById("confirm-modal");
  if (!dialog || typeof dialog.showModal !== "function") return Promise.resolve(window.confirm(message));

  dialog.querySelector("[data-confirm-title]").textContent = title;
  dialog.querySelector("[data-confirm-text]").textContent = message;
  dialog.querySelector("[data-confirm-ok]").textContent = confirmLabel;
  dialog.returnValue = "";

  return new Promise((resolve) => {
    dialog.addEventListener("close", () => resolve(dialog.returnValue === "confirm"), { once: true });
    dialog.showModal();
  });
}

export function formatNumber(value) {
  return value.toLocaleString("ko-KR");
}

// 분 -> 시간 문자열 (최대 소수 2자리, 불필요한 0 제거)
export function formatHours(minutes) {
  return `${formatNumber(Number((minutes / 60).toFixed(2)))}시간`;
}

// 점수 표시 (소수점 최대 둘째 자리, 불필요한 0 제거: 100, 69.33, 0)
export function formatScore(value) {
  return String(Number(value.toFixed(2)));
}

// 시간 단위 값(API 의 *_hours) 표시 (최대 소수 2자리)
export function formatHoursValue(hours) {
  return `${formatNumber(Number(hours.toFixed(2)))}시간`;
}

// ---------- 시각화 컴포넌트 (5~7차 공통) ----------
const SVG_NS = "http://www.w3.org/2000/svg";

function clampPercent(value) {
  return Math.min(100, Math.max(0, value));
}

// 원형 진행 그래프. size: "lg" | "md" | "sm" (크기는 CSS .gauge--* 로 조절), 값은 0~100 점수 그대로 사용한다.
export function createGauge(value, { size = "md", label = "점수", unit = "점" } = {}) {
  const percent = clampPercent(value);
  const wrapper = document.createElement("div");
  wrapper.className = `gauge gauge--${size}`;
  wrapper.setAttribute("role", "img");
  wrapper.setAttribute("aria-label", `${label} ${formatScore(value)}${unit}`);

  const svg = document.createElementNS(SVG_NS, "svg");
  svg.setAttribute("viewBox", "0 0 100 100");
  svg.setAttribute("aria-hidden", "true");
  const track = document.createElementNS(SVG_NS, "circle");
  track.setAttribute("class", "gauge__track");
  const arc = document.createElementNS(SVG_NS, "circle");
  arc.setAttribute("class", "gauge__arc");
  for (const circle of [track, arc]) {
    circle.setAttribute("cx", "50");
    circle.setAttribute("cy", "50");
    circle.setAttribute("r", "42");
  }
  // pathLength=100 으로 정규화해 점수를 그대로 길이로 사용한다 (0점은 호가 없음).
  // 100점은 dasharray 없이 완전한 원으로 그려 시작/끝 이음새가 보이지 않게 한다.
  arc.setAttribute("pathLength", "100");
  if (percent < 100) arc.setAttribute("stroke-dasharray", `${percent} 100`);
  svg.append(track, arc);

  const text = document.createElement("div");
  text.className = "gauge__text";
  text.setAttribute("aria-hidden", "true");
  const number = document.createElement("span");
  number.className = "gauge__value";
  number.textContent = formatScore(value);
  const suffix = document.createElement("span");
  suffix.className = "gauge__unit";
  suffix.textContent = unit;
  text.append(number, suffix);

  wrapper.append(svg, text);
  return wrapper;
}

// 가로 막대. key 는 색상 구분용 클래스(ownership | playtime | genre), 길이는 0~100 점수 그대로다.
export function createMetricBar(label, value, key) {
  const percent = clampPercent(value);
  const metric = document.createElement("div");
  metric.className = `metric metric--${key}`;

  const head = document.createElement("div");
  head.className = "metric__head";
  const name = document.createElement("span");
  name.className = "metric__label";
  name.textContent = label;
  const number = document.createElement("span");
  number.className = "metric__value";
  number.textContent = formatScore(value);
  head.append(name, number);

  const track = document.createElement("div");
  track.className = "metric__track";
  track.setAttribute("role", "meter");
  track.setAttribute("aria-label", label);
  track.setAttribute("aria-valuemin", "0");
  track.setAttribute("aria-valuemax", "100");
  track.setAttribute("aria-valuenow", String(Number(value.toFixed(2))));
  const fill = document.createElement("div");
  fill.className = "metric__fill";
  fill.style.width = `${percent}%`;
  track.append(fill);

  metric.append(head, track);
  return metric;
}
