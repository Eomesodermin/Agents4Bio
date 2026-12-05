/* Agents for Biology - Client Choreography & Controls (Zero External Dependencies) */
(function () {
  'use strict';

  var prefersReduced = !!(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);

  // 1. Right-Weighted Interactive Biological Pathway Network behind Hero Only (paused when hidden/offscreen, static under reduced-motion)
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

    var MAX_PULSES = 40;
    var PROXIMITY_RADIUS = 200;
    var AMBIENT_INTERVAL_MS = 1800;
    var NODE_COOLDOWN_MS = 480;

    var nodes = [];
    var edges = [];
    var pulses = [];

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

    function makeNode(nx, ny, hub, coral, peripheral) {
      return {
        hx: nx,
        hy: ny,
        x: nx * (width || 1200),
        y: ny * (height || 420),
        vx: 0,
        vy: 0,
        phaseX: rand() * Math.PI * 2,
        phaseY: rand() * Math.PI * 2,
        freqX: 0.45 + rand() * 0.45,
        freqY: 0.40 + rand() * 0.45,
        ampX: peripheral ? 3 + rand() * 3 : (hub ? 4 + rand() * 3 : 6 + rand() * 5),
        ampY: peripheral ? 3 + rand() * 3 : (hub ? 4 + rand() * 3 : 6 + rand() * 5),
        r: hub ? (4.5 + rand() * 1.1) : (peripheral ? (1.5 + rand() * 0.6) : (2.1 + rand() * 1.1)),
        hub: !!hub,
        coral: !!coral,
        peripheral: !!peripheral,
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
      var rightWeight = clamp((midX - 0.16) / 0.48, 0, 1);
      var baseAlpha = backbone
        ? lerp(0.10, 0.36, rightWeight)
        : lerp(0.06, 0.28, rightWeight);
      if (!na.peripheral && !nb.peripheral) {
        baseAlpha = clamp(baseAlpha + (backbone ? 0.02 : 0), 0.24, 0.38);
      }
      var idx = edges.length;
      edges.push({
        a: a,
        b: b,
        backbone: !!backbone,
        baseAlpha: baseAlpha,
        glow: 0
      });
      na.edges.push(idx);
      nb.edges.push(idx);
    }

    function initTopology() {
      nodes = [];
      edges = [];
      pulses = [];

      // 8 primary hub anchors weighted across the right ~60% of the hero stage
      var hubAnchors = [
        [0.44, 0.28, true],
        [0.54, 0.64, false],
        [0.62, 0.24, false],
        [0.68, 0.50, true],
        [0.75, 0.78, false],
        [0.80, 0.22, false],
        [0.87, 0.56, true],
        [0.92, 0.32, false]
      ];
      var hubIndices = [];
      for (var h = 0; h < hubAnchors.length; h++) {
        var hx = clamp(hubAnchors[h][0] + (rand() - 0.5) * 0.03, 0.40, 0.94);
        var hy = clamp(hubAnchors[h][1] + (rand() - 0.5) * 0.05, 0.14, 0.86);
        hubIndices.push(nodes.length);
        nodes.push(makeNode(hx, hy, true, hubAnchors[h][2], false));
      }

      // 42 right-weighted satellite nodes clustered around hubs (nx in [0.35, 0.96])
      for (var s = 0; s < 42; s++) {
        var parentIdx = hubIndices[s % hubIndices.length];
        var parent = nodes[parentIdx];
        var ang = rand() * Math.PI * 2;
        var rad = 0.04 + rand() * 0.12;
        var sx = clamp(parent.hx + Math.cos(ang) * rad, 0.35, 0.96);
        var sy = clamp(parent.hy + Math.sin(ang) * rad * 1.15, 0.07, 0.93);
        var isCoralSat = parent.coral && (s % 4 === 0);
        nodes.push(makeNode(sx, sy, false, isCoralSat, false));
      }

      // 8 sparser faint peripheral nodes on the left [0.04, 0.38] so left hero copy remains crisp
      for (var p = 0; p < 8; p++) {
        var px = 0.04 + (p / 7) * 0.30 + (rand() - 0.5) * 0.04;
        var py = 0.10 + rand() * 0.80;
        nodes.push(makeNode(clamp(px, 0.04, 0.38), clamp(py, 0.08, 0.92), false, false, true));
      }

      // Connect each hub to its 2 nearest hubs (pathway backbone)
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

      // Connect each satellite / peripheral node to nearest neighbors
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
        if (nk.peripheral) {
          addEdge(k, near[0].idx, false);
          if (near[1].d < 0.045) addEdge(k, near[1].idx, false);
        } else {
          // Link to closest hub or neighbor + 1-2 cluster neighbors
          addEdge(k, near[0].idx, near[0].hub);
          addEdge(k, near[1].idx, false);
          if (near[2].d < 0.024) addEdge(k, near[2].idx, false);
        }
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
        speed: generation === 0 ? (0.72 + rand() * 0.38) : (0.90 + rand() * 0.45),
        generation: generation,
        coral: !!preferCoral
      });
    }

    function triggerNodePulses(nodeIdx, now, maxOut, generation) {
      var nd = nodes[nodeIdx];
      if (!nd || nd.edges.length === 0) return;
      if (now < nd.cooldownUntil) return;
      nd.cooldownUntil = now + NODE_COOLDOWN_MS;
      nd.pulseGlow = 1;
      var count = Math.min(maxOut, nd.edges.length);
      var startOffset = Math.floor(rand() * nd.edges.length);
      for (var i = 0; i < count; i++) {
        var eIdx = nd.edges[(startOffset + i) % nd.edges.length];
        spawnPulse(eIdx, nodeIdx, generation, nd.coral || (i % 2 === 1));
      }
    }

    function spawnAmbientPulse(now) {
      if (edges.length === 0) return;
      var hubNodeIdx = Math.floor(rand() * 8);
      var nd = nodes[hubNodeIdx];
      if (!nd || nd.edges.length === 0) return;
      var eIdx = nd.edges[Math.floor(rand() * nd.edges.length)];
      nd.pulseGlow = Math.max(nd.pulseGlow, 0.6);
      spawnPulse(eIdx, hubNodeIdx, 0, nd.coral);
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
      drawFrame(window.performance ? performance.now() : Date.now());
    }

    function colorMix(t, coralBias) {
      // Smoothly interpolate teal (#0F766E: 15,118,110) -> luminous aqua (#14B8A6: 20,184,166) -> warm coral (#E85D4A: 232,93,74)
      var r, g, b;
      if (t < 0.55) {
        var u = t / 0.55;
        r = Math.round(lerp(15, 20, u));
        g = Math.round(lerp(118, 184, u));
        b = Math.round(lerp(110, 166, u));
      } else {
        var v = (t - 0.55) / 0.45;
        if (coralBias) {
          r = Math.round(lerp(20, 232, v));
          g = Math.round(lerp(184, 93, v));
          b = Math.round(lerp(166, 74, v));
        } else {
          r = Math.round(lerp(20, 120, v * 0.7));
          g = Math.round(lerp(184, 150, v * 0.7));
          b = Math.round(lerp(166, 130, v * 0.7));
        }
      }
      return r + ', ' + g + ', ' + b;
    }

    function stepSimulation(dt, now) {
      if (!width || !height) return;
      var tSec = now * 0.001;

      if (now - lastAmbientAt >= AMBIENT_INTERVAL_MS) {
        spawnAmbientPulse(now);
      }

      var springK = 14.0;
      var damping = Math.pow(0.06, dt);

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
            targetGlow = Math.pow(prox, 1.25);
            if (dist > 2) {
              var pullStrength = pointer.down ? 26.0 : 8.5;
              var force = pullStrength * prox;
              n.vx += (dx / dist) * force * dt * 60 * 0.08;
              n.vy += (dy / dist) * force * dt * 60 * 0.08;
            }
          }
        }

        n.glow += (targetGlow - n.glow) * clamp(dt * 10, 0.08, 0.35);
        n.pulseGlow *= Math.pow(0.04, dt);

        // Hookean spring return to drifting anchor
        n.vx += (anchorX - n.x) * springK * dt;
        n.vy += (anchorY - n.y) * springK * dt;
        n.vx *= damping;
        n.vy *= damping;
        n.x += n.vx * dt * 60 * 0.16;
        n.y += n.vy * dt * 60 * 0.16;
      }

      for (var e = 0; e < edges.length; e++) {
        var edge = edges[e];
        var eg = Math.max(nodes[edge.a].glow, nodes[edge.b].glow);
        edge.glow += (eg - edge.glow) * clamp(dt * 12, 0.1, 0.4);
      }

      // Advance active signal pulses and trigger 1-hop secondary waves
      for (var p = pulses.length - 1; p >= 0; p--) {
        var pulse = pulses[p];
        pulse.t += pulse.speed * dt;
        if (pulse.t >= 1) {
          var finishedEdge = edges[pulse.edgeIdx];
          var destIdx = pulse.dir === 1 ? finishedEdge.b : finishedEdge.a;
          var destNode = nodes[destIdx];
          if (destNode) {
            destNode.pulseGlow = Math.max(destNode.pulseGlow, 0.9);
            if (pulse.generation === 0 && pulses.length < MAX_PULSES) {
              triggerNodePulses(destIdx, now, 2, 1);
            }
          }
          pulses.splice(p, 1);
        }
      }
    }

    function drawFrame() {
      if (!width || !height) return;
      ctx.clearRect(0, 0, width, height);

      // 1. Pathway edges with baseline right-weighted visibility & proximity color gradient
      for (var i = 0; i < edges.length; i++) {
        var edge = edges[i];
        var na = nodes[edge.a];
        var nb = nodes[edge.b];
        var g = edge.glow;
        var alpha = clamp(edge.baseAlpha + g * 0.42, 0.05, 0.78);
        var coralBias = na.coral || nb.coral || g > 0.55;
        ctx.lineWidth = edge.backbone ? (1.25 + g * 0.85) : (0.95 + g * 0.75);
        if (g < 0.03) {
          ctx.strokeStyle = edge.backbone
            ? 'rgba(15, 118, 110, ' + alpha.toFixed(3) + ')'
            : 'rgba(30, 122, 118, ' + alpha.toFixed(3) + ')';
        } else {
          ctx.strokeStyle = 'rgba(' + colorMix(g, coralBias) + ', ' + alpha.toFixed(3) + ')';
        }
        ctx.beginPath();
        ctx.moveTo(na.x, na.y);
        ctx.lineTo(nb.x, nb.y);
        ctx.stroke();
      }

      // 2. Flowing signal pulses (soft gradient tail + glowing head)
      for (var p = 0; p < pulses.length; p++) {
        var pulse = pulses[p];
        var pe = edges[pulse.edgeIdx];
        if (!pe) continue;
        var fromN = pulse.dir === 1 ? nodes[pe.a] : nodes[pe.b];
        var toN = pulse.dir === 1 ? nodes[pe.b] : nodes[pe.a];
        var headT = clamp(pulse.t, 0, 1);
        var tailT = Math.max(0, headT - 0.24);
        var hx = lerp(fromN.x, toN.x, headT);
        var hy = lerp(fromN.y, toN.y, headT);
        var tx = lerp(fromN.x, toN.x, tailT);
        var ty = lerp(fromN.y, toN.y, tailT);

        var rgb = pulse.coral ? '232, 93, 74' : '20, 184, 166';
        var grad = ctx.createLinearGradient(tx, ty, hx, hy);
        grad.addColorStop(0, 'rgba(' + rgb + ', 0)');
        grad.addColorStop(1, 'rgba(' + rgb + ', 0.92)');
        ctx.lineWidth = 2.2;
        ctx.strokeStyle = grad;
        ctx.beginPath();
        ctx.moveTo(tx, ty);
        ctx.lineTo(hx, hy);
        ctx.stroke();

        var halo = ctx.createRadialGradient(hx, hy, 0.5, hx, hy, 7.5);
        halo.addColorStop(0, 'rgba(' + rgb + ', 0.65)');
        halo.addColorStop(1, 'rgba(' + rgb + ', 0)');
        ctx.fillStyle = halo;
        ctx.beginPath();
        ctx.arc(hx, hy, 7.5, 0, Math.PI * 2);
        ctx.fill();

        ctx.fillStyle = 'rgba(' + rgb + ', 0.96)';
        ctx.beginPath();
        ctx.arc(hx, hy, 2.2, 0, Math.PI * 2);
        ctx.fill();
      }

      // 3. Nodes, soft radial halos, and subtle hub rings
      for (var k = 0; k < nodes.length; k++) {
        var nd = nodes[k];
        var energy = Math.max(nd.glow, nd.pulseGlow * 0.9);
        var leftScale = nd.peripheral ? 0.48 : 1.0;

        if (energy > 0.04 || nd.hub) {
          var haloR = nd.r * (2.6 + energy * 2.4);
          var haloRgb = nd.coral ? '232, 93, 74' : (energy > 0.25 ? '20, 184, 166' : '15, 118, 110');
          var haloAlpha = clamp((nd.hub ? 0.14 : 0) + energy * 0.34, 0, 0.45) * leftScale;
          var radGrad = ctx.createRadialGradient(nd.x, nd.y, 0.5, nd.x, nd.y, haloR);
          radGrad.addColorStop(0, 'rgba(' + haloRgb + ', ' + haloAlpha.toFixed(3) + ')');
          radGrad.addColorStop(1, 'rgba(' + haloRgb + ', 0)');
          ctx.fillStyle = radGrad;
          ctx.beginPath();
          ctx.arc(nd.x, nd.y, haloR, 0, Math.PI * 2);
          ctx.fill();
        }

        if (nd.hub) {
          var ringAlpha = clamp((0.26 + energy * 0.45) * leftScale, 0.12, 0.72);
          ctx.lineWidth = 1.1;
          ctx.strokeStyle = nd.coral
            ? 'rgba(232, 93, 74, ' + ringAlpha.toFixed(3) + ')'
            : 'rgba(15, 118, 110, ' + ringAlpha.toFixed(3) + ')';
          ctx.beginPath();
          ctx.arc(nd.x, nd.y, nd.r + 3.6 + energy * 1.4, 0, Math.PI * 2);
          ctx.stroke();
        }

        var dotAlpha = clamp(((nd.hub ? 0.72 : 0.46) + energy * 0.42) * leftScale, 0.18, 0.96);
        if (nd.coral) {
          ctx.fillStyle = 'rgba(232, 93, 74, ' + dotAlpha.toFixed(3) + ')';
        } else if (energy > 0.15) {
          ctx.fillStyle = 'rgba(' + colorMix(energy, false) + ', ' + dotAlpha.toFixed(3) + ')';
        } else {
          ctx.fillStyle = 'rgba(15, 118, 110, ' + dotAlpha.toFixed(3) + ')';
        }
        ctx.beginPath();
        ctx.arc(nd.x, nd.y, nd.r + energy * 1.1, 0, Math.PI * 2);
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
      if (moved >= 6) {
        var nearestIdx = -1;
        var nearestDistSq = 110 * 110;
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
          triggerNodePulses(nearestIdx, now, 2, 0);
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
        if (dSq < 180 * 180) near.push({ idx: i, dSq: dSq });
      }
      near.sort(function (a, b) { return a.dSq - b.dSq; });
      for (var k = 0; k < Math.min(3, near.length); k++) {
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

  // 3. Copy buttons with tactile feedback + optional 1-paper / batch prompt mode toggle
  document.querySelectorAll('[data-copy-text]').forEach(function (btn) {
    btn.addEventListener('click', function () {
      var text = btn.getAttribute('data-copy-prompt') || btn.getAttribute('data-copy-text') || '';
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(text).catch(function () {});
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
    if (items.length === 0) return;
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

    return { paper: paperId, agentModel: agentModel, hasChecked: hasChecked };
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
    return out;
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
          renderPlainStripNotice(track, 'No open or recently merged pull requests on ' + repo + ' yet.');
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
    var cmapRows = Array.prototype.slice.call(cmapRoot.querySelectorAll('[data-cmap-link]'));
    var cmapTabs = Array.prototype.slice.call(cmapRoot.querySelectorAll('[data-cmap-tab]'));
    var activeKind = 'all';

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
})();
