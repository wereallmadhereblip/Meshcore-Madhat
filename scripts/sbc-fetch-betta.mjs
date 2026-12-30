export function renderBettaPage(W, H, elapsed, speed, box, innerW, bCol, rst) {
  const t = elapsed * speed;
  if (!renderBettaPage.st || renderBettaPage.st.W !== W || renderBettaPage.st.H !== H) {
    const plankton = Array.from({ length: 48 }, (_, i) => ({
      ang: (i * 2.39996) % (Math.PI * 2), rad: 5 + (i % 19) * 1.3,
      spd: 0.6 + (i % 6) * 0.18, ch: i % 2 === 0 ? '·' : '∘'
    }));
    const trail = Float32Array.from({ length: W * H }, () => 0);
    const trailRgb = Array.from({ length: W * H }, () => Array(0, 0, 0));
    renderBettaPage.st = { W, H, plankton, trail, trailRgb };
  }
  const st = renderBettaPage.st;
  const mix3 = (a, b, k) => Array(a.at(0)+(b.at(0)-a.at(0))*k, a.at(1)+(b.at(1)-a.at(1))*k, a.at(2)+(b.at(2)-a.at(2))*k);
  const palettes = Array(
    { core: Array(40, 125, 255), mid: Array(170, 65, 250), tip: Array(255, 85, 190) },
    { core: Array(15, 230, 250), mid: Array(55, 140, 255), tip: Array(210, 110, 255) },
    { core: Array(245, 45, 90),  mid: Array(255, 125, 65), tip: Array(255, 235, 130) },
    { core: Array(65, 245, 185), mid: Array(55, 155, 255), tip: Array(180, 120, 255) }
  );
  const beatP = 2.4, beatIdx = Math.floor(t / beatP), beatF = (t % beatP) / beatP;
  const palA = palettes.at(beatIdx % palettes.length), palB = palettes.at((beatIdx + 1) % palettes.length);
  const swimA = Math.sin(t * 0.65) * 0.28 + Math.cos(t * 0.32) * 0.11;
  const dir = Math.cos(t * 0.26) >= 0 ? 1 : -1;
  const cx = W * 0.50 + Math.sin(t * 0.26) * (W * 0.13);
  const cy = H * 0.50 + Math.sin(t * 0.52) * (H * 0.12);
  const scale = Math.max(0.75, Math.min(W / 82, H / 25));

  const bodyGrow = Math.min(1, t / 1.5);
  const tailGrow = Math.max(0, Math.min(1, (t - 1.0) / 1.8));
  const dorsalGrow = Math.max(0, Math.min(1, (t - 1.8) / 1.6));
  const analGrow = Math.max(0, Math.min(1, (t - 2.4) / 1.6));
  const ventralGrow = Math.max(0, Math.min(1, (t - 3.0) / 1.2));
  const flashOf = (g, dT) => (g >= 1 && t >= dT && t < dT + 0.28) ? (1 - (t - dT) / 0.28) : 0;
  const tailFlash = flashOf(tailGrow, 2.8), dorsalFlash = flashOf(dorsalGrow, 3.4);
  const analFlash = flashOf(analGrow, 4.0), ventralFlash = flashOf(ventralGrow, 4.2);

  const ca = Math.cos(-swimA * dir), sa = Math.sin(-swimA * dir);
  const ramp = ' .:-=+*#%@';
  const lines = Array(`${bCol}${box.tl}${box.h.repeat(innerW)}${box.tr}${rst}`);
  const planktonFade = Math.max(0.10, 1 - t / 8.0);
  for (let y = 0; y < H; y++) {
    let rowStr = '', lastAnsi = '';
    for (let x = 0; x < W; x++) {
      const idx = y * W + x;
      st.trail.set(Array.of(st.trail.at(idx) * 0.58), idx);
      const dx = (x - cx) / (2.05 * scale), dy = (y - cy) / scale;
      const lx = (dx * ca - dy * sa) * dir, ly = dx * sa + dy * ca;

      let ch = ' ', lum = 0, col = null;

      // 1. Body region: lx from +7.2 (nose) back to -8.8 (peduncle)
      const u = (7.2 - lx) / 16.0;
      const sw = Math.sin(u * 4.0 - t * 4.2) * (0.45 + Math.max(0, u) * 1.45);
      if (u >= 0 && u <= bodyGrow) {
        const halfH = Math.sin(Math.pow(u, 0.65) * Math.PI) * 2.55 + 0.22;
        const distY = Math.abs(ly - sw);
        if (distY <= halfH) {
          const ny = distY / halfH;
          lum = Math.max(0.28, 1.0 - ny * 0.65 + Math.cos(u * 10 - t * 4) * 0.10);
          const bK = (u * 1.4 - beatF * 1.6) < 0 ? 1 : 0;
          col = mix3(mix3(palA.core, palB.core, bK), mix3(palA.mid, palB.mid, bK), ny * 0.6);
          if (Math.hypot(u - 0.16, (ly - sw + 0.45) / 1.2) < 0.085) { ch = '◉'; col = Array(255, 255, 255); lum = 1.0; }
          else if (u < 0.06) ch = dir > 0 ? '>' : '<';
          else if (ny > 0.84) ch = '~';
          else ch = ramp.at(Math.min(ramp.length - 1, Math.floor(lum * (ramp.length - 1))));
        }
      }

      // 2. Caudal (Tail) Veil: continuous fan attached seamlessly at lx <= -7.6
      if (ch === ' ' && tailGrow > 0.02 && lx <= -7.4) {
        const tx = -7.4 - lx;
        const maxR = 14.5 * tailGrow;
        const r = Math.hypot(tx, ly - sw);
        if (r <= maxR) {
          const f = r / 14.5;
          const wave = Math.sin(f * 5.2 - t * 4.6) * (0.8 + f * 2.6);
          const ang = Math.atan2(ly - sw - wave, tx);
          const maxAng = 0.96 - f * 0.14;
          if (Math.abs(ang) <= maxAng) {
            const fold = Math.sin(ang * 13.0 + t * 3.8 + f * 3.0);
            lum = 0.52 + 0.36 * fold + 0.12 * Math.cos(f * 8 - t * 5);
            const bK = ((0.30 + f * 0.85) - beatF * 1.5) < 0 ? 1 : 0;
            col = mix3(mix3(mix3(palA.core, palA.mid, f), mix3(palA.mid, palA.tip, f), f), mix3(mix3(palB.core, palB.mid, f), mix3(palB.mid, palB.tip, f), f), bK);
            if (tailFlash > 0) col = mix3(col, Array(255, 255, 255), tailFlash * 0.9);
            const isHem = r >= maxR - 0.75 || Math.abs(ang) >= maxAng - 0.08;
            ch = isHem ? '~' : (lum > 0.74 ? '#' : (lum > 0.56 ? '*' : (lum > 0.40 ? '+' : (lum > 0.26 ? ':' : '·'))));
            if (isHem) lum = 0.98;
          }
        }
      }

      // 3. Dorsal (top) & Anal (bottom) Silk Veils
      if (ch === ' ' && u >= 0.25 && u <= 1.18) {
        const bodyE = u <= 1.0 ? Math.sin(Math.pow(u, 0.65) * Math.PI) * 2.35 : 0.3;
        const dH = 7.4 * dorsalGrow * Math.sin(Math.max(0, Math.min(1, (u - 0.28) / 0.85)) * Math.PI * 0.88);
        const aH = 8.2 * analGrow * Math.sin(Math.max(0, Math.min(1, (u - 0.25) / 0.90)) * Math.PI * 0.88);
        const dyFin = ly - sw;
        if (dorsalGrow > 0.02 && dyFin < -bodyE && dyFin >= -(bodyE + dH)) {
          const f = (-dyFin - bodyE) / 7.4, fold = Math.sin(u * 14.0 - t * 4.4 - f * 4.0);
          lum = 0.52 + 0.38 * fold;
          col = mix3(mix3(palA.mid, palA.tip, f), mix3(palB.mid, palB.tip, f), ((0.25 + f * 0.9) - beatF * 1.5) < 0 ? 1 : 0);
          if (dorsalFlash > 0) col = mix3(col, Array(255, 255, 255), dorsalFlash * 0.9);
          const isHem = -dyFin >= bodyE + dH - 0.65;
          ch = isHem ? '~' : (lum > 0.70 ? '#' : (lum > 0.50 ? '*' : (lum > 0.34 ? '=' : '-')));
          if (isHem) lum = 0.96;
        } else if (analGrow > 0.02 && dyFin > bodyE && dyFin <= bodyE + aH) {
          const f = (dyFin - bodyE) / 8.2, fold = Math.sin(u * 14.0 - t * 4.4 - f * 4.0);
          lum = 0.52 + 0.38 * fold;
          col = mix3(mix3(palA.mid, palA.tip, f), mix3(palB.mid, palB.tip, f), ((0.25 + f * 0.9) - beatF * 1.5) < 0 ? 1 : 0);
          if (analFlash > 0) col = mix3(col, Array(255, 255, 255), analFlash * 0.9);
          const isHem = dyFin >= bodyE + aH - 0.65;
          ch = isHem ? '~' : (lum > 0.70 ? '#' : (lum > 0.50 ? '*' : (lum > 0.34 ? '=' : '-')));
          if (isHem) lum = 0.96;
        }
      }

      // 4. Twin Ventral Ribbons
      if (ch === ' ' && ventralGrow > 0.02 && ly > sw + 1.5) {
        const drop = ly - (sw + 1.5), maxDrop = 7.5 * ventralGrow;
        if (drop <= maxDrop) {
          const f = drop / 7.5;
          for (let sI = 0; sI < 2; sI++) {
            const targetLx = 3.2 - sI * 0.8 - f * 4.8 + Math.sin(f * 5.2 - t * 4.8 + sI) * 1.2;
            if (Math.abs(lx - targetLx) < 0.42) {
              col = mix3(palA.tip, palB.tip, beatF);
              if (ventralFlash > 0) col = mix3(col, Array(255, 255, 255), ventralFlash * 0.9);
              ch = drop >= maxDrop - 0.5 ? '·' : '∫'; lum = 0.95;
            }
          }
        }
      }

      if (ch !== ' ' && col) {
        st.trail.set(Array.of(lum * 0.55), idx); st.trailRgb.splice(idx, 1, col);
      } else if (st.trail.at(idx) > 0.12) {
        lum = st.trail.at(idx); col = st.trailRgb.at(idx); ch = lum > 0.28 ? ':' : '·';
      } else {
        for (const p of st.plankton) {
          const a = p.ang + t * p.spd, r = p.rad * (0.35 + 0.65 * planktonFade);
          if (Math.abs(x - (cx + Math.cos(a) * r * 2.05)) < 0.55 && Math.abs(y - (cy + Math.sin(a) * r)) < 0.55) {
            const g = 85 + 115 * planktonFade; col = Array(g * 0.55, g * 0.88, g); ch = p.ch; lum = 0.45; break;
          }
        }
      }

      if (ch === ' ') { if (lastAnsi !== '') { rowStr += rst; lastAnsi = ''; } rowStr += ' '; }
      else {
        const bold = lum > 0.78 ? '1;' : '';
        const a = `\x1b[${bold}38;2;${Math.max(0,Math.min(255,(col.at(0)*lum+20)|0))};${Math.max(0,Math.min(255,(col.at(1)*lum+20)|0))};${Math.max(0,Math.min(255,(col.at(2)*lum+30)|0))}m`;
        if (a !== lastAnsi) { rowStr += rst + a; lastAnsi = a; }
        rowStr += ch;
      }
    }
    if (lastAnsi !== '') rowStr += rst;
    lines.push(`${bCol}${box.v}${rst} ${rowStr} ${bCol}${box.v}${rst}`);
  }
  lines.push(`${bCol}${box.bl}${box.h.repeat(innerW)}${box.br}${rst}`);
  return lines;
}
