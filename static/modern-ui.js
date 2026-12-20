/* FaceAttend Modern UI interaction engine — vanilla ES6+, no dependencies. */
(() => {
  "use strict";
  const reducedMotion = window.matchMedia &&
    window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  document.querySelectorAll("[data-auth-toggle]").forEach((toggle) => {
    toggle.addEventListener("click", (event) => {
      const mode = toggle.getAttribute("data-auth-toggle");
      const box = toggle.closest(".ui-auth-box") || document.querySelector(".ui-auth-box");
      if (!box || (mode !== "signup" && mode !== "signin")) return;
      event.preventDefault();
      box.classList.toggle("ui-right-panel-active", mode === "signup");
      box.setAttribute("data-auth-mode", mode);
    });
  });

  if (!reducedMotion && window.matchMedia("(pointer: fine)").matches) {
    document.querySelectorAll(".ui-btn-magnetic").forEach((button) => {
      let frame = 0;
      const strength = Number(button.getAttribute("data-magnetic-strength")) || 0.18;
      const reset = () => {
        cancelAnimationFrame(frame);
        button.style.transform = "";
      };
      button.addEventListener("pointermove", (event) => {
        const rect = button.getBoundingClientRect();
        const dx = event.clientX - (rect.left + rect.width / 2);
        const dy = event.clientY - (rect.top + rect.height / 2);
        cancelAnimationFrame(frame);
        frame = requestAnimationFrame(() => {
          button.style.transform = "translate3d(" + (dx * strength) + "px," + (dy * strength) + "px,0)";
        });
      });
      button.addEventListener("pointerleave", reset);
      button.addEventListener("pointercancel", reset);
    });
  }

  document.querySelectorAll("[data-toggle-password]").forEach((toggle) => {
    toggle.addEventListener("click", () => {
      const id = toggle.getAttribute("aria-controls");
      const wrapper = toggle.closest(".ui-password-wrap");
      const selector = toggle.getAttribute("data-toggle-password");
      const input = (id && document.getElementById(id)) ||
        (wrapper && wrapper.querySelector("input")) ||
        (selector && document.querySelector(selector));
      if (!input || !("type" in input)) return;
      const showing = input.type === "password";
      input.type = showing ? "text" : "password";
      toggle.setAttribute("aria-pressed", String(showing));
      toggle.setAttribute("aria-label", showing ? "Hide password" : "Show password");
      toggle.textContent = showing ? "Hide" : "Show";
    });
  });

  const items = document.querySelectorAll(".ui-reveal");
  if (reducedMotion || !("IntersectionObserver" in window)) {
    items.forEach((item) => item.classList.add("ui-is-visible"));
  } else {
    const observer = new IntersectionObserver((entries, currentObserver) => {
      entries.forEach((entry) => {
        if (!entry.isIntersecting) return;
        entry.target.classList.add("ui-is-visible");
        currentObserver.unobserve(entry.target);
      });
    }, { threshold: 0.12, rootMargin: "0px 0px -40px 0px" });
    items.forEach((item) => observer.observe(item));
  }
})();
