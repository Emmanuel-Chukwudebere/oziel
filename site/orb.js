/**
 * Signature Oziel dot-matrix breathing orb (matches oziel/ui/app.html).
 * Zero dependencies, honors prefers-reduced-motion.
 */
export function mountOrb(canvas, initialState = "idle") {
  if (!canvas) return { setState() {} };
  const ctx = canvas.getContext("2d");
  const reduced = window.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches;
  let state = initialState;

  const MODES = {
    idle:       { r: 212, g: 162, b: 78,  speed: 0.9, amp: 0.06, base: 0.58 },
    online:     { r: 212, g: 162, b: 78,  speed: 1.4, amp: 0.10, base: 0.78 },
    listening:  { r: 235, g: 186, b: 96,  speed: 2.2, amp: 0.14, base: 0.90 },
    offline:    { r: 160, g: 160, b: 160, speed: 0.5, amp: 0.03, base: 0.28 },
  };

  function resize() {
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    const rect = canvas.getBoundingClientRect();
    const w = Math.max(80, Math.round(rect.width || 180));
    const h = Math.max(80, Math.round(rect.height || 180));
    if (canvas.width !== w * dpr || canvas.height !== h * dpr) {
      canvas.width = w * dpr;
      canvas.height = h * dpr;
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    }
    return { w, h };
  }

  function draw(tSec) {
    const { w, h } = resize();
    ctx.clearRect(0, 0, w, h);
    const m = MODES[state] || MODES.idle;
    const cx = w / 2;
    const cy = h / 2;
    const maxR = Math.min(w, h) * 0.42;
    const breathe = reduced ? 1 : 1 + Math.sin(tSec * m.speed) * m.amp;
    const step = w < 180 ? 11 : 13;

    for (let y = -maxR; y <= maxR; y += step) {
      for (let x = -maxR; x <= maxR; x += step) {
        const dist = Math.hypot(x, y);
        const norm = dist / (maxR * breathe);
        if (norm > 1.0) continue;
        const ripple = reduced ? 0 : Math.sin(dist * 0.085 - tSec * m.speed * 1.6) * 0.16;
        const falloff = Math.pow(Math.max(0, 1 - norm), 1.35);
        const alpha = Math.max(0.06, Math.min(1, falloff * m.base + ripple * falloff));
        const dotR = Math.max(1.2, (1.4 + falloff * 2.1));
        ctx.fillStyle = `rgba(${m.r},${m.g},${m.b},${alpha.toFixed(3)})`;
        ctx.beginPath();
        ctx.arc(cx + x, cy + y, dotR, 0, Math.PI * 2);
        ctx.fill();
      }
    }
    if (!reduced) requestAnimationFrame((now) => draw(now * 0.001));
  }

  draw(0);
  return {
    setState(next) {
      state = MODES[next] ? next : "idle";
      if (reduced) draw(0);
    },
  };
}
