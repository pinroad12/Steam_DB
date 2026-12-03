/* 모든 페이지 공통 동작: 이미지 대체, 모달, 모바일 메뉴 */
(() => {
  "use strict";

  // 이미지 로딩 실패 시 대체 이미지로 교체 (data-fallback 속성이 있는 <img>)
  const placeholder = document.body.dataset.placeholder;

  function useFallback(img) {
    if (!placeholder || img.dataset.fallbackApplied) return;
    img.dataset.fallbackApplied = "1";
    img.classList.add("is-fallback");
    img.removeAttribute("srcset");
    img.src = placeholder;
  }

  document.addEventListener("error", (event) => {
    const img = event.target;
    if (img instanceof HTMLImageElement && img.hasAttribute("data-fallback")) useFallback(img);
  }, true);

  // 스크립트 실행 전에 이미 실패한 이미지 처리
  document.querySelectorAll("img[data-fallback]").forEach((img) => {
    if (img.complete && img.naturalWidth === 0) useFallback(img);
  });

  // 모달: [data-modal-open="id"] 로 열고 [data-modal-close], 배경 클릭, ESC 로 닫는다
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape") return;
    const openModal = document.querySelector("dialog.modal[open]");
    if (openModal) openModal.close();
  });

  document.addEventListener("click", (event) => {
    const opener = event.target.closest("[data-modal-open]");
    if (opener) {
      const dialog = document.getElementById(opener.dataset.modalOpen);
      if (dialog && typeof dialog.showModal === "function") dialog.showModal();
      return;
    }
    if (event.target.closest("[data-modal-close]")) {
      event.target.closest("dialog")?.close();
      return;
    }
    if (event.target instanceof HTMLDialogElement && event.target.classList.contains("modal")) {
      event.target.close();
    }
  });

  // 모바일 메뉴 토글
  const toggle = document.querySelector("[data-nav-toggle]");
  const menu = document.querySelector("[data-nav-menu]");
  if (toggle && menu) {
    const setOpen = (open) => {
      menu.classList.toggle("is-open", open);
      toggle.setAttribute("aria-expanded", String(open));
      toggle.setAttribute("aria-label", open ? "메뉴 닫기" : "메뉴 열기");
    };
    toggle.addEventListener("click", () => setOpen(toggle.getAttribute("aria-expanded") !== "true"));
    menu.addEventListener("click", (event) => {
      if (event.target.closest("a")) setOpen(false);
    });
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && toggle.getAttribute("aria-expanded") === "true") {
        setOpen(false);
        toggle.focus();
      }
    });
  }
})();
