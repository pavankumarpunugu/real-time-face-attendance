/* FaceAttend Modern UI interaction engine — vanilla ES6+, no dependencies. */
(() => {
  "use strict";
  const motionQuery = window.matchMedia ? window.matchMedia("(prefers-reduced-motion: reduce)") : null;
  const reducedMotion = Boolean(motionQuery && motionQuery.matches);
  const finePointer = window.matchMedia && window.matchMedia("(pointer: fine)").matches;

  /* Existing auth switch behavior is preserved exactly. */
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

  /* Existing opt-in magnetic buttons; transforms are frame-throttled. */
  if (!reducedMotion && finePointer) {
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

  /* Existing password visibility behavior is preserved exactly. */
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

  /* Add reveal behavior to safe visual containers without changing markup,
     form controls, IDs, names, actions, or application event handlers. */
  const revealTargets = [
    ".ui-reveal",
    "#main-content > .page-head",
    "#main-content > .student-hero",
    "#main-content > .student-welcome-strip",
    "#main-content > .dashboard-toolbar",
    "#main-content > .cards > .card",
    "#main-content > .cards > .panel",
    "#main-content > .card",
    "#main-content > .panel",
    "#main-content > .attendance-help",
    "#main-content > .report-card",
    "#main-content > .qr-step",
    "#main-content > .table-wrap"
  ];
  const revealSet = new Set();
  revealTargets.forEach((selector) => {
    document.querySelectorAll(selector).forEach((item) => revealSet.add(item));
  });
  const revealItems = Array.from(revealSet);
  revealItems.forEach((item, index) => {
    if (!item.classList.contains("ui-reveal")) item.classList.add("ui-reveal");
    if (item.parentElement && item.parentElement.classList.contains("cards")) {
      item.style.setProperty("--ui-reveal-delay", Math.min(index % 6, 5) * 70 + "ms");
    }
  });

  if (reducedMotion || !("IntersectionObserver" in window)) {
    revealItems.forEach((item) => item.classList.add("ui-is-visible"));
  } else {
    document.documentElement.classList.add("ui-motion-enabled");
    const observer = new IntersectionObserver((entries, currentObserver) => {
      entries.forEach((entry) => {
        if (!entry.isIntersecting) return;
        entry.target.classList.add("ui-is-visible");
        currentObserver.unobserve(entry.target);
      });
    }, { threshold: 0.12, rootMargin: "0px 0px -36px 0px" });
    revealItems.forEach((item) => observer.observe(item));
  }

  /* Optional pointer tilt: only elements explicitly marked .ui-tilt opt in. */
  if (!reducedMotion && finePointer) {
    document.querySelectorAll(".ui-tilt").forEach((element) => {
      let frame = 0;
      const reset = () => {
        cancelAnimationFrame(frame);
        element.style.transform = "";
      };
      element.addEventListener("pointermove", (event) => {
        const rect = element.getBoundingClientRect();
        const x = (event.clientX - rect.left) / rect.width - 0.5;
        const y = (event.clientY - rect.top) / rect.height - 0.5;
        cancelAnimationFrame(frame);
        frame = requestAnimationFrame(() => {
          element.style.transform = "perspective(900px) rotateX(" + (-y * 2.2) +
            "deg) rotateY(" + (x * 2.2) + "deg) translate3d(0,-2px,0)";
        });
      });
      element.addEventListener("pointerleave", reset);
      element.addEventListener("pointercancel", reset);
    });
  }
})();
