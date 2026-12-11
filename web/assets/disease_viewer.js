/* Agents for Biology - Client Disease Viewer (DOM-only, zero dependencies) */
(function () {
  'use strict';

  var MONDO_RE = /^MONDO_[0-9]{7}$/;
  var CONTROL_WS_RE = /[\u0000-\u0020\u007f-\u009f]/;

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function clearNode(node) {
    while (node.firstChild) {
      node.removeChild(node.firstChild);
    }
  }

  function validHttpsUrl(url) {
    if (typeof url !== 'string') return '';
    var trimmed = url.trim();
    if (trimmed.indexOf('https://') !== 0) return '';
    if (CONTROL_WS_RE.test(trimmed)) return '';
    return trimmed;
  }

  function extractQueryState() {
    var raw = '';
    var hasParam = false;
    try {
      var params = new URLSearchParams(window.location.search || '');
      if (params.has('id')) {
        hasParam = true;
        raw = params.get('id') || '';
      }
    } catch (err) {
      raw = '';
    }
    if (!hasParam && window.location.hash) {
      var hash = window.location.hash.replace(/^#/, '');
      if (hash.indexOf('id=') === 0) {
        hasParam = true;
        try {
          raw = new URLSearchParams(hash).get('id') || '';
        } catch (err2) {
          raw = hash.slice(3);
        }
      } else if (hash) {
        hasParam = true;
        raw = hash;
      }
    }
    var trimmed = String(raw);
    var candidate = trimmed.indexOf('MONDO:') === 0 ? 'MONDO_' + trimmed.slice(6) : trimmed;
    return {
      hasParam: hasParam,
      raw: trimmed,
      validId: MONDO_RE.test(candidate) ? candidate : ''
    };
  }

  function fetchJsonTimeout(url, timeoutMs) {
    if (typeof fetch !== 'function') {
      return Promise.reject(new Error('fetch unavailable'));
    }
    var ctrl = typeof AbortController === 'function' ? new AbortController() : null;
    var timer = null;
    return new Promise(function (resolve, reject) {
      var settled = false;
      function cleanup() {
        settled = true;
        if (timer !== null) {
          clearTimeout(timer);
          timer = null;
        }
      }
      if (timeoutMs > 0) {
        timer = setTimeout(function () {
          if (settled) return;
          settled = true;
          if (ctrl) {
            try {
              ctrl.abort();
            } catch (e) {}
          }
          var err = new Error('request timed out');
          err.status = 504;
          reject(err);
        }, timeoutMs);
      }
      var opts = ctrl ? { signal: ctrl.signal } : {};
      Promise.resolve(fetch(url, opts))
        .then(function (res) {
          if (!res || !res.ok) {
            var httpErr = new Error('HTTP ' + (res ? res.status : 'error'));
            httpErr.status = res ? res.status : 0;
            httpErr.isApiServer = false;
            if (res && typeof res.json === 'function') {
              return Promise.resolve(res.json()).then(
                function (errBody) {
                  if (errBody && typeof errBody === 'object' && typeof errBody.error === 'string') {
                    httpErr.isApiServer = true;
                    httpErr.apiMessage = errBody.error;
                  }
                  throw httpErr;
                },
                function () {
                  throw httpErr;
                }
              );
            }
            throw httpErr;
          }
          return res.json();
        })
        .then(
          function (data) {
            if (settled) return;
            cleanup();
            resolve(data);
          },
          function (err) {
            if (settled) return;
            cleanup();
            reject(err);
          }
        );
    });
  }

  function formatScore(val) {
    if (typeof val !== 'number' || !isFinite(val)) return 'n/a';
    return val.toFixed(3);
  }

  function renderReviewedIndex(container, indexDoc) {
    var rows = indexDoc && Array.isArray(indexDoc.diseases) ? indexDoc.diseases : [];
    if (!rows.length) return;
    var sec = el('section', 'page-section');
    var head = el('div', 'section-head');
    head.appendChild(el('h2', '', 'Reviewed stored disease views (' + rows.length + ')'));
    sec.appendChild(head);
    var grid = el('div', 'cards-grid');
    for (var i = 0; i < rows.length; i++) {
      var r = rows[i];
      if (!r || !MONDO_RE.test(String(r.disease_id || ''))) continue;
      var card = el('article', 'directory-card');
      var cardHead = el('div', 'portal-card-head');
      var h3 = document.createElement('h3');
      var link = el('a', '', r.disease_name || r.disease_id);
      link.setAttribute('href', '?id=' + encodeURIComponent(r.disease_id));
      h3.appendChild(link);
      cardHead.appendChild(h3);
      cardHead.appendChild(el('span', 'code-id muted', r.disease_id));
      card.appendChild(cardHead);
      var metaText =
        Number(r.genes_associated || 0).toLocaleString() +
        ' open-core genes \u00b7 ' +
        Number(r.claims_from_papers || 0).toLocaleString() +
        ' claims \u00b7 Open Targets ' +
        String(r.ot_release || 'unknown');
      card.appendChild(el('div', 'directory-meta', metaText));
      grid.appendChild(card);
    }
    sec.appendChild(grid);
    container.appendChild(sec);
  }

  function renderNotice(root, title, message, deskHref, viewsBase) {
    clearNode(root);
    var box = el('div', 'progress-surface paper-viewer-notice');
    box.appendChild(el('strong', '', title));
    box.appendChild(document.createTextNode(' ' + message + ' '));
    var link = el('a', '', 'Browse listed diseases \u2192');
    link.setAttribute('href', deskHref);
    box.appendChild(link);
    root.appendChild(box);

    fetchJsonTimeout(viewsBase + 'index.json', 3000)
      .then(function (idxDoc) {
        renderReviewedIndex(root, idxDoc);
      })
      .catch(function () {});
  }

  function originDisplayMeta(rec) {
    if (rec.reviewed === true || rec.view_origin === 'reviewed_stored') {
      return {
        pillText: 'Reviewed, checksummed stored view',
        pillClass: 'status-pill status-passed',
        detailText:
          'Pre-built from repository-stored, SHA-256 verified open-core Open Targets files (reviewed before merge).'
      };
    }
    var subNote = 'Fetched on demand';
    if (rec.cached === true || rec.view_origin === 'on_demand_cached') {
      subNote = 'On-demand cached view';
    } else if (rec.view_origin === 'on_demand_local') {
      subNote = 'On-demand view (local Open Targets release)';
    }
    return {
      pillText: subNote + ' \u00b7 not manually reviewed',
      pillClass: 'status-pill status-pending',
      detailText:
        'Loaded on demand by the lab server and filtered to open-core sources only. Unlike repository-stored views, on-demand payloads are not manually reviewed or PR-checksummed.'
    };
  }

  function renderDisease(root, rec, opts) {
    clearNode(root);
    var titleName = rec.disease_name || rec.disease_id;
    document.title = titleName + ' (' + rec.disease_id + ') | Agents for Biology';

    var headerCard = el('article', 'paper-viewer-header');
    var topMeta = el('div', 'paper-viewer-meta-row');
    topMeta.appendChild(el('span', 'code-id paper-viewer-pmcid', rec.disease_id));
    if (rec.disease_curie) {
      topMeta.appendChild(el('span', 'code-id muted', rec.disease_curie));
    }
    topMeta.appendChild(
      el('span', 'status-pill status-passed', 'Open Targets release ' + String(rec.ot_release || 'unknown'))
    );
    topMeta.appendChild(el('span', 'status-pill status-pending', 'Layer: open_core'));

    var originMeta = originDisplayMeta(rec);
    topMeta.appendChild(el('span', originMeta.pillClass, originMeta.pillText));
    headerCard.appendChild(topMeta);

    headerCard.appendChild(el('h2', 'paper-viewer-title', titleName));
    headerCard.appendChild(el('p', 'paper-viewer-provenance muted', originMeta.detailText));

    var actions = el('div', 'paper-viewer-actions');
    var mapLink = el('a', 'btn-primary', 'Search on Claims map');
    mapLink.setAttribute('href', opts.mapHref + '?q=' + encodeURIComponent(rec.disease_curie || rec.disease_id));
    actions.appendChild(mapLink);

    var deskLink = el('a', 'btn-secondary-sm', 'All diseases');
    deskLink.setAttribute('href', opts.deskHref);
    actions.appendChild(deskLink);
    headerCard.appendChild(actions);
    root.appendChild(headerCard);

    var stats = rec.stats || {};
    var kpiRow = el('div', 'kpi-row disease-kpi-row');
    var kpis = [
      { label: 'Associated genes (open-core)', val: Number(stats.genes_associated || 0).toLocaleString() },
      { label: 'Drugs (open-core clinical links)', val: Number(stats.drugs || 0).toLocaleString() },
      { label: 'Claims from papers', val: Number(stats.claims_from_papers || 0).toLocaleString() },
      { label: 'Open Targets release', val: String(rec.ot_release || 'unknown') }
    ];
    for (var k = 0; k < kpis.length; k++) {
      var kc = el('div', 'kpi-card');
      kc.appendChild(el('div', 'kpi-val', kpis[k].val));
      kc.appendChild(el('div', 'kpi-label muted', kpis[k].label));
      kpiRow.appendChild(kc);
    }
    root.appendChild(kpiRow);

    if (rec.truncation && rec.truncation.associated_targets_truncated) {
      var truncBox = el('div', 'progress-surface');
      truncBox.appendChild(
        document.createTextNode(
          'Showing top open-core associated targets from the first ' +
            Number((rec.genes || []).length).toLocaleString() +
            ' filtered rows (Open Targets reports ' +
            Number(rec.truncation.associated_targets_total || 0).toLocaleString() +
            ' total associated targets before licence filtering).'
        )
      );
      root.appendChild(truncBox);
    }

    // Associated genes section
    var genes = Array.isArray(rec.genes) ? rec.genes : [];
    var genesSec = el('section', 'page-section');
    var genesHead = el('div', 'section-head');
    genesHead.appendChild(el('h2', '', 'Open-core associated genes (' + genes.length.toLocaleString() + ')'));
    genesSec.appendChild(genesHead);
    if (rec.gene_order_basis) {
      genesSec.appendChild(el('p', 'muted', 'Ranked by ' + rec.gene_order_basis + '.'));
    }

    if (!genes.length) {
      genesSec.appendChild(el('div', 'progress-surface', 'No open-core gene associations recorded for this disease.'));
    } else {
      var toolbar = el('div', 'search-toolbar');
      var geneCountEl = el('span', 'muted', genes.length.toLocaleString() + ' of ' + genes.length.toLocaleString() + ' genes');
      var geneFilter = el('input', 'search-field');
      geneFilter.type = 'search';
      geneFilter.setAttribute('placeholder', 'Filter genes by symbol, Ensembl ID, or source...');
      geneFilter.setAttribute('aria-label', 'Filter associated genes');
      toolbar.appendChild(geneCountEl);
      toolbar.appendChild(geneFilter);
      genesSec.appendChild(toolbar);

      var tblSurf = el('div', 'table-surface');
      var table = el('table', 'clean-table');
      var thead = document.createElement('thead');
      var trH = document.createElement('tr');
      ['Rank', 'Gene', 'Ensembl ID', 'Top single-source score', 'Open-core sources'].forEach(function (col) {
        trH.appendChild(el('th', '', col));
      });
      thead.appendChild(trH);
      table.appendChild(thead);

      var tbody = document.createElement('tbody');
      var rowRecords = [];
      for (var i = 0; i < genes.length; i++) {
        var g = genes[i];
        var tr = document.createElement('tr');
        tr.appendChild(el('td', 'code-id', g.rank !== null && g.rank !== undefined ? String(g.rank) : String(i + 1)));
        tr.appendChild(el('td', '', g.symbol || g.gene_id));
        tr.appendChild(el('td', 'code-id muted', g.gene_id));
        var orderTxt =
          g.order_score !== null && g.order_score !== undefined
            ? formatScore(g.order_score) + (g.order_source_name ? ' (' + g.order_source_name + ')' : '')
            : 'n/a';
        tr.appendChild(el('td', '', orderTxt));

        var srcs = Array.isArray(g.sources) ? g.sources : [];
        var srcLabels = [];
        for (var sIdx = 0; sIdx < srcs.length; sIdx++) {
          var s = srcs[sIdx];
          srcLabels.push((s.source_name || s.source) + ': ' + formatScore(s.score));
        }
        tr.appendChild(el('td', '', srcLabels.join('; ')));
        tbody.appendChild(tr);

        rowRecords.push({
          tr: tr,
          hay: [g.symbol || '', g.gene_id || '', orderTxt, srcLabels.join(' ')].join(' ').toLowerCase()
        });
      }
      table.appendChild(tbody);
      tblSurf.appendChild(table);
      genesSec.appendChild(tblSurf);

      geneFilter.addEventListener('input', function () {
        var q = String(geneFilter.value || '').trim().toLowerCase();
        var visible = 0;
        for (var rIdx = 0; rIdx < rowRecords.length; rIdx++) {
          var ok = !q || rowRecords[rIdx].hay.indexOf(q) !== -1;
          rowRecords[rIdx].tr.hidden = !ok;
          if (ok) visible++;
        }
        geneCountEl.textContent = visible.toLocaleString() + ' of ' + genes.length.toLocaleString() + ' genes';
      });
    }
    root.appendChild(genesSec);

    // Drugs section
    var drugs = Array.isArray(rec.drugs) ? rec.drugs : [];
    var drugsSec = el('section', 'page-section');
    var drugsHead = el('div', 'section-head');
    drugsHead.appendChild(el('h2', '', 'Open-core clinical candidates (' + drugs.length.toLocaleString() + ')'));
    drugsSec.appendChild(drugsHead);
    if (!drugs.length) {
      drugsSec.appendChild(
        el('div', 'progress-surface', 'No drugs with open-core clinical links recorded for this disease.')
      );
    } else {
      var dSurf = el('div', 'table-surface');
      var dTbl = el('table', 'clean-table');
      var dHead = document.createElement('thead');
      var dTrH = document.createElement('tr');
      ['Drug', 'ChEMBL ID', 'Open-core sources & clinical stages'].forEach(function (col) {
        dTrH.appendChild(el('th', '', col));
      });
      dHead.appendChild(dTrH);
      dTbl.appendChild(dHead);
      var dBody = document.createElement('tbody');
      for (var dIdx = 0; dIdx < drugs.length; dIdx++) {
        var dr = drugs[dIdx];
        var dTr = document.createElement('tr');
        dTr.appendChild(el('td', '', dr.name || dr.drug_id));
        dTr.appendChild(el('td', 'code-id muted', dr.drug_id));
        var linkTexts = [];
        var dLinks = Array.isArray(dr.disease_links) ? dr.disease_links : [];
        for (var lIdx = 0; lIdx < dLinks.length; lIdx++) {
          var dl = dLinks[lIdx];
          var st = Array.isArray(dl.stage_labels) && dl.stage_labels.length ? dl.stage_labels.join(', ') : 'stage not known';
          linkTexts.push((dl.source_name || dl.source) + ' (' + st + ')');
        }
        dTr.appendChild(el('td', '', linkTexts.join('; ')));
        dBody.appendChild(dTr);
      }
      dTbl.appendChild(dBody);
      dSurf.appendChild(dTbl);
      drugsSec.appendChild(dSurf);
    }
    root.appendChild(drugsSec);

    // Baseline expression section (when present)
    var exprList = Array.isArray(rec.expression) ? rec.expression : [];
    if (exprList.length) {
      var exprSec = el('section', 'page-section');
      var exprHead = el('div', 'section-head');
      exprHead.appendChild(el('h2', '', 'Healthy-tissue baseline expression (' + exprList.length + ' top genes)'));
      exprSec.appendChild(exprHead);
      if (rec.expression_label) {
        exprSec.appendChild(el('p', 'muted', rec.expression_label));
      }
      var exprGrid = el('div', 'cards-grid');
      for (var eIdx = 0; eIdx < exprList.length; eIdx++) {
        var eg = exprList[eIdx];
        var eCard = el('article', 'directory-card');
        var eHead = el('div', 'portal-card-head');
        eHead.appendChild(el('h3', '', eg.symbol || eg.gene_id));
        eHead.appendChild(el('span', 'code-id muted', eg.gene_id));
        eCard.appendChild(eHead);
        var bySrc = Array.isArray(eg.by_source) ? eg.by_source : [];
        for (var bIdx = 0; bIdx < bySrc.length; bIdx++) {
          var bs = bySrc[bIdx];
          var parts = [];
          if (Array.isArray(bs.top_tissues) && bs.top_tissues.length) {
            parts.push(
              'Tissues: ' +
                bs.top_tissues
                  .map(function (t) {
                    return (t.tissue || t.tissue_id || 'tissue') + ' (' + Number(t.value).toFixed(1) + ')';
                  })
                  .join(', ')
            );
          }
          if (Array.isArray(bs.top_cell_types) && bs.top_cell_types.length) {
            parts.push(
              'Cell types: ' +
                bs.top_cell_types
                  .map(function (c) {
                    return (c.cell_type || c.cell_type_id || 'cell type') + ' (' + Number(c.value).toFixed(1) + ')';
                  })
                  .join(', ')
            );
          }
          eCard.appendChild(
            el(
              'p',
              'directory-meta',
              (bs.source_name || bs.source) + ' [' + (bs.unit || '') + ']: ' + (parts.join(' | ') || 'no rows')
            )
          );
        }
        exprGrid.appendChild(eCard);
      }
      exprSec.appendChild(exprGrid);
      root.appendChild(exprSec);
    }

    // Claims / map links section
    var claims = Array.isArray(rec.claims) ? rec.claims : [];
    var mapLinks = Array.isArray(rec.map_links) ? rec.map_links : [];
    if (claims.length || mapLinks.length) {
      var clSec = el('section', 'page-section');
      var clHead = el('div', 'section-head');
      clHead.appendChild(
        el('h2', '', 'Claims in map (' + (claims.length || mapLinks.length).toLocaleString() + ')')
      );
      clSec.appendChild(clHead);
      var clList = el('div', 'paper-viewer-claims-list');
      for (var cIdx = 0; cIdx < claims.length; cIdx++) {
        var cl = claims[cIdx];
        var clCard = el('article', 'paper-viewer-claim');
        var clH = el('div', 'paper-viewer-claim-head');
        clH.appendChild(el('span', 'code-id paper-viewer-claim-id', cl.claim_id));
        if (cl.paper_id) {
          var pLink = el('a', 'code-id', cl.paper_id);
          pLink.setAttribute('href', opts.paperHref + '?id=' + encodeURIComponent(cl.paper_id));
          clH.appendChild(pLink);
        }
        if (cl.status_label) {
          clH.appendChild(el('span', 'status-pill status-pending', cl.status_label));
        }
        clCard.appendChild(clH);
        clCard.appendChild(el('p', 'paper-viewer-sentence', cl.sentence || ''));
        clList.appendChild(clCard);
      }
      for (var mIdx = 0; mIdx < mapLinks.length; mIdx++) {
        var ml = mapLinks[mIdx];
        var mCard = el('article', 'paper-viewer-claim');
        var mLine = (ml.s || '') + ' ' + (ml.dir ? '\u2192 ' : '\u2194 ') + (ml.p || '') + ' ' + (ml.t || '');
        mCard.appendChild(el('p', 'paper-viewer-sentence', mLine));
        mCard.appendChild(
          el(
            'p',
            'paper-viewer-claim-meta muted',
            String(ml.np || 0) + ' papers, ' + String(ml.nc || 0) + ' claims'
          )
        );
        clList.appendChild(mCard);
      }
      clSec.appendChild(clList);
      root.appendChild(clSec);
    }

    // Open-core sources & licences attribution
    var sources = Array.isArray(rec.sources) ? rec.sources : [];
    if (sources.length) {
      var srcSec = el('section', 'page-section');
      var srcHead = el('div', 'section-head');
      srcHead.appendChild(el('h2', '', 'Open-core sources & licences'));
      srcSec.appendChild(srcHead);
      var ul = document.createElement('ul');
      for (var srIdx = 0; srIdx < sources.length; srIdx++) {
        var sr = sources[srIdx];
        var li = document.createElement('li');
        li.appendChild(el('strong', '', (sr.source_name || sr.source) + ' (' + sr.licence + '): '));
        if (sr.note) {
          li.appendChild(document.createTextNode(sr.note + ' '));
        }
        var sUrl = validHttpsUrl(sr.url);
        if (sUrl) {
          var sA = el('a', '', 'Source terms');
          sA.setAttribute('href', sUrl);
          sA.setAttribute('target', '_blank');
          sA.setAttribute('rel', 'noopener noreferrer');
          li.appendChild(sA);
        }
        ul.appendChild(li);
      }
      srcSec.appendChild(ul);
      root.appendChild(srcSec);
    }
  }

  function init() {
    var root = document.querySelector('[data-disease-viewer]');
    if (!root) return;

    var viewsBase = root.getAttribute('data-views-base') || './views/';
    var apiBase = root.getAttribute('data-api-base') || '/api/disease';
    var deskHref = root.getAttribute('data-desk-href') || '../desk/index.html';
    var mapHref = root.getAttribute('data-map-href') || '../map/index.html';
    var paperHref = root.getAttribute('data-paper-href') || '../paper/index.html';

    var qState = extractQueryState();
    var inputEl = document.getElementById('disease-mondo-input');
    if (inputEl && qState.validId) {
      inputEl.value = qState.validId;
    }

    if (!qState.hasParam) {
      renderNotice(
        root,
        'Select a disease ID.',
        'Enter a MONDO disease ID above (e.g. MONDO_0001734) or pick a reviewed disease below.',
        deskHref,
        viewsBase
      );
      return;
    }

    if (!qState.validId) {
      renderNotice(
        root,
        'Invalid disease ID.',
        'Disease IDs must match MONDO_0000000 (7 digits).',
        deskHref,
        viewsBase
      );
      return;
    }

    var opts = { deskHref: deskHref, mapHref: mapHref, paperHref: paperHref };
    var isFile = !!(window.location && window.location.protocol === 'file:');

    function loadStaticFallback(apiErr) {
      return fetchJsonTimeout(viewsBase + encodeURIComponent(qState.validId) + '.json', 4000)
        .then(function (data) {
          if (!data || data.disease_id !== qState.validId) {
            throw new Error('invalid static disease view');
          }
          renderDisease(root, data, opts);
        })
        .catch(function () {
          if (apiErr && apiErr.status === 429) {
            renderNotice(
              root,
              'Rate limit reached.',
              'Too many disease requests from your address. Please wait a moment and retry.',
              deskHref,
              viewsBase
            );
            return;
          }
          if (apiErr && apiErr.status === 404 && apiErr.isApiServer) {
            renderNotice(
              root,
              'Disease not found.',
              qState.validId + ' was not found in Open Targets or in the pre-built reviewed set.',
              deskHref,
              viewsBase
            );
            return;
          }
          renderNotice(
            root,
            'Disease view not available here.',
            qState.validId +
              ' is not in the static pre-built reviewed set. On-demand MONDO views are served by the lab server.',
            deskHref,
            viewsBase
          );
        });
    }

    if (isFile) {
      loadStaticFallback(null);
      return;
    }

    fetchJsonTimeout(apiBase + '?id=' + encodeURIComponent(qState.validId), 28000)
      .then(function (data) {
        if (!data || data.api_version !== '1' || data.disease_id !== qState.validId) {
          throw new Error('unexpected API payload');
        }
        renderDisease(root, data, opts);
      })
      .catch(function (err) {
        loadStaticFallback(err);
      });
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
