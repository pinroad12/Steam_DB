/* 메인페이지: Hero 슬라이드, 내비게이션 '서비스 소개' 활성 표시 */
(() => {
  "use strict";

  const AUTOPLAY_MS = 5000;

  const root = document.querySelector("[data-hero]");
  if (root) initHero(root);
  initAboutSpy();

  function initHero(hero) {
    const slides = [...hero.querySelectorAll("[data-hero-slide]")];
    const backgrounds = [...hero.querySelectorAll("[data-hero-bg]")];
    const dots = [...hero.querySelectorAll("[data-hero-dot]")];
    const viewport = hero.querySelector("[data-hero-viewport]");
    const toggleBtn = hero.querySelector("[data-hero-toggle]");
    const counter = hero.querySelector("[data-hero-current]");
    const total = slides.length;
    if (total === 0) return;

    const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
    let index = 0;
    let timer = null;
    let userPaused = reducedMotion.matches; // 모션 감소 설정이면 자동 재생하지 않는다
    let hoverPaused = false;
    let focusPaused = false;

    function show(next) {
      index = (next + total) % total;
      slides.forEach((slide, i) => {
        const active = i === index;
        slide.classList.toggle("is-active", active);
        if (active) slide.removeAttribute("aria-hidden");
        else slide.setAttribute("aria-hidden", "true");
      });
      backgrounds.forEach((bg, i) => bg.classList.toggle("is-active", i === index));
      dots.forEach((dot, i) => {
        dot.classList.toggle("is-active", i === index);
        if (i === index) dot.setAttribute("aria-current", "true");
        else dot.removeAttribute("aria-current");
      });
      if (counter) counter.textContent = String(index + 1);
    }

    function shouldPlay() {
      return !userPaused && !hoverPaused && !focusPaused && !document.hidden;
    }

    function schedule() {
      clearInterval(timer);
      timer = null;
      if (shouldPlay()) timer = setInterval(() => show(index + 1), AUTOPLAY_MS);
      // 자동 재생 중에는 스크린리더 안내를 끄고, 멈춘 상태에서는 슬라이드 변경을 알린다
      viewport.setAttribute("aria-live", userPaused ? "polite" : "off");
    }

    function go(next) {
      show(next);
      schedule(); // 수동 이동 후 5초 간격을 다시 시작
    }

    function setUserPaused(paused) {
      userPaused = paused;
      toggleBtn.dataset.state = paused ? "paused" : "playing";
      toggleBtn.setAttribute("aria-label", paused ? "슬라이드 재생" : "슬라이드 일시정지");
      schedule();
    }

    hero.querySelector("[data-hero-prev]").addEventListener("click", () => go(index - 1));
    hero.querySelector("[data-hero-next]").addEventListener("click", () => go(index + 1));
    dots.forEach((dot, i) => dot.addEventListener("click", () => go(i)));
    toggleBtn.addEventListener("click", () => setUserPaused(!userPaused));

    // 포인터가 올라가 있거나 슬라이드 영역에 포커스가 있으면 일시정지
    const stage = hero.querySelector(".hero-stage");
    stage.addEventListener("mouseenter", () => { hoverPaused = true; schedule(); });
    stage.addEventListener("mouseleave", () => { hoverPaused = false; schedule(); });
    stage.addEventListener("focusin", () => { focusPaused = true; schedule(); });
    stage.addEventListener("focusout", () => { focusPaused = false; schedule(); });
    stage.addEventListener("keydown", (event) => {
      if (event.key === "ArrowLeft") { go(index - 1); event.preventDefault(); }
      if (event.key === "ArrowRight") { go(index + 1); event.preventDefault(); }
    });

    document.addEventListener("visibilitychange", schedule);
    reducedMotion.addEventListener("change", (event) => setUserPaused(event.matches));

    setUserPaused(userPaused);
  }

  // 스크롤 위치가 '서비스 소개' 영역이면 해당 메뉴를, 아니면 '홈' 메뉴를 강조
  function initAboutSpy() {
    const about = document.querySelector("[data-about]");
    const homeLink = document.querySelector('[data-nav="home"]');
    const aboutLink = document.querySelector('[data-nav="about"]');
    if (!about || !homeLink || !aboutLink || !("IntersectionObserver" in window)) return;

    const setActive = (isAbout) => {
      const [on, off] = isAbout ? [aboutLink, homeLink] : [homeLink, aboutLink];
      on.setAttribute("aria-current", "page");
      off.removeAttribute("aria-current");
    };

    new IntersectionObserver((entries) => {
      entries.forEach((entry) => setActive(entry.isIntersecting));
    }, { rootMargin: "-35% 0px -55% 0px" }).observe(about);
  }
})();
