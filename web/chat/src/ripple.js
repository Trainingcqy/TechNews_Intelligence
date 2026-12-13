// v-ripple: a press spreads a circle from the pointer to the farthest corner of the element, and the circle fades once
// the pointer is released, as on Google's Material components. Every press adds a circle of its own.
const GROW_MS = 225;
const FADE_MS = 150;

// The layer clips the circles to the rounded box of the element. Vue replaces all children of an element whose only
// child is text when the text changes, so the layer is put back after updates.
function layer(el) {
  if (!el._ripple) {
    el._ripple = document.createElement("span");
    el._ripple.className = "ripple";
  }
  if (el._ripple.parentNode !== el) el.append(el._ripple);
  return el._ripple;
}

function released(el) {
  return new Promise((resolve) => {
    const listening = new AbortController();
    const done = () => {
      listening.abort();
      resolve();
    };
    window.addEventListener("pointerup", done, { signal: listening.signal });
    window.addEventListener("pointercancel", done, { signal: listening.signal });
    el.addEventListener("pointerleave", done, { signal: listening.signal });
  });
}

function onPointerDown(event) {
  const el = event.currentTarget;
  // The innermost element with v-ripple answers the press; a disabled control shows none.
  if (event.button !== 0 || event.target.closest("[data-ripple]") !== el || event.target.closest(":disabled")) return;
  const box = el.getBoundingClientRect();
  const x = event.clientX - box.left;
  const y = event.clientY - box.top;
  const radius = Math.hypot(Math.max(x, box.width - x), Math.max(y, box.height - y));
  const wave = document.createElement("span");
  wave.className = "ripple-wave";
  wave.style.cssText = `left: ${x - radius}px; top: ${y - radius}px; width: ${2 * radius}px; height: ${2 * radius}px`;
  layer(el).append(wave);
  const grown = wave.animate(
    { transform: ["scale(0)", "scale(1)"] },
    { duration: GROW_MS, easing: "cubic-bezier(0, 0, 0.2, 1)" }
  ).finished;
  // After a quick click the circle still reaches the corners before it fades.
  Promise.all([grown, released(el)])
    .then(() => wave.animate({ opacity: 0 }, { duration: FADE_MS, fill: "forwards" }).finished)
    .then(() => wave.remove());
}

export const ripple = {
  mounted(el) {
    el.dataset.ripple = "";
    el.addEventListener("pointerdown", onPointerDown);
  },
  updated(el) {
    if (el._ripple) layer(el);
  }
};
