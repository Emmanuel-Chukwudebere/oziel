/**
 * Oziel Particle-Physics Dot Orb (shared across oziel.vercel.app & /remote/).
 *
 * 3D Fibonacci sphere projection with spring-damped radial displacement,
 * orbital curl drift, depth-sorted perspective dot sizing, subtle specular
 * highlight, and pointer-reactive magnetic repulsion/attraction.
 * Honors prefers-reduced-motion cleanly.
 */
export function mountOrb(canvas, initialState = "idle") {
  if (!canvas) return { setState() {} };
  const ctx = canvas.getContext("2d");
  const reduced = window.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches;
  let state = initialState;
  let energy = 0;

  const MODES = {
    idle:      { r: 212, g: 162, b: 78,  r2: 245, g2: 214, b2: 148, spin: 0.22, wave: 0.055, freq: 2.1, spread: 0.03, base: 0.72 },
    online:    { r: 216, g: 164, b: 74,  r2: 252, g2: 224, b2: 164, spin: 0.34, wave: 0.085, freq: 2.8, spread: 0.05, base: 0.88 },
    listening: { r: 235, g: 186, b: 92,  r2: 255, g2: 238, b2: 196, spin: 0.56, wave: 0.145, freq: 4.1, spread: 0.09, base: 0.96 },
    speaking:  { r: 240, g: 174, b: 72,  r2: 255, g2: 240, b2: 205, spin: 0.68, wave: 0.175, freq: 4.8, spread: 0.11, base: 1.00 },
    offline:   { r: 150, g: 148, b: 142, r2: 196, g2: 194, b2: 188, spin: 0.08, wave: 0.018, freq: 1.2, spread: 0.01, base: 0.36 },
  };

  // Build uniform Fibonacci sphere lattice + per-particle phase/velocity
  const N = 260;
  const GOLDEN = Math.PI * (3 - Math.sqrt(5));
  const particles = [];
  for (let i = 0; i < N; i++) {
    const y = 1 - (i / (N - 1)) * 2;
    const radiusAtY = Math.sqrt(Math.max(0, 1 - y * y));
    const theta = GOLDEN * i;
    particles.push({
      bx: Math.cos(theta) * radiusAtY,
      by: y,
      bz: Math.sin(theta) * radiusAtY,
      phase: (i * 1.6180339) % (Math.PI * 2),
      disp: 0,
      vel: 0,
      sizeBias: 0.72 + ((i * 53) % 100) / 170,
    });
  }

  let pointer = { x: 0, y: 0, active: false };
  canvas.addEventListener("pointermove", (e) => {
    const rect = canvas.getBoundingClientRect();
    pointer.x = ((e.clientX - rect.left) / rect.width) * 2 - 1;
    pointer.y = ((e.clientY - rect.top) / rect.height) * 2 - 1;
    pointer.active = true;
  });
  canvas.addEventListener("pointerleave", () => {
    pointer.active = false;
  });

  function resize() {
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    const rect = canvas.getBoundingClientRect();
    const w = Math.max(64, Math.round(rect.width || 200));
    const h = Math.max(64, Math.round(rect.height || 200));
    if (canvas.width !== w * dpr || canvas.height !== h * dpr) {
      canvas.width = w * dpr;
      canvas.height = h * dpr;
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    }
    return { w, h };
  }

  let lastT = 0;
  let rotY = 0;
  let rotX = 0.24;

  function draw(nowMs) {
    const t = nowMs * 0.001;
    const dt = Math.min(0.05, Math.max(0.008, lastT ? t - lastT : 0.016));
    lastT = t;

    const { w, h } = resize();
    ctx.clearRect(0, 0, w, h);

    const m = MODES[state] || MODES.idle;
    const targetE = state === "speaking" || state === "listening" ? 1 : state === "online" ? 0.5 : 0.15;
    energy += (targetE - energy) * 0.08;

    const cx = w / 2;
    const cy = h / 2;
    const R = Math.min(w, h) * 0.34;

    if (!reduced) {
      rotY += dt * m.spin;
      rotX = 0.24 + Math.sin(t * 0.45) * 0.16;
    }
    const cosY = Math.cos(rotY);
    const sinY = Math.sin(rotY);
    const cosX = Math.cos(rotX);
    const sinX = Math.sin(rotX);

    // Soft ambient core glow behind the front hemisphere
    const glow = ctx.createRadialGradient(cx, cy, R * 0.08, cx, cy, R * 1.38);
    glow.addColorStop(0, `rgba(${m.r2},${m.g2},${m.b2},${(0.18 * m.base).toFixed(3)})`);
    glow.addColorStop(0.55, `rgba(${m.r},${m.g},${m.b},${(0.07 * m.base).toFixed(3)})`);
    glow.addColorStop(1, "rgba(0,0,0,0)");
    ctx.fillStyle = glow;
    ctx.beginPath();
    ctx.arc(cx, cy, R * 1.38, 0, Math.PI * 2);
    ctx.fill();

    const proj = new Array(N);
    for (let i = 0; i < N; i++) {
      const p = particles[i];
      // Layered harmonic field (simulates standing acoustic waves on a sphere)
      const harmonic =
        Math.sin(p.by * 5.0 + t * m.freq + p.phase * 0.4) *
        Math.cos(p.bx * 4.2 - t * (m.freq * 0.7)) * m.wave;
      const breath = Math.sin(t * 1.3 + p.bz * 1.8) * (0.025 + 0.02 * energy);
      let targetDisp = harmonic + breath;

      // Spring-damper integration
      const force = (targetDisp - p.disp) * 18.0;
      p.vel = (p.vel + force * dt) * 0.84;
      p.disp += p.vel * dt;

      // Orbital curl shimmer
      const rr = 1 + p.disp;
      let x = p.bx * rr;
      let y = p.by * rr;
      let z = p.bz * rr;

      // Rotate Y then X
      const rx = x * cosY - z * sinY;
      const rz1 = x * sinY + z * cosY;
      const ry = y * cosX - rz1 * sinX;
      const rz = y * sinX + rz1 * cosX;

      const persp = 2.65 / (2.65 - rz);
      let sx = cx + rx * R * persp;
      let sy = cy + ry * R * persp;

      // Subtle magnetic pointer interaction
      if (pointer.active) {
        const px = cx + pointer.x * R * 1.25;
        const py = cy + pointer.y * R * 1.25;
        const dx = sx - px;
        const dy = sy - py;
        const d = Math.hypot(dx, dy);
        if (d < R * 0.85 && d > 1) {
          const push = (1 - d / (R * 0.85)) * 12;
          sx += (dx / d) * push;
          sy += (dy / d) * push;
        }
      }

      const depth = (rz + 1.15) / 2.3; // 0 (back) .. 1 (front)
      proj[i] = { sx, sy, rz, depth: Math.max(0, Math.min(1, depth)), p };
    }

    proj.sort((a, b) => a.rz - b.rz);

    for (let i = 0; i < N; i++) {
      const q = proj[i];
      const alpha = (0.14 + Math.pow(q.depth, 1.45) * 0.86) * m.base;
      const radius = Math.max(0.85, (0.9 + Math.pow(q.depth, 1.2) * 2.15) * q.p.sizeBias);
      // Warm white-gold highlight on front-most particles
      const mix = Math.pow(q.depth, 2.2);
      const cr = Math.round(m.r + (m.r2 - m.r) * mix);
      const cg = Math.round(m.g + (m.g2 - m.g) * mix);
      const cb = Math.round(m.b + (m.b2 - m.b) * mix);

      ctx.fillStyle = `rgba(${cr},${cg},${cb},${alpha.toFixed(3)})`;
      ctx.beginPath();
      ctx.arc(q.sx, q.sy, radius, 0, Math.PI * 2);
      ctx.fill();
    }

    if (!reduced) requestAnimationFrame(draw);
  }

  requestAnimationFrame(draw);
  return {
    setState(next) {
      state = MODES[next] ? next : "idle";
      if (reduced) requestAnimationFrame(draw);
    },
  };
}
