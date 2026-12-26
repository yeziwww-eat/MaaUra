window.MaaLedgerFx = (() => {
  const format = n => n == null ? '—' : n.toLocaleString('en-US');
  const clamp = n => Math.min(1, Math.max(0, n));
  const tau = Math.PI * 2;

  function animateSlots(fromVal, toVal, onTick, {duration = 1500, reduced = false} = {}) {
    const end = format(toVal), start = performance.now();
    const digits = String(Math.abs(toVal)).length;
    const from = String(Math.abs(fromVal)).padStart(digits, '0').slice(-digits);
    let frame;
    function tick(now) {
      const p = reduced || toVal == null || duration <= 0 ? 1 : clamp((now - start) / duration);
      if (p === 1) return onTick(end, true);
      let i = 0;
      const text = end.replace(/\d/g, target => {
        const offset = i / Math.max(1, digits - 1);
        const a = Number(from[i++]);
        const t = clamp((p - offset * .18) / (.62 + offset * .2));
        const turns = 30 + Number(target) - a;
        return (a + Math.floor(turns * (1 - (1 - t) ** 3))) % 10;
      });
      frame = requestAnimationFrame(tick);
      onTick(text, false);
    }
    frame = requestAnimationFrame(tick);
    return {cancel: () => cancelAnimationFrame(frame)};
  }

  function lights(ctx, tier, p, w, h, x, y) {
    ctx.save();
    if (tier >= 4) {
      ctx.fillStyle = 'rgba(32,23,81,.12)';
      ctx.fillRect(0, 0, w, h);
      for (let i = 0; i < 4; i++) {
        const r = (p * 1.4 + i / 4) % 1;
        ctx.beginPath();
        ctx.arc(x, y, r * Math.max(w, h), 0, tau);
        ctx.strokeStyle = `hsla(${i * 85 + p * 360},95%,75%,${.55 * (1-r)})`;
        ctx.lineWidth = 3 + 9 * r;
        ctx.stroke();
      }
    }
    if (tier === 5) {
      for (let i = 0; i < 12; i++) {
        const left = (i + Math.sin(i + p * tau) * .35) * w / 11;
        const beam = ctx.createLinearGradient(left - 50, 0, left + 50, 0);
        beam.addColorStop(0, 'transparent');
        beam.addColorStop(.5, `hsla(${30*i + 180*p},100%,78%,.5)`);
        beam.addColorStop(1, 'transparent');
        ctx.fillStyle = beam;
        ctx.fillRect(left - 50, 0, 100, h);
      }
    } else if (tier === 3) {
      ctx.translate(x, y);
      ctx.rotate(p);
      for (let i = 0; i < 16; i++) {
        ctx.rotate(tau / 16);
        ctx.fillStyle = i % 2 ? '#ffce6155' : '#b494ff44';
        ctx.beginPath(); ctx.moveTo(0, 0);
        ctx.lineTo(-12, 280 * Math.sqrt(p)); ctx.lineTo(12, 280 * Math.sqrt(p)); ctx.fill();
      }
    }
    ctx.restore();
  }

  function particle(ctx, tier, p, w, h, x, y, s) {
    const t = clamp((p - s.delay) / (1 - s.delay));
    if (!t) return;
    const distance = (1 - (1-t) ** 3) * s.speed;
    if (tier === 4 || (tier === 5 && s.index % 3 === 0)) {
      x = s.u * w + 50 * Math.sin(t * tau); y = (t * 1.6 - s.speed * .6) * h;
    } else if (tier === 1) {
      x += (t - .5) * 240; y += (s.u - .5) * 135;
    } else {
      const radius = tier === 5 ? Math.max(w, h) : tier * 95;
      x += Math.cos(s.angle) * distance * radius;
      y += Math.sin(s.angle) * distance * radius + 145 * t * t;
    }
    ctx.save();
    ctx.translate(x, y); ctx.rotate(s.angle + t * 5);
    const r = (3 + 7 * s.speed) * Math.sin(Math.PI * t) ** .5;
    ctx.fillStyle = s.color;
    if (tier === 3 && s.index % 2) {
      ctx.fillStyle = '#ffbf38'; ctx.fillRect(-2, -r, 4, r * 2.6);
    } else {
      ctx.beginPath();
      const star = tier === 1 || tier === 4;
      for (let i = 0; i < 8; i++) {
        const a = i * tau / 8, len = i % 2 ? (star ? .23 : .7) * r : r;
        ctx.lineTo(Math.cos(a) * len * .78, Math.sin(a) * len * 1.35);
      }
      ctx.closePath(); ctx.fill(); ctx.strokeStyle = '#ffffffaa'; ctx.stroke();
    }
    ctx.restore();
  }

  function playGemCelebration(canvas, tier, delta, {reduced = false, origin, onEnd = () => {}} = {}) {
    const duration = reduced ? 650 : [0, 1200, 1800, 2400, 3200, 4000][tier];
    const banner = !reduced && tier === 5 ? `✦ 虹彩盛典 · 宝石 +${format(delta)} ✦` : '';
    const ctx = !reduced && tier > 0 && canvas.getContext('2d');
    const start = performance.now(), rect = origin?.getBoundingClientRect();
    let frame, ended = false;
    const w = window.innerWidth, h = window.innerHeight;
    const x = tier >= 4 || !rect ? w / 2 : rect.left + rect.width / 2;
    const y = tier >= 4 || !rect ? h / 2 : rect.top + rect.height / 2;
    const particles = [];
    if (ctx) {
      canvas.width = w; canvas.height = h;
      const colors = ['#80e9bd', '#ffdc8c', '#ac93ff', '#6fdfff'];
      for (let i = 0; i < [0, 26, 65, 110, 180, 300][tier]; i++) {
        particles.push({index:i, angle:Math.random()*tau, speed:.25 + .75*Math.random(),
          u:Math.random(), delay:Math.random()*.32,
          color:tier >= 4 ? `hsl(${i*47},95%,73%)` : colors[i % (tier === 1 ? 2 : 4)]});
      }
    }
    function cancel() {
      if (ended) return;
      ended = true;
      window.removeEventListener('click', cancel, true);
      cancelAnimationFrame(frame);
      if (ctx) canvas.width = canvas.height = 0;
      onEnd();
    }
    function draw(now) {
      const p = clamp((now - start) / duration);
      if (!duration || p >= 1) return cancel();
      if (ctx) {
        ctx.clearRect(0, 0, w, h);
        ctx.globalAlpha = Math.min(1, p * 10, (1 - p) * 4);
        lights(ctx, tier, p, w, h, x, y);
        for (const s of particles) particle(ctx, tier, p, w, h, x, y, s);
      }
      frame = requestAnimationFrame(draw);
    }
    window.addEventListener('click', cancel, true);
    frame = requestAnimationFrame(draw);
    return {cancel, banner};
  }
  return {animateSlots, playGemCelebration};
})();
