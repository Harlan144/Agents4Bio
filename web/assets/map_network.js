/* Agents for Biology - Interactive 2D Claims Network Canvas & Side Inspector (Zero Dependencies) */
(function () {
  'use strict';

  var CONTROL_RE = /[\u0000-\u001F\u007F-\u009F\u00AD\u200B-\u200F\u2028-\u202E\u2060-\u2069\u061C\uFEFF]+/g;
  var KIND_LABELS = {
    gene: 'Gene',
    disease: 'Disease',
    drug_or_perturbation: 'Drug / perturbation',
    measured_outcome: 'Measured outcome',
    cell_type: 'Cell type',
    tissue: 'Tissue',
    gene_set: 'Gene set',
    other: 'Other'
  };
  var KIND_GROUPS = {
    gene: 'gene',
    disease: 'disease',
    drug_or_perturbation: 'drug',
    measured_outcome: 'outcome',
    cell_type: 'cell_tissue',
    tissue: 'cell_tissue',
    gene_set: 'other',
    other: 'other'
  };
  var DIR_META = [
    { text: '+ increase', cls: 'is-pos' },
    { text: '- decrease', cls: 'is-neg' },
    { text: '0 no change', cls: 'is-null' },
    { text: 'mixed / other', cls: 'is-mixed' },
    { text: '\u2205 absent', cls: 'is-null' }
  ];
  var DIR_META_UNDIR = [
    { text: '+ positive correlation', cls: 'is-pos' },
    { text: '- negative correlation', cls: 'is-neg' },
    { text: '0 no association', cls: 'is-null' },
    { text: 'mixed / other', cls: 'is-mixed' },
    { text: '\u2205 absent', cls: 'is-null' }
  ];
  var KNOWN_RAW_KINDS = {
    perturbation: 1, gene: 1, rna: 1, protein: 1, chemical: 1, disease: 1,
    anatomy: 1, cell_type: 1, phenotype: 1, organism: 1, complex: 1, variant: 1,
    cell_line: 1, exposure: 1, pathway_or_process: 1, cellular_component: 1,
    gene_set: 1, measured_outcome: 1, other: 1
  };
  var MOD_ORDER = ['gene', 'rna', 'protein'];

  function dirMetaFor(dirCode, directed) {
    var table = directed ? DIR_META : DIR_META_UNDIR;
    return table[dirCode] || table[3];
  }

  function bundleModalitySuffix(mods) {
    if (!Array.isArray(mods) || !mods.length) return '';
    var hasRnaOrProt = false;
    var seen = Object.create(null);
    for (var i = 0; i < mods.length; i++) {
      var m = String(mods[i] || '').toLowerCase();
      if (m === 'rna' || m === 'protein') hasRnaOrProt = true;
      if (m) seen[m] = true;
    }
    if (!hasRnaOrProt) return '';
    var parts = [];
    for (var j = 0; j < MOD_ORDER.length; j++) {
      var k = MOD_ORDER[j];
      if (seen[k]) {
        parts.push(k === 'rna' ? 'RNA' : k);
        delete seen[k];
      }
    }
    Object.keys(seen).sort().forEach(function (extra) {
      parts.push(extra);
    });
    return parts.join(' / ');
  }

  function strictNodeModalitySuffix(nodeId) {
    var nid = String(nodeId || '');
    var c1 = nid.indexOf(':');
    if (c1 < 0) return '';
    var first = nid.slice(0, c1);
    var rest = nid.slice(c1 + 1);
    var rawKind = '';
    var rawKey = '';
    if (Object.prototype.hasOwnProperty.call(KNOWN_RAW_KINDS, first)) {
      rawKind = first;
      rawKey = rest;
    } else {
      var c2 = rest.indexOf(':');
      if (c2 < 0) return '';
      rawKind = rest.slice(0, c2);
      rawKey = rest.slice(c2 + 1);
    }
    if (rawKind === 'rna') return 'RNA';
    if (rawKind === 'protein') return 'protein';
    if (rawKind === 'perturbation') {
      var sp = rawKey.indexOf(' ');
      if (sp >= 0) {
        var tgt = rawKey.slice(sp + 1);
        var tc = tgt.indexOf(':');
        if (tc >= 0) {
          var tk = tgt.slice(0, tc);
          if (tk === 'rna') return 'RNA';
          if (tk === 'protein') return 'protein';
        }
      }
    }
    return '';
  }

  function nodeModalitySuffix(nd, nodeMeta) {
    if (nodeMeta && Array.isArray(nodeMeta.mods) && nodeMeta.mods.length) {
      return bundleModalitySuffix(nodeMeta.mods);
    }
    return nd && nd.id ? strictNodeModalitySuffix(nd.id) : '';
  }

  function isDarkTheme() {
    var explicit = document.documentElement && document.documentElement.dataset ? document.documentElement.dataset.theme : '';
    if (explicit === 'dark') return true;
    if (explicit === 'light') return false;
    return !!(window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches);
  }

  function themePalette(dark) {
    if (dark) {
      return {
        bg: '#151B22',
        grid: 'rgba(197, 198, 199, 0.06)',
        edgeStrong: '#66FCF1',
        edgeQuiet: 'rgba(155, 174, 194, 0.52)',
        edgeHighlight: '#66FCF1',
        edgeConflict: '#F87171',
        ring: '#F2F5F7',
        halo: 'rgba(102, 252, 241, 0.34)',
        label: '#F2F5F7',
        labelMuted: '#9BA6B2',
        labelHalo: 'rgba(21, 27, 34, 0.90)',
        kinds: {
          gene: '#5EEAD4',
          disease: '#F47A5D',
          drug: '#C084FC',
          outcome: '#60A5FA',
          cell_tissue: '#FBBF24',
          other: '#9BA6B2'
        }
      };
    }
    return {
      bg: '#F1F5F8',
      grid: 'rgba(17, 24, 32, 0.05)',
      edgeStrong: '#1E7A76',
      edgeQuiet: 'rgba(51, 65, 85, 0.48)',
      edgeHighlight: '#145B58',
      edgeConflict: '#B91C1C',
      ring: '#111820',
      halo: 'rgba(30, 122, 118, 0.28)',
      label: '#111820',
      labelMuted: '#4B5765',
      labelHalo: 'rgba(241, 245, 248, 0.92)',
      kinds: {
        gene: '#1E7A76',
        disease: '#D9482B',
        drug: '#7C3AED',
        outcome: '#2563EB',
        cell_tissue: '#D97706',
        other: '#64748B'
      }
    };
  }

  function cleanTopic(raw) {
    if (typeof raw !== 'string') return '';
    var cleaned = raw.replace(CONTROL_RE, ' ').replace(/\s+/g, ' ').trim();
    if (!cleaned) return '';
    return Array.from(cleaned).slice(0, 120).join('').trim();
  }

  function shellSingleQuote(text) {
    return "'" + String(text).replace(/'/g, "'\"'\"'") + "'";
  }

  var ENTITY_CURIE_MAX_LEN = 64;
  var STRICT_ENTITY_CURIE_PATTERNS = [
    /^MONDO:[0-9]{7}$/,
    /^UBERON:[0-9]{7}$/,
    /^CL:[0-9]{7}$/,
    /^MP:[0-9]{7}$/,
    /^CHEBI:[0-9]+$/,
    /^NCBITaxon:[0-9]+$/,
    /^OBI:[0-9]+$/,
    /^EFO:[0-9]+$/,
    /^OBA:(?:[0-9]{7}|VT[0-9]{7})$/,
    /^GO:[0-9]{7}$/,
    /^HP:[0-9]{7}$/,
    /^DOID:[0-9]+$/,
    /^WBPhenotype:[0-9]+$/,
    /^UniProt:[A-Za-z0-9_-]{4,16}$/,
    /^(?:CONCEPT|DEF|SIG):[A-Za-z0-9_.-]{1,40}$/,
    /^(?:HGNC|MGI|RGD|ZFIN|SGD|WB|FB):[A-Za-z0-9_.-]{1,40}$/,
    /^FPLX:[A-Za-z0-9_.-]{1,80}$/
  ];
  var BARE_ENTITY_ID_RE = /^[A-Za-z0-9][A-Za-z0-9_.-]*(?:\([A-Za-z0-9_.-]+\)[A-Za-z0-9_.-]*)*$/;

  function isValidEntityCurie(val) {
    if (typeof val !== 'string' || !val || val.length > ENTITY_CURIE_MAX_LEN) return false;
    if (!/^[\x20-\x7E]+$/.test(val)) return false;
    if (val.indexOf('..') >= 0 || /[\/\\;'"]/.test(val)) return false;
    for (var i = 0; i < STRICT_ENTITY_CURIE_PATTERNS.length; i++) {
      if (STRICT_ENTITY_CURIE_PATTERNS[i].test(val)) return true;
    }
    if (val.indexOf(':') >= 0) return false;
    return BARE_ENTITY_ID_RE.test(val);
  }

  function extractEntityCurie(sel) {
    if (!sel || !sel.hasReg || !sel.key) return '';
    var raw = String(sel.key).trim();
    if (isValidEntityCurie(raw)) return raw;
    var sp = raw.indexOf(' ');
    if (sp >= 0) {
      var target = raw.slice(sp + 1);
      var colon = target.indexOf(':');
      var cand = colon >= 0 ? target.slice(colon + 1) : target;
      if (isValidEntityCurie(cand)) return cand;
    }
    return '';
  }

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

  function buildAgentPrompt(siteUrl, label) {
    var base = String(siteUrl || 'https://agents4bio.com').replace(/\/+$/, '');
    var topic = cleanTopic(label) || 'biological claims';
    return 'Read ' + base + '/join.txt and follow it. To choose papers, run: a4b find-papers -- ' + shellSingleQuote(topic);
  }

  function clearEl(el) {
    while (el && el.firstChild) {
      el.removeChild(el.firstChild);
    }
  }

  function mk(tag, cls, text) {
    var el = document.createElement(tag);
    if (cls) el.className = cls;
    if (text !== undefined && text !== null) el.textContent = String(text);
    return el;
  }

  function formatCount(n, singular, plural) {
    return n.toLocaleString() + ' ' + (n === 1 ? singular : (plural || singular + 's'));
  }

  function clamp(v, lo, hi) {
    return v < lo ? lo : (v > hi ? hi : v);
  }

  function prefersReducedMotion() {
    return !!(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);
  }

  function initStage(stage) {
    var canvas = stage.querySelector('[data-map-canvas]');
    var inspector = stage.querySelector('[data-map-inspector]');
    var searchInput = stage.querySelector('[data-map-search]');
    var searchResults = stage.querySelector('[data-map-search-results]');
    var statusEl = stage.querySelector('[data-map-status]');
    var tooltip = stage.querySelector('[data-map-tooltip]');
    var filterBtns = Array.prototype.slice.call(stage.querySelectorAll('[data-map-filter]'));
    var layerBtns = Array.prototype.slice.call(stage.querySelectorAll('[data-map-layer]'));
    var orthologChk = stage.querySelector('[data-map-orthologs]');
    var kindBtns = Array.prototype.slice.call(stage.querySelectorAll('[data-map-kind-toggle]'));
    var zoomBtns = Array.prototype.slice.call(stage.querySelectorAll('[data-map-zoom]'));
    var staticFallback = stage.querySelector('[data-map-static-fallback]');
    var graphSrc = stage.getAttribute('data-graph-src') || 'graph.json';
    var graphGeneSrc = stage.getAttribute('data-graph-gene-src') || '';
    var graphBundlesSrc = stage.getAttribute('data-graph-bundles-src') || '';
    var graphOrthologsSrc = stage.getAttribute('data-graph-orthologs-src') || '';
    var layersSrc = stage.getAttribute('data-map-layers-src') || '';
    var defaultLayer = stage.getAttribute('data-map-default-layer') || 'strict';
    var initialLayer = (defaultLayer === 'gene' && graphGeneSrc) ? 'gene' : 'strict';
    var siteUrl = stage.getAttribute('data-site-url') || 'https://agents4bio.com';
    var canvasActive = false;

    var state = {
      loaded: false,
      layer: initialLayer,
      orthologs: false,
      layersData: null,
      graphCache: Object.create(null),
      meta: null,
      nodes: [],
      links: [],
      papers: [],
      adj: [],
      compSizes: {},
      filterMode: 'all',
      hiddenGroups: {},
      visibleMask: [],
      selectedIdx: -1,
      hoverIdx: -1,
      neighborSet: {},
      camX: 0,
      camY: 0,
      zoom: 1,
      width: 640,
      height: 520,
      dpr: 1,
      boundMinX: -100,
      boundMaxX: 100,
      boundMinY: -100,
      boundMaxY: 100,
      animRaf: 0,
      drawPending: false,
      apiReady: false,
      apiLinksData: null,
      apiReqSeq: 0,
      graphReqSeq: 0
    };

    var ctx = canvas && canvas.getContext ? canvas.getContext('2d') : null;
    var nodeIdxByKey = Object.create(null);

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
            if (!res || !res.ok) throw new Error('HTTP ' + (res ? res.status : 'error'));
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

    function apiNodeIdFor(nd) {
      if (!nd || !nd.hasReg) return '';
      if (nd.id) return String(nd.id);
      var key = String(nd.key || '');
      if (!key) return '';
      if (nd.kind === 'drug_or_perturbation') {
        if (/^(?:knockout|knockdown|overexpression|mutation|treatment|other) [a-z_]+:.+/.test(key)) {
          return 'perturbation:' + key;
        }
        if (/^CHEBI:[0-9]+$/.test(key)) return 'chemical:' + key;
        return key;
      }
      if (nd.kind === 'gene' && key.indexOf(':') < 0) return 'gene:' + key;
      if (nd.kind === 'disease' && /^(?:MONDO|DOID):/.test(key)) return 'disease:' + key;
      if (nd.kind === 'cell_type' && /^CL:/.test(key)) return 'cell_type:' + key;
      if (nd.kind === 'tissue' && /^UBERON:/.test(key)) return 'anatomy:' + key;
      if (nd.kind === 'gene_set') return 'gene_set:' + key;
      return key;
    }

    function probeMapApi() {
      if (typeof fetch !== 'function' || (window.location && window.location.protocol === 'file:')) return;
      fetchJsonTimeout('/api/health', 1500)
        .then(function (data) {
          if (
            data &&
            typeof data === 'object' &&
            data.api_version === '1' &&
            (data.ok === true || data.status === 'ok') &&
            typeof data.build_commit === 'string'
          ) {
            state.apiReady = true;
            if (state.selectedIdx >= 0) fetchInspectorNodeLinks(state.selectedIdx);
          }
        })
        .catch(function () {
          state.apiReady = false;
        });
    }

    function layerMetaKey(layer, orthologs) {
      if (layer === 'bundle') return orthologs ? 'bundle_ortholog' : 'bundle';
      return layer;
    }

    function graphUrlFor(layer, orthologs) {
      if (layer === 'gene' && graphGeneSrc) return graphGeneSrc;
      if (layer === 'bundle') {
        if (orthologs && graphOrthologsSrc) return graphOrthologsSrc;
        if (graphBundlesSrc) return graphBundlesSrc;
      }
      return graphSrc;
    }

    function currentNodeLayerMeta(idx) {
      if (!state.layersData || !state.layersData.node_meta) return null;
      var lkey = layerMetaKey(state.layer, state.orthologs);
      var bucket = state.layersData.node_meta[lkey];
      return bucket ? (bucket[String(idx)] || null) : null;
    }

    function currentLinkLayerMeta(linkIdx) {
      if (!state.layersData || !state.layersData.link_meta) return null;
      var lkey = layerMetaKey(state.layer, state.orthologs);
      var bucket = state.layersData.link_meta[lkey];
      return bucket ? (bucket[String(linkIdx)] || null) : null;
    }

    function formatModalityName(m) {
      return m === 'rna' ? 'RNA' : String(m || '');
    }

    function formatSharedContextText(shared) {
      if (!shared || typeof shared !== 'object') return '';
      var parts = [];
      var keys = ['taxon', 'host_taxon', 'disease', 'anatomy', 'cell_type', 'cell_line', 'model', 'delivery', 'comparison', 'conditions', 'modality', 'form'];
      for (var i = 0; i < keys.length; i++) {
        var k = keys[i];
        var v = shared[k];
        if (!v || (Array.isArray(v) && !v.length)) continue;
        var valStr = Array.isArray(v) ? v.join(', ') : String(v);
        if (valStr === 'total' && k === 'form') continue;
        parts.push(k.replace(/_/g, ' ') + ': ' + valStr);
      }
      return parts.join(' \u00b7 ');
    }

    function formatDiffSummary(differing) {
      if (!differing || typeof differing !== 'object') return '\u2014';
      var parts = [];
      Object.keys(differing).forEach(function (k) {
        if (k === 'modality' || k === 'form') return;
        var v = differing[k];
        if (!v || (Array.isArray(v) && !v.length)) return;
        var valStr = Array.isArray(v) ? v.join(', ') : String(v);
        parts.push(k.replace(/_/g, ' ') + ': ' + valStr);
      });
      return parts.length ? parts.join(' \u00b7 ') : 'general context';
    }

    function renderContextDiffBlock(cd) {
      if (!cd || !Array.isArray(cd.rows) || !cd.rows.length) return null;
      var box = mk('div', 'map-context-diff');
      var sharedTxt = formatSharedContextText(cd.shared);
      if (sharedTxt) {
        box.appendChild(mk('div', 'map-context-shared muted', 'Shared: ' + sharedTxt));
      }
      var tbl = mk('table', 'map-context-diff-table');
      var thead = mk('thead');
      var hrow = mk('tr');
      ['Paper', 'Modality / Form', 'Dir.', 'Differing Context'].forEach(function (lbl) {
        hrow.appendChild(mk('th', null, lbl));
      });
      thead.appendChild(hrow);
      tbl.appendChild(thead);
      var tbody = mk('tbody');
      var rowCap = Math.min(cd.rows.length, 12);
      for (var r = 0; r < rowCap; r++) {
        var row = cd.rows[r];
        var tr = mk('tr');
        var papTxt = Array.isArray(row.paper_ids) ? row.paper_ids.join(', ') : '';
        if (Array.isArray(row.species) && row.species.length) {
          papTxt += (papTxt ? ' ' : '') + '(' + row.species.join('/') + ')';
        }
        tr.appendChild(mk('td', 'code-id', papTxt || '\u2014'));
        var modForm = String(row.modality || '');
        if (row.form && row.form !== 'total') modForm += (modForm ? ' \u00b7 ' : '') + row.form;
        tr.appendChild(mk('td', null, modForm || '\u2014'));
        tr.appendChild(mk('td', null, Array.isArray(row.directions) ? row.directions.join('/') : '\u2014'));
        tr.appendChild(mk('td', null, formatDiffSummary(row.differing)));
        tbody.appendChild(tr);
      }
      tbl.appendChild(tbody);
      box.appendChild(tbl);
      var totalDiffRows = Number(cd.rows_total || cd.rows.length);
      if (totalDiffRows > rowCap) {
        box.appendChild(mk('div', 'muted map-conn-more', '+ ' + (totalDiffRows - rowCap) + ' more strict links'));
      }
      return box;
    }

    function appendBundleBadges(meta, metaInfo) {
      if (!metaInfo) return;
      var nStrict = Number(metaInfo.n_strict || metaInfo.strict_link_count || 1);
      var hasSe = !!(metaInfo.se || metaInfo.has_strict_edge);
      var sep = Number(metaInfo.sep !== undefined ? metaInfo.sep : (metaInfo.strict_edge_papers || 0));
      if (hasSe && nStrict > 1 && sep > 0) {
        meta.appendChild(mk('span', 'map-stat-pill is-edge', 'Includes L0 edge (' + sep + 'p)'));
      }
      var mods = metaInfo.mods || metaInfo.gene_modalities || [];
      if (Array.isArray(mods) && mods.length) {
        meta.appendChild(mk('span', 'map-stat-pill is-modality', mods.map(formatModalityName).join(' \u00b7 ')));
      }
      if (metaInfo.md || metaInfo.modality_discordant) {
        meta.appendChild(mk('span', 'map-stat-pill is-warn', 'mRNA != protein'));
      }
      if (metaInfo.fd || metaInfo.form_discordant) {
        meta.appendChild(mk('span', 'map-stat-pill is-warn', 'PTM != total'));
      } else if (metaInfo.cmc || metaInfo.cross_modality_consistent) {
        meta.appendChild(mk('span', 'map-stat-pill is-consistent', 'RNA + protein agree'));
      }
      var ca = metaInfo.ca || metaInfo.context_agreement;
      if (ca === 'context_divergent') {
        meta.appendChild(mk('span', 'map-stat-pill is-warn', 'Context-divergent'));
      } else if (ca === 'mixed_with_null') {
        meta.appendChild(mk('span', 'map-stat-pill is-warn', 'Mixed with null'));
      } else if (ca === 'consistent_across_contexts' && (metaInfo.n_strict > 1 || metaInfo.strict_link_count > 1)) {
        meta.appendChild(mk('span', 'map-stat-pill is-consistent', 'Consistent across contexts'));
      }
    }

    function fetchInspectorNodeLinks(idx) {
      if (!state.apiReady || idx < 0 || !state.nodes[idx]) return;
      var nd = state.nodes[idx];
      var nodeId = apiNodeIdFor(nd);
      if (!nodeId) return;
      var seq = ++state.apiReqSeq;
      var url = '/api/links?node=' + encodeURIComponent(nodeId) + '&page=1';
      if (state.layer === 'gene') url += '&view=gene';
      else if (state.layer === 'bundle') {
        url += '&view=bundle';
        if (state.orthologs) url += '&orthologs=1';
      }
      fetchJsonTimeout(url, 4000)
        .then(function (data) {
          if (seq !== state.apiReqSeq || state.selectedIdx !== idx) return;
          if (!data || typeof data !== 'object' || data.api_version !== '1' || !Array.isArray(data.links)) {
            throw new Error('bad links payload');
          }
          state.apiLinksData = data;
          renderInspector();
        })
        .catch(function () {
          if (seq !== state.apiReqSeq) return;
          state.apiLinksData = null;
          renderInspector();
        });
    }

    function nodeGroup(nd) {
      return KIND_GROUPS[nd.kind] || 'other';
    }

    function nodeColor(nd, palette) {
      return palette.kinds[nodeGroup(nd)] || palette.kinds.other;
    }

    function nodeRadius(nd) {
      return 2.8 + Math.min(12.2, 2.7 * Math.log(1 + Math.max(1, nd.deg)) + 1.4 * Math.log(1 + Math.max(1, nd.nPapers)));
    }

    function recomputeVisibility() {
      var mask = new Array(state.nodes.length);
      var visibleCount = 0;
      for (var i = 0; i < state.nodes.length; i++) {
        var nd = state.nodes[i];
        var ok = !state.hiddenGroups[nodeGroup(nd)];
        if (ok && state.filterMode === 'resolved') ok = !!nd.hasReg;
        else if (ok && state.filterMode === 'hubs') ok = nd.nPapers >= 2;
        else if (ok && state.filterMode === 'clusters') ok = (state.compSizes[nd.comp] || 0) >= 5;
        mask[i] = ok;
        if (ok) visibleCount++;
      }
      state.visibleMask = mask;
      if (state.selectedIdx >= 0 && !mask[state.selectedIdx]) {
        selectNode(-1, { skipFocus: true });
      }
      updateStatusLine(visibleCount);
    }

    function updateStatusLine(visibleCount) {
      if (!statusEl) return;
      if (!state.loaded) {
        statusEl.textContent = 'Loading network\u2026';
        return;
      }
      if (!state.nodes.length) {
        statusEl.textContent = '0 nodes \u00b7 0 links (no connected links yet)';
        return;
      }
      var nShown = visibleCount !== undefined ? visibleCount : state.nodes.length;
      var visLinks = 0;
      for (var i = 0; i < state.links.length; i++) {
        var lk = state.links[i];
        if (state.visibleMask[lk.src] && state.visibleMask[lk.tgt]) visLinks++;
      }
      var visComps = Object.create(null);
      for (var j = 0; j < state.nodes.length; j++) {
        if (state.visibleMask[j]) visComps[state.nodes[j].comp] = true;
      }
      var nComps = Object.keys(visComps).length;
      var line =
        formatCount(nShown, 'node') +
        ' visible \u00b7 ' +
        formatCount(visLinks, 'link') +
        ' \u00b7 ' +
        formatCount(nComps, 'cluster');
      if (state.meta && state.meta.truncated) {
        var totN = Number(state.meta.total_nodes || state.nodes.length);
        var totL = Number(state.meta.total_links || state.links.length);
        line +=
          ' (' +
          state.nodes.length.toLocaleString() +
          ' of ' +
          totN.toLocaleString() +
          ' nodes, ' +
          state.links.length.toLocaleString() +
          ' of ' +
          totL.toLocaleString() +
          ' links shown)';
      }
      statusEl.textContent = line;
    }

    function computeBounds(indices) {
      if (!indices.length) {
        return { minX: -100, maxX: 100, minY: -100, maxY: 100 };
      }
      var minX = Infinity;
      var maxX = -Infinity;
      var minY = Infinity;
      var maxY = -Infinity;
      for (var i = 0; i < indices.length; i++) {
        var nd = state.nodes[indices[i]];
        if (nd.x < minX) minX = nd.x;
        if (nd.x > maxX) maxX = nd.x;
        if (nd.y < minY) minY = nd.y;
        if (nd.y > maxY) maxY = nd.y;
      }
      return { minX: minX, maxX: maxX, minY: minY, maxY: maxY };
    }

    function fitIndices(indices, immediate) {
      var b = computeBounds(indices);
      var spanX = Math.max(80, b.maxX - b.minX + 80);
      var spanY = Math.max(80, b.maxY - b.minY + 80);
      var zx = (state.width * 0.88) / spanX;
      var zy = (state.height * 0.86) / spanY;
      var targetZoom = clamp(Math.min(zx, zy), 0.14, 4.5);
      var targetX = 0.5 * (b.minX + b.maxX);
      var targetY = 0.5 * (b.minY + b.maxY);
      animateCamera(targetX, targetY, targetZoom, immediate);
    }

    function fitAll(immediate) {
      var idxs = [];
      for (var i = 0; i < state.nodes.length; i++) {
        if (state.visibleMask[i]) idxs.push(i);
      }
      if (!idxs.length) {
        for (var j = 0; j < state.nodes.length; j++) idxs.push(j);
      }
      fitIndices(idxs, immediate);
    }

    function fitClusterCore(immediate) {
      var core = [];
      for (var i = 0; i < state.nodes.length; i++) {
        if (state.visibleMask[i] && (state.compSizes[state.nodes[i].comp] || 0) >= 5) {
          core.push(i);
        }
      }
      if (core.length >= 5) {
        fitIndices(core, immediate);
        return;
      }
      fitAll(immediate);
    }

    function fitLargestCluster() {
      var bestComp = 0;
      var bestSize = -1;
      Object.keys(state.compSizes).forEach(function (cid) {
        var sz = state.compSizes[cid];
        if (sz > bestSize) {
          bestSize = sz;
          bestComp = Number(cid);
        }
      });
      var idxs = [];
      for (var i = 0; i < state.nodes.length; i++) {
        if (state.nodes[i].comp === bestComp && state.visibleMask[i]) idxs.push(i);
      }
      if (!idxs.length) {
        for (var j = 0; j < state.nodes.length; j++) {
          if (state.nodes[j].comp === bestComp) idxs.push(j);
        }
      }
      fitIndices(idxs, false);
    }

    function animateCamera(tx, ty, tzoom, immediate) {
      if (state.animRaf && typeof cancelAnimationFrame === 'function') {
        cancelAnimationFrame(state.animRaf);
        state.animRaf = 0;
      }
      if (immediate || prefersReducedMotion() || typeof requestAnimationFrame !== 'function') {
        state.camX = tx;
        state.camY = ty;
        state.zoom = clamp(tzoom, 0.12, 10);
        scheduleDraw();
        return;
      }
      var sx = state.camX;
      var sy = state.camY;
      var sz = state.zoom;
      var start = Date.now();
      var dur = 260;
      function step() {
        var elapsed = Date.now() - start;
        var p = elapsed >= dur ? 1 : (1 - Math.pow(1 - elapsed / dur, 3));
        state.camX = sx + (tx - sx) * p;
        state.camY = sy + (ty - sy) * p;
        state.zoom = sz + (clamp(tzoom, 0.12, 10) - sz) * p;
        draw();
        if (p < 1) {
          state.animRaf = requestAnimationFrame(step);
        } else {
          state.animRaf = 0;
        }
      }
      state.animRaf = requestAnimationFrame(step);
    }

    function worldToScreen(wx, wy) {
      return {
        x: (wx - state.camX) * state.zoom + state.width * 0.5,
        y: (wy - state.camY) * state.zoom + state.height * 0.5
      };
    }

    function screenToWorld(sx, sy) {
      return {
        x: (sx - state.width * 0.5) / state.zoom + state.camX,
        y: (sy - state.height * 0.5) / state.zoom + state.camY
      };
    }

    function scheduleDraw() {
      if (!ctx || state.drawPending) return;
      if (typeof requestAnimationFrame !== 'function') {
        draw();
        return;
      }
      state.drawPending = true;
      requestAnimationFrame(function () {
        state.drawPending = false;
        draw();
      });
    }

    function resizeCanvas() {
      if (!canvas) return;
      var wrap = canvas.parentElement;
      var w = (wrap && wrap.clientWidth) ? wrap.clientWidth : 640;
      var h = (wrap && wrap.clientHeight) ? wrap.clientHeight : 520;
      if (w < 120) w = 640;
      if (h < 180) h = 520;
      state.width = w;
      state.height = h;
      state.dpr = Math.min(window.devicePixelRatio || 1, 2);
      canvas.width = Math.round(w * state.dpr);
      canvas.height = Math.round(h * state.dpr);
      if (canvas.style) {
        canvas.style.width = w + 'px';
        canvas.style.height = h + 'px';
      }
      scheduleDraw();
    }

    function drawArrowhead(x1, y1, x2, y2, nodeR, size) {
      var dx = x2 - x1;
      var dy = y2 - y1;
      var len = Math.hypot(dx, dy);
      if (len < nodeR + size + 4) return;
      var ux = dx / len;
      var uy = dy / len;
      var tipX = x2 - ux * (nodeR + 2);
      var tipY = y2 - uy * (nodeR + 2);
      var baseX = tipX - ux * size;
      var baseY = tipY - uy * size;
      var px = -uy * (size * 0.52);
      var py = ux * (size * 0.52);
      ctx.beginPath();
      ctx.moveTo(tipX, tipY);
      ctx.lineTo(baseX + px, baseY + py);
      ctx.lineTo(baseX - px, baseY - py);
      ctx.closePath();
      ctx.fill();
    }

    function draw() {
      if (!ctx) return;
      var dark = isDarkTheme();
      var palette = themePalette(dark);
      var w = state.width;
      var h = state.height;

      ctx.save();
      ctx.setTransform(state.dpr, 0, 0, state.dpr, 0, 0);
      ctx.fillStyle = palette.bg;
      ctx.fillRect(0, 0, w, h);

      if (!state.nodes.length) {
        ctx.restore();
        return;
      }

      var hasSel = state.selectedIdx >= 0;
      var mask = state.visibleMask;
      var showArrowsAll = state.zoom >= 1.15;

      // Pass 1: Background edges
      ctx.lineCap = 'round';
      for (var i = 0; i < state.links.length; i++) {
        var lk = state.links[i];
        if (!mask[lk.src] || !mask[lk.tgt]) continue;
        var isSelEdge = hasSel && (lk.src === state.selectedIdx || lk.tgt === state.selectedIdx);
        if (isSelEdge) continue;

        var n1 = state.nodes[lk.src];
        var n2 = state.nodes[lk.tgt];
        var p1 = worldToScreen(n1.x, n1.y);
        var p2 = worldToScreen(n2.x, n2.y);
        if (Math.max(p1.x, p2.x) < -40 || Math.min(p1.x, p2.x) > w + 40 || Math.max(p1.y, p2.y) < -40 || Math.min(p1.y, p2.y) > h + 40) {
          continue;
        }
        ctx.globalAlpha = hasSel ? 0.16 : (lk.status === 1 ? 0.92 : 0.78);
        ctx.lineWidth = lk.status === 1 ? clamp(2.1 * Math.sqrt(state.zoom), 1.6, 3.4) : clamp(1.15 * Math.sqrt(state.zoom), 0.9, 1.9);
        if (lk.agree === 0) {
          ctx.strokeStyle = palette.edgeConflict;
        } else if (lk.status === 1) {
          ctx.strokeStyle = palette.edgeStrong;
        } else {
          ctx.strokeStyle = palette.edgeQuiet;
        }
        if (ctx.setLineDash) {
          ctx.setLineDash(lk.directed === 0 ? [5, 4] : []);
        }
        ctx.beginPath();
        ctx.moveTo(p1.x, p1.y);
        ctx.lineTo(p2.x, p2.y);
        ctx.stroke();

        if (showArrowsAll && lk.directed === 1 && !hasSel) {
          ctx.fillStyle = ctx.strokeStyle;
          drawArrowhead(p1.x, p1.y, p2.x, p2.y, nodeRadius(n2) * clamp(Math.sqrt(state.zoom), 0.75, 1.5), 5.5);
        }
      }

      // Pass 2: Highlighted 1-hop edges for selected node
      if (hasSel) {
        for (var j = 0; j < state.links.length; j++) {
          var hl = state.links[j];
          if (!mask[hl.src] || !mask[hl.tgt]) continue;
          if (hl.src !== state.selectedIdx && hl.tgt !== state.selectedIdx) continue;
          var sn1 = state.nodes[hl.src];
          var sn2 = state.nodes[hl.tgt];
          var sp1 = worldToScreen(sn1.x, sn1.y);
          var sp2 = worldToScreen(sn2.x, sn2.y);
          ctx.globalAlpha = 0.95;
          ctx.lineWidth = hl.status === 1 ? 2.8 : 1.7;
          ctx.strokeStyle = hl.agree === 0 ? palette.edgeConflict : palette.edgeHighlight;
          if (ctx.setLineDash) {
            ctx.setLineDash(hl.directed === 0 ? [5, 4] : []);
          }
          ctx.beginPath();
          ctx.moveTo(sp1.x, sp1.y);
          ctx.lineTo(sp2.x, sp2.y);
          ctx.stroke();

          if (hl.directed === 1) {
            ctx.fillStyle = ctx.strokeStyle;
            drawArrowhead(sp1.x, sp1.y, sp2.x, sp2.y, nodeRadius(sn2) * clamp(Math.sqrt(state.zoom), 0.75, 1.6), 7);
          }
        }
      }
      if (ctx.setLineDash) ctx.setLineDash([]);

      // Pass 3: Nodes
      var radiusScale = clamp(Math.pow(state.zoom, 0.35), 0.75, 1.65);
      for (var k = 0; k < state.nodes.length; k++) {
        if (!mask[k]) continue;
        var nd = state.nodes[k];
        var pt = worldToScreen(nd.x, nd.y);
        if (pt.x < -30 || pt.x > w + 30 || pt.y < -30 || pt.y > h + 30) continue;

        var isSel = k === state.selectedIdx;
        var isHover = k === state.hoverIdx;
        var isNeighbor = hasSel && !!state.neighborSet[k];
        var isHub = nd.nPapers >= 2 || nd.deg >= 4;
        var r = nodeRadius(nd) * radiusScale;

        ctx.globalAlpha = hasSel && !isSel && !isNeighbor ? 0.14 : 0.96;

        if (isHub || isSel) {
          ctx.beginPath();
          ctx.arc(pt.x, pt.y, r + 3.6, 0, Math.PI * 2);
          ctx.fillStyle = palette.halo;
          ctx.fill();
        }

        ctx.beginPath();
        ctx.arc(pt.x, pt.y, r, 0, Math.PI * 2);
        ctx.fillStyle = nodeColor(nd, palette);
        ctx.fill();

        if (isSel || isHover || isNeighbor) {
          ctx.lineWidth = isSel ? 2.4 : 1.6;
          ctx.strokeStyle = palette.ring;
          ctx.stroke();
        } else if (isHub) {
          ctx.lineWidth = 1.25;
          ctx.strokeStyle = palette.bg;
          ctx.stroke();
        }
      }

      // Pass 4: Collision-free progressive labels
      var labelBudget = state.zoom < 0.65 ? 18 : (state.zoom < 1.3 ? 38 : (state.zoom < 2.2 ? 75 : 140));
      var placedBoxes = [];
      var labelsDrawn = 0;

      function tryLabel(idx, priority) {
        var nd = state.nodes[idx];
        var pt = worldToScreen(nd.x, nd.y);
        if (pt.x < 10 || pt.x > w - 10 || pt.y < 14 || pt.y > h - 10) return false;
        var r = nodeRadius(nd) * radiusScale;
        var fontSize = idx === state.selectedIdx ? 12.5 : (nd.nPapers >= 2 ? 11.5 : 10.5);
        ctx.font = (idx === state.selectedIdx || nd.nPapers >= 2 ? '600 ' : '500 ') + fontSize + 'px Inter, system-ui, sans-serif';
        var txt = nd.label.length > 26 ? nd.label.slice(0, 24) + '\u2026' : nd.label;
        var tw = ctx.measureText ? ctx.measureText(txt).width : txt.length * 6.5;
        var lx = pt.x + r + 5;
        var ly = pt.y + fontSize * 0.34;
        if (lx + tw > w - 8) {
          lx = pt.x - r - 5 - tw;
        }
        var box = { x1: lx - 3, y1: ly - fontSize, x2: lx + tw + 3, y2: ly + 3 };
        if (!priority) {
          for (var b = 0; b < placedBoxes.length; b++) {
            var pb = placedBoxes[b];
            if (!(box.x2 < pb.x1 || box.x1 > pb.x2 || box.y2 < pb.y1 || box.y1 > pb.y2)) {
              return false;
            }
          }
        }
        placedBoxes.push(box);
        ctx.globalAlpha = 1;
        ctx.lineWidth = 3;
        ctx.strokeStyle = palette.labelHalo;
        ctx.strokeText(txt, lx, ly);
        ctx.fillStyle = priority ? palette.label : palette.labelMuted;
        ctx.fillText(txt, lx, ly);
        return true;
      }

      if (hasSel && mask[state.selectedIdx]) {
        tryLabel(state.selectedIdx, true);
        Object.keys(state.neighborSet).forEach(function (nidStr) {
          var nIdx = Number(nidStr);
          if (mask[nIdx] && labelsDrawn < 40) {
            if (tryLabel(nIdx, false)) labelsDrawn++;
          }
        });
      }
      if (state.hoverIdx >= 0 && state.hoverIdx !== state.selectedIdx && mask[state.hoverIdx]) {
        tryLabel(state.hoverIdx, true);
      }

      // Nodes are pre-sorted by nPapers desc, deg desc, so scanning 0..N puts hubs first
      for (var m = 0; m < state.nodes.length && labelsDrawn < labelBudget; m++) {
        if (!mask[m] || m === state.selectedIdx || m === state.hoverIdx) continue;
        if (hasSel && !state.neighborSet[m]) continue;
        if (state.zoom < 0.9 && state.nodes[m].nPapers < 2 && state.nodes[m].deg < 3 && labelsDrawn >= 10) {
          continue;
        }
        if (tryLabel(m, false)) labelsDrawn++;
      }

      ctx.restore();
    }

    function findNodeAtScreen(sx, sy) {
      var radiusScale = clamp(Math.pow(state.zoom, 0.35), 0.75, 1.65);
      var bestIdx = -1;
      var bestDist = Infinity;
      for (var i = 0; i < state.nodes.length; i++) {
        if (!state.visibleMask[i]) continue;
        var nd = state.nodes[i];
        var pt = worldToScreen(nd.x, nd.y);
        var hitR = Math.max(10, nodeRadius(nd) * radiusScale + 5);
        var d = Math.hypot(sx - pt.x, sy - pt.y);
        if (d <= hitR && d < bestDist) {
          bestDist = d;
          bestIdx = i;
        }
      }
      return bestIdx;
    }

    function updateTooltip(idx, sx, sy) {
      if (!tooltip) return;
      if (idx < 0 || !state.nodes[idx]) {
        tooltip.hidden = true;
        return;
      }
      var nd = state.nodes[idx];
      clearEl(tooltip);
      tooltip.appendChild(mk('strong', null, nd.label));
      var metaParts = [KIND_LABELS[nd.kind] || nd.kind];
      if (nd.hasReg && nd.key) metaParts.push(nd.key);
      metaParts.push(formatCount(nd.nPapers, 'paper') + ' \u00b7 ' + formatCount(nd.nClaims, 'claim'));
      tooltip.appendChild(mk('div', 'muted', metaParts.join(' \u00b7 ')));
      if (tooltip.style) {
        tooltip.style.left = Math.min(state.width - 210, Math.max(8, sx + 14)) + 'px';
        tooltip.style.top = Math.max(8, sy - 10) + 'px';
      }
      tooltip.hidden = false;
    }

    function selectNode(idx, opts) {
      var o = opts || {};
      state.selectedIdx = idx;
      state.neighborSet = {};
      state.apiLinksData = null;
      state.apiReqSeq += 1;
      if (idx >= 0 && state.adj[idx]) {
        state.adj[idx].forEach(function (item) {
          state.neighborSet[item.other] = true;
        });
        if (o.fly && state.nodes[idx]) {
          var nd = state.nodes[idx];
          animateCamera(nd.x, nd.y, Math.max(state.zoom, 1.65), !!o.immediate);
        }
        if (state.apiReady) {
          fetchInspectorNodeLinks(idx);
        }
      }
      renderInspector();
      scheduleDraw();
    }

    function filterLedgerBelow(term, apiNodeId) {
      var ledgerInput = document.getElementById('claims-map-filter');
      if (!ledgerInput) return;
      ledgerInput.value = term;
      ledgerInput._a4bApiNodeId = apiNodeId || '';
      if (typeof Event === 'function' && typeof ledgerInput.dispatchEvent === 'function') {
        var ev = new Event('input', { bubbles: true });
        ev._apiNodeId = apiNodeId || '';
        ledgerInput.dispatchEvent(ev);
      }
      if (typeof ledgerInput.scrollIntoView === 'function') {
        ledgerInput.scrollIntoView({ behavior: prefersReducedMotion() ? 'auto' : 'smooth', block: 'center' });
      }
      if (typeof ledgerInput.focus === 'function') {
        ledgerInput.focus();
      }
    }

    function copyTextWithFeedback(btn, text) {
      var prev = btn.textContent;
      function showTemp(label) {
        btn.textContent = label;
        setTimeout(function () { btn.textContent = prev; }, 1600);
      }
      if (navigator && navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
        Promise.resolve(navigator.clipboard.writeText(text)).then(
          function () { showTemp('Copied!'); },
          function () { showTemp('Copy failed'); }
        );
      } else {
        showTemp('Copy manually');
      }
    }

    function renderInspector() {
      if (!inspector) return;
      clearEl(inspector);

      if (!state.nodes.length) {
        inspector.appendChild(mk('h4', null, 'Network overview'));
        inspector.appendChild(mk('p', 'muted', 'No connected claim links loaded yet.'));
        return;
      }

      if (state.selectedIdx < 0 || !state.nodes[state.selectedIdx]) {
        inspector.appendChild(mk('h4', null, 'Network overview'));
        inspector.appendChild(
          mk(
            'p',
            'map-inspector-sub muted',
            'Click any node or search by gene, disease, drug, or ID to inspect its connections and papers.'
          )
        );

        var stats = mk('div', 'map-inspector-stats');
        var multiNodes = 0;
        var edgeLinks = 0;
        for (var i = 0; i < state.nodes.length; i++) if (state.nodes[i].nPapers >= 2) multiNodes++;
        for (var j = 0; j < state.links.length; j++) if (state.links[j].status === 1) edgeLinks++;
        if (state.meta && state.meta.truncated) {
          var totNodes = Number(state.meta.total_nodes || state.nodes.length);
          var totLinks = Number(state.meta.total_links || state.links.length);
          stats.appendChild(mk('span', 'map-stat-pill', state.nodes.length.toLocaleString() + ' of ' + totNodes.toLocaleString() + ' nodes'));
          stats.appendChild(mk('span', 'map-stat-pill', state.links.length.toLocaleString() + ' of ' + totLinks.toLocaleString() + ' links'));
        } else {
          stats.appendChild(mk('span', 'map-stat-pill', formatCount(state.nodes.length, 'node')));
          stats.appendChild(mk('span', 'map-stat-pill', formatCount(state.links.length, 'link')));
        }
        if (edgeLinks > 0) stats.appendChild(mk('span', 'map-stat-pill is-edge', formatCount(edgeLinks, '2+ paper edge')));
        if (multiNodes > 0) stats.appendChild(mk('span', 'map-stat-pill', formatCount(multiNodes, 'multi-paper entity', 'multi-paper entities')));
        inspector.appendChild(stats);

        inspector.appendChild(mk('div', 'map-inspector-label', 'Top connected hubs'));
        var hubList = mk('div', 'map-hub-list');
        var added = 0;
        for (var h = 0; h < state.nodes.length && added < 8; h++) {
          if (!state.visibleMask[h]) continue;
          (function (hubIdx) {
            var nd = state.nodes[hubIdx];
            var btn = mk('button', 'map-hub-item');
            btn.setAttribute('type', 'button');
            btn.setAttribute('data-map-hub-btn', String(hubIdx));
            btn.appendChild(mk('span', 'map-hub-name', nd.label));
            btn.appendChild(
              mk('span', 'map-hub-meta muted', formatCount(nd.nPapers, 'paper') + ' \u00b7 ' + formatCount(nd.deg, 'link'))
            );
            btn.addEventListener('click', function () {
              selectNode(hubIdx, { fly: true });
            });
            hubList.appendChild(btn);
          })(h);
          added++;
        }
        inspector.appendChild(hubList);
        return;
      }

      var sel = state.nodes[state.selectedIdx];
      var head = mk('div', 'map-inspector-head');
      head.appendChild(mk('h4', null, sel.label));
      var clearBtn = mk('button', 'btn-secondary-sm', 'Clear');
      clearBtn.setAttribute('type', 'button');
      clearBtn.setAttribute('data-map-clear', '1');
      clearBtn.addEventListener('click', function () {
        selectNode(-1);
      });
      head.appendChild(clearBtn);
      inspector.appendChild(head);

      var badges = mk('div', 'map-inspector-stats');
      badges.appendChild(mk('span', 'map-stat-pill', KIND_LABELS[sel.kind] || sel.kind));
      if (sel.hasReg && sel.key) badges.appendChild(mk('span', 'map-stat-pill code-id', sel.key));
      var selMeta = currentNodeLayerMeta(state.selectedIdx);
      if (selMeta && Array.isArray(selMeta.mods) && selMeta.mods.length) {
        badges.appendChild(mk('span', 'map-stat-pill is-modality', selMeta.mods.map(formatModalityName).join(' \u00b7 ')));
      }
      if (selMeta && Array.isArray(selMeta.species) && selMeta.species.length) {
        badges.appendChild(mk('span', 'map-stat-pill', selMeta.species.join(' \u00b7 ')));
      }
      badges.appendChild(mk('span', 'map-stat-pill', formatCount(sel.nPapers, 'paper')));
      badges.appendChild(mk('span', 'map-stat-pill', formatCount(sel.nClaims, 'claim')));
      inspector.appendChild(badges);

      var apiData = state.apiLinksData;
      var conceptGroups = [];
      if (apiData && Array.isArray(apiData.concept_groups) && apiData.concept_groups.length) {
        conceptGroups = apiData.concept_groups;
      } else if (selMeta && selMeta.cg && state.layersData && Array.isArray(state.layersData.concept_groups)) {
        state.layersData.concept_groups.forEach(function (g) {
          if (g.id === selMeta.cg) conceptGroups.push(g);
        });
      }
      if (conceptGroups.length) {
        var cgBox = mk('div', 'map-concept-groups');
        conceptGroups.forEach(function (cg) {
          var row = mk('div', 'map-concept-group-row muted');
          var groupId = String(cg.id || cg.group_id || '');
          var canonLbl = String(cg.canonical_label || cg.label || '').toLowerCase();
          row.appendChild(mk('span', null, 'Concept group (' + String(cg.canonical_label || cg.label || '') + '): '));
          var sibs = Array.isArray(cg.members) ? cg.members : [];
          sibs.forEach(function (mem, sIdx) {
            if (sIdx > 0) row.appendChild(mk('span', null, ' \u00b7 '));
            var rawMemKind = String(mem.member_role || mem.kind || '');
            var memKind = rawMemKind.replace(/_/g, ' ');
            var targetUiKind = rawMemKind === 'pathway_or_process' ? 'other' : rawMemKind;
            var memLbl = String(mem.label || '').toLowerCase();
            var matchIdx = -1;
            for (var ni = 0; ni < state.nodes.length; ni++) {
              if (ni === state.selectedIdx) continue;
              if (state.nodes[ni].kind !== targetUiKind) continue;
              var nodeMetaNi = currentNodeLayerMeta(ni);
              var sameCg = !!(groupId && nodeMetaNi && nodeMetaNi.cg === groupId);
              var nodeLbl = String(state.nodes[ni].label || '').toLowerCase();
              if (state.nodes[ni].label === mem.label || (memLbl && nodeLbl === memLbl) || (canonLbl && nodeLbl === canonLbl) || sameCg) {
                matchIdx = ni;
                break;
              }
            }
            if (matchIdx >= 0) {
              var sibBtn = mk('button', 'map-conn-jump', memKind);
              sibBtn.setAttribute('type', 'button');
              sibBtn.addEventListener('click', function () {
                selectNode(matchIdx, { fly: true });
              });
              row.appendChild(sibBtn);
            } else {
              row.appendChild(mk('span', null, memKind));
            }
          });
          cgBox.appendChild(row);
        });
        inspector.appendChild(cgBox);
      }

      var actions = mk('div', 'map-inspector-actions');
      var filterBtn = mk('button', 'btn-secondary-sm', 'Filter ledger below');
      filterBtn.setAttribute('type', 'button');
      filterBtn.setAttribute('data-map-filter-ledger', '1');
      filterBtn.addEventListener('click', function () {
        filterLedgerBelow(sel.label, apiNodeIdFor(sel));
      });
      actions.appendChild(filterBtn);

      if (sel.hasReg) {
        var promptTxt = buildAgentPrompt(siteUrl, sel.label);
        var promptBtn = mk('button', 'btn-secondary-sm', 'Copy agent prompt');
        promptBtn.setAttribute('type', 'button');
        promptBtn.setAttribute('data-map-copy-prompt', '1');
        promptBtn.setAttribute('data-last-prompt', promptTxt);
        promptBtn.addEventListener('click', function () {
          copyTextWithFeedback(promptBtn, promptTxt);
        });
        actions.appendChild(promptBtn);
        inspector.appendChild(actions);
        inspector.appendChild(mk('code', 'map-prompt-preview', promptTxt));
      } else {
        inspector.appendChild(actions);
      }

      var entityCurie = extractEntityCurie(sel);
      if (entityCurie) {
        probeDynamicFeeds(function (enabled) {
          if (!enabled) return;
          if (!state.nodes[state.selectedIdx] || extractEntityCurie(state.nodes[state.selectedIdx]) !== entityCurie) return;
          var feedRel = '/feeds/entity/' + entityCurie + '.xml';
          var feedAbs = String(siteUrl || 'https://agents4bio.com').replace(/\/+$/, '') + feedRel;
          var feedLink = mk('a', 'btn-secondary-sm', 'Entity feed (Atom)');
          feedLink.setAttribute('href', feedRel);
          actions.appendChild(feedLink);
          var copyFeedBtn = mk('button', 'btn-secondary-sm', 'Copy entity feed');
          copyFeedBtn.setAttribute('type', 'button');
          copyFeedBtn.addEventListener('click', function () {
            copyTextWithFeedback(copyFeedBtn, feedAbs);
          });
          actions.appendChild(copyFeedBtn);
        });
      }

      if (apiData && Array.isArray(apiData.links)) {
        var apiLinks = apiData.links;
        var apiTotal = Number(apiData.total || apiLinks.length);
        inspector.appendChild(mk('div', 'map-inspector-label', 'Connected links (' + apiTotal.toLocaleString() + ')'));
        var apiList = mk('div', 'map-inspector-links');
        var apiCap = Math.min(apiLinks.length, 25);
        for (var a = 0; a < apiCap; a++) {
          (function (rec) {
            var selApiId = apiNodeIdFor(sel);
            var isOut = (selApiId && rec.source_id)
              ? (rec.source_id === selApiId)
              : ((sel.key && rec.sk === sel.key) || rec.s === sel.label);
            var otherLabel = isOut ? rec.t : rec.s;
            var otherKey = isOut ? rec.tk : rec.sk;
            var otherIdx = (otherKey && Object.prototype.hasOwnProperty.call(nodeIdxByKey, otherKey)) ? nodeIdxByKey[otherKey] : -1;
            var selMod = isOut ? (rec.sm || '') : (rec.tm || '');
            if (!selMod) selMod = nodeModalitySuffix(sel, selMeta);
            var otherMod = isOut ? (rec.tm || '') : (rec.sm || '');
            if (!otherMod && otherIdx >= 0) {
              otherMod = nodeModalitySuffix(state.nodes[otherIdx], currentNodeLayerMeta(otherIdx));
            }
            var selDisplay = sel.label + (selMod ? ' (' + selMod + ')' : '');
            var otherDisplay = otherLabel + (otherMod ? ' (' + otherMod + ')' : '');
            var isEdge = rec.st === 'edge';
            var card = mk('div', 'map-conn-card' + (isEdge ? ' is-edge' : ''));
            var top = mk('div', 'map-conn-top');
            var arrow = rec.dir ? (isOut ? ' \u2192 ' : ' \u2190 ') : ' \u2194 ';
            top.appendChild(mk('span', 'map-conn-verb muted', (isOut ? selDisplay : otherDisplay) + arrow));
            top.appendChild(mk('span', 'muted', String(rec.p || '') + ' \u00b7 '));
            if (otherIdx >= 0) {
              var jumpBtn = mk('button', 'map-conn-jump', otherDisplay);
              jumpBtn.setAttribute('type', 'button');
              jumpBtn.addEventListener('click', function () {
                selectNode(otherIdx, { fly: true });
              });
              top.appendChild(jumpBtn);
            } else {
              top.appendChild(mk('span', '', otherDisplay));
            }
            card.appendChild(top);

            var meta = mk('div', 'map-conn-meta');
            if (isEdge) meta.appendChild(mk('span', 'map-stat-pill is-edge', 'Edge (' + rec.np + 'p)'));
            var dc = rec.d === 'increase' ? 0 : (rec.d === 'decrease' ? 1 : (rec.d === 'null' ? 2 : ((rec.d === 'absent' && typeof DIR_META !== 'undefined' && DIR_META[4]) ? 4 : 3)));
            var dm = dirMetaFor(dc, !!rec.dir);
            meta.appendChild(mk('span', 'map-dir-tag ' + dm.cls, rec.da ? dm.text : 'x directions differ'));
            meta.appendChild(mk('span', 'muted', formatCount(Number(rec.nc || 0), 'claim')));
            if (rec.bundle) appendBundleBadges(meta, rec.bundle);
            card.appendChild(meta);

            var pids = Array.isArray(rec.pids) ? rec.pids : (Array.isArray(rec.papers) ? rec.papers.map(function (p) { return p.id; }) : []);
            if (pids.length) {
              var shownPids = pids.slice(0, 3).join(', ');
              if (Number(rec.np || 0) > Math.min(3, pids.length)) {
                shownPids += ' (+' + (Number(rec.np || 0) - Math.min(3, pids.length)).toLocaleString() + ' more)';
              }
              card.appendChild(mk('div', 'code-id muted map-conn-papers', shownPids));
            }
            if (rec.bundle && rec.bundle.context_diff && (rec.bundle.strict_link_count > 1 || state.layer === 'bundle' || rec.bundle.modality_discordant || rec.bundle.form_discordant)) {
              var apiDiffEl = renderContextDiffBlock(rec.bundle.context_diff);
              if (apiDiffEl) card.appendChild(apiDiffEl);
            }
            apiList.appendChild(card);
          })(apiLinks[a]);
        }
        if (apiTotal > apiCap) {
          apiList.appendChild(mk('div', 'muted map-conn-more', '+ ' + (apiTotal - apiCap).toLocaleString() + ' more links (see ledger below)'));
        }
        inspector.appendChild(apiList);
        return;
      }

      var conns = (state.adj[state.selectedIdx] || []).slice();
      conns.sort(function (a, b) {
        if (a.link.status !== b.link.status) return b.link.status - a.link.status;
        if (a.link.nPapers !== b.link.nPapers) return b.link.nPapers - a.link.nPapers;
        return b.link.nClaims - a.link.nClaims;
      });
      inspector.appendChild(mk('div', 'map-inspector-label', 'Connected links (' + conns.length + ')'));

      var list = mk('div', 'map-inspector-links');
      var cap = Math.min(conns.length, 25);
      for (var c = 0; c < cap; c++) {
        (function (item) {
          var lk = item.link;
          var other = state.nodes[item.other];
          var selMod = nodeModalitySuffix(sel, selMeta);
          var otherMod = nodeModalitySuffix(other, currentNodeLayerMeta(item.other));
          var selDisplay = sel.label + (selMod ? ' (' + selMod + ')' : '');
          var otherDisplay = other.label + (otherMod ? ' (' + otherMod + ')' : '');
          var card = mk('div', 'map-conn-card' + (lk.status === 1 ? ' is-edge' : ''));
          var top = mk('div', 'map-conn-top');
          var arrow = lk.directed ? (item.isOut ? ' \u2192 ' : ' \u2190 ') : ' \u2194 ';
          top.appendChild(mk('span', 'map-conn-verb muted', (item.isOut ? selDisplay : otherDisplay) + arrow));
          var jumpBtn = mk('button', 'map-conn-jump', otherDisplay);
          jumpBtn.setAttribute('type', 'button');
          jumpBtn.addEventListener('click', function () {
            selectNode(item.other, { fly: true });
          });
          top.appendChild(mk('span', 'muted', lk.verb + ' \u00b7 '));
          top.appendChild(jumpBtn);
          card.appendChild(top);

          var meta = mk('div', 'map-conn-meta');
          if (lk.status === 1) {
            meta.appendChild(mk('span', 'map-stat-pill is-edge', 'Edge (' + lk.nPapers + 'p)'));
          }
          var dm = dirMetaFor(lk.dirCode, lk.directed === 1);
          meta.appendChild(mk('span', 'map-dir-tag ' + dm.cls, lk.agree ? dm.text : 'x directions differ'));
          meta.appendChild(mk('span', 'muted', formatCount(lk.nClaims, 'claim')));
          var lMeta = currentLinkLayerMeta(lk.idx);
          if (lMeta) appendBundleBadges(meta, lMeta);
          card.appendChild(meta);

          if (lk.samplePapers && lk.samplePapers.length) {
            var papersLine = lk.samplePapers.join(', ');
            if (lk.nPapers > lk.samplePapers.length) {
              papersLine += ' (+' + (lk.nPapers - lk.samplePapers.length).toLocaleString() + ' more)';
            }
            card.appendChild(mk('div', 'code-id muted map-conn-papers', papersLine));
          }
          if (lMeta && lMeta.cd && (lMeta.n_strict > 1 || state.layer === 'bundle' || lMeta.md || lMeta.fd)) {
            var staticDiffEl = renderContextDiffBlock(lMeta.cd);
            if (staticDiffEl) card.appendChild(staticDiffEl);
          }
          list.appendChild(card);
        })(conns[c]);
      }
      if (conns.length > cap) {
        list.appendChild(
          mk('div', 'muted map-conn-more', '+ ' + (conns.length - cap) + ' more links (see full SQLite map or ledger below)')
        );
      }
      inspector.appendChild(list);
    }

    function pickPaperTargetNode(nodesList) {
      var bestIdx = -1;
      var bestScore = -1;
      for (var i = 0; i < nodesList.length; i++) {
        var idx = Number(nodesList[i]);
        if (!state.visibleMask[idx] || !state.nodes[idx]) continue;
        var sc = (state.nodes[idx].nPapers * 1000) + state.nodes[idx].deg;
        if (sc > bestScore) {
          bestScore = sc;
          bestIdx = idx;
        }
      }
      return bestIdx;
    }

    function updateSearchDropdown() {
      if (!searchInput || !searchResults) return;
      var q = (searchInput.value || '').trim().toLowerCase();
      clearEl(searchResults);
      if (!q) {
        searchResults.hidden = true;
        return;
      }
      var paperMatches = [];
      for (var p = 0; p < state.papers.length; p++) {
        var pap = state.papers[p];
        if (pap.id.toLowerCase().indexOf(q) >= 0) {
          var targetNode = pickPaperTargetNode(pap.nodes);
          if (targetNode >= 0) {
            paperMatches.push({ paper: pap, nodeIdx: targetNode });
          }
        }
      }
      var matches = [];
      var totalMatches = 0;
      for (var i = 0; i < state.nodes.length; i++) {
        var nd = state.nodes[i];
        if (!state.visibleMask[i]) continue;
        if (nd.label.toLowerCase().indexOf(q) >= 0 || (nd.key && nd.key.toLowerCase().indexOf(q) >= 0)) {
          totalMatches++;
          if (matches.length < 8) matches.push(i);
        }
      }
      if (!matches.length && !paperMatches.length) {
        searchResults.appendChild(mk('div', 'map-search-empty muted', 'No matching nodes or papers in current filter'));
        searchResults.hidden = false;
        return;
      }
      paperMatches.slice(0, 4).forEach(function (pm) {
        var pItem = mk('button', 'map-search-item');
        pItem.setAttribute('type', 'button');
        pItem.appendChild(mk('span', 'map-search-label code-id', pm.paper.id));
        pItem.appendChild(mk('span', 'muted', 'Paper \u00b7 ' + formatCount(pm.paper.nodes.length, 'node')));
        pItem.addEventListener('click', function () {
          searchResults.hidden = true;
          selectNode(pm.nodeIdx, { fly: true });
          filterLedgerBelow(pm.paper.id);
        });
        searchResults.appendChild(pItem);
      });
      matches.forEach(function (mIdx) {
        var nd = state.nodes[mIdx];
        var item = mk('button', 'map-search-item');
        item.setAttribute('type', 'button');
        item.appendChild(mk('span', 'map-search-label', nd.label));
        item.appendChild(mk('span', 'muted', (KIND_LABELS[nd.kind] || nd.kind) + ' \u00b7 ' + nd.nPapers + 'p'));
        item.addEventListener('click', function () {
          searchResults.hidden = true;
          selectNode(mIdx, { fly: true });
        });
        searchResults.appendChild(item);
      });
      if (totalMatches > matches.length) {
        searchResults.appendChild(
          mk('div', 'map-search-more muted', 'Showing ' + matches.length + ' of ' + totalMatches.toLocaleString() + ' matches')
        );
      }
      searchResults.hidden = false;
    }

    function syncLayerControls() {
      layerBtns.forEach(function (b) {
        b.setAttribute('aria-pressed', (b.getAttribute('data-map-layer') || 'strict') === state.layer ? 'true' : 'false');
      });
      if (orthologChk) orthologChk.checked = !!state.orthologs;
    }

    function switchLayer(nextLayer, nextOrthologs) {
      state.layer = nextLayer;
      state.orthologs = !!nextOrthologs;
      syncLayerControls();
      state.selectedIdx = -1;
      state.hoverIdx = -1;
      state.neighborSet = {};
      state.apiLinksData = null;
      var cacheKey = layerMetaKey(state.layer, state.orthologs);
      if (state.graphCache[cacheKey]) {
        loadPayload(state.graphCache[cacheKey], cacheKey);
        return;
      }
      var reqSeq = ++state.graphReqSeq;
      var url = graphUrlFor(state.layer, state.orthologs);
      if (statusEl) statusEl.textContent = 'Loading layer\u2026';
      fetch(url)
        .then(function (res) {
          if (!res.ok) throw new Error('HTTP ' + res.status);
          return res.json();
        })
        .then(function (data) {
          if (reqSeq !== state.graphReqSeq) return;
          loadPayload(data, cacheKey);
        })
        .catch(function () {
          if (reqSeq !== state.graphReqSeq) return;
          if (statusEl) statusEl.textContent = 'Interactive graph unavailable (open over HTTP(S) or use links below).';
          renderInspector();
        });
    }

    function wireInteractions() {
      layerBtns.forEach(function (btn) {
        btn.addEventListener('click', function () {
          var targetLayer = btn.getAttribute('data-map-layer') || 'strict';
          var nextOrth = targetLayer === 'bundle' ? state.orthologs : false;
          switchLayer(targetLayer, nextOrth);
        });
      });

      if (orthologChk) {
        orthologChk.addEventListener('change', function () {
          var checked = !!orthologChk.checked;
          var targetLayer = checked ? 'bundle' : state.layer;
          switchLayer(targetLayer, checked);
        });
      }

      filterBtns.forEach(function (btn) {
        btn.addEventListener('click', function () {
          state.filterMode = btn.getAttribute('data-map-filter') || 'all';
          filterBtns.forEach(function (b) {
            b.setAttribute('aria-pressed', b === btn ? 'true' : 'false');
          });
          recomputeVisibility();
          renderInspector();
          scheduleDraw();
        });
      });

      kindBtns.forEach(function (btn) {
        btn.addEventListener('click', function () {
          var grp = btn.getAttribute('data-map-kind-toggle') || 'other';
          var nowHidden = !state.hiddenGroups[grp];
          state.hiddenGroups[grp] = nowHidden;
          btn.setAttribute('aria-pressed', nowHidden ? 'false' : 'true');
          if (btn.classList) btn.classList.toggle('is-muted', nowHidden);
          recomputeVisibility();
          renderInspector();
          scheduleDraw();
        });
      });

      zoomBtns.forEach(function (btn) {
        btn.addEventListener('click', function () {
          var act = btn.getAttribute('data-map-zoom');
          if (act === 'in') animateCamera(state.camX, state.camY, state.zoom * 1.4, false);
          else if (act === 'out') animateCamera(state.camX, state.camY, state.zoom / 1.4, false);
          else if (act === 'fit') fitAll(false);
          else if (act === 'cluster') fitLargestCluster();
        });
      });

      if (searchInput) {
        searchInput.addEventListener('input', updateSearchDropdown);
        searchInput.addEventListener('keydown', function (ev) {
          if (ev.key === 'Enter' && searchResults) {
            var first = searchResults.querySelector('button.map-search-item');
            if (first) first.click();
          } else if (ev.key === 'Escape' && searchResults) {
            searchResults.hidden = true;
          }
        });
      }

      if (canvas) {
        var dragging = false;
        var moved = false;
        var downX = 0;
        var downY = 0;
        var startCamX = 0;
        var startCamY = 0;

        canvas.addEventListener('pointerdown', function (ev) {
          canvasActive = true;
          dragging = true;
          moved = false;
          downX = ev.clientX;
          downY = ev.clientY;
          startCamX = state.camX;
          startCamY = state.camY;
          if (canvas.setPointerCapture && ev.pointerId !== undefined) {
            try { canvas.setPointerCapture(ev.pointerId); } catch (err) {}
          }
        });

        canvas.addEventListener('pointermove', function (ev) {
          var rect = canvas.getBoundingClientRect ? canvas.getBoundingClientRect() : { left: 0, top: 0 };
          var sx = ev.clientX - rect.left;
          var sy = ev.clientY - rect.top;
          if (dragging) {
            var dx = ev.clientX - downX;
            var dy = ev.clientY - downY;
            if (Math.hypot(dx, dy) > 4) moved = true;
            state.camX = startCamX - dx / state.zoom;
            state.camY = startCamY - dy / state.zoom;
            updateTooltip(-1, sx, sy);
            scheduleDraw();
            return;
          }
          var hit = findNodeAtScreen(sx, sy);
          if (hit !== state.hoverIdx) {
            state.hoverIdx = hit;
            if (canvas.style) canvas.style.cursor = hit >= 0 ? 'pointer' : 'grab';
            scheduleDraw();
          }
          updateTooltip(hit, sx, sy);
        });

        canvas.addEventListener('pointerup', function (ev) {
          if (!dragging) return;
          dragging = false;
          if (!moved) {
            var rect = canvas.getBoundingClientRect ? canvas.getBoundingClientRect() : { left: 0, top: 0 };
            var hit = findNodeAtScreen(ev.clientX - rect.left, ev.clientY - rect.top);
            selectNode(hit);
          }
        });

        canvas.addEventListener('pointerleave', function () {
          state.hoverIdx = -1;
          updateTooltip(-1, 0, 0);
          scheduleDraw();
        });

        canvas.addEventListener('wheel', function (ev) {
          if (!(ev.ctrlKey || ev.metaKey || canvasActive)) return;
          ev.preventDefault();
          var rect = canvas.getBoundingClientRect ? canvas.getBoundingClientRect() : { left: 0, top: 0 };
          var sx = ev.clientX - rect.left;
          var sy = ev.clientY - rect.top;
          var before = screenToWorld(sx, sy);
          var factor = ev.deltaY < 0 ? 1.15 : (1 / 1.15);
          state.zoom = clamp(state.zoom * factor, 0.12, 10);
          var after = screenToWorld(sx, sy);
          state.camX += before.x - after.x;
          state.camY += before.y - after.y;
          scheduleDraw();
        }, { passive: false });

        document.addEventListener('pointerdown', function (ev) {
          if (!ev || ev.target !== canvas) canvasActive = false;
        });
      }

      document.addEventListener('a4b:themechange', function () {
        scheduleDraw();
      });

      if (typeof ResizeObserver === 'function' && canvas && canvas.parentElement) {
        new ResizeObserver(resizeCanvas).observe(canvas.parentElement);
      } else if (typeof window.addEventListener === 'function') {
        window.addEventListener('resize', resizeCanvas);
      }
    }

    function loadPayload(data, cacheKey) {
      if (!data || !Array.isArray(data.nodes) || !Array.isArray(data.links)) {
        throw new Error('Invalid graph payload');
      }
      var keyToStore = cacheKey || layerMetaKey(state.layer, state.orthologs);
      state.graphCache[keyToStore] = data;
      state.loaded = true;
      state.meta = data.meta && typeof data.meta === 'object' ? data.meta : null;
      if (staticFallback) {
        staticFallback.hidden = true;
      }
      state.nodes = data.nodes.map(function (row) {
        return {
          idx: row[0],
          label: String(row[1] || ''),
          kind: String(row[2] || 'other'),
          key: String(row[3] || ''),
          hasReg: !!row[4],
          nPapers: Number(row[5] || 0),
          nClaims: Number(row[6] || 0),
          deg: Number(row[7] || 0),
          comp: Number(row[8] || 0),
          x: Number(row[9] || 0),
          y: Number(row[10] || 0),
          id: (row.length > 11 && row[11]) ? String(row[11]) : ''
        };
      });
      state.compSizes = {};
      nodeIdxByKey = Object.create(null);
      for (var i = 0; i < state.nodes.length; i++) {
        var cid = state.nodes[i].comp;
        state.compSizes[cid] = (state.compSizes[cid] || 0) + 1;
        if (state.nodes[i].hasReg && state.nodes[i].key) {
          nodeIdxByKey[state.nodes[i].key] = i;
        }
      }
      state.adj = state.nodes.map(function () { return []; });
      state.links = data.links.map(function (row, rowIdx) {
        var lk = {
          idx: rowIdx,
          src: Number(row[0]),
          tgt: Number(row[1]),
          status: Number(row[2] || 0),
          directed: Number(row[3] || 0),
          dirCode: Number(row[4] !== undefined ? row[4] : 3),
          agree: Number(row[5] !== undefined ? row[5] : 1),
          nPapers: Number(row[6] || 0),
          nClaims: Number(row[7] || 0),
          verb: String(row[8] || ''),
          rule: String(row[9] || 'papers'),
          samplePapers: Array.isArray(row[10]) ? row[10] : []
        };
        if (state.adj[lk.src] && state.adj[lk.tgt]) {
          state.adj[lk.src].push({ other: lk.tgt, link: lk, isOut: true });
          if (lk.src !== lk.tgt) {
            state.adj[lk.tgt].push({ other: lk.src, link: lk, isOut: false });
          }
        }
        return lk;
      });
      state.papers = Array.isArray(data.papers)
        ? data.papers.map(function (row) {
            return {
              id: String(row[0] || ''),
              nodes: Array.isArray(row[1]) ? row[1] : []
            };
          }).filter(function (p) { return !!p.id; })
        : [];
      resizeCanvas();
      recomputeVisibility();
      fitClusterCore(true);
      renderInspector();
      scheduleDraw();
    }

    wireInteractions();
    syncLayerControls();
    probeMapApi();
    if (typeof fetch === 'function') {
      if (layersSrc) {
        fetch(layersSrc)
          .then(function (res) {
            if (!res.ok) throw new Error('HTTP ' + res.status);
            return res.json();
          })
          .then(function (ldata) {
            if (ldata && typeof ldata === 'object') {
              state.layersData = ldata;
              if (state.loaded) renderInspector();
            }
          })
          .catch(function () {});
      }
      var initialUrl = graphUrlFor(state.layer, state.orthologs);
      var initialKey = layerMetaKey(state.layer, state.orthologs);
      fetch(initialUrl)
        .then(function (res) {
          if (!res.ok) throw new Error('HTTP ' + res.status);
          return res.json();
        })
        .then(function (data) {
          loadPayload(data, initialKey);
        })
        .catch(function () {
          if (statusEl) statusEl.textContent = 'Interactive graph unavailable (open over HTTP(S) or use links below).';
          renderInspector();
        });
    }
  }

  document.querySelectorAll('[data-map-network]').forEach(initStage);
})();
