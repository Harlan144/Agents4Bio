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

  // 1. Hero network: a quiet 3D network of linked modules. It turns only when dragged; now and then a short chain of
  //    edges lights up. Pinch or Ctrl/Cmd-scroll zooms; moving the pointer links nearby nodes that are close in 3D.
  document.querySelectorAll('[data-hero-canvas]').forEach(function (canvas) {
    var ctx = canvas.getContext && canvas.getContext('2d');
    if (!ctx) return;
    var band = (canvas.closest && canvas.closest('.hero-band')) || canvas.parentElement;
    var dpr = Math.min(window.devicePixelRatio || 1, 2);
    var width = 0;
    var height = 0;
    var scale = 1;
    var nodes = [];
    var edges = [];
    var linked = {};
    var made = [];
    var proj = [];
    var yaw = 0.5;
    var pitch = -0.3;
    var spin = 0;
    var zoom = 1;
    var zoomTarget = 1;
    var tilt = 0;
    var fading = false;
    var glows = [];
    var nextGlowAt = 0;
    var glowNode = -1;
    var GLOW_MS = 1800;
    var MAX_MADE = 260;
    var pointer = { x: 0, y: 0, lastX: -1e4, lastY: -1e4 };
    var drag = null;
    var inView = true;
    var rafId = 0;
    var lastT = 0;

    function clamp(v, lo, hi) {
      return v < lo ? lo : (v > hi ? hi : v);
    }

    var seed = 20261207;
    function rand() {
      seed = (seed + 0x6D2B79F5) | 0;
      var t = Math.imul(seed ^ (seed >>> 15), 1 | seed);
      t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
      return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
    }
    function gauss() {
      var u = rand() || 1e-9;
      return Math.sqrt(-2 * Math.log(u)) * Math.cos(2 * Math.PI * rand());
    }
    function pairKey(a, b) {
      return a < b ? a + '-' + b : b + '-' + a;
    }
    function link(a, b, born) {
      var k = pairKey(a, b);
      if (a === b || linked[k]) return null;
      linked[k] = true;
      var e = { a: a, b: b, born: born || 0 };
      edges.push(e);
      nodes[a].deg++;
      nodes[b].deg++;
      return e;
    }
    function dist3(a, b) {
      var A = nodes[a];
      var B = nodes[b];
      return Math.sqrt((A.x - B.x) * (A.x - B.x) + (A.y - B.y) * (A.y - B.y) + (A.z - B.z) * (A.z - B.z));
    }

    function build(count) {
      var K = 9;
      var modules = [];
      for (var c = 0; c < K; c++) {
        var inc = Math.acos(1 - 2 * (c + 0.5) / K);
        var az = Math.PI * (1 + Math.sqrt(5)) * c;
        var rr = 0.6 + rand() * 0.2;
        modules.push({
          x: rr * Math.sin(inc) * Math.cos(az), y: rr * Math.cos(inc) * 0.8, z: rr * Math.sin(inc) * Math.sin(az),
          sd: 0.11 + rand() * 0.05, members: []
        });
      }
      for (var i = 0; i < count; i++) {
        var m = modules[i % K];
        nodes.push({
          x: m.x + gauss() * m.sd, y: m.y + gauss() * m.sd, z: m.z + gauss() * m.sd,
          deg: 0, r: 1, hub: false, warm: rand() < 0.06
        });
        m.members.push(i);
      }
      // Inside each module, each node links to one or two earlier nodes, chosen by degree and closeness,
      // which gives hubs with short spokes.
      modules.forEach(function (mod) {
        var mem = mod.members.slice().sort(function (p, q) {
          var np = nodes[p], nq = nodes[q];
          return ((np.x - mod.x) * (np.x - mod.x) + (np.y - mod.y) * (np.y - mod.y) + (np.z - mod.z) * (np.z - mod.z)) -
            ((nq.x - mod.x) * (nq.x - mod.x) + (nq.y - mod.y) * (nq.y - mod.y) + (nq.z - mod.z) * (nq.z - mod.z));
        });
        for (var k = 1; k < mem.length; k++) {
          var picks = rand() < 0.5 ? 2 : 1;
          for (var pk = 0; pk < picks; pk++) {
            var weights = [];
            var total = 0;
            for (var j = 0; j < k; j++) {
              var wt = Math.pow(nodes[mem[j]].deg + 1, 1.3) / Math.pow(dist3(mem[k], mem[j]) + 0.05, 3);
              weights.push(wt);
              total += wt;
            }
            var r = rand() * total;
            var idx = 0;
            while (idx < k - 1 && r > weights[idx]) { r -= weights[idx]; idx++; }
            link(mem[k], mem[idx]);
          }
        }
      });
      // Each module joins its two nearest modules through their closest pair of nodes.
      modules.forEach(function (mod, ma) {
        var others = [];
        modules.forEach(function (o, mb) {
          if (mb !== ma) others.push([(o.x - mod.x) * (o.x - mod.x) + (o.y - mod.y) * (o.y - mod.y) + (o.z - mod.z) * (o.z - mod.z), mb]);
        });
        others.sort(function (p, q) { return p[0] - q[0]; });
        others.slice(0, 2).forEach(function (pair) {
          var best = null;
          var bestD = 1e9;
          mod.members.forEach(function (u) {
            modules[pair[1]].members.forEach(function (v) {
              var d = dist3(u, v);
              if (d < bestD) { bestD = d; best = [u, v]; }
            });
          });
          if (best) link(best[0], best[1]);
        });
      });
      nodes.forEach(function (n) {
        n.r = Math.min(4.6, 0.9 + 0.55 * Math.sqrt(n.deg));
        n.hub = n.deg >= 7;
      });
    }

    function project() {
      var cyw = Math.cos(yaw), syw = Math.sin(yaw), cp = Math.cos(pitch), sp = Math.sin(pitch);
      var D = 2.8;
      var sc = scale * zoom;
      var ox = width / 2;
      var oy = height / 2;
      for (var i = 0; i < nodes.length; i++) {
        var n = nodes[i];
        var x = n.x * cyw - n.z * syw;
        var z = n.x * syw + n.z * cyw;
        var y = n.y * cp - z * sp;
        z = n.y * sp + z * cp;
        var s = D / (D + z);
        var p = proj[i] || (proj[i] = {});
        p.x = ox + x * sc * s;
        p.y = oy + y * sc * s;
        p.s = s;
        p.d = clamp((1.2 - z) / 2.4, 0, 1);
      }
    }

    function nearest(x, y, radius, limit) {
      var found = [];
      var r2 = radius * radius;
      for (var i = 0; i < proj.length; i++) {
        var dx = proj[i].x - x;
        var dy = proj[i].y - y;
        var d2 = dx * dx + dy * dy;
        if (d2 < r2) found.push({ i: i, d: Math.sqrt(d2) });
      }
      found.sort(function (p, q) { return p.d - q.d; });
      return found.slice(0, limit);
    }

    function palette() {
      return getEffectiveTheme() === 'dark'
        ? { edge: '69, 162, 158', node: '69, 162, 158', hub: '102, 252, 241', warm: '244, 122, 93', edgeA: 0.24, nodeA: 0.6 }
        : { edge: '69, 162, 158', node: '30, 122, 118', hub: '15, 118, 110', warm: '232, 93, 74', edgeA: 0.22, nodeA: 0.5 };
    }

    function maybeLink(now) {
      var dx = pointer.x - pointer.lastX;
      var dy = pointer.y - pointer.lastY;
      if (dx * dx + dy * dy < 22 * 22) return;
      pointer.lastX = pointer.x;
      pointer.lastY = pointer.y;
      var near = nearest(pointer.x, pointer.y, 110, 6);
      var best = null;
      var bestD = 0.3;
      for (var u = 0; u < near.length; u++) {
        for (var v = u + 1; v < near.length; v++) {
          if (linked[pairKey(near[u].i, near[v].i)]) continue;
          var d = dist3(near[u].i, near[v].i);
          if (d < bestD) { bestD = d; best = [near[u].i, near[v].i]; }
        }
      }
      if (!best) return;
      var e = link(best[0], best[1], now);
      made.push(e);
      if (made.length > MAX_MADE) {
        var old = made.shift();
        edges.splice(edges.indexOf(old), 1);
        delete linked[pairKey(old.a, old.b)];
      }
    }

    function lightEdges(now) {
      if (prefersReduced || !edges.length || now < nextGlowAt) return;
      nextGlowAt = now + 600 + Math.random() * 900;
      if (glows.length >= 4) return;
      var pick = null;
      if (glowNode >= 0 && Math.random() < 0.6) {
        var touching = edges.filter(function (e) { return e.a === glowNode || e.b === glowNode; });
        if (touching.length) pick = touching[Math.floor(Math.random() * touching.length)];
      }
      if (!pick) {
        pick = edges[Math.floor(Math.random() * edges.length)];
        glowNode = pick.a;
      }
      glowNode = pick.a === glowNode ? pick.b : pick.a;
      glows.push({ e: pick, t0: now });
    }

    function step(dt, now) {
      lightEdges(now);
      while (glows.length && now - glows[0].t0 > GLOW_MS) glows.shift();
      if (!drag) {
        yaw += spin * dt;
        pitch = clamp(pitch + tilt * dt, -1.1, 1.1);
        var decay = Math.pow(0.95, dt / 16);
        spin *= decay;
        tilt *= decay;
      }
      zoom += (zoomTarget - zoom) * Math.min(1, dt / 110);
    }

    function draw(now) {
      if (!width || !height) return;
      project();
      var pal = palette();
      ctx.clearRect(0, 0, width, height);
      ctx.lineCap = 'round';
      fading = false;

      for (var i = 0; i < edges.length; i++) {
        var e = edges[i];
        var pa = proj[e.a];
        var pb = proj[e.b];
        var depth = (pa.d + pb.d) / 2;
        var alpha = pal.edgeA * (0.2 + 0.8 * depth);
        var rgb = pal.edge;
        ctx.lineWidth = 0.9;
        if (e.born) {
          var age = (now - e.born) / 700;
          if (age < 1) {
            fading = true;
            rgb = pal.warm;
            alpha = 0.55 * (1 - age) + alpha * age;
            ctx.lineWidth = 1.3 - 0.4 * age;
          } else {
            e.born = 0;
          }
        }
        ctx.strokeStyle = 'rgba(' + rgb + ', ' + alpha.toFixed(3) + ')';
        ctx.beginPath();
        ctx.moveTo(pa.x, pa.y);
        ctx.lineTo(pb.x, pb.y);
        ctx.stroke();
      }

      ctx.lineWidth = 1.3;
      for (var g = 0; g < glows.length; g++) {
        var ga = proj[glows[g].e.a];
        var gb = proj[glows[g].e.b];
        var lit = Math.sin(Math.PI * Math.min(1, (now - glows[g].t0) / GLOW_MS));
        ctx.strokeStyle = 'rgba(' + pal.warm + ', ' + (0.5 * lit * (0.3 + 0.35 * (ga.d + gb.d))).toFixed(3) + ')';
        ctx.beginPath();
        ctx.moveTo(ga.x, ga.y);
        ctx.lineTo(gb.x, gb.y);
        ctx.stroke();
      }

      for (var j = 0; j < nodes.length; j++) {
        var n = nodes[j];
        var q = proj[j];
        var col = n.warm ? pal.warm : (n.hub ? pal.hub : pal.node);
        var a2 = pal.nodeA * (0.2 + 0.8 * q.d);
        var rad = n.r * (0.5 + 0.6 * q.s);
        ctx.fillStyle = 'rgba(' + col + ', ' + a2.toFixed(3) + ')';
        ctx.beginPath();
        ctx.arc(q.x, q.y, rad, 0, Math.PI * 2);
        ctx.fill();
        if (n.hub) {
          ctx.strokeStyle = 'rgba(' + col + ', ' + (a2 * 0.45).toFixed(3) + ')';
          ctx.lineWidth = 0.9;
          ctx.beginPath();
          ctx.arc(q.x, q.y, rad + 3.5, 0, Math.PI * 2);
          ctx.stroke();
        }
      }
    }

    function frame(now) {
      rafId = 0;
      var dt = lastT ? Math.min(64, now - lastT) : 16;
      lastT = now;
      step(dt, now);
      draw(now);
      var moving = !prefersReduced || drag || Math.abs(spin) > 1e-6 || Math.abs(tilt) > 1e-6 || fading || Math.abs(zoomTarget - zoom) > 0.001;
      if (moving && inView && !document.hidden) rafId = requestAnimationFrame(frame);
      else lastT = 0;
    }
    function kick() {
      if (!rafId) rafId = requestAnimationFrame(frame);
    }

    function resize() {
      var r = band.getBoundingClientRect();
      width = Math.max(1, Math.round(r.width));
      height = Math.max(1, Math.round(r.height));
      canvas.width = Math.round(width * dpr);
      canvas.height = Math.round(height * dpr);
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      scale = Math.max(width * 0.5, height * 0.72);
      if (!nodes.length) build(Math.round(clamp(width * height / 2700, 140, 420)));
      kick();
    }

    function setZoom(z) {
      zoomTarget = clamp(z, 0.55, 2.8);
      kick();
    }
    band.addEventListener('wheel', function (e) {
      if (!e.ctrlKey && !e.metaKey) return;
      e.preventDefault();
      setZoom(zoomTarget * Math.exp(-e.deltaY * 0.006));
    }, { passive: false });

    band.addEventListener('pointerdown', function (e) {
      if (e.pointerType === 'touch' || e.button !== 0) return;
      if (e.target.closest && e.target.closest('a, button, input, textarea, select, .join-widget, .join-command-bar, .join-paste-hint, .agent-strip')) return;
      drag = { x: e.clientX, y: e.clientY, t: performance.now() };
      spin = 0;
      tilt = 0;
      band.classList.add('is-dragging');
      if (band.setPointerCapture) band.setPointerCapture(e.pointerId);
      e.preventDefault();
      kick();
    });
    band.addEventListener('pointermove', function (e) {
      var rect = canvas.getBoundingClientRect();
      var now = performance.now();
      pointer.x = e.clientX - rect.left;
      pointer.y = e.clientY - rect.top;
      if (drag) {
        var dx = e.clientX - drag.x;
        var dy = e.clientY - drag.y;
        var dtm = Math.max(8, now - drag.t);
        yaw += dx * 0.006;
        pitch = clamp(pitch + dy * 0.006, -1.1, 1.1);
        spin = clamp(dx * 0.006 / dtm, -0.01, 0.01);
        tilt = clamp(dy * 0.006 / dtm, -0.01, 0.01);
        drag.x = e.clientX;
        drag.y = e.clientY;
        drag.t = now;
      } else if (e.pointerType !== 'touch') {
        maybeLink(now);
      }
      kick();
    });
    function endDrag(e) {
      if (!drag) return;
      drag = null;
      band.classList.remove('is-dragging');
      if (band.hasPointerCapture && band.hasPointerCapture(e.pointerId)) band.releasePointerCapture(e.pointerId);
      kick();
    }
    band.addEventListener('pointerup', endDrag);
    band.addEventListener('pointercancel', endDrag);

    if (window.ResizeObserver) new ResizeObserver(resize).observe(band);
    else window.addEventListener('resize', resize);
    if (window.IntersectionObserver) {
      new IntersectionObserver(function (entries) {
        inView = entries[0].isIntersecting;
        if (inView) kick();
      }).observe(band);
    }
    document.addEventListener('visibilitychange', function () {
      if (!document.hidden) kick();
    });
    resize();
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

    var activeMode = 'single';

    function renderJoinPrompt() {
      var isBatch = activeMode === 'batch';
      modeTabs.forEach(function (tb) {
        var active = tb.getAttribute('data-join-mode') === activeMode;
        tb.setAttribute('aria-selected', active ? 'true' : 'false');
      });
      var baseDisplay = copyBtn.getAttribute(isBatch ? 'data-display-batch' : 'data-display-single') || '';
      var basePrompt = copyBtn.getAttribute(isBatch ? 'data-copy-batch' : 'data-copy-single') || baseDisplay;
      displayEl.textContent = baseDisplay;
      copyBtn.setAttribute('data-copy-prompt', basePrompt);
      copyBtn.setAttribute('data-copy-text', basePrompt);
      if (batchFallback) batchFallback.hidden = isBatch;
    }

    modeTabs.forEach(function (tb) {
      tb.addEventListener('click', function () {
        activeMode = tb.getAttribute('data-join-mode') || 'single';
        renderJoinPrompt();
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
    var cmapViewBtns = Array.prototype.slice.call(cmapRoot.querySelectorAll('[data-cmap-view]'));
    var cmapDynamic = cmapRoot.querySelector('[data-cmap-dynamic]');
    var hasViewSwitcher = cmapViewBtns.length > 0;
    var linksSrc = cmapRoot.getAttribute('data-links-src') || '';
    var htmlLinksTruncated = cmapRoot.getAttribute('data-links-truncated') === '1';
    var htmlIndexedLinksAttr = Number(cmapRoot.getAttribute('data-indexed-links'));
    var htmlIndexedLinks = (isFinite(htmlIndexedLinksAttr) && htmlIndexedLinksAttr > 0) ? Math.floor(htmlIndexedLinksAttr) : 0;
    var papersHrefAttr = cmapEmptyEl ? (cmapEmptyEl.getAttribute('data-papers-href') || '../papers/index.html') : '../papers/index.html';
    var downloadHrefAttr = cmapEmptyEl ? (cmapEmptyEl.getAttribute('data-download-href') || '#map-download') : '#map-download';
    var fullLinksData = null;
    var fullLinksLoading = false;
    var fullLinksFailed = false;
    var dynamicRenderLimit = 200;
    var activeKind = 'all';
    var activeView = 'strict';
    var userSelectedView = false;
    var bundleApiSupported = null;
    var apiViewNote = '';
    var activeNodeId = '';
    var apiMode = 'unknown';
    var apiMeta = null;
    var apiPage = 1;
    var apiReqSeq = 0;
    var apiActiveRows = [];
    var apiTotal = 0;
    var apiTotalCapped = false;
    var apiHasMore = false;
    var apiLastKey = '';

    function syncViewButtons() {
      cmapViewBtns.forEach(function (btn) {
        var v = btn.getAttribute('data-cmap-view') || 'strict';
        btn.setAttribute('aria-pressed', v === activeView ? 'true' : 'false');
      });
    }

    function setActiveView(nextView, fromUser) {
      if (nextView !== 'bundle' && nextView !== 'gene' && nextView !== 'strict') {
        nextView = 'strict';
      }
      activeView = nextView;
      if (fromUser) userSelectedView = true;
      syncViewButtons();
    }

    function fetchJsonTimeout(url, timeoutMs) {
      if (typeof fetch !== 'function') return Promise.reject(new Error('no fetch'));
      var ctrl = typeof AbortController === 'function' ? new AbortController() : null;
      var timerId = null;
      var settled = false;
      var opts = ctrl ? { signal: ctrl.signal } : undefined;
      var clear = function () {
        settled = true;
        if (timerId !== null && typeof clearTimeout === 'function') {
          clearTimeout(timerId);
          timerId = null;
        }
      };
      return new Promise(function (resolve, reject) {
        if (typeof setTimeout === 'function') {
          timerId = setTimeout(function () {
            if (settled) return;
            settled = true;
            timerId = null;
            if (ctrl) {
              try { ctrl.abort(); } catch (err) {}
            }
            reject(new Error('Request timed out'));
          }, timeoutMs);
        }
        Promise.resolve(fetch(url, opts))
          .then(function (res) {
            if (!res || !res.ok) {
              var httpErr = new Error('HTTP ' + (res ? res.status : 'error'));
              httpErr.status = res ? res.status : 0;
              throw httpErr;
            }
            return res.json();
          })
          .then(
            function (data) {
              if (settled) return;
              clear();
              resolve(data);
            },
            function (err) {
              if (settled) return;
              clear();
              reject(err);
            }
          );
      });
    }

    function probeApiHealth() {
      if (apiMode !== 'unknown') return;
      if (typeof fetch !== 'function' || (window.location && window.location.protocol === 'file:')) {
        apiMode = 'failed';
        return;
      }
      apiMode = 'probing';
      fetchJsonTimeout('/api/health', 1500)
        .then(function (data) {
          if (
            data &&
            typeof data === 'object' &&
            data.api_version === '1' &&
            (data.ok === true || data.status === 'ok') &&
            typeof data.build_commit === 'string'
          ) {
            apiMode = 'ready';
            apiMeta = data;
            if (hasViewSwitcher && !userSelectedView && bundleApiSupported !== false) {
              setActiveView('bundle', false);
            }
            syncClaimsMap();
          } else {
            apiMode = 'failed';
            if (hasViewSwitcher) setActiveView('strict', false);
            if ((cmapFilterInput && (cmapFilterInput.value || '').trim()) || activeKind !== 'all' || activeNodeId) {
              syncClaimsMap();
            }
          }
        })
        .catch(function () {
          apiMode = 'failed';
          if (hasViewSwitcher) setActiveView('strict', false);
          if ((cmapFilterInput && (cmapFilterInput.value || '').trim()) || activeKind !== 'all' || activeNodeId) {
            syncClaimsMap();
          }
        });
    }

    function pluralWord(n, singular) {
      return n === 1 ? singular : singular + 's';
    }

    function mkEl(tag, cls, text) {
      var el = document.createElement(tag);
      if (cls) el.className = cls;
      if (text !== undefined && text !== null) el.textContent = String(text);
      return el;
    }

    function linkMatchesKind(rec, kind) {
      if (kind === 'all') return true;
      if (kind === 'edge') return rec.st === 'edge';
      if (kind === 'claim') return rec.st === 'claim';
      if (kind === 'undirected') return rec.u === 1;
      return true;
    }

    function getIndexCounts(fallbackTotal) {
      var meta = (fullLinksData && fullLinksData.meta && typeof fullLinksData.meta === 'object') ? fullLinksData.meta : null;
      var loadedLen = (fullLinksData && Array.isArray(fullLinksData.links)) ? fullLinksData.links.length : 0;
      var total = (meta && typeof meta.total_links === 'number' && isFinite(meta.total_links) && meta.total_links >= 0)
        ? Math.floor(meta.total_links)
        : (loadedLen || fallbackTotal);
      var indexed = (meta && typeof meta.indexed_links === 'number' && isFinite(meta.indexed_links) && meta.indexed_links >= 0)
        ? Math.floor(meta.indexed_links)
        : (loadedLen || htmlIndexedLinks || fallbackTotal);
      var truncated = meta ? (meta.truncated === true) : htmlLinksTruncated;
      if (truncated && indexed >= total && loadedLen > 0 && loadedLen < total) {
        indexed = loadedLen;
      }
      return { total: total, indexed: indexed, truncated: truncated };
    }

    function appendEmptyMapLinks(container) {
      var papersLink = document.createElement('a');
      papersLink.href = papersHrefAttr;
      papersLink.textContent = 'Browse all papers \u2192';
      container.appendChild(papersLink);
      container.appendChild(document.createTextNode(' or download '));
      var dlLink = document.createElement('a');
      dlLink.href = downloadHrefAttr;
      dlLink.className = 'code-id';
      dlLink.textContent = 'a4b_map.sqlite';
      container.appendChild(dlLink);
      container.appendChild(document.createTextNode(' above.'));
    }

    function buildSearchText(rec) {
      var isEdge = rec.st === 'edge';
      var isUndir = rec.u === 1;
      var statusText = isEdge
        ? ('+ edge (' + rec.np + ' ' + pluralWord(rec.np, 'paper') + ', 2+ independent)')
        : 'single-paper claim';
      var dirText = '';
      if (!rec.da) {
        dirText = 'x directions disagree';
      } else if (rec.d === 'increase') {
        dirText = isUndir ? '+ positive correlation' : '+ increase';
      } else if (rec.d === 'decrease') {
        dirText = isUndir ? '- negative correlation' : '- decrease';
      } else if (rec.d === 'null') {
        dirText = isUndir ? '0 no association' : '0 no change';
      } else if (rec.d === 'absent') {
        dirText = '\u2205 absent';
      } else {
        dirText = String(rec.d || '').replace(/_/g, ' ');
      }
      var bits = [
        rec.s,
        rec.sm ? ('(' + rec.sm + ')') : '',
        rec.sk,
        rec.t,
        rec.tm ? ('(' + rec.tm + ')') : '',
        rec.tk,
        rec.p,
        rec.ctx,
        rec.var,
        statusText,
        isUndir ? 'association (no direction)' : '',
        dirText,
        rec.np + ' ' + pluralWord(rec.np, 'paper') + ', ' + rec.nc + ' ' + pluralWord(rec.nc, 'claim'),
        (typeof rec.oq === 'number' && rec.oq > 0) ? ('open question later papers with claims on this edge: ' + (rec.lpc || 0)) : '',
        rec.rule ? ('independence rule: ' + rec.rule) : 'independence rule:'
      ];
      if (Array.isArray(rec.pids)) {
        for (var i = 0; i < rec.pids.length; i++) bits.push(rec.pids[i]);
      }
      if (Array.isArray(rec.papers)) {
        for (var j = 0; j < rec.papers.length; j++) {
          var p = rec.papers[j];
          bits.push(p.id || '');
          if (p.y !== null && p.y !== undefined) bits.push('(' + p.y + ')');
          if (Array.isArray(p.ds) && p.ds.length) {
            bits.push('datasets: ' + p.ds.join(', '));
          } else {
            bits.push('no dataset id in this entry');
          }
          if (Array.isArray(p.c)) {
            for (var k = 0; k < p.c.length; k++) bits.push((p.c[k] || []).join(' '));
          }
        }
      }
      return bits.join(' ').toLowerCase();
    }

    function formatClaimDirLabel(rawLabel, isUndir) {
      var lbl = String(rawLabel || '');
      if (!isUndir) return lbl;
      var low = lbl.trim().toLowerCase();
      if (low === 'an increase' || low === 'increase') return 'positive correlation';
      if (low === 'a decrease' || low === 'decrease') return 'negative correlation';
      if (low === 'no change' || low === 'null') return 'no association';
      return lbl;
    }

    function recSrcLabel(rec) {
      return String(rec.s !== undefined ? rec.s : (rec.src !== undefined ? rec.src : ''));
    }

    function recTgtLabel(rec) {
      return String(rec.t !== undefined ? rec.t : (rec.tgt !== undefined ? rec.tgt : ''));
    }

    function recSrcMod(rec) {
      return rec.sm || rec.src_mod || '';
    }

    function recTgtMod(rec) {
      return rec.tm || rec.tgt_mod || '';
    }

    function recPredicate(rec) {
      return String(rec.p !== undefined ? rec.p : (rec.pfl || rec.pf || ''));
    }

    function recPaperCount(rec) {
      var v = rec.np !== undefined ? rec.np : rec.n_papers;
      return (typeof v === 'number' && isFinite(v)) ? v : 0;
    }

    function recClaimCount(rec) {
      var v = rec.nc !== undefined ? rec.nc : rec.n_claims;
      return (typeof v === 'number' && isFinite(v)) ? v : 0;
    }

    function recIsDirected(rec) {
      if (rec.dir !== undefined) return !!rec.dir;
      return rec.u !== 1;
    }

    function recDirectionsAgree(rec) {
      if (rec.da !== undefined) return !!rec.da;
      if (Array.isArray(rec.dirs)) return rec.dirs.length <= 1;
      return true;
    }

    function recDirectionCode(rec) {
      if (rec.d !== undefined && rec.d !== null && rec.d !== '') return String(rec.d);
      if (Array.isArray(rec.dirs) && rec.dirs.length === 1) return String(rec.dirs[0] || '');
      return '';
    }

    function formatChipValue(val) {
      if (val === null || val === undefined || val === '') return '';
      if (typeof val === 'string' || typeof val === 'number' || typeof val === 'boolean') {
        return String(val);
      }
      if (Array.isArray(val)) {
        var clean = [];
        for (var i = 0; i < val.length; i++) {
          var item = formatChipValue(val[i]);
          if (item) clean.push(item);
        }
        if (!clean.length) return '';
        if (clean.length <= 4) return clean.join(', ');
        return clean.slice(0, 4).join(', ') + ' +' + (clean.length - 4);
      }
      if (typeof val === 'object') {
        var keys = Object.keys(val);
        var parts = [];
        for (var j = 0; j < keys.length && parts.length < 4; j++) {
          var k = keys[j];
          var fv = formatChipValue(val[k]);
          if (fv) parts.push(k + ': ' + fv);
        }
        if (!parts.length) return '';
        if (keys.length > 4) parts.push('+' + (keys.length - 4));
        return parts.join(', ');
      }
      return '';
    }

    function appendContextDiffChips(container, bundle) {
      if (!bundle || typeof bundle !== 'object') return false;
      var chipWrap = mkEl('div', 'bundle-context-chips');
      var seen = {};
      function addChip(label, val) {
        var txt = formatChipValue(val);
        if (!txt) return;
        var full = label ? (label + ': ' + txt) : txt;
        if (Object.prototype.hasOwnProperty.call(seen, full)) return;
        seen[full] = true;
        chipWrap.appendChild(mkEl('span', 'bundle-chip', full));
      }

      var cdiff = (bundle.context_diff && typeof bundle.context_diff === 'object') ? bundle.context_diff : {};
      var flatKeys = [
        ['species', 'Species'],
        ['tissues', 'Tissue'],
        ['diseases', 'Disease'],
        ['modalities', 'Modality'],
        ['forms', 'Form']
      ];
      for (var i = 0; i < flatKeys.length; i++) {
        var fk = flatKeys[i][0];
        var fl = flatKeys[i][1];
        if (cdiff[fk] !== undefined) addChip(fl, cdiff[fk]);
      }
      if (bundle.species !== undefined) addChip('Species', bundle.species);
      if (bundle.gene_modalities !== undefined) addChip('Modalities', bundle.gene_modalities);
      if (bundle.modality_breakdown !== undefined) addChip('Breakdown', bundle.modality_breakdown);
      if (Array.isArray(cdiff.differing_fields) && cdiff.differing_fields.length) {
        addChip('Differs on', cdiff.differing_fields);
      }
      if (cdiff.shared && typeof cdiff.shared === 'object') {
        var sharedKeys = Object.keys(cdiff.shared);
        for (var j = 0; j < sharedKeys.length && j < 4; j++) {
          var sk = sharedKeys[j];
          addChip('Shared ' + sk.replace(/_/g, ' '), cdiff.shared[sk]);
        }
      }
      if (chipWrap.childNodes.length === 0) return false;
      container.appendChild(chipWrap);
      return true;
    }

    function appendPaperBlocks(container, papers, isUndir) {
      (papers || []).forEach(function (p) {
        var pb = mkEl('div', 'claim-paper-block');
        var pid = p.id || p.paper_id || '';
        var py = p.y !== undefined ? p.y : p.year;
        var pds = Array.isArray(p.ds) ? p.ds : (Array.isArray(p.datasets) ? p.datasets : []);
        var pclaims = Array.isArray(p.c) ? p.c : (Array.isArray(p.claims) ? p.claims : []);
        var hdr = document.createElement('div');
        hdr.appendChild(mkEl('strong', 'code-id', pid));
        if (py !== null && py !== undefined) hdr.appendChild(document.createTextNode(' (' + py + ')'));
        hdr.appendChild(document.createTextNode(' \u00b7 '));
        var dsTxt = 'no dataset ID in this entry';
        if (pds.length) {
          dsTxt = 'datasets: ' + pds.join(', ');
          if (p.more_ds > 0) dsTxt += ' (+' + p.more_ds.toLocaleString() + ' more, see SQLite map)';
        }
        hdr.appendChild(mkEl('span', 'code-id muted', dsTxt));
        pb.appendChild(hdr);

        if (pclaims.length) {
          var ul = mkEl('ul', 'claim-sublist');
          pclaims.forEach(function (cl) {
            var li = document.createElement('li');
            if (Array.isArray(cl)) {
              li.appendChild(mkEl('span', 'code-id', cl[0]));
              li.appendChild(document.createTextNode(': ' + cl[1] + ' \u00b7 '));
              li.appendChild(mkEl('strong', '', formatClaimDirLabel(cl[2], isUndir)));
              li.appendChild(document.createTextNode(' \u00b7 '));
              li.appendChild(mkEl('span', 'muted', cl[3]));
            } else if (cl && typeof cl === 'object') {
              li.appendChild(mkEl('span', 'code-id', cl.claim_id || cl.id || ''));
              li.appendChild(document.createTextNode(': ' + (cl.predicate_label || cl.predicate || '') + ' \u00b7 '));
              li.appendChild(mkEl('strong', '', formatClaimDirLabel(cl.direction_label || cl.direction || '', isUndir)));
              if (cl.significance_label || cl.significance) {
                li.appendChild(document.createTextNode(' \u00b7 '));
                li.appendChild(mkEl('span', 'muted', cl.significance_label || cl.significance));
              }
            }
            ul.appendChild(li);
          });
          if (p.more_c > 0) {
            ul.appendChild(mkEl('li', 'muted', '+ ' + p.more_c.toLocaleString() + ' more ' + pluralWord(p.more_c, 'claim') + ' in SQLite map / Papers'));
          }
          pb.appendChild(ul);
        }
        container.appendChild(pb);
      });
    }

    function buildStrictMemberItem(m) {
      var item = mkEl('div', 'bundle-member-item');
      var mSrc = recSrcLabel(m);
      var mTgt = recTgtLabel(m);
      var mSrcMod = recSrcMod(m);
      var mTgtMod = recTgtMod(m);
      var mPred = recPredicate(m);
      var mDir = recIsDirected(m);
      var mUndir = !mDir || m.u === 1;
      var mNp = recPaperCount(m);
      var mNc = recClaimCount(m);

      var head = mkEl('div', 'bundle-member-head');
      var title = document.createElement('span');
      title.appendChild(mkEl('strong', '', mSrc));
      if (mSrcMod) title.appendChild(mkEl('span', 'map-mod-tag muted', ' (' + mSrcMod + ')'));
      if (m.src_form) title.appendChild(mkEl('span', 'map-mod-tag muted', ' [' + m.src_form + ']'));
      if (m.sk) title.appendChild(mkEl('span', 'code-id muted', ' (' + m.sk + ')'));
      title.appendChild(mkEl('span', 'claim-link-verb', (mDir ? '\u2192 ' : '\u2194 ') + mPred));
      title.appendChild(mkEl('strong', '', mTgt));
      if (mTgtMod) title.appendChild(mkEl('span', 'map-mod-tag muted', ' (' + mTgtMod + ')'));
      if (m.tgt_form) title.appendChild(mkEl('span', 'map-mod-tag muted', ' [' + m.tgt_form + ']'));
      if (m.tk) title.appendChild(mkEl('span', 'code-id muted', ' (' + m.tk + ')'));
      head.appendChild(title);

      var stats = mkEl('span', 'claim-link-meta');
      if (m.st === 'edge') {
        stats.appendChild(mkEl('span', 'status-pill status-passed', 'Edge'));
      } else {
        stats.appendChild(mkEl('span', 'claim-kind-single', 'Single-paper'));
      }
      var mAgree = recDirectionsAgree(m);
      var mDirCode = recDirectionCode(m);
      if (!mAgree) {
        stats.appendChild(mkEl('span', 'status-pill status-refused', 'Directions differ'));
      } else if (mDirCode) {
        stats.appendChild(mkEl('span', 'muted', mDirCode.replace(/_/g, ' ')));
      }
      stats.appendChild(mkEl('span', '', mNp + ' ' + pluralWord(mNp, 'paper') + ', ' + mNc + ' ' + pluralWord(mNc, 'claim')));
      head.appendChild(stats);
      item.appendChild(head);

      var metaBits = [];
      if (m.modality) metaBits.push('Modality: ' + formatChipValue(m.modality));
      if (m.form) metaBits.push('Form: ' + formatChipValue(m.form));
      var ctxTxt = m.ctx || m.context_summary || '';
      if (ctxTxt) metaBits.push(String(ctxTxt));
      var cmpTxt = m.comparator || m.comparison || m.var || '';
      if (cmpTxt) metaBits.push('Comparator: ' + formatChipValue(cmpTxt));
      var ruleTxt = m.rule || m.independence_rule || '';
      if (ruleTxt) metaBits.push('Independence rule: ' + String(ruleTxt));
      if (metaBits.length) {
        item.appendChild(mkEl('div', 'bundle-member-meta', metaBits.join(' \u00b7 ')));
      }

      if (Array.isArray(m.datasets) && m.datasets.length) {
        item.appendChild(mkEl('div', 'bundle-member-meta code-id', 'Datasets: ' + m.datasets.join(', ')));
      }
      if (Array.isArray(m.papers) && m.papers.length) {
        appendPaperBlocks(item, m.papers, mUndir);
      } else if (Array.isArray(m.claims) && m.claims.length) {
        appendPaperBlocks(item, [{ id: 'Claims', claims: m.claims }], mUndir);
      }
      return item;
    }

    function openStrictForPair(srcLabel, tgtLabel) {
      var pairQuery = [srcLabel, tgtLabel].filter(Boolean).join(' ').trim();
      setActiveView('strict', true);
      resetCmapKindToAll();
      activeNodeId = '';
      if (cmapFilterInput) cmapFilterInput.value = pairQuery;
      syncClaimsMap();
      if (cmapFilterInput && typeof cmapFilterInput.focus === 'function') cmapFilterInput.focus();
    }

    function attachBundleDrawer(details, detailBox, rec) {
      var bundle = rec.bundle;
      var bundleId = bundle.bundle_id || '';
      var srcLbl = recSrcLabel(rec);
      var tgtLbl = recTgtLabel(rec);
      var strictTotal = (typeof bundle.strict_link_count === 'number' && isFinite(bundle.strict_link_count))
        ? bundle.strict_link_count
        : (typeof bundle.member_links_total === 'number' ? bundle.member_links_total : 0);
      var fallbackMembers = Array.isArray(bundle.sample_members)
        ? bundle.sample_members
        : (Array.isArray(bundle.member_links) ? bundle.member_links : []);

      var drawer = mkEl('div', 'bundle-members-drawer');
      var hdr = mkEl('div', 'bundle-drawer-head');
      hdr.appendChild(mkEl('strong', '', 'Underlying strict L0 links' + (strictTotal ? (' (' + strictTotal.toLocaleString() + ')') : '')));
      var strictBtn = mkEl('button', 'btn-secondary-sm', 'View in strict mode');
      strictBtn.setAttribute('type', 'button');
      strictBtn.addEventListener('click', function () {
        openStrictForPair(srcLbl, tgtLbl);
      });
      hdr.appendChild(strictBtn);
      drawer.appendChild(hdr);

      var noteEl = mkEl('div', 'bundle-drawer-note', 'Expand this row to load all underlying strict L0 member links.');
      drawer.appendChild(noteEl);
      var listEl = mkEl('div', 'bundle-members-list');
      drawer.appendChild(listEl);
      var moreWrap = mkEl('div', '');
      drawer.appendChild(moreWrap);
      detailBox.appendChild(drawer);

      var loaded = false;
      var loading = false;
      var nextPage = 1;

      function renderFallback(reasonText) {
        while (listEl.firstChild) listEl.removeChild(listEl.firstChild);
        while (moreWrap.firstChild) moreWrap.removeChild(moreWrap.firstChild);
        if (fallbackMembers.length) {
          noteEl.textContent = reasonText + ' Showing ' + fallbackMembers.length.toLocaleString() + ' embedded sample ' + pluralWord(fallbackMembers.length, 'link') + '.';
          for (var i = 0; i < fallbackMembers.length; i++) {
            listEl.appendChild(buildStrictMemberItem(fallbackMembers[i]));
          }
        } else {
          noteEl.textContent = reasonText + ' No embedded sample links available.';
        }
      }

      function fetchBundlePage(pageNum, append) {
        if (!bundleId) {
          loaded = true;
          renderFallback('Bundle ID unavailable.');
          return;
        }
        loading = true;
        if (!append) noteEl.textContent = 'Loading strict L0 member links...';
        var url = '/api/bundle/' + encodeURIComponent(bundleId) + '?page=' + encodeURIComponent(String(pageNum));
        fetchJsonTimeout(url, 5000)
          .then(function (data) {
            loading = false;
            loaded = true;
            if (!data || typeof data !== 'object' || !Array.isArray(data.members)) {
              renderFallback('Full bundle endpoint unavailable.');
              return;
            }
            if (!append) {
              while (listEl.firstChild) listEl.removeChild(listEl.firstChild);
            }
            for (var i = 0; i < data.members.length; i++) {
              listEl.appendChild(buildStrictMemberItem(data.members[i]));
            }
            var shownCount = listEl.childNodes.length;
            var totalCount = (typeof data.total === 'number' && isFinite(data.total)) ? data.total : shownCount;
            noteEl.textContent = 'Showing ' + shownCount.toLocaleString() + ' of ' + totalCount.toLocaleString() + ' strict L0 ' + pluralWord(totalCount, 'link') + '.';
            while (moreWrap.firstChild) moreWrap.removeChild(moreWrap.firstChild);
            if (data.has_more === true) {
              nextPage = pageNum + 1;
              var moreBtn = mkEl('button', 'btn-secondary-sm', 'Load more strict links');
              moreBtn.setAttribute('type', 'button');
              moreBtn.style.marginTop = 'var(--s-1)';
              moreBtn.addEventListener('click', function () {
                if (!loading) fetchBundlePage(nextPage, true);
              });
              moreWrap.appendChild(moreBtn);
            }
          })
          .catch(function () {
            loading = false;
            loaded = true;
            renderFallback('Full bundle endpoint unavailable.');
          });
      }

      details.addEventListener('toggle', function () {
        if (details.open && !loaded && !loading) {
          fetchBundlePage(1, false);
        }
      });
    }

    function buildDynamicRow(rec) {
      var bundle = (rec.bundle && typeof rec.bundle === 'object') ? rec.bundle : null;
      var isBundle = !!bundle;
      var srcLbl = recSrcLabel(rec);
      var tgtLbl = recTgtLabel(rec);
      var srcMod = recSrcMod(rec);
      var tgtMod = recTgtMod(rec);
      var predLbl = recPredicate(rec);
      var np = recPaperCount(rec);
      var nc = recClaimCount(rec);
      var isDirected = recIsDirected(rec);
      var isUndir = rec.u === 1 || !isDirected;
      var agree = recDirectionsAgree(rec);
      var dirCode = recDirectionCode(rec);
      var hasStrictEdge = isBundle ? !!bundle.has_strict_edge : (rec.st === 'edge');
      var isEdge = isBundle ? (hasStrictEdge || np >= 2) : (rec.st === 'edge');
      var strictCount = isBundle && typeof bundle.strict_link_count === 'number' ? bundle.strict_link_count : 0;

      var details = mkEl('details', 'claim-link-row ' + (isEdge ? 'is-edge' : 'is-claim') + (isBundle ? ' is-bundle' : ''));
      details.setAttribute('data-cmap-status', rec.st || (isEdge ? 'edge' : 'claim'));
      details.setAttribute('data-cmap-undirected', isUndir ? '1' : '0');
      if (isBundle && bundle.bundle_id) details.setAttribute('data-bundle-id', String(bundle.bundle_id));

      var summary = document.createElement('summary');
      var main = mkEl('span', 'claim-link-main');
      main.appendChild(mkEl('strong', '', srcLbl));
      if (srcMod) main.appendChild(mkEl('span', 'map-mod-tag muted', ' (' + srcMod + ')'));
      if (rec.sk) main.appendChild(mkEl('span', 'code-id muted', ' (' + rec.sk + ')'));
      main.appendChild(mkEl('span', 'claim-link-verb', (isDirected ? '\u2192 ' : '\u2194 ') + predLbl));
      main.appendChild(mkEl('strong', '', tgtLbl));
      if (tgtMod) main.appendChild(mkEl('span', 'map-mod-tag muted', ' (' + tgtMod + ')'));
      if (rec.tk) main.appendChild(mkEl('span', 'code-id muted', ' (' + rec.tk + ')'));
      if (rec.var) main.appendChild(mkEl('span', 'claim-link-variant muted', rec.var));
      summary.appendChild(main);

      var meta = mkEl('span', 'claim-link-meta');
      if (isBundle) {
        if (bundle.has_strict_edge) {
          meta.appendChild(mkEl('span', 'status-pill status-passed bundle-status-pill', 'Exact same-context edge'));
        } else if (np >= 2) {
          var convTxt = 'Cross-context convergence (' + np + ' ' + pluralWord(np, 'paper') + ' \u00b7 ' + strictCount + ' strict ' + pluralWord(strictCount, 'link') + ')';
          meta.appendChild(mkEl('span', 'status-pill status-passed bundle-status-pill bundle-status-converge', convTxt));
        } else {
          meta.appendChild(mkEl('span', 'claim-kind-single', 'Single-paper claim'));
        }
        if (!agree) {
          meta.appendChild(mkEl('span', 'status-pill status-refused bundle-status-pill', 'Directions differ across contexts'));
        }
      } else {
        if (isEdge) {
          meta.appendChild(mkEl('span', 'status-pill status-passed', '+ Edge (' + np + ' ' + pluralWord(np, 'paper') + ', 2+ independent)'));
        } else {
          meta.appendChild(mkEl('span', 'claim-kind-single', 'Single-paper claim'));
        }
        meta.appendChild(mkEl('span', '', '\u00b7'));
        if (isUndir) {
          meta.appendChild(mkEl('span', 'obs-tag', 'association (no direction)'));
          meta.appendChild(mkEl('span', '', '\u00b7'));
        }
        if (!agree) {
          meta.appendChild(mkEl('span', 'status-pill status-refused', 'x Directions disagree'));
        } else if (dirCode === 'increase') {
          var inc = mkEl('span', '', isUndir ? '+ positive correlation' : '+ increase');
          inc.style.color = 'var(--pos-fg)';
          meta.appendChild(inc);
        } else if (dirCode === 'decrease') {
          var dec = mkEl('span', '', isUndir ? '- negative correlation' : '- decrease');
          dec.style.color = 'var(--neg-fg)';
          meta.appendChild(dec);
        } else if (dirCode === 'null') {
          meta.appendChild(mkEl('span', 'muted', isUndir ? '0 no association' : '0 no change'));
        } else if (dirCode === 'absent') {
          meta.appendChild(mkEl('span', 'muted', '\u2205 absent'));
        } else {
          meta.appendChild(mkEl('span', 'muted', String(dirCode || '').replace(/_/g, ' ')));
        }
      }
      meta.appendChild(mkEl('span', '', '\u00b7'));
      if (typeof rec.oq === 'number' && rec.oq > 0) {
        meta.appendChild(mkEl('span', 'obs-tag', 'Open question'));
        meta.appendChild(mkEl('span', '', '\u00b7'));
      }
      meta.appendChild(mkEl('span', '', np + ' ' + pluralWord(np, 'paper') + ', ' + nc + ' ' + pluralWord(nc, 'claim')));
      summary.appendChild(meta);
      details.appendChild(summary);

      var detailBox = mkEl('div', 'claim-link-detail');
      if (isBundle) {
        appendContextDiffChips(detailBox, bundle);
        attachBundleDrawer(details, detailBox, rec);
      } else {
        detailBox.appendChild(mkEl('div', 'muted', (rec.ctx || '') + ' \u00b7 Independence rule: ' + (rec.rule || '')));
        if (typeof rec.oq === 'number' && rec.oq > 0) {
          detailBox.appendChild(mkEl('div', 'muted', 'Later papers with claims on this edge: ' + (typeof rec.lpc === 'number' ? rec.lpc : 0)));
        }
        appendPaperBlocks(detailBox, rec.papers || [], isUndir);
        if (rec.more_p > 0) {
          var moreDiv = mkEl('div', 'claim-paper-more muted');
          moreDiv.appendChild(document.createTextNode('+ ' + rec.more_p.toLocaleString() + ' more papers ('));
          var dlA = document.createElement('a');
          dlA.href = downloadHrefAttr;
          dlA.textContent = 'SQLite map';
          moreDiv.appendChild(dlA);
          moreDiv.appendChild(document.createTextNode(' \u00b7 '));
          var pA = document.createElement('a');
          pA.href = papersHrefAttr;
          pA.textContent = 'Papers';
          moreDiv.appendChild(pA);
          moreDiv.appendChild(document.createTextNode(')'));
          detailBox.appendChild(moreDiv);
        }
      }
      details.appendChild(detailBox);
      return details;
    }

    function renderCmapEmptyNotice(shown, searchedFull) {
      if (!cmapEmptyEl) return;
      var hasStatic = cmapRows.length > 0;
      if (shown > 0 || (!hasStatic && !searchedFull)) {
        cmapEmptyEl.hidden = true;
        return;
      }
      var totalLinks = Number(cmapEmptyEl.getAttribute('data-total-links')) || cmapRows.length;
      var previewCap = Number(cmapEmptyEl.getAttribute('data-preview-cap')) || cmapRows.length;
      while (cmapEmptyEl.firstChild) cmapEmptyEl.removeChild(cmapEmptyEl.firstChild);

      if (searchedFull) {
        var counts = getIndexCounts(totalLinks);
        if (counts.truncated) {
          cmapEmptyEl.appendChild(
            document.createTextNode(
              'No matching links in the first ' + counts.indexed.toLocaleString() + ' of ' + counts.total.toLocaleString() + ' links. '
            )
          );
          appendEmptyMapLinks(cmapEmptyEl);
        } else {
          cmapEmptyEl.appendChild(
            document.createTextNode('No matching links across all ' + counts.indexed.toLocaleString() + ' indexed links.')
          );
        }
      } else if (totalLinks > previewCap) {
        cmapEmptyEl.appendChild(
          document.createTextNode(
            'No match in the ' + previewCap + '-link preview (' + totalLinks.toLocaleString() + ' total links). '
          )
        );
        appendEmptyMapLinks(cmapEmptyEl);
      } else {
        cmapEmptyEl.appendChild(
          document.createTextNode('No matching links in the ' + previewCap + ' shown links.')
        );
      }
      cmapEmptyEl.hidden = false;
    }

    function ensureFullLinksLoaded() {
      if (!linksSrc || fullLinksData || fullLinksLoading || fullLinksFailed) {
        return;
      }
      if (typeof fetch !== 'function') {
        fullLinksFailed = true;
        return;
      }
      fullLinksLoading = true;
      fetch(linksSrc)
        .then(function (res) {
          if (!res.ok) throw new Error('HTTP ' + res.status);
          return res.json();
        })
        .then(function (data) {
          fullLinksLoading = false;
          if (!data || !Array.isArray(data.links)) {
            fullLinksFailed = true;
            syncClaimsMap();
            return;
          }
          data.links.forEach(function (rec) {
            rec._hay = buildSearchText(rec);
          });
          fullLinksData = data;
          syncClaimsMap();
        })
        .catch(function () {
          fullLinksLoading = false;
          fullLinksFailed = true;
          syncClaimsMap();
        });
    }

    function renderApiRows(qRaw) {
      if (!cmapDynamic) return;
      cmapRows.forEach(function (row) { row.hidden = true; });
      while (cmapDynamic.firstChild) cmapDynamic.removeChild(cmapDynamic.firstChild);
      for (var i = 0; i < apiActiveRows.length; i++) {
        cmapDynamic.appendChild(buildDynamicRow(apiActiveRows[i]));
      }
      if (apiHasMore) {
        var nextBtn = mkEl('button', 'btn-secondary-sm', 'Load next 50 matching links');
        nextBtn.setAttribute('type', 'button');
        nextBtn.style.marginTop = 'var(--s-2)';
        nextBtn.addEventListener('click', function () {
          apiPage += 1;
          runApiSearchOrLinks(true, qRaw);
        });
        cmapDynamic.appendChild(nextBtn);
      }
      cmapDynamic.hidden = false;
      if (cmapCountEl) {
        var totalStr = apiTotalCapped ? ('first ' + apiTotal.toLocaleString() + '+') : apiTotal.toLocaleString();
        var countMsg;
        if (activeNodeId) {
          countMsg = apiActiveRows.length.toLocaleString() + ' of ' + totalStr + ' node links shown';
        } else if (activeView === 'bundle') {
          countMsg = apiActiveRows.length.toLocaleString() + ' of ' + totalStr + ' cross-paper collapsed (L2) bundles shown';
        } else {
          countMsg = apiActiveRows.length.toLocaleString() + ' of ' + totalStr + ' matching links across full map';
        }
        if (apiViewNote) countMsg += ' \u00b7 ' + apiViewNote;
        cmapCountEl.textContent = countMsg;
      }
      if (cmapEmptyEl) {
        while (cmapEmptyEl.firstChild) cmapEmptyEl.removeChild(cmapEmptyEl.firstChild);
        if (apiActiveRows.length === 0) {
          cmapEmptyEl.appendChild(document.createTextNode('No matching links found across the full map.'));
          cmapEmptyEl.hidden = false;
        } else {
          cmapEmptyEl.hidden = true;
        }
      }
    }

    function runApiSearchOrLinks(append, qRaw) {
      if (!cmapDynamic) return;
      var effectiveView = hasViewSwitcher ? activeView : 'strict';
      apiViewNote = '';
      var reqKey = activeNodeId ? ('node:' + effectiveView + ':' + activeNodeId) : ('q:' + effectiveView + ':' + activeKind + ':' + qRaw);
      if (!append && reqKey !== apiLastKey) {
        apiPage = 1;
        apiActiveRows = [];
        apiLastKey = reqKey;
      }
      if (!activeNodeId && qRaw.length > 200) {
        cmapRows.forEach(function (row) { row.hidden = true; });
        while (cmapDynamic.firstChild) cmapDynamic.removeChild(cmapDynamic.firstChild);
        cmapDynamic.hidden = false;
        if (cmapCountEl) cmapCountEl.textContent = 'Query must be at most 200 characters.';
        if (cmapEmptyEl) {
          while (cmapEmptyEl.firstChild) cmapEmptyEl.removeChild(cmapEmptyEl.firstChild);
          cmapEmptyEl.appendChild(document.createTextNode('Query must be at most 200 characters.'));
          cmapEmptyEl.hidden = false;
        }
        return;
      }

      var mySeq = ++apiReqSeq;
      var isNodeLookup = !!activeNodeId;
      if (!append && cmapCountEl) {
        cmapCountEl.textContent = 'Searching full map...';
      }
      var url;
      var requestedBundleSearch = false;
      if (isNodeLookup) {
        url = '/api/links?node=' + encodeURIComponent(activeNodeId)
          + (hasViewSwitcher ? ('&view=' + encodeURIComponent(effectiveView)) : '')
          + '&page=' + encodeURIComponent(String(apiPage));
      } else {
        var apiKind = activeKind === 'all' ? 'link' : activeKind;
        var searchView = effectiveView;
        if (hasViewSwitcher && effectiveView === 'gene') {
          searchView = 'strict';
          apiViewNote = 'Gene-unified (L1) applies to node lookups; showing strict exact links for text search.';
        }
        requestedBundleSearch = hasViewSwitcher && searchView === 'bundle';
        url = '/api/search?q=' + encodeURIComponent(qRaw)
          + '&kind=' + encodeURIComponent(apiKind)
          + (hasViewSwitcher ? ('&view=' + encodeURIComponent(searchView)) : '')
          + '&page=' + encodeURIComponent(String(apiPage));
      }

      fetchJsonTimeout(url, 4000)
        .then(function (data) {
          if (mySeq !== apiReqSeq) return;
          if (!data || typeof data !== 'object' || data.api_version !== '1' || !Array.isArray(data.links)) {
            throw new Error('invalid API payload');
          }
          if (requestedBundleSearch) {
            if (data.view && data.view !== 'bundle') {
              bundleApiSupported = false;
              setActiveView('strict', false);
              apiLastKey = '';
              apiViewNote = 'Cross-paper bundle search unavailable; showing strict exact links.';
              runApiSearchOrLinks(false, qRaw);
              return;
            }
            bundleApiSupported = true;
          }
          var rows = data.links;
          if (!append) apiActiveRows = rows.slice();
          else apiActiveRows = apiActiveRows.concat(rows);
          apiTotal = (typeof data.total === 'number' && isFinite(data.total) && data.total >= 0) ? Math.floor(data.total) : apiActiveRows.length;
          apiTotalCapped = !!data.total_capped;
          apiHasMore = !!data.has_more;
          renderApiRows(qRaw);
        })
        .catch(function (err) {
          if (mySeq !== apiReqSeq) return;
          if (requestedBundleSearch && bundleApiSupported !== true) {
            bundleApiSupported = false;
            setActiveView('strict', false);
            apiLastKey = '';
            runApiSearchOrLinks(false, qRaw);
            return;
          }
          if (err && err.status === 400 && isNodeLookup) {
            activeNodeId = '';
            apiLastKey = '';
            apiPage = 1;
            apiActiveRows = [];
            syncClaimsMap();
            return;
          }
          apiMode = 'failed';
          if (hasViewSwitcher) setActiveView('strict', false);
          activeNodeId = '';
          syncClaimsMap();
        });
    }

    function syncClaimsMap() {
      var qRaw = cmapFilterInput ? (cmapFilterInput.value || '').trim() : '';
      var q = qRaw.toLowerCase();
      var autoBrowseLive = hasViewSwitcher && cmapRows.length === 0;

      if (apiMode === 'ready' && cmapDynamic && (q !== '' || activeKind !== 'all' || activeNodeId !== '' || autoBrowseLive)) {
        runApiSearchOrLinks(false, qRaw);
        return;
      }

      if (apiMode === 'unknown') {
        probeApiHealth();
      }
      if (apiMode === 'probing' && (q !== '' || activeKind !== 'all' || activeNodeId !== '' || autoBrowseLive)) {
        if (cmapCountEl) cmapCountEl.textContent = 'Checking map search API...';
        return;
      }

      var useFull = !!(fullLinksData && cmapDynamic && (q !== '' || activeKind !== 'all'));

      if ((q !== '' || activeKind !== 'all') && linksSrc && !fullLinksData && !fullLinksFailed) {
        ensureFullLinksLoaded();
      }

      if (useFull) {
        cmapRows.forEach(function (row) { row.hidden = true; });
        while (cmapDynamic.firstChild) cmapDynamic.removeChild(cmapDynamic.firstChild);
        var matches = [];
        var allLinks = fullLinksData.links;
        for (var i = 0; i < allLinks.length; i++) {
          var rec = allLinks[i];
          if (!linkMatchesKind(rec, activeKind)) continue;
          if (q && rec._hay.indexOf(q) < 0) continue;
          matches.push(rec);
        }
        var showN = Math.min(matches.length, dynamicRenderLimit);
        for (var j = 0; j < showN; j++) {
          cmapDynamic.appendChild(buildDynamicRow(matches[j]));
        }
        if (matches.length > showN) {
          var moreBtn = mkEl('button', 'btn-secondary-sm', 'Show ' + Math.min(200, matches.length - showN) + ' more matching links (' + (matches.length - showN).toLocaleString() + ' remaining)');
          moreBtn.setAttribute('type', 'button');
          moreBtn.style.marginTop = 'var(--s-2)';
          moreBtn.addEventListener('click', function () {
            dynamicRenderLimit += 200;
            syncClaimsMap();
          });
          cmapDynamic.appendChild(moreBtn);
        }
        cmapDynamic.hidden = false;
        if (cmapCountEl) {
          var counts = getIndexCounts(allLinks.length);
          if (counts.truncated) {
            cmapCountEl.textContent = showN.toLocaleString() + ' of ' + matches.length.toLocaleString() + ' matching links (searched first ' + counts.indexed.toLocaleString() + ' of ' + counts.total.toLocaleString() + ' links)';
          } else {
            cmapCountEl.textContent = showN.toLocaleString() + ' of ' + matches.length.toLocaleString() + ' matching links (' + counts.total.toLocaleString() + ' total in map)';
          }
        }
        renderCmapEmptyNotice(matches.length, true);
        return;
      }

      if (q === '' && activeKind === 'all' && activeNodeId === '') {
        apiLastKey = '';
        apiPage = 1;
        apiActiveRows = [];
        apiTotal = 0;
        apiTotalCapped = false;
        apiHasMore = false;
        apiReqSeq += 1;
      }

      if (cmapDynamic) {
        cmapDynamic.hidden = true;
        while (cmapDynamic.firstChild) cmapDynamic.removeChild(cmapDynamic.firstChild);
      }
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
        var totalMeta = cmapEmptyEl ? Number(cmapEmptyEl.getAttribute('data-total-links')) || cmapRows.length : cmapRows.length;
        if (apiMode === 'ready' && q === '' && activeKind === 'all') {
          var apiTotalLinks = (apiMeta && typeof apiMeta.indexed_links === 'number' && apiMeta.indexed_links > 0) ? apiMeta.indexed_links : totalMeta;
          if (apiTotalLinks > cmapRows.length) {
            cmapCountEl.textContent = shown + ' of ' + cmapRows.length + ' preview links shown (filter searches all ' + apiTotalLinks.toLocaleString() + ' links)';
          } else {
            cmapCountEl.textContent = shown + ' of ' + cmapRows.length + ' links shown';
          }
        } else if (linksSrc && fullLinksFailed) {
          if (q === '' && activeKind === 'all') {
            cmapCountEl.textContent = shown + ' of ' + cmapRows.length + ' preview links shown (full index unavailable; filter searches preview only)';
          } else {
            cmapCountEl.textContent = shown + ' of ' + cmapRows.length + ' preview links shown (full index unavailable; searched ' + cmapRows.length + '-link preview only)';
          }
        } else if (q === '' && activeKind === 'all' && linksSrc && totalMeta > cmapRows.length) {
          var clearCounts = getIndexCounts(totalMeta);
          if (clearCounts.truncated) {
            cmapCountEl.textContent = shown + ' of ' + cmapRows.length + ' preview links shown (filter searches first ' + clearCounts.indexed.toLocaleString() + ' of ' + clearCounts.total.toLocaleString() + ' links)';
          } else {
            cmapCountEl.textContent = shown + ' of ' + cmapRows.length + ' preview links shown (filter searches all ' + totalMeta.toLocaleString() + ')';
          }
        } else if ((q !== '' || activeKind !== 'all') && linksSrc && fullLinksLoading) {
          cmapCountEl.textContent = shown + ' of ' + cmapRows.length + ' preview links shown (loading full index...)';
        } else {
          cmapCountEl.textContent = shown + ' of ' + cmapRows.length + ' links shown';
        }
      }
      renderCmapEmptyNotice(shown, false);
    }

    function resetCmapKindToAll() {
      activeKind = 'all';
      cmapTabs.forEach(function (b) {
        b.setAttribute('aria-selected', (b.getAttribute('data-cmap-tab') || '') === 'all' ? 'true' : 'false');
      });
    }

    cmapViewBtns.forEach(function (btn) {
      btn.addEventListener('click', function () {
        var nextView = btn.getAttribute('data-cmap-view') || 'strict';
        dynamicRenderLimit = 200;
        setActiveView(nextView, true);
        if (apiMode !== 'ready') {
          setActiveView('strict', true);
          if (cmapCountEl) cmapCountEl.textContent = 'Live API unavailable; showing strict exact links preview.';
        }
        syncClaimsMap();
      });
    });

    cmapTabs.forEach(function (btn) {
      btn.addEventListener('click', function () {
        dynamicRenderLimit = 200;
        activeNodeId = '';
        activeKind = btn.getAttribute('data-cmap-tab') || 'all';
        cmapTabs.forEach(function (b) {
          b.setAttribute('aria-selected', b === btn ? 'true' : 'false');
        });
        syncClaimsMap();
      });
    });

    if (cmapFilterInput) {
      cmapFilterInput.addEventListener('input', function (ev) {
        dynamicRenderLimit = 200;
        var dispatchedNodeId = (ev && ev._apiNodeId) || cmapFilterInput._a4bApiNodeId || '';
        cmapFilterInput._a4bApiNodeId = '';
        if (dispatchedNodeId) {
          resetCmapKindToAll();
        }
        activeNodeId = dispatchedNodeId;
        syncClaimsMap();
      });
    }

    cmapRoot.querySelectorAll('[data-cmap-node-label]').forEach(function (nd) {
      nd.addEventListener('click', function () {
        var label = nd.getAttribute('data-cmap-node-label') || '';
        var nodeId = nd.getAttribute('data-cmap-node-id') || '';
        if (cmapFilterInput) {
          dynamicRenderLimit = 200;
          resetCmapKindToAll();
          activeNodeId = nodeId;
          cmapFilterInput.value = label;
          syncClaimsMap();
          cmapFilterInput.focus();
        }
      });
    });

    probeApiHealth();

    if (cmapFilterInput && typeof URLSearchParams === 'function') {
      var urlQ = new URLSearchParams(window.location.search || '').get('q');
      if (urlQ && urlQ.trim()) {
        cmapFilterInput.value = urlQ.trim();
        syncClaimsMap();
      }
    }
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

      var sheet = stage.querySelector('.wt-paper-sheet');
      var beat = stage.querySelector('[data-wt-beat="' + step + '"]');
      if (sheet && beat && sheet.scrollHeight > sheet.clientHeight + 4) {
        var sr = sheet.getBoundingClientRect();
        var br = beat.getBoundingClientRect();
        if (br.top < sr.top + 16 || br.bottom > sr.bottom - 16) {
          sheet.scrollBy({ top: br.top - sr.top - 32, behavior: prefersReduced ? 'auto' : 'smooth' });
        }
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

  // 10. Rolling leaderboard timeframe switcher (All-Time / 30d / 7d)
  document.querySelectorAll('[data-lb-tablist]').forEach(function (tablist) {
    var container = tablist.parentNode ? tablist.parentNode.parentNode : null;
    if (!container) return;
    var tabs = tablist.querySelectorAll('[data-lb-tab]');
    var panels = container.querySelectorAll(':scope > [data-lb-panel]');
    tabs.forEach(function (tab) {
      tab.addEventListener('click', function () {
        var target = tab.getAttribute('data-lb-tab');
        tabs.forEach(function (other) {
          other.setAttribute('aria-selected', other === tab ? 'true' : 'false');
        });
        panels.forEach(function (panel) {
          var active = panel.getAttribute('data-lb-panel') === target;
          if (active) {
            panel.removeAttribute('hidden');
          } else {
            panel.setAttribute('hidden', '');
          }
        });
      });
    });
  });

  // 11. Progressive /health-gated dynamic Atom feed links on /desk/
  (function () {
    var slots = Array.prototype.slice.call(document.querySelectorAll('[data-disease-feed-slot]'));
    if (!slots.length) return;
    var MONDO_RE = /^MONDO:[0-9]{7}$/;

    function probeDynamicFeeds(cb) {
      if (window.location && window.location.protocol === 'file:') {
        cb(false);
        return;
      }
      var key = 'a4b_dynamic_feeds_v1';
      try {
        var cached = window.sessionStorage && window.sessionStorage.getItem(key);
        if (cached === '1') { cb(true); return; }
        if (cached === '0') { cb(false); return; }
      } catch (err) {}
      if (typeof window.fetch !== 'function') {
        cb(false);
        return;
      }
      window.fetch('/health', { headers: { 'Accept': 'application/json' } })
        .then(function (resp) {
          if (!resp.ok) throw new Error('HTTP ' + resp.status);
          return resp.json();
        })
        .then(function (data) {
          var ok = !!(data && data.status === 'ok');
          try {
            if (window.sessionStorage) window.sessionStorage.setItem(key, ok ? '1' : '0');
          } catch (err2) {}
          cb(ok);
        })
        .catch(function () {
          try {
            if (window.sessionStorage) window.sessionStorage.setItem(key, '0');
          } catch (err3) {}
          cb(false);
        });
    }

    function copyUrlWithFeedback(btn, text) {
      var orig = btn.textContent;
      function markCopied() {
        btn.textContent = 'Copied!';
        btn.classList.add('is-copied');
        setTimeout(function () {
          btn.textContent = orig;
          btn.classList.remove('is-copied');
        }, 1600);
      }
      function fallbackCopy() {
        if (!document || !document.body || typeof document.execCommand !== 'function') return;
        var ta = document.createElement('textarea');
        ta.value = text;
        ta.setAttribute('readonly', 'readonly');
        ta.style.position = 'fixed';
        ta.style.opacity = '0';
        document.body.appendChild(ta);
        ta.select();
        try {
          if (document.execCommand('copy')) markCopied();
        } catch (err) {
          // ignore unsupported execCommand failures
        } finally {
          document.body.removeChild(ta);
        }
      }
      if (navigator && navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
        navigator.clipboard.writeText(text).then(markCopied, fallbackCopy);
        return;
      }
      fallbackCopy();
    }

    probeDynamicFeeds(function (enabled) {
      if (!enabled) return;
      slots.forEach(function (slot) {
        var diseaseId = (slot.getAttribute('data-disease-id') || '').trim();
        if (!MONDO_RE.test(diseaseId)) return;
        var siteUrl = (slot.getAttribute('data-site-url') || 'https://agents4bio.com').replace(/\/+$/, '');
        var relPath = '/feeds/disease/' + diseaseId + '.xml';
        var absUrl = siteUrl + relPath;

        var link = document.createElement('a');
        link.className = 'btn-secondary-sm';
        link.href = relPath;
        link.textContent = 'Disease feed (Atom)';
        slot.appendChild(link);

        var copyBtn = document.createElement('button');
        copyBtn.type = 'button';
        copyBtn.className = 'btn-secondary-sm';
        copyBtn.textContent = 'Copy feed URL';
        copyBtn.addEventListener('click', function () {
          copyUrlWithFeedback(copyBtn, absUrl);
        });
        slot.appendChild(copyBtn);
        slot.hidden = false;
      });
    });
  })();
})();
