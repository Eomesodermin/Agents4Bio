/* Agents for Biology - Client Choreography & Controls (Zero External Dependencies) */
(function () {
  'use strict';

  var prefersReduced = !!(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);

  // 1. Quiet Drifting Graph Background behind the Hero Only (< 0.5% idle CPU, paused when hidden/offscreen, static frame on reduced-motion)
  document.querySelectorAll('[data-hero-canvas]').forEach(function (canvas) {
    var ctx = canvas.getContext && canvas.getContext('2d');
    if (!ctx) return;

    var wrap = canvas.parentElement;
    var width = 0;
    var height = 0;
    var dpr = Math.min(window.devicePixelRatio || 1, 2);
    var rafId = 0;
    var lastStep = 0;
    var inView = true;
    var STEP_MS = 48;
    var NODE_COUNT = 20;
    var nodes = [];

    var seed = 48162;
    function rand() {
      seed = (seed * 1664525 + 1013904223) % 4294967296;
      return seed / 4294967296;
    }

    function initNodes() {
      nodes = [];
      for (var i = 0; i < NODE_COUNT; i++) {
        var angle = rand() * Math.PI * 2;
        var speed = 0.08 + rand() * 0.09;
        nodes.push({
          nx: 0.05 + rand() * 0.90,
          ny: 0.08 + rand() * 0.84,
          vx: Math.cos(angle) * speed,
          vy: Math.sin(angle) * speed,
          r: (i % 6 === 0) ? 2.8 : 1.9,
          focal: (i % 6 === 0)
        });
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
      drawFrame();
    }

    function drawFrame() {
      if (!width || !height) return;
      ctx.clearRect(0, 0, width, height);
      var maxDist = Math.min(210, Math.max(130, width * 0.17));
      var maxDistSq = maxDist * maxDist;

      ctx.lineWidth = 1;
      for (var i = 0; i < nodes.length; i++) {
        var ax = nodes[i].nx * width;
        var ay = nodes[i].ny * height;
        for (var j = i + 1; j < nodes.length; j++) {
          var bx = nodes[j].nx * width;
          var by = nodes[j].ny * height;
          var dx = ax - bx;
          var dy = ay - by;
          var dSq = dx * dx + dy * dy;
          if (dSq < maxDistSq) {
            var t = 1 - Math.sqrt(dSq) / maxDist;
            ctx.strokeStyle = 'rgba(30, 122, 118, ' + (t * 0.20).toFixed(3) + ')';
            ctx.beginPath();
            ctx.moveTo(ax, ay);
            ctx.lineTo(bx, by);
            ctx.stroke();
          }
        }
      }

      for (var k = 0; k < nodes.length; k++) {
        var nd = nodes[k];
        ctx.fillStyle = nd.focal ? 'rgba(232, 93, 74, 0.45)' : 'rgba(30, 122, 118, 0.36)';
        ctx.beginPath();
        ctx.arc(nd.nx * width, nd.ny * height, nd.r, 0, Math.PI * 2);
        ctx.fill();
      }
    }

    function stepNodes() {
      if (!width || !height) return;
      for (var i = 0; i < nodes.length; i++) {
        var n = nodes[i];
        n.nx += n.vx / width;
        n.ny += n.vy / height;
        if (n.nx < 0.03 || n.nx > 0.97) n.vx = -n.vx;
        if (n.ny < 0.06 || n.ny > 0.94) n.vy = -n.vy;
      }
    }

    function tick(now) {
      rafId = 0;
      if (prefersReduced || document.hidden || !inView) return;
      if (!lastStep || (now - lastStep) >= STEP_MS) {
        lastStep = now;
        stepNodes();
        drawFrame();
      }
      rafId = window.requestAnimationFrame(tick);
    }

    function startLoop() {
      if (prefersReduced || document.hidden || !inView || rafId) return;
      rafId = window.requestAnimationFrame(tick);
    }

    function stopLoop() {
      if (rafId) {
        window.cancelAnimationFrame(rafId);
        rafId = 0;
      }
    }

    initNodes();
    resize();
    window.addEventListener('resize', resize, { passive: true });
    document.addEventListener('visibilitychange', function () {
      if (document.hidden) stopLoop();
      else startLoop();
    });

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

  // 5. Searchable directory cards filter on Home
  var homeCardFilter = document.getElementById('home-card-filter');
  var homeCardCount = document.getElementById('home-card-count');
  var homeCards = Array.prototype.slice.call(document.querySelectorAll('[data-searchable-card]'));
  if (homeCardFilter && homeCards.length > 0) {
    homeCardFilter.addEventListener('input', function (e) {
      var q = (e.target.value || '').toLowerCase();
      var shown = 0;
      homeCards.forEach(function (card) {
        var hide = !!(q && card.textContent.toLowerCase().indexOf(q) < 0);
        card.hidden = hide;
        if (!hide) shown++;
      });
      if (homeCardCount) {
        homeCardCount.textContent = shown + ' of ' + homeCards.length + ' records';
      }
    });
  }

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
