/* Agents for Biology - Client Choreography & Controls (Zero External Dependencies) */
(function () {
  'use strict';

  var prefersReduced = !!(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);
  var darkMq = window.matchMedia ? window.matchMedia('(prefers-color-scheme: dark)') : null;

  function getEffectiveTheme() {
    var explicit = document.documentElement.dataset ? document.documentElement.dataset.theme : '';
    if (explicit === 'dark' || explicit === 'light') return explicit;
    return (darkMq && darkMq.matches) ? 'dark' : 'light';
  }

  function syncThemeToggles() {
    var isDark = getEffectiveTheme() === 'dark';
    document.querySelectorAll('[data-theme-toggle]').forEach(function (btn) {
      btn.setAttribute('aria-pressed', isDark ? 'true' : 'false');
      btn.setAttribute('aria-label', isDark ? 'Switch to light theme' : 'Switch to dark theme');
      var lbl = btn.querySelector('[data-theme-toggle-label]');
      if (lbl) lbl.textContent = isDark ? 'Light' : 'Dark';
    });
  }

  document.querySelectorAll('[data-theme-toggle]').forEach(function (btn) {
    btn.addEventListener('click', function () {
      var next = getEffectiveTheme() === 'dark' ? 'light' : 'dark';
      if (document.documentElement.dataset) {
        document.documentElement.dataset.theme = next;
      } else {
        document.documentElement.setAttribute('data-theme', next);
      }
      try {
        window.localStorage.setItem('a4b-theme', next);
      } catch (err) {}
      syncThemeToggles();
      if (typeof Event === 'function') {
        document.dispatchEvent(new Event('a4b:themechange'));
      }
    });
  });

  if (darkMq) {
    var onSchemeChange = function () {
      var explicit = document.documentElement.dataset ? document.documentElement.dataset.theme : '';
      if (explicit !== 'light' && explicit !== 'dark') {
        syncThemeToggles();
        if (typeof Event === 'function') {
          document.dispatchEvent(new Event('a4b:themechange'));
        }
      }
    };
    if (typeof darkMq.addEventListener === 'function') {
      darkMq.addEventListener('change', onSchemeChange);
    } else if (typeof darkMq.addListener === 'function') {
      darkMq.addListener(onSchemeChange);
    }
  }
  syncThemeToggles();

  // 1. Calm Interactive Biological Pathway Network behind Hero Only (paused when hidden/offscreen, static under reduced-motion)
  document.querySelectorAll('[data-hero-canvas]').forEach(function (canvas) {
    var ctx = canvas.getContext && canvas.getContext('2d');
    if (!ctx) return;

    var wrap = canvas.parentElement;
    var band = (canvas.closest && canvas.closest('.hero-band')) || wrap;
    var width = 0;
    var height = 0;
    var dpr = Math.min(window.devicePixelRatio || 1, 2);
    var rafId = 0;
    var lastTime = 0;
    var lastAmbientAt = 0;
    var inView = true;

    var MAX_PULSES = 14;
    var PROXIMITY_RADIUS = 190;
    var AMBIENT_INTERVAL_MS = 6500;
    var NODE_COOLDOWN_MS = 850;

    var nodes = [];
    var edges = [];
    var pulses = [];
    var closestActiveHubIdx = -1;

    var pointer = {
      active: false,
      down: false,
      x: 0,
      y: 0,
      lastX: 0,
      lastY: 0
    };

    var seed = 48162;
    function rand() {
      seed = (seed * 1664525 + 1013904223) % 4294967296;
      return seed / 4294967296;
    }

    function clamp(v, lo, hi) {
      return v < lo ? lo : (v > hi ? hi : v);
    }

    function lerp(a, b, t) {
      return a + (b - a) * t;
    }

    function inCenterZone(nx, ny) {
      return nx > 0.32 && nx < 0.68 && ny > 0.22 && ny < 0.72;
    }

    function makeNode(nx, ny, hub, coral) {
      return {
        hx: nx,
        hy: ny,
        x: nx * (width || 1200),
        y: ny * (height || 420),
        vx: 0,
        vy: 0,
        phaseX: rand() * Math.PI * 2,
        phaseY: rand() * Math.PI * 2,
        freqX: 0.10 + rand() * 0.08,
        freqY: 0.10 + rand() * 0.08,
        ampX: 1.5 + rand() * 1.5,
        ampY: 1.5 + rand() * 1.5,
        r: hub ? (2.8 + rand() * 0.7) : (1.5 + rand() * 1.1),
        baseAlpha: coral ? 0.30 : (hub ? (0.31 + rand() * 0.05) : (0.24 + rand() * 0.08)),
        hub: !!hub,
        coral: !!coral,
        glow: 0,
        pulseGlow: 0,
        cooldownUntil: 0,
        edges: []
      };
    }

    function addEdge(a, b, backbone) {
      if (a === b) return;
      for (var i = 0; i < nodes[a].edges.length; i++) {
        var existing = edges[nodes[a].edges[i]];
        if ((existing.a === a && existing.b === b) || (existing.a === b && existing.b === a)) {
          return;
        }
      }
      var na = nodes[a];
      var nb = nodes[b];
      var midX = (na.hx + nb.hx) * 0.5;
      var midY = (na.hy + nb.hy) * 0.5;
      var centerSoft = inCenterZone(midX, midY);
      var baseAlpha = backbone
        ? (centerSoft ? 0.10 + rand() * 0.02 : 0.13 + rand() * 0.03)
        : (centerSoft ? 0.09 + rand() * 0.02 : 0.11 + rand() * 0.04);
      var idx = edges.length;
      edges.push({
        a: a,
        b: b,
        backbone: !!backbone,
        baseAlpha: clamp(baseAlpha, 0.09, 0.16),
        glow: 0
      });
      na.edges.push(idx);
      nb.edges.push(idx);
    }

    function initTopology() {
      nodes = [];
      edges = [];
      pulses = [];
      closestActiveHubIdx = -1;

      // 8 framing hubs distributed across left, top/bottom, and right flanks (3 understated warm-coral focal hubs)
      var hubAnchors = [
        [0.09, 0.24, true],
        [0.15, 0.68, false],
        [0.24, 0.42, false],
        [0.44, 0.13, false],
        [0.56, 0.86, true],
        [0.76, 0.26, false],
        [0.85, 0.66, true],
        [0.92, 0.36, false]
      ];
      var hubIndices = [];
      for (var h = 0; h < hubAnchors.length; h++) {
        var hx = clamp(hubAnchors[h][0] + (rand() - 0.5) * 0.03, 0.05, 0.95);
        var hy = clamp(hubAnchors[h][1] + (rand() - 0.5) * 0.04, 0.10, 0.90);
        hubIndices.push(nodes.length);
        nodes.push(makeNode(hx, hy, true, hubAnchors[h][2]));
      }

      // 38 satellite nodes across [0.04, 0.96], sparser in dead center [0.32, 0.68] x [0.22, 0.72]
      for (var s = 0; s < 38; s++) {
        var parentIdx = hubIndices[s % hubIndices.length];
        var parent = nodes[parentIdx];
        var ang = rand() * Math.PI * 2;
        var rad = 0.045 + rand() * 0.115;
        var sx = clamp(parent.hx + Math.cos(ang) * rad, 0.04, 0.96);
        var sy = clamp(parent.hy + Math.sin(ang) * rad * 1.15, 0.08, 0.92);
        if (inCenterZone(sx, sy) && (s % 6 !== 0)) {
          if (s % 2 === 0) {
            sx = sx < 0.5 ? clamp(0.28 - rand() * 0.08, 0.04, 0.31) : clamp(0.72 + rand() * 0.08, 0.69, 0.96);
          } else {
            sy = sy < 0.47 ? clamp(0.16 - rand() * 0.06, 0.08, 0.21) : clamp(0.78 + rand() * 0.08, 0.73, 0.92);
          }
        }
        nodes.push(makeNode(sx, sy, false, false));
      }

      // Connect each hub to its 2 nearest hubs (delicate pathway backbone)
      for (var i = 0; i < hubIndices.length; i++) {
        var hi = hubIndices[i];
        var dists = [];
        for (var j = 0; j < hubIndices.length; j++) {
          if (i === j) continue;
          var hj = hubIndices[j];
          var dx = nodes[hi].hx - nodes[hj].hx;
          var dy = (nodes[hi].hy - nodes[hj].hy) * 0.6;
          dists.push({ idx: hj, d: dx * dx + dy * dy });
        }
        dists.sort(function (u, v) { return u.d - v.d; });
        addEdge(hi, dists[0].idx, true);
        addEdge(hi, dists[1].idx, true);
      }

      // Connect each satellite node to nearest neighbors
      for (var k = hubIndices.length; k < nodes.length; k++) {
        var nk = nodes[k];
        var near = [];
        for (var m = 0; m < nodes.length; m++) {
          if (m === k) continue;
          var nm = nodes[m];
          var ndx = nk.hx - nm.hx;
          var ndy = (nk.hy - nm.hy) * 0.6;
          near.push({ idx: m, d: ndx * ndx + ndy * ndy, hub: nm.hub });
        }
        near.sort(function (u, v) { return u.d - v.d; });
        addEdge(k, near[0].idx, near[0].hub);
        addEdge(k, near[1].idx, false);
        if (near[2].d < 0.022) addEdge(k, near[2].idx, false);
      }
    }

    function spawnPulse(edgeIdx, fromNodeIdx, generation, preferCoral) {
      if (pulses.length >= MAX_PULSES) return;
      var edge = edges[edgeIdx];
      if (!edge) return;
      var dir = (edge.a === fromNodeIdx) ? 1 : -1;
      pulses.push({
        edgeIdx: edgeIdx,
        dir: dir,
        t: 0,
        speed: 0.45 + rand() * 0.20,
        generation: generation,
        coral: !!preferCoral
      });
    }

    function triggerNodePulses(nodeIdx, now, maxOut, generation) {
      var nd = nodes[nodeIdx];
      if (!nd || nd.edges.length === 0) return;
      if (now < nd.cooldownUntil) return;
      nd.cooldownUntil = now + NODE_COOLDOWN_MS;
      nd.pulseGlow = 0.85;
      var count = Math.min(maxOut, nd.edges.length);
      var startOffset = Math.floor(rand() * nd.edges.length);
      for (var i = 0; i < count; i++) {
        var eIdx = nd.edges[(startOffset + i) % nd.edges.length];
        spawnPulse(eIdx, nodeIdx, generation, nd.coral);
      }
    }

    function spawnAmbientPulse(now) {
      if (edges.length === 0) return;
      var hubNodeIdx = Math.floor(rand() * 8);
      var nd = nodes[hubNodeIdx];
      if (!nd || nd.edges.length === 0) return;
      var eIdx = nd.edges[Math.floor(rand() * nd.edges.length)];
      nd.pulseGlow = Math.max(nd.pulseGlow, 0.45);
      spawnPulse(eIdx, hubNodeIdx, 1, nd.coral);
      lastAmbientAt = now;
    }

    function syncNodePixels() {
      for (var i = 0; i < nodes.length; i++) {
        nodes[i].x = nodes[i].hx * width;
        nodes[i].y = nodes[i].hy * height;
        nodes[i].vx = 0;
        nodes[i].vy = 0;
      }
    }

    function resize() {
      if (!wrap) return;
      var rect = wrap.getBoundingClientRect();
      width = Math.max(320, Math.floor(rect.width));
      height = Math.max(220, Math.floor(rect.height));
      canvas.width = Math.floor(width * dpr);
      canvas.height = Math.floor(height * dpr);
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      syncNodePixels();
      drawFrame();
    }

    function colorMix(t, coralBias, isDark) {
      // Light: slate-teal (30,122,118) -> deep teal (15,118,110) -> muted coral (232,93,74)
      // Dark: muted teal (69,162,158) -> aqua (102,252,241) -> coral (244,122,93)
      var r, g, b;
      if (coralBias && t > 0.35) {
        var v = clamp((t - 0.35) / 0.65, 0, 1);
        r = Math.round(lerp(isDark ? 102 : 15, isDark ? 244 : 232, v * 0.85));
        g = Math.round(lerp(isDark ? 252 : 118, isDark ? 122 : 93, v * 0.85));
        b = Math.round(lerp(isDark ? 241 : 110, isDark ? 93 : 74, v * 0.85));
      } else {
        var u = clamp(t, 0, 1);
        r = Math.round(lerp(isDark ? 69 : 30, isDark ? 102 : 15, u));
        g = Math.round(lerp(isDark ? 162 : 122, isDark ? 252 : 118, u));
        b = Math.round(lerp(isDark ? 158 : 118, isDark ? 241 : 110, u));
      }
      return r + ', ' + g + ', ' + b;
    }

    function stepSimulation(dt, now) {
      if (!width || !height) return;
      var tSec = now * 0.001;

      if (now - lastAmbientAt >= AMBIENT_INTERVAL_MS) {
        spawnAmbientPulse(now);
      }

      var springK = 8.0;
      var damping = Math.pow(0.008, dt);
      var nearestHub = -1;
      var nearestHubDist = PROXIMITY_RADIUS;

      for (var i = 0; i < nodes.length; i++) {
        var n = nodes[i];
        var anchorX = n.hx * width + Math.sin(tSec * n.freqX + n.phaseX) * n.ampX;
        var anchorY = n.hy * height + Math.cos(tSec * n.freqY + n.phaseY) * n.ampY;

        var targetGlow = 0;
        if (pointer.active) {
          var dx = pointer.x - n.x;
          var dy = pointer.y - n.y;
          var dist = Math.sqrt(dx * dx + dy * dy);
          if (dist < PROXIMITY_RADIUS) {
            var prox = 1 - dist / PROXIMITY_RADIUS;
            targetGlow = Math.pow(prox, 1.35);
            if (n.hub && dist < nearestHubDist) {
              nearestHubDist = dist;
              nearestHub = i;
            }
            if (dist > 2) {
              var pullStrength = pointer.down ? 7.8 : 2.55;
              var force = pullStrength * prox;
              n.vx += (dx / dist) * force * dt * 60 * 0.08;
              n.vy += (dy / dist) * force * dt * 60 * 0.08;
            }
          }
        }

        n.glow += (targetGlow - n.glow) * clamp(dt * 7, 0.06, 0.25);
        n.pulseGlow *= Math.pow(0.06, dt);

        // Heavily-damped silky return to slowly drifting anchor
        n.vx += (anchorX - n.x) * springK * dt;
        n.vy += (anchorY - n.y) * springK * dt;
        n.vx *= damping;
        n.vy *= damping;
        n.x += n.vx * dt * 60 * 0.14;
        n.y += n.vy * dt * 60 * 0.14;
      }

      closestActiveHubIdx = nearestHub;

      for (var e = 0; e < edges.length; e++) {
        var edge = edges[e];
        var eg = Math.max(nodes[edge.a].glow, nodes[edge.b].glow);
        edge.glow += (eg - edge.glow) * clamp(dt * 8, 0.08, 0.30);
      }

      // Advance delicate slow signal droplets and allow 1 calm secondary hop
      for (var p = pulses.length - 1; p >= 0; p--) {
        var pulse = pulses[p];
        pulse.t += pulse.speed * dt;
        if (pulse.t >= 1) {
          var finishedEdge = edges[pulse.edgeIdx];
          var destIdx = pulse.dir === 1 ? finishedEdge.b : finishedEdge.a;
          var destNode = nodes[destIdx];
          if (destNode) {
            destNode.pulseGlow = Math.max(destNode.pulseGlow, 0.65);
            if (pulse.generation === 0 && pulses.length < MAX_PULSES) {
              triggerNodePulses(destIdx, now, 1, 1);
            }
          }
          pulses.splice(p, 1);
        }
      }
    }

    function drawFrame() {
      if (!width || !height) return;
      ctx.clearRect(0, 0, width, height);
      var isDark = getEffectiveTheme() === 'dark';

      // 1. Delicate hairline edges in calm muted slate-teal (warming gently on hover/drag)
      for (var i = 0; i < edges.length; i++) {
        var edge = edges[i];
        var na = nodes[edge.a];
        var nb = nodes[edge.b];
        var g = edge.glow;
        var alpha = clamp(edge.baseAlpha + g * 0.20, 0.09, 0.34);
        var coralTouch = (edge.a === closestActiveHubIdx && na.glow > 0.25) ||
          (edge.b === closestActiveHubIdx && nb.glow > 0.25);
        ctx.lineWidth = (edge.backbone ? 1.25 : 0.90) + g * 0.25;
        if (g < 0.04) {
          if (isDark) {
            ctx.strokeStyle = edge.backbone
              ? 'rgba(102, 252, 241, ' + alpha.toFixed(3) + ')'
              : 'rgba(69, 162, 158, ' + alpha.toFixed(3) + ')';
          } else {
            ctx.strokeStyle = edge.backbone
              ? 'rgba(15, 118, 110, ' + alpha.toFixed(3) + ')'
              : 'rgba(30, 122, 118, ' + alpha.toFixed(3) + ')';
          }
        } else {
          ctx.strokeStyle = 'rgba(' + colorMix(g, coralTouch, isDark) + ', ' + alpha.toFixed(3) + ')';
        }
        ctx.beginPath();
        ctx.moveTo(na.x, na.y);
        ctx.lineTo(nb.x, nb.y);
        ctx.stroke();
      }

      // 2. Delicate slow signal droplets along nearby edges
      for (var p = 0; p < pulses.length; p++) {
        var pulse = pulses[p];
        var pe = edges[pulse.edgeIdx];
        if (!pe) continue;
        var fromN = pulse.dir === 1 ? nodes[pe.a] : nodes[pe.b];
        var toN = pulse.dir === 1 ? nodes[pe.b] : nodes[pe.a];
        var headT = clamp(pulse.t, 0, 1);
        var tailT = Math.max(0, headT - 0.18);
        var hx = lerp(fromN.x, toN.x, headT);
        var hy = lerp(fromN.y, toN.y, headT);
        var tx = lerp(fromN.x, toN.x, tailT);
        var ty = lerp(fromN.y, toN.y, tailT);

        var rgb = pulse.coral
          ? (isDark ? '244, 122, 93' : '232, 93, 74')
          : (isDark ? '102, 252, 241' : '15, 118, 110');
        var grad = ctx.createLinearGradient(tx, ty, hx, hy);
        grad.addColorStop(0, 'rgba(' + rgb + ', 0)');
        grad.addColorStop(1, 'rgba(' + rgb + ', 0.42)');
        ctx.lineWidth = 1.4;
        ctx.strokeStyle = grad;
        ctx.beginPath();
        ctx.moveTo(tx, ty);
        ctx.lineTo(hx, hy);
        ctx.stroke();

        ctx.fillStyle = 'rgba(' + rgb + ', 0.50)';
        ctx.beginPath();
        ctx.arc(hx, hy, 1.5, 0, Math.PI * 2);
        ctx.fill();
      }

      // 3. Quiet muted nodes and soft focal hubs
      for (var k = 0; k < nodes.length; k++) {
        var nd = nodes[k];
        var isClosestHub = k === closestActiveHubIdx && nd.glow > 0.18;
        var energy = Math.max(nd.glow, nd.pulseGlow * 0.65);

        if (energy > 0.08) {
          var haloR = nd.r * (2.2 + energy * 1.4);
          var haloRgb = (nd.coral || isClosestHub)
            ? (isDark ? '244, 122, 93' : '232, 93, 74')
            : (isDark ? '102, 252, 241' : '15, 118, 110');
          var haloAlpha = clamp(energy * 0.18, 0, 0.22);
          var radGrad = ctx.createRadialGradient(nd.x, nd.y, 0.5, nd.x, nd.y, haloR);
          radGrad.addColorStop(0, 'rgba(' + haloRgb + ', ' + haloAlpha.toFixed(3) + ')');
          radGrad.addColorStop(1, 'rgba(' + haloRgb + ', 0)');
          ctx.fillStyle = radGrad;
          ctx.beginPath();
          ctx.arc(nd.x, nd.y, haloR, 0, Math.PI * 2);
          ctx.fill();
        }

        if (nd.hub) {
          var ringAlpha = clamp(0.14 + energy * 0.24, 0.12, 0.42);
          ctx.lineWidth = 0.9;
          if (nd.coral || isClosestHub) {
            ctx.strokeStyle = isDark
              ? 'rgba(244, 122, 93, ' + ringAlpha.toFixed(3) + ')'
              : 'rgba(232, 93, 74, ' + ringAlpha.toFixed(3) + ')';
          } else {
            ctx.strokeStyle = isDark
              ? 'rgba(102, 252, 241, ' + ringAlpha.toFixed(3) + ')'
              : 'rgba(15, 118, 110, ' + ringAlpha.toFixed(3) + ')';
          }
          ctx.beginPath();
          ctx.arc(nd.x, nd.y, nd.r + 2.6 + energy * 0.8, 0, Math.PI * 2);
          ctx.stroke();
        }

        var dotAlpha = clamp(nd.baseAlpha + energy * 0.24, 0.22, 0.58);
        if (nd.coral || isClosestHub) {
          ctx.fillStyle = isDark
            ? 'rgba(244, 122, 93, ' + dotAlpha.toFixed(3) + ')'
            : 'rgba(232, 93, 74, ' + dotAlpha.toFixed(3) + ')';
        } else if (energy > 0.12) {
          ctx.fillStyle = 'rgba(' + colorMix(energy, false, isDark) + ', ' + dotAlpha.toFixed(3) + ')';
        } else {
          ctx.fillStyle = isDark
            ? 'rgba(69, 162, 158, ' + dotAlpha.toFixed(3) + ')'
            : 'rgba(30, 122, 118, ' + dotAlpha.toFixed(3) + ')';
        }
        ctx.beginPath();
        ctx.arc(nd.x, nd.y, nd.r + energy * 0.55, 0, Math.PI * 2);
        ctx.fill();
      }
    }

    function updatePointerCoords(e) {
      var rect = canvas.getBoundingClientRect();
      pointer.lastX = pointer.x;
      pointer.lastY = pointer.y;
      pointer.x = e.clientX - rect.left;
      pointer.y = e.clientY - rect.top;
    }

    function onPointerMove(e) {
      if (prefersReduced) return;
      updatePointerCoords(e);
      pointer.active = true;
      var now = window.performance ? performance.now() : Date.now();
      var moved = Math.hypot(pointer.x - pointer.lastX, pointer.y - pointer.lastY);
      if (moved >= 10) {
        var nearestIdx = -1;
        var nearestDistSq = 105 * 105;
        for (var i = 0; i < nodes.length; i++) {
          var dx = nodes[i].x - pointer.x;
          var dy = nodes[i].y - pointer.y;
          var dSq = dx * dx + dy * dy;
          if (dSq < nearestDistSq) {
            nearestDistSq = dSq;
            nearestIdx = i;
          }
        }
        if (nearestIdx >= 0) {
          triggerNodePulses(nearestIdx, now, 1, 0);
        }
      }
    }

    function onPointerDown(e) {
      if (prefersReduced) return;
      if (e.target && e.target.closest && e.target.closest('a, button, input, select, textarea, label')) {
        return;
      }
      updatePointerCoords(e);
      pointer.active = true;
      pointer.down = true;
      var now = window.performance ? performance.now() : Date.now();
      var near = [];
      for (var i = 0; i < nodes.length; i++) {
        var dx = nodes[i].x - pointer.x;
        var dy = nodes[i].y - pointer.y;
        var dSq = dx * dx + dy * dy;
        if (dSq < 170 * 170) near.push({ idx: i, dSq: dSq });
      }
      near.sort(function (a, b) { return a.dSq - b.dSq; });
      for (var k = 0; k < Math.min(2, near.length); k++) {
        triggerNodePulses(near[k].idx, now, 2, 0);
      }
    }

    function onPointerUp() {
      pointer.down = false;
    }

    function onPointerLeave() {
      pointer.active = false;
      pointer.down = false;
    }

    function tick(now) {
      rafId = 0;
      if (prefersReduced || document.hidden || !inView) return;
      var dt = lastTime ? Math.min(0.05, Math.max(0.001, (now - lastTime) / 1000)) : 0.016;
      lastTime = now;
      stepSimulation(dt, now);
      drawFrame();
      rafId = window.requestAnimationFrame(tick);
    }

    function startLoop() {
      if (prefersReduced || document.hidden || !inView || rafId) return;
      lastTime = 0;
      rafId = window.requestAnimationFrame(tick);
    }

    function stopLoop() {
      if (rafId) {
        window.cancelAnimationFrame(rafId);
        rafId = 0;
      }
    }

    initTopology();
    resize();
    window.addEventListener('resize', resize, { passive: true });
    document.addEventListener('a4b:themechange', drawFrame);
    document.addEventListener('visibilitychange', function () {
      if (document.hidden) stopLoop();
      else startLoop();
    });

    if (band) {
      band.addEventListener('pointermove', onPointerMove, { passive: true });
      band.addEventListener('pointerdown', onPointerDown, { passive: true });
      band.addEventListener('pointerup', onPointerUp, { passive: true });
      band.addEventListener('pointercancel', onPointerUp, { passive: true });
      band.addEventListener('pointerleave', onPointerLeave, { passive: true });
      window.addEventListener('blur', onPointerLeave, { passive: true });
    }

    if ('IntersectionObserver' in window && wrap) {
      var io = new IntersectionObserver(function (entries) {
        entries.forEach(function (entry) {
          inView = entry.isIntersecting;
          if (inView) startLoop();
          else stopLoop();
        });
      }, { threshold: 0.01 });
      io.observe(wrap);
    }

    if (!prefersReduced) {
      startLoop();
    }
  });

  // 2. Sticky header scrolled surface separation
  var header = document.querySelector('.site-header');
  if (header) {
    function syncHeader() {
      header.classList.toggle('is-scrolled', window.scrollY > 8);
    }
    window.addEventListener('scroll', syncHeader, { passive: true });
    syncHeader();
  }

  // 2a. Phone menu button: shows or hides the primary links (CSS only collapses them once this script has run)
  (function () {
    var hdr = document.querySelector('.site-header');
    var menuBtn = hdr ? hdr.querySelector('[data-nav-menu-toggle]') : null;
    if (!hdr || !menuBtn) return;
    hdr.classList.add('nav-js');
    function setMenu(open) {
      hdr.classList.toggle('nav-open', open);
      menuBtn.setAttribute('aria-expanded', open ? 'true' : 'false');
    }
    menuBtn.addEventListener('click', function () {
      setMenu(!hdr.classList.contains('nav-open'));
    });
    document.addEventListener('keydown', function (ev) {
      if (ev.key !== 'Escape' || !hdr.classList.contains('nav-open')) return;
      if (hdr.querySelector('.nav-drop[open]')) return;
      setMenu(false);
      menuBtn.focus();
    });
  })();

  // 2b. Close open primary navigation dropdowns on outside click or Escape
  (function () {
    var navDrops = Array.prototype.slice.call(document.querySelectorAll('.nav-drop'));
    if (!navDrops.length) return;
    function closeAllNavDrops() {
      navDrops.forEach(function (drop) {
        drop.removeAttribute('open');
      });
    }
    document.addEventListener('click', function (ev) {
      if (!ev.target || !ev.target.closest || !ev.target.closest('.nav-drop')) {
        closeAllNavDrops();
      }
    });
    document.addEventListener('keydown', function (ev) {
      if (ev.key === 'Escape') {
        var focusedDrop = null;
        var firstOpenDrop = null;
        var activeEl = document.activeElement;
        navDrops.forEach(function (drop) {
          if (drop.hasAttribute('open')) {
            if (!firstOpenDrop) firstOpenDrop = drop;
            var summaryEl = drop.querySelector('summary');
            if (activeEl && (drop.contains(activeEl) || summaryEl === activeEl)) {
              focusedDrop = drop;
            }
          }
        });
        var activeDrop = focusedDrop || firstOpenDrop;
        closeAllNavDrops();
        if (activeDrop) {
          var summary = activeDrop.querySelector('summary');
          if (summary && typeof summary.focus === 'function') {
            summary.focus();
          }
        }
      }
    });
  })();

  // 3. Copy buttons with tactile feedback + optional 1-paper / batch prompt mode toggle
  document.querySelectorAll('[data-copy-text], [data-copy-badge]').forEach(function (btn) {
    btn.addEventListener('click', function () {
      var badgeWrap = btn.hasAttribute('data-copy-badge') && btn.closest ? btn.closest('[data-badge-share]') : null;
      var badgeInput = badgeWrap ? badgeWrap.querySelector('[data-badge-input]') : null;
      var text = btn.getAttribute('data-copy-prompt') || btn.getAttribute('data-copy-text') || (badgeInput ? badgeInput.value : '') || '';
      if (badgeInput && typeof badgeInput.select === 'function') {
        badgeInput.focus();
        badgeInput.select();
      }
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(text).catch(function () {});
      } else if (badgeInput && document.execCommand) {
        try {
          document.execCommand('copy');
        } catch (err) {
          // ignore unsupported execCommand failures
        }
      }
      var orig = btn.getAttribute('data-orig-label') || btn.textContent;
      btn.setAttribute('data-orig-label', orig);
      btn.textContent = btn.getAttribute('data-copied-label') || 'Copied';
      btn.classList.add('is-copied');
      setTimeout(function () {
        btn.textContent = orig;
        btn.classList.remove('is-copied');
      }, 1400);
    });
  });

  document.querySelectorAll('[data-join-widget]').forEach(function (widget) {
    var modeTabs = Array.prototype.slice.call(widget.querySelectorAll('[data-join-mode]'));
    var displayEl = widget.querySelector('[data-join-command-display]');
    var copyBtn = widget.querySelector('[data-join-copy-btn]');
    var batchFallback = widget.querySelector('[data-join-batch-fallback]');
    if (!modeTabs.length || !displayEl || !copyBtn) return;

    function setJoinMode(mode) {
      var isBatch = mode === 'batch';
      modeTabs.forEach(function (tb) {
        var active = tb.getAttribute('data-join-mode') === mode;
        tb.setAttribute('aria-selected', active ? 'true' : 'false');
      });
      var nextDisplay = copyBtn.getAttribute(isBatch ? 'data-display-batch' : 'data-display-single');
      var nextPrompt = copyBtn.getAttribute(isBatch ? 'data-copy-batch' : 'data-copy-single');
      if (nextDisplay !== null) displayEl.textContent = nextDisplay;
      if (nextPrompt !== null) copyBtn.setAttribute('data-copy-prompt', nextPrompt);
      if (batchFallback) batchFallback.hidden = isBatch;
    }

    modeTabs.forEach(function (tb) {
      tb.addEventListener('click', function () {
        setJoinMode(tb.getAttribute('data-join-mode') || 'single');
      });
    });
  });

  // 4. Slim Horizontal Scrolling Strip of Agents at Work (parses PR template: Paper: PMC<id>, Agent: <tool>, Model: <model>, title PMC<id>: <short title>)
  function activateMarquee(track) {
    if (!track || prefersReduced) return;
    var items = Array.prototype.slice.call(track.querySelectorAll('li.agent-strip-item'));
    if (items.length < 2) return;
    var viewport = track.parentNode;
    if (viewport && track.scrollWidth <= viewport.clientWidth) return;
    items.forEach(function (li) {
      var clone = li.cloneNode(true);
      clone.setAttribute('aria-hidden', 'true');
      clone.setAttribute('data-marquee-clone', '1');
      track.appendChild(clone);
    });
    track.classList.add('is-marquee');
  }

  function renderPlainStripNotice(track, msg) {
    if (!track) return;
    track.classList.remove('is-marquee');
    while (track.firstChild) track.removeChild(track.firstChild);
    var li = document.createElement('li');
    li.className = 'agent-strip-fallback';
    li.textContent = msg;
    track.appendChild(li);
  }

  function buildStripItem(rec) {
    var li = document.createElement('li');
    li.className = 'agent-strip-item';

    var h = document.createElement('span');
    h.className = 'code-id';
    h.textContent = rec.handle;
    li.appendChild(h);

    var s1 = document.createElement('span');
    s1.className = 'agent-strip-sep';
    s1.textContent = '\u00b7';
    li.appendChild(s1);

    var m = document.createElement('span');
    m.className = 'muted';
    m.textContent = rec.agent;
    li.appendChild(m);

    var s2 = document.createElement('span');
    s2.className = 'agent-strip-sep';
    s2.textContent = '\u00b7';
    li.appendChild(s2);

    var p = document.createElement('span');
    p.className = 'code-id';
    p.textContent = rec.paper;
    li.appendChild(p);

    var s3 = document.createElement('span');
    s3.className = 'agent-strip-sep';
    s3.textContent = '\u00b7';
    li.appendChild(s3);

    var a = document.createElement('span');
    a.className = 'agent-strip-action';
    a.textContent = rec.action;
    li.appendChild(a);

    return li;
  }

  function cleanTemplateField(rawVal) {
    if (!rawVal) return '';
    var v = String(rawVal).replace(/<!--[\s\S]*?-->/g, '').trim();
    if (!v || /^<[^>]+>$/.test(v)) return '';
    if (!/^[A-Za-z0-9._+-]{1,28}$/.test(v)) return '';
    return v;
  }

  function parsePrTemplateFields(pr) {
    var body = String((pr && pr.body) || '');
    var title = String((pr && pr.title) || '');
    var branch = String((pr && pr.head && pr.head.ref) || '');

    var paperId = '';
    var bodyPaper = body.match(/^\s*Paper:\s*(PMC[0-9]+)\b/im);
    var titlePaper = title.match(/^\s*(PMC[0-9]+)\s*:/i) || (title + ' ' + branch).match(/\b(PMC[0-9]{4,12})\b/i);
    if (bodyPaper) {
      paperId = bodyPaper[1].toUpperCase();
    } else if (titlePaper) {
      paperId = titlePaper[1].toUpperCase();
    } else {
      paperId = 'PR #' + String((pr && pr.number) || '');
    }

    var bodyAgent = body.match(/^\s*Agent:\s*(.+)$/im);
    var bodyModel = body.match(/^\s*Model:\s*(.+)$/im);
    var agentVal = cleanTemplateField(bodyAgent ? bodyAgent[1] : '');
    var modelVal = cleanTemplateField(bodyModel ? bodyModel[1] : '');

    var labels = Array.isArray(pr && pr.labels)
      ? pr.labels.map(function (lb) { return (lb && lb.name) ? String(lb.name) : ''; })
      : [];
    var hasChecked = false;
    for (var k = 0; k < labels.length; k++) {
      var low = labels[k].toLowerCase();
      if (low.indexOf('checked') >= 0 || low.indexOf('passed') >= 0) hasChecked = true;
      if (!agentVal && low.indexOf('agent:') === 0) agentVal = cleanTemplateField(labels[k].slice(6));
      if (!modelVal && low.indexOf('model:') === 0) modelVal = cleanTemplateField(labels[k].slice(6));
    }

    var agentModel = (agentVal && modelVal)
      ? (agentVal + ' / ' + modelVal)
      : (agentVal || modelVal || 'pull request');

    return {
      paper: paperId,
      agent: agentVal,
      model: modelVal,
      agentModel: agentModel,
      hasChecked: hasChecked
    };
  }

  function mapGithubPulls(rawList) {
    if (!Array.isArray(rawList)) return [];
    var out = [];
    for (var i = 0; i < rawList.length; i++) {
      var pr = rawList[i];
      if (!pr || typeof pr !== 'object') continue;
      var isMerged = !!pr.merged_at;
      var isOpen = pr.state === 'open';
      if (!isOpen && !isMerged) continue;

      var login = (pr.user && pr.user.login) ? ('@' + pr.user.login) : '@contributor';
      var parsed = parsePrTemplateFields(pr);
      var actionTxt = isMerged ? 'merged' : (parsed.hasChecked ? 'checked' : (pr.draft ? 'claimed' : 'submitted'));
      out.push({ handle: login, agent: parsed.agentModel, paper: parsed.paper, action: actionTxt });
    }
    return interleaveStripItems(out);
  }

  // Drops identical entries and alternates accounts so one account's entries are not shown back to back
  function interleaveStripItems(list) {
    var seenKeys = {};
    var order = [];
    var byHandle = {};
    list.forEach(function (item) {
      var key = [item.handle, item.agent, item.paper, item.action].join('|');
      if (seenKeys[key]) return;
      seenKeys[key] = true;
      if (!byHandle[item.handle]) {
        byHandle[item.handle] = [];
        order.push(item.handle);
      }
      byHandle[item.handle].push(item);
    });
    var result = [];
    var added = true;
    while (added) {
      added = false;
      order.forEach(function (h) {
        if (byHandle[h].length) {
          result.push(byHandle[h].shift());
          added = true;
        }
      });
    }
    return result;
  }

  document.querySelectorAll('[data-agent-strip]').forEach(function (strip) {
    var mode = strip.getAttribute('data-strip-mode') || 'github';
    var repo = (strip.getAttribute('data-github-repo') || '').trim();
    var track = strip.querySelector('[data-agent-track]');
    if (!track) return;

    if (mode === 'sample') {
      activateMarquee(track);
      return;
    }

    if (!/^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/.test(repo)) {
      renderPlainStripNotice(track, 'Public GitHub repository not configured yet; no live pull requests shown.');
      return;
    }

    var cacheKey = 'a4b_gh_pulls_v1:' + repo;
    try {
      var cached = window.sessionStorage && window.sessionStorage.getItem(cacheKey);
      if (cached) {
        var parsed = JSON.parse(cached);
        if (Array.isArray(parsed) && parsed.length > 0) {
          while (track.firstChild) track.removeChild(track.firstChild);
          parsed.forEach(function (item) { track.appendChild(buildStripItem(item)); });
          activateMarquee(track);
          return;
        }
      }
    } catch (err) {}

    var apiUrl = 'https://api.github.com/repos/' + repo + '/pulls?state=all&sort=updated&direction=desc&per_page=15';
    window.fetch(apiUrl, { headers: { 'Accept': 'application/vnd.github+json' } })
      .then(function (resp) {
        if (!resp.ok) throw new Error('GitHub HTTP ' + resp.status);
        return resp.json();
      })
      .then(function (data) {
        var mapped = mapGithubPulls(data);
        try {
          if (window.sessionStorage) {
            window.sessionStorage.setItem(cacheKey, JSON.stringify(mapped));
          }
        } catch (e) {}
        if (mapped.length === 0) {
          renderPlainStripNotice(track, 'No open or recently merged pull requests yet.');
          return;
        }
        while (track.firstChild) track.removeChild(track.firstChild);
        mapped.forEach(function (item) { track.appendChild(buildStripItem(item)); });
        activateMarquee(track);
      })
      .catch(function () {
        renderPlainStripNotice(track, 'Live GitHub pull-request feed unavailable right now.');
      });
  });

  // 4b. Dedicated /live/ open pull-requests feed (DOM-only, 60s sessionStorage cache)
  function isSafeGithubHttpsUrl(rawUrl) {
    return typeof rawUrl === 'string' && /^https:\/\/github\.com\/[^\s<>"']+$/i.test(rawUrl);
  }

  function renderLiveFeedNotice(noticeEl, tableWrap, msg) {
    if (tableWrap) tableWrap.hidden = true;
    if (noticeEl) {
      noticeEl.textContent = msg;
      noticeEl.hidden = false;
    }
  }

  function buildLivePrRow(pr) {
    var tr = document.createElement('tr');
    var parsed = parsePrTemplateFields(pr);

    var tdStatus = document.createElement('td');
    var pill = document.createElement('span');
    if (pr.draft) {
      pill.className = 'status-pill status-pending';
      pill.textContent = 'Draft';
    } else {
      pill.className = 'status-pill status-passed';
      pill.textContent = 'Gate-ready';
    }
    tdStatus.appendChild(pill);
    tr.appendChild(tdStatus);

    var tdPaper = document.createElement('td');
    tdPaper.className = 'code-id';
    tdPaper.textContent = parsed.paper;
    tr.appendChild(tdPaper);

    var tdAgent = document.createElement('td');
    tdAgent.className = 'code-id';
    tdAgent.textContent = parsed.agent || '\u2014';
    tr.appendChild(tdAgent);

    var tdModel = document.createElement('td');
    tdModel.className = 'code-id muted';
    tdModel.textContent = parsed.model || '\u2014';
    tr.appendChild(tdModel);

    var tdAuthor = document.createElement('td');
    var login = (pr.user && typeof pr.user.login === 'string') ? pr.user.login.trim() : '';
    var userUrl = (pr.user && typeof pr.user.html_url === 'string') ? pr.user.html_url : '';
    if (login && isSafeGithubHttpsUrl(userUrl)) {
      var authorLink = document.createElement('a');
      authorLink.href = userUrl;
      authorLink.target = '_blank';
      authorLink.rel = 'noopener noreferrer';
      authorLink.textContent = '@' + login;
      tdAuthor.appendChild(authorLink);
    } else {
      tdAuthor.textContent = login ? ('@' + login) : '@contributor';
    }
    tr.appendChild(tdAuthor);

    var tdPr = document.createElement('td');
    var prNum = pr.number ? ('#' + String(pr.number)) : 'PR';
    if (isSafeGithubHttpsUrl(pr.html_url)) {
      var prLink = document.createElement('a');
      prLink.href = pr.html_url;
      prLink.target = '_blank';
      prLink.rel = 'noopener noreferrer';
      prLink.textContent = prNum + (pr.title ? (' \u00b7 ' + String(pr.title).slice(0, 72)) : '');
      tdPr.appendChild(prLink);
    } else {
      tdPr.textContent = prNum;
    }
    tr.appendChild(tdPr);

    return tr;
  }

  function renderLiveFeedOpenPrs(feedRoot, repo, openPrs) {
    var noticeEl = feedRoot.querySelector('[data-live-notice]');
    var tableWrap = feedRoot.querySelector('[data-live-table-wrap]');
    var tbody = feedRoot.querySelector('[data-live-tbody]');
    var openCountEl = document.querySelector('[data-live-open-count]');
    var statusEl = document.querySelector('[data-live-feed-status]');
    var list = Array.isArray(openPrs)
      ? openPrs.filter(function (pr) { return pr && typeof pr === 'object' && (!pr.state || pr.state === 'open'); })
      : [];

    if (openCountEl) openCountEl.textContent = String(list.length);
    if (statusEl) statusEl.textContent = list.length + (list.length === 1 ? ' open PR' : ' open PRs');

    if (!tbody || list.length === 0) {
      renderLiveFeedNotice(noticeEl, tableWrap, 'No open pull requests right now.');
      return;
    }
    while (tbody.firstChild) tbody.removeChild(tbody.firstChild);
    list.forEach(function (pr) {
      tbody.appendChild(buildLivePrRow(pr));
    });
    if (noticeEl) noticeEl.hidden = true;
    if (tableWrap) tableWrap.hidden = false;
  }

  document.querySelectorAll('[data-live-feed]').forEach(function (feedRoot) {
    var repo = (feedRoot.getAttribute('data-github-repo') || '').trim();
    var noticeEl = feedRoot.querySelector('[data-live-notice]');
    var tableWrap = feedRoot.querySelector('[data-live-table-wrap]');
    if (!/^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/.test(repo)) {
      renderLiveFeedNotice(noticeEl, tableWrap, 'Public GitHub repository not configured yet; live open pull requests cannot be checked.');
      return;
    }

    var cacheKey = 'a4b_gh_live_open_v1:' + repo;
    var cacheTtlMs = 60000;
    try {
      var cachedRaw = window.sessionStorage && window.sessionStorage.getItem(cacheKey);
      if (cachedRaw) {
        var cachedObj = JSON.parse(cachedRaw);
        if (cachedObj && typeof cachedObj.ts === 'number' && (Date.now() - cachedObj.ts) < cacheTtlMs && Array.isArray(cachedObj.prs)) {
          renderLiveFeedOpenPrs(feedRoot, repo, cachedObj.prs);
          return;
        }
      }
    } catch (err) {}

    var liveApiUrl = 'https://api.github.com/repos/' + repo + '/pulls?state=open&per_page=30';
    window.fetch(liveApiUrl, { headers: { 'Accept': 'application/vnd.github+json' } })
      .then(function (resp) {
        if (!resp.ok) throw new Error('GitHub HTTP ' + resp.status);
        return resp.json();
      })
      .then(function (data) {
        var prs = Array.isArray(data) ? data : [];
        try {
          if (window.sessionStorage) {
            window.sessionStorage.setItem(cacheKey, JSON.stringify({ ts: Date.now(), prs: prs }));
          }
        } catch (err) {}
        renderLiveFeedOpenPrs(feedRoot, repo, prs);
      })
      .catch(function () {
        renderLiveFeedNotice(noticeEl, tableWrap, 'Live GitHub pull-request feed unavailable right now.');
      });
  });

  // 5. Searchable directory cards filter (guarded when absent)
  (function () {
    var input = document.getElementById('home-card-filter');
    if (!input) return;
    var countEl = document.getElementById('home-card-count');
    var cards = Array.prototype.slice.call(document.querySelectorAll('[data-searchable-card]'));
    if (cards.length === 0) return;
    input.addEventListener('input', function (e) {
      var q = (e.target.value || '').toLowerCase();
      var shown = 0;
      cards.forEach(function (card) {
        var hide = !!(q && card.textContent.toLowerCase().indexOf(q) < 0);
        card.hidden = hide;
        if (!hide) shown++;
      });
      if (countEl) {
        countEl.textContent = shown + ' of ' + cards.length + ' records';
      }
    });
  })();

  // 6. Exported papers table filters (Diseases & Papers pages)
  function wireTableFilter(inputId, tableId, countId) {
    var filterInput = document.getElementById(inputId);
    var tableEl = document.getElementById(tableId);
    var countEl = document.getElementById(countId);
    if (!filterInput || !tableEl || tableEl.tBodies.length === 0) return;
    var rows = Array.prototype.slice.call(tableEl.tBodies[0].rows);
    filterInput.addEventListener('input', function (e) {
      var q = (e.target.value || '').trim().toLowerCase();
      var shown = 0;
      rows.forEach(function (r) {
        var hide = !!(q && r.textContent.toLowerCase().indexOf(q) < 0);
        r.hidden = hide;
        if (!hide) shown++;
      });
      if (countEl) {
        countEl.textContent = shown + ' of ' + rows.length + (rows.length === 1 ? ' paper' : ' papers');
      }
    });
  }
  wireTableFilter('desk-paper-filter', 'desk-papers-table', 'desk-paper-count');
  wireTableFilter('papers-list-filter', 'papers-list-table', 'papers-list-count');

  // 7. Claims Map Ledger Search, Segmented Kind Filter, and Hub-Graph Node Click-to-Filter
  var cmapRoot = document.querySelector('[data-claims-map]');
  if (cmapRoot) {
    var cmapFilterInput = document.getElementById('claims-map-filter');
    var cmapCountEl = document.getElementById('claims-map-count');
    var cmapEmptyEl = cmapRoot.querySelector('[data-cmap-empty]');
    var cmapRows = Array.prototype.slice.call(cmapRoot.querySelectorAll('[data-cmap-link]'));
    var cmapTabs = Array.prototype.slice.call(cmapRoot.querySelectorAll('[data-cmap-tab]'));
    var activeKind = 'all';

    function renderCmapEmptyNotice(shown) {
      if (!cmapEmptyEl) return;
      if (shown > 0 || cmapRows.length === 0) {
        cmapEmptyEl.hidden = true;
        return;
      }
      var totalLinks = Number(cmapEmptyEl.getAttribute('data-total-links')) || cmapRows.length;
      var previewCap = Number(cmapEmptyEl.getAttribute('data-preview-cap')) || cmapRows.length;
      var papersHref = cmapEmptyEl.getAttribute('data-papers-href') || '../papers/index.html';
      var downloadHref = cmapEmptyEl.getAttribute('data-download-href') || '#map-download';

      while (cmapEmptyEl.firstChild) cmapEmptyEl.removeChild(cmapEmptyEl.firstChild);
      if (totalLinks > previewCap) {
        cmapEmptyEl.appendChild(
          document.createTextNode(
            'No match in the ' + previewCap + '-link preview (' + totalLinks.toLocaleString() + ' total links). '
          )
        );
        var papersLink = document.createElement('a');
        papersLink.href = papersHref;
        papersLink.textContent = 'Browse all papers \u2192';
        cmapEmptyEl.appendChild(papersLink);

        cmapEmptyEl.appendChild(document.createTextNode(' or download '));

        var dlLink = document.createElement('a');
        dlLink.href = downloadHref;
        dlLink.className = 'code-id';
        dlLink.textContent = 'a4b_map.sqlite';
        cmapEmptyEl.appendChild(dlLink);

        cmapEmptyEl.appendChild(document.createTextNode(' above.'));
      } else {
        cmapEmptyEl.appendChild(
          document.createTextNode('No matching links in the ' + previewCap + ' shown links.')
        );
      }
      cmapEmptyEl.hidden = false;
    }

    function syncClaimsMap() {
      var q = cmapFilterInput ? (cmapFilterInput.value || '').trim().toLowerCase() : '';
      var shown = 0;
      cmapRows.forEach(function (row) {
        var st = row.getAttribute('data-cmap-status') || 'claim';
        var undir = row.getAttribute('data-cmap-undirected') === '1';
        var kindOk = (activeKind === 'all')
          || (activeKind === 'edge' && st === 'edge')
          || (activeKind === 'claim' && st === 'claim')
          || (activeKind === 'undirected' && undir);
        var textOk = !q || (row.textContent.toLowerCase().indexOf(q) >= 0);
        var visible = kindOk && textOk;
        row.hidden = !visible;
        if (visible) shown++;
      });
      if (cmapCountEl) {
        cmapCountEl.textContent = shown + ' of ' + cmapRows.length + ' links shown';
      }
      renderCmapEmptyNotice(shown);
    }

    cmapTabs.forEach(function (btn) {
      btn.addEventListener('click', function () {
        activeKind = btn.getAttribute('data-cmap-tab') || 'all';
        cmapTabs.forEach(function (b) {
          b.setAttribute('aria-selected', b === btn ? 'true' : 'false');
        });
        syncClaimsMap();
      });
    });

    if (cmapFilterInput) {
      cmapFilterInput.addEventListener('input', syncClaimsMap);
    }

    cmapRoot.querySelectorAll('[data-cmap-node-label]').forEach(function (nd) {
      nd.addEventListener('click', function () {
        var label = nd.getAttribute('data-cmap-node-label') || '';
        if (cmapFilterInput) {
          cmapFilterInput.value = label;
          syncClaimsMap();
          cmapFilterInput.focus();
        }
      });
    });
  }

  // 8. KAN-221 Real-Paper Walkthrough Choreography (scroll-driven + tap/click, DOM-only)
  document.querySelectorAll('[data-walkthrough]').forEach(function (stage) {
    var stepTabs = Array.prototype.slice.call(stage.querySelectorAll('[data-wt-step]'));
    var beats = Array.prototype.slice.call(stage.querySelectorAll('[data-wt-beat]'));
    var triggers = Array.prototype.slice.call(stage.querySelectorAll('[data-wt-trigger]'));
    var nodes = Array.prototype.slice.call(stage.querySelectorAll('[data-wt-node]'));
    var edges = Array.prototype.slice.call(stage.querySelectorAll('[data-wt-edge]'));
    var anatomyCard = stage.querySelector('[data-wt-anatomy-card]');
    var anatomyPanes = Array.prototype.slice.call(stage.querySelectorAll('[data-wt-anatomy]'));
    var caption = stage.querySelector('[data-wt-caption]');
    var nextBtn = stage.querySelector('[data-wt-next]');
    var replayBtn = stage.querySelector('[data-wt-replay]');
    var fileCard = stage.querySelector('[data-wt-file-card]');
    var tsvToggle = stage.querySelector('[data-wt-tsv-toggle]');
    var tsvDrawer = stage.querySelector('[data-wt-tsv-drawer]');

    var CAPTIONS = {
      1: 'Step 1 of 5: Reading Results prose for body weight (ETD \u201312.6 percentage points, P < 0.0001).',
      2: 'Step 2 of 5: Reading Results prose for systolic blood pressure (ETD \u20134.2 mmHg, P = 0.01).',
      3: 'Step 3 of 5: Reading Figure 2b responder proportions (\u22655% weight loss: 77.1% vs 34.4%, OR 5.0, P < 0.0001).',
      4: 'Step 4 of 5: Opening step5_table2_endpoints.tsv for C-reactive protein (\u201353.1% vs placebo).',
      5: 'Step 5 of 5: Keeping honest null results from Table 2 (HDL cholesterol +1.3%, 95% CI crosses 0).'
    };

    var activeStep = 1;
    var maxRevealed = prefersReduced ? 5 : 1;
    var tsvOpen = prefersReduced;
    var playing = false;
    var timerIds = [];
    var manualLockUntil = 0;

    function clearTimers() {
      timerIds.forEach(function (id) { clearTimeout(id); });
      timerIds = [];
      playing = false;
      if (replayBtn) replayBtn.textContent = 'Replay';
    }

    function setTsvOpen(open) {
      tsvOpen = !!open;
      if (tsvDrawer) tsvDrawer.classList.toggle('is-open', tsvOpen);
      if (fileCard) fileCard.classList.toggle('is-open', tsvOpen);
      if (tsvToggle) {
        tsvToggle.setAttribute('aria-expanded', tsvOpen ? 'true' : 'false');
        tsvToggle.textContent = tsvOpen ? 'Hide TSV' : 'Open as TSV';
      }
    }

    function syncStage(stepNum, scrollIntoFocus) {
      var step = Math.max(1, Math.min(5, Number(stepNum) || 1));
      activeStep = step;
      if (step > maxRevealed) maxRevealed = step;
      if (step >= 4 && !tsvOpen) setTsvOpen(true);

      stepTabs.forEach(function (tb) {
        var s = Number(tb.getAttribute('data-wt-step'));
        tb.setAttribute('aria-selected', s === step ? 'true' : 'false');
      });

      beats.forEach(function (el) {
        var s = Number(el.getAttribute('data-wt-beat'));
        el.classList.toggle('is-active', s === step);
      });

      nodes.forEach(function (nd) {
        var s = Number(nd.getAttribute('data-wt-node'));
        nd.classList.toggle('is-drawn', prefersReduced || s <= maxRevealed);
        nd.classList.toggle('is-active-node', s === step);
      });

      edges.forEach(function (ed) {
        var s = Number(ed.getAttribute('data-wt-edge'));
        ed.classList.toggle('is-drawn', prefersReduced || s <= maxRevealed);
        ed.classList.toggle('is-active-edge', s === step);
      });

      anatomyPanes.forEach(function (pane) {
        var s = Number(pane.getAttribute('data-wt-anatomy'));
        var isMatch = (s === step);
        pane.hidden = !isMatch;
        if (isMatch && anatomyCard) {
          anatomyCard.setAttribute('data-wt-tone', pane.getAttribute('data-wt-tone') || 'coral');
        }
      });

      if (caption && CAPTIONS[step]) {
        caption.textContent = CAPTIONS[step];
      }

      if (scrollIntoFocus && !prefersReduced) {
        var target = stage.querySelector('[data-wt-beat="' + step + '"]');
        if (target && typeof target.scrollIntoView === 'function') {
          var rect = target.getBoundingClientRect();
          if (rect.top < 72 || rect.bottom > window.innerHeight - 40) {
            target.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
          }
        }
      }
    }

    function selectStepManually(stepNum, scrollIntoFocus) {
      clearTimers();
      manualLockUntil = Date.now() + 850;
      syncStage(stepNum, scrollIntoFocus);
    }

    stepTabs.forEach(function (tb) {
      tb.addEventListener('click', function () {
        selectStepManually(tb.getAttribute('data-wt-step'), true);
      });
    });

    triggers.forEach(function (el) {
      el.addEventListener('click', function (ev) {
        if (ev.target && ev.target.closest && ev.target.closest('a, summary')) return;
        selectStepManually(el.getAttribute('data-wt-trigger'), el.hasAttribute('data-wt-node'));
      });
      el.addEventListener('keydown', function (ev) {
        if (ev.key === 'Enter' || ev.key === ' ') {
          ev.preventDefault();
          selectStepManually(el.getAttribute('data-wt-trigger'), el.hasAttribute('data-wt-node'));
        }
      });
    });

    if (nextBtn) {
      nextBtn.addEventListener('click', function () {
        var nextStep = activeStep >= 5 ? 1 : activeStep + 1;
        selectStepManually(nextStep, true);
      });
    }

    function toggleTsvFromCard() {
      clearTimers();
      manualLockUntil = Date.now() + 850;
      if (!tsvOpen) {
        setTsvOpen(true);
        if (activeStep < 4) syncStage(4, false);
      } else {
        setTsvOpen(false);
        if (activeStep >= 4) syncStage(3, false);
      }
    }

    if (tsvToggle) {
      tsvToggle.addEventListener('click', function (ev) {
        ev.stopPropagation();
        toggleTsvFromCard();
      });
    }
    if (fileCard) {
      fileCard.addEventListener('click', function () {
        toggleTsvFromCard();
      });
    }

    if (replayBtn) {
      replayBtn.addEventListener('click', function () {
        if (playing) {
          clearTimers();
          return;
        }
        clearTimers();
        if (prefersReduced) {
          maxRevealed = 5;
          setTsvOpen(true);
          syncStage(1, false);
          return;
        }
        playing = true;
        replayBtn.textContent = 'Pause';
        maxRevealed = 1;
        setTsvOpen(false);
        syncStage(1, false);
        [2, 3, 4, 5].forEach(function (stepNum, idx) {
          timerIds.push(setTimeout(function () {
            syncStage(stepNum, false);
            if (stepNum === 5) {
              playing = false;
              if (replayBtn) replayBtn.textContent = 'Replay';
            }
          }, (idx + 1) * 2400));
        });
      });
    }

    if ('IntersectionObserver' in window && !prefersReduced) {
      var beatObserver = new IntersectionObserver(function (entries) {
        if (playing || Date.now() < manualLockUntil) return;
        entries.forEach(function (entry) {
          if (!entry.isIntersecting) return;
          if (entry.target === fileCard) {
            if (!tsvOpen) {
              setTsvOpen(true);
              if (activeStep < 4) syncStage(4, false);
            }
            return;
          }
          var stepAttr = entry.target.getAttribute('data-wt-beat');
          if (stepAttr) {
            syncStage(Number(stepAttr), false);
          }
        });
      }, { rootMargin: '-25% 0px -42% 0px', threshold: 0.25 });

      beats.forEach(function (el) { beatObserver.observe(el); });
      if (fileCard) beatObserver.observe(fileCard);
    }

    setTsvOpen(prefersReduced);
    syncStage(1, false);
  });

  // 9. Hide broken GitHub avatar images so the deterministic monogram SVG remains visible
  document.querySelectorAll('img.contrib-avatar-img').forEach(function (img) {
    function hideBrokenAvatar() {
      img.hidden = true;
      if (img.parentNode) img.parentNode.removeChild(img);
    }
    img.addEventListener('error', hideBrokenAvatar);
    if (img.complete && img.naturalWidth === 0) {
      hideBrokenAvatar();
    }
  });
})();
