(() => {
  // Copy link buttons
  document.querySelectorAll("[data-copy-link]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const url = window.location.href.split("#")[0];
      const orig = btn.textContent;
      try {
        await navigator.clipboard.writeText(url);
        btn.textContent = "Link copied!";
      } catch {
        window.prompt("Copy this link:", url);
      }
      setTimeout(() => {
        btn.textContent = orig;
      }, 1800);
    });
  });

  // Gear category filter
  const pills = document.querySelectorAll("[data-gear-filter]");
  const cards = document.querySelectorAll("[data-gear-cat]");
  if (pills.length && cards.length) {
    pills.forEach((pill) => {
      pill.addEventListener("click", () => {
        const target = pill.getAttribute("data-gear-filter");
        pills.forEach((p) => p.classList.toggle("is-active", p === pill));
        cards.forEach((card) => {
          const cat = card.getAttribute("data-gear-cat");
          card.hidden = target !== "all" && cat !== target;
        });
      });
    });
  }

  // Lightbox
  const dataEl = document.getElementById("gallery-data");
  const lightbox = document.getElementById("lightbox");
  if (!dataEl || !lightbox) return;
  let photos = [];
  try {
    photos = JSON.parse(dataEl.textContent || "[]");
  } catch {
    return;
  }
  if (!photos.length) return;

  const img = document.getElementById("lb-img");
  const caption = document.getElementById("lb-caption");
  const counter = document.getElementById("lb-counter");
  const btnClose = document.getElementById("lb-close");
  const btnPrev = document.getElementById("lb-prev");
  const btnNext = document.getElementById("lb-next");
  let current = 0;

  function show(index) {
    current = (index + photos.length) % photos.length;
    const ph = photos[current];
    img.src = ph.src;
    img.alt = ph.alt || "";
    caption.textContent = ph.caption || "";
    counter.textContent = `${current + 1} / ${photos.length}`;
    const multi = photos.length > 1;
    btnPrev.hidden = !multi;
    btnNext.hidden = !multi;
  }

  function open(index) {
    show(index);
    lightbox.hidden = false;
    document.body.style.overflow = "hidden";
    btnClose.focus();
  }

  function close() {
    lightbox.hidden = true;
    document.body.style.overflow = "";
  }

  document.querySelectorAll("[data-lightbox-index]").forEach((el) => {
    el.addEventListener("click", () => {
      const idx = parseInt(el.getAttribute("data-lightbox-index") || "0", 10);
      if (!Number.isNaN(idx)) open(idx);
    });
  });

  btnClose.addEventListener("click", close);
  btnPrev.addEventListener("click", () => show(current - 1));
  btnNext.addEventListener("click", () => show(current + 1));
  lightbox.addEventListener("click", (ev) => {
    if (ev.target === lightbox) close();
  });
  document.addEventListener("keydown", (ev) => {
    if (lightbox.hidden) return;
    if (ev.key === "Escape") close();
    else if (ev.key === "ArrowLeft") show(current - 1);
    else if (ev.key === "ArrowRight") show(current + 1);
  });
})();
