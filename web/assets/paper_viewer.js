/* Agents for Biology - Client Paper Viewer (DOM-only, zero dependencies) */
(function () {
  'use strict';

  var PMCID_RE = /^PMC[0-9]{1,12}$/;
  var CONTROL_WS_RE = /[\u0000-\u0020\u007f-\u009f]/;

  var _dynamicFeedsCache = null;

  function probeDynamicFeeds(cb) {
    if (window.location && window.location.protocol === 'file:') {
      cb(false);
      return;
    }
    if (_dynamicFeedsCache !== null) {
      cb(_dynamicFeedsCache);
      return;
    }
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
        _dynamicFeedsCache = ok;
        cb(ok);
      })
      .catch(function () {
        _dynamicFeedsCache = false;
        cb(false);
      });
  }

  function injectWatchHeadLink(paperId) {
    if (!document.head || !PMCID_RE.test(paperId)) return;
    var existing = document.head.querySelector('link[data-a4b-dynamic-feed="1"]');
    if (existing && existing.parentNode) existing.parentNode.removeChild(existing);
    var link = document.createElement('link');
    link.rel = 'alternate';
    link.type = 'application/atom+xml';
    link.title = 'Watch ' + paperId + ' (Atom)';
    link.href = '/feeds/paper/' + encodeURIComponent(paperId) + '.xml';
    link.setAttribute('data-a4b-dynamic-feed', '1');
    document.head.appendChild(link);
  }

  function utf8Bytes(str) {
    if (typeof TextEncoder === 'function') {
      return new TextEncoder().encode(str);
    }
    var out = [];
    for (var i = 0; i < str.length; i++) {
      var code = str.charCodeAt(i);
      if (code < 0x80) {
        out.push(code);
      } else if (code < 0x800) {
        out.push(0xc0 | (code >> 6), 0x80 | (code & 0x3f));
      } else if (code >= 0xd800 && code <= 0xdbff && i + 1 < str.length) {
        var next = str.charCodeAt(i + 1);
        if (next >= 0xdc00 && next <= 0xdfff) {
          var cp = 0x10000 + ((code - 0xd800) << 10) + (next - 0xdc00);
          out.push(
            0xf0 | (cp >> 18),
            0x80 | ((cp >> 12) & 0x3f),
            0x80 | ((cp >> 6) & 0x3f),
            0x80 | (cp & 0x3f)
          );
          i++;
          continue;
        }
        out.push(0xef, 0xbf, 0xbd);
      } else {
        out.push(0xe0 | (code >> 12), 0x80 | ((code >> 6) & 0x3f), 0x80 | (code & 0x3f));
      }
    }
    return out;
  }

  function paperShardKey(paperId) {
    var bytes = utf8Bytes(String(paperId || ''));
    var h = 0x811c9dc5;
    for (var i = 0; i < bytes.length; i++) {
      h = Math.imul(h ^ bytes[i], 0x01000193) >>> 0;
    }
    return ('0' + (h & 0xff).toString(16)).slice(-2);
  }

  function validExternalUrl(url, prefix) {
    if (typeof url !== 'string') return '';
    var trimmed = url.trim();
    if (trimmed.indexOf(prefix) !== 0) return '';
    if (CONTROL_WS_RE.test(trimmed)) return '';
    return trimmed;
  }

  function extractPaperId() {
    var raw = '';
    try {
      var params = new URLSearchParams(window.location.search || '');
      raw = params.get('id') || '';
    } catch (err) {
      raw = '';
    }
    if (!raw && window.location.hash) {
      var hash = window.location.hash.replace(/^#/, '');
      if (hash.indexOf('id=') === 0) {
        try {
          raw = new URLSearchParams(hash).get('id') || '';
        } catch (err2) {
          raw = hash.slice(3);
        }
      } else {
        raw = hash;
      }
    }
    var trimmed = String(raw).trim();
    return PMCID_RE.test(trimmed) ? trimmed : '';
  }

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

  function renderNotice(root, title, message, papersHref) {
    clearNode(root);
    var box = el('div', 'progress-surface paper-viewer-notice');
    box.appendChild(el('strong', '', title));
    box.appendChild(document.createTextNode(' ' + message + ' '));
    var link = el('a', '', 'Browse all entered papers \u2192');
    link.setAttribute('href', papersHref);
    box.appendChild(link);
    root.appendChild(box);
  }

  function directionBadgeMeta(dir) {
    switch (dir) {
      case 'increase':
        return { text: '+ increase', cls: 'direction-pill dir-increase' };
      case 'decrease':
        return { text: '- decrease', cls: 'direction-pill dir-decrease' };
      case 'null':
        return { text: '0 no change', cls: 'direction-pill dir-neutral' };
      case 'bidirectional':
        return { text: '\u00b1 bidirectional', cls: 'direction-pill dir-neutral' };
      case 'present':
        return { text: 'present', cls: 'direction-pill dir-increase' };
      case 'absent':
        return { text: '\u2205 absent', cls: 'direction-pill dir-neutral' };
      default:
        return { text: String(dir || 'not stated').replace(/_/g, ' '), cls: 'direction-pill dir-neutral' };
    }
  }

  function verificationBadgeMeta(status) {
    switch (status) {
      case 'reader_verified':
        return { text: 'reader verified', cls: 'status-pill status-passed' };
      case 'machine_verified':
        return { text: 'machine verified', cls: 'status-pill status-passed' };
      case 'disputed':
        return { text: 'disputed', cls: 'status-pill status-refused' };
      default:
        return null;
    }
  }

  function depthBadgeClass(depth) {
    var d = String(depth || 'Text');
    if (d.indexOf('(Reproduced)') !== -1) return 'depth-badge is-data-reproduced';
    if (d.indexOf('+ Data') !== -1) return 'depth-badge is-data';
    if (d.indexOf('Figures') !== -1) return 'depth-badge is-figures';
    return 'depth-badge is-text';
  }

  function copyText(text, btn) {
    var orig = btn.textContent;
    function markCopied() {
      btn.textContent = 'Copied!';
      btn.classList.add('is-copied');
      window.setTimeout(function () {
        btn.textContent = orig;
        btn.classList.remove('is-copied');
      }, 1800);
    }
    if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
      navigator.clipboard.writeText(text).then(markCopied, function () {});
      return;
    }
    try {
      var ta = document.createElement('textarea');
      ta.value = text;
      ta.setAttribute('readonly', 'readonly');
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      document.body.appendChild(ta);
      ta.select();
      document.execCommand('copy');
      document.body.removeChild(ta);
      markCopied();
    } catch (err) {}
  }

  function renderPaper(root, rec, opts) {
    clearNode(root);
    document.title = rec.paper_id + (rec.title ? ' - ' + rec.title : '') + ' | Agents for Biology';

    if (rec.retracted === true) {
      var retractBanner = el('div', 'paper-viewer-retracted-banner');
      retractBanner.appendChild(el('strong', '', 'Retracted paper: '));
      retractBanner.appendChild(
        document.createTextNode('This paper has been retracted. Extracted claims are preserved for record-keeping only.')
      );
      root.appendChild(retractBanner);
    }

    var headerCard = el('article', 'paper-viewer-header');
    var topMeta = el('div', 'paper-viewer-meta-row');
    topMeta.appendChild(el('span', 'code-id paper-viewer-pmcid', rec.paper_id));
    if (rec.retracted === true) {
      topMeta.appendChild(el('span', 'status-pill status-refused', 'x Retracted'));
    }
    if (rec.depth) {
      topMeta.appendChild(el('span', depthBadgeClass(rec.depth), rec.depth));
    }
    if (rec.journal) {
      topMeta.appendChild(el('span', 'muted', rec.journal));
    }
    if (rec.year !== null && rec.year !== undefined) {
      topMeta.appendChild(el('span', 'muted', String(rec.year)));
    }
    if (rec.license) {
      topMeta.appendChild(el('span', 'status-pill status-pending', rec.license));
    }
    if (rec.access_status === 'free_to_read_no_reuse') {
      topMeta.appendChild(el('span', 'status-pill status-refused', 'No-reuse licence'));
    }
    headerCard.appendChild(topMeta);

    headerCard.appendChild(el('h2', 'paper-viewer-title', rec.title || rec.paper_id));

    if (rec.authors) {
      headerCard.appendChild(el('p', 'paper-viewer-authors muted', rec.authors));
    }

    var provParts = [];
    if (rec.contributor) provParts.push('Contributor: ' + rec.contributor);
    if (rec.agent) provParts.push('Agent: ' + rec.agent);
    if (rec.model) provParts.push('Model: ' + rec.model);
    if (rec.doi) provParts.push('DOI: ' + rec.doi);
    if (provParts.length) {
      headerCard.appendChild(el('p', 'paper-viewer-provenance muted', provParts.join(' \u00b7 ')));
    }

    var actions = el('div', 'paper-viewer-actions');
    var shareBase = String(opts.siteUrl || 'https://agents4bio.com').replace(/\/+$/, '');
    var shareUrl = shareBase + '/paper/?id=' + encodeURIComponent(rec.paper_id);
    var copyBtn = el('button', 'btn-secondary-sm', 'Copy share link');
    copyBtn.type = 'button';
    copyBtn.addEventListener('click', function () {
      copyText(shareUrl, copyBtn);
    });
    actions.appendChild(copyBtn);

    var mapLink = el('a', 'btn-primary', 'View on Claims map');
    mapLink.setAttribute('href', opts.mapHref + '?q=' + encodeURIComponent(rec.paper_id));
    actions.appendChild(mapLink);

    var epmcUrl = validExternalUrl(rec.epmc_url, 'https://europepmc.org/');
    if (epmcUrl) {
      var epmcLink = el('a', 'btn-secondary-sm', 'Europe PMC');
      epmcLink.setAttribute('href', epmcUrl);
      epmcLink.setAttribute('target', '_blank');
      epmcLink.setAttribute('rel', 'noopener noreferrer');
      actions.appendChild(epmcLink);
    }

    var ghUrl = validExternalUrl(rec.github_url, 'https://github.com/');
    if (ghUrl) {
      var ghLink = el('a', 'btn-secondary-sm', 'Source YAML on GitHub');
      ghLink.setAttribute('href', ghUrl);
      ghLink.setAttribute('target', '_blank');
      ghLink.setAttribute('rel', 'noopener noreferrer');
      actions.appendChild(ghLink);
    }
    headerCard.appendChild(actions);
    root.appendChild(headerCard);

    if (PMCID_RE.test(rec.paper_id)) {
      probeDynamicFeeds(function (enabled) {
        if (!enabled) return;
        injectWatchHeadLink(rec.paper_id);
        var feedRel = '/feeds/paper/' + encodeURIComponent(rec.paper_id) + '.xml';
        var feedAbs = shareBase + feedRel;
        var watchLink = el('a', 'btn-secondary-sm', 'Watch paper (Atom)');
        watchLink.setAttribute('href', feedRel);
        actions.appendChild(watchLink);
        var copyWatchBtn = el('button', 'btn-secondary-sm', 'Copy watch feed');
        copyWatchBtn.type = 'button';
        copyWatchBtn.addEventListener('click', function () {
          copyText(feedAbs, copyWatchBtn);
        });
        actions.appendChild(copyWatchBtn);
      });
    }

    if (rec.reviews && rec.reviews.count > 0) {
      var revBox = el('div', 'progress-surface paper-viewer-reviews');
      var nRev = rec.reviews.count;
      var revText = nRev + (nRev === 1 ? ' counted review' : ' counted reviews');
      if (Array.isArray(rec.reviews.reviewers) && rec.reviews.reviewers.length) {
        revText += ' by ' + rec.reviews.reviewers.join(', ');
      }
      revBox.appendChild(el('strong', '', 'Reviews: '));
      revBox.appendChild(document.createTextNode(revText + ' '));
      if (rec.reviews.claims_reviews_differ > 0) {
        var diffCount = rec.reviews.claims_reviews_differ;
        revBox.appendChild(
          el(
            'span',
            'status-pill status-pending',
            'Reviews differ on ' + diffCount + (diffCount === 1 ? ' claim' : ' claims')
          )
        );
      }
      root.appendChild(revBox);
    }

    var claims = Array.isArray(rec.claims) ? rec.claims : [];
    var claimsSection = el('section', 'paper-viewer-claims-section');
    var toolbar = el('div', 'search-toolbar');
    var countEl = el('span', 'muted paper-viewer-count', claims.length + ' of ' + claims.length + (claims.length === 1 ? ' claim' : ' claims'));
    var searchInput = el('input', 'search-field');
    searchInput.type = 'search';
    searchInput.setAttribute('placeholder', 'Filter claims by entity, context, certainty, or locator...');
    searchInput.setAttribute('aria-label', 'Filter claims in this paper');
    toolbar.appendChild(countEl);
    toolbar.appendChild(searchInput);
    claimsSection.appendChild(toolbar);

    if (!claims.length) {
      claimsSection.appendChild(el('div', 'progress-surface', 'No extracted claims recorded for this paper.'));
      root.appendChild(claimsSection);
      return;
    }

    var list = el('div', 'paper-viewer-claims-list');
    var cards = [];
    for (var i = 0; i < claims.length; i++) {
      var cl = claims[i];
      var card = el('article', 'paper-viewer-claim');
      card.appendChild(el('p', 'paper-viewer-sentence', cl.sentence || ''));

      var head = el('div', 'paper-viewer-claim-head');
      var dirMeta = directionBadgeMeta(cl.direction);
      head.appendChild(el('span', dirMeta.cls, dirMeta.text));
      var verMeta = verificationBadgeMeta(cl.verification_status);
      if (verMeta) {
        head.appendChild(el('span', verMeta.cls, verMeta.text));
      }

      var summaryParts = [];
      if (cl.locator) summaryParts.push(cl.locator);
      if (cl.stats) summaryParts.push(cl.stats);
      if (summaryParts.length || epmcUrl) {
        var summaryEl = el('span', 'paper-viewer-claim-summary muted');
        if (summaryParts.length) {
          summaryEl.appendChild(document.createTextNode(summaryParts.join(' \u00b7 ')));
        }
        if (epmcUrl) {
          if (summaryParts.length) {
            summaryEl.appendChild(document.createTextNode(' \u00b7 '));
          }
          var locEpmc = el('a', '', 'Europe PMC');
          locEpmc.setAttribute('href', epmcUrl);
          locEpmc.setAttribute('target', '_blank');
          locEpmc.setAttribute('rel', 'noopener noreferrer');
          summaryEl.appendChild(locEpmc);
        }
        head.appendChild(summaryEl);
      }
      card.appendChild(head);

      var details = el('details', 'paper-viewer-claim-details');
      details.appendChild(el('summary', '', 'Evidence & details'));
      var dl = el('dl', 'paper-viewer-detail-list');
      var addDetail = function (label, val) {
        if (!val) return;
        dl.appendChild(el('dt', '', label + ': '));
        var dd = el('dd');
        if (typeof val === 'string') {
          dd.textContent = val;
        } else {
          dd.appendChild(val);
        }
        dl.appendChild(dd);
      };
      if (cl.context) addDetail('Context', cl.context);
      if (cl.qualifiers) addDetail('Qualifiers', cl.qualifiers);
      if (cl.locator) addDetail('Location', cl.locator);
      if (cl.stats) addDetail('Stats', cl.stats);
      if (epmcUrl) {
        var detailEpmc = el('a', '', 'Europe PMC');
        detailEpmc.setAttribute('href', epmcUrl);
        detailEpmc.setAttribute('target', '_blank');
        detailEpmc.setAttribute('rel', 'noopener noreferrer');
        addDetail('Source', detailEpmc);
      }
      if (cl.id) addDetail('Claim ID', el('span', 'code-id', cl.id));
      if (cl.claim_type) addDetail('Claim type', String(cl.claim_type).replace(/_/g, ' '));
      if (cl.author_certainty) addDetail('Author certainty', String(cl.author_certainty).replace(/_/g, ' '));
      if (cl.significance && cl.significance !== 'not_reported') {
        addDetail('Significance', String(cl.significance).replace(/_/g, ' '));
      }
      if (verMeta) addDetail('Verification', verMeta.text);
      if (dl.children.length) {
        details.appendChild(dl);
        card.appendChild(details);
      }

      var searchText = [
        cl.id || '',
        cl.sentence || '',
        cl.direction || '',
        cl.significance || '',
        String(cl.significance || '').replace(/_/g, ' '),
        cl.claim_type || '',
        String(cl.claim_type || '').replace(/_/g, ' '),
        cl.author_certainty || '',
        String(cl.author_certainty || '').replace(/_/g, ' '),
        cl.verification_status || '',
        verMeta ? verMeta.text : '',
        cl.qualifiers || '',
        cl.context || '',
        cl.locator || '',
        cl.stats || ''
      ].join(' ').toLowerCase();

      cards.push({ node: card, searchText: searchText });
      list.appendChild(card);
    }

    claimsSection.appendChild(list);
    root.appendChild(claimsSection);

    searchInput.addEventListener('input', function () {
      var q = String(searchInput.value || '').trim().toLowerCase();
      var visible = 0;
      for (var k = 0; k < cards.length; k++) {
        var match = !q || cards[k].searchText.indexOf(q) !== -1;
        cards[k].node.hidden = !match;
        if (match) visible++;
      }
      countEl.textContent = visible + ' of ' + claims.length + (claims.length === 1 ? ' claim' : ' claims');
    });
  }

  function normalizeApiPaper(apiData, fallbackId) {
    if (!apiData || typeof apiData !== 'object') return null;
    var pid = String(apiData.paper_id || apiData.pmcid || fallbackId || '').trim();
    if (!pid) return null;
    var nodes = (apiData.nodes && typeof apiData.nodes === 'object') ? apiData.nodes : {};
    var rawClaims = Array.isArray(apiData.claims) ? apiData.claims : [];
    var claims = [];
    for (var i = 0; i < rawClaims.length; i++) {
      var cl = rawClaims[i];
      if (!cl || typeof cl !== 'object') continue;
      var subjId = String(cl.subject_id || '');
      var objId = String(cl.object_id || '');
      var subjNode = Object.prototype.hasOwnProperty.call(nodes, subjId) ? nodes[subjId] : null;
      var objNode = Object.prototype.hasOwnProperty.call(nodes, objId) ? nodes[objId] : null;
      var subjLabel = (subjNode && subjNode.label) ? String(subjNode.label) : subjId;
      var objLabel = (objNode && objNode.label) ? String(objNode.label) : objId;
      var predLabel = cl.predicate_label ? String(cl.predicate_label) : String(cl.predicate || 'relates_to').replace(/_/g, ' ');
      var locParts = [];
      if (cl.locator_section) locParts.push(String(cl.locator_section));
      if (cl.locator_figure_or_table) locParts.push(String(cl.locator_figure_or_table));
      var ctxParts = [];
      if (cl.disease_context) ctxParts.push(String(cl.disease_context));
      if (cl.tissue_context) ctxParts.push(String(cl.tissue_context));
      if (cl.cell_type_context) ctxParts.push(String(cl.cell_type_context));
      if (cl.taxon) ctxParts.push(String(cl.taxon));
      claims.push({
        id: cl.claim_id ? String(cl.claim_id) : '',
        sentence: [subjLabel, predLabel, objLabel].filter(Boolean).join(' '),
        direction: cl.direction ? String(cl.direction) : 'not_stated',
        significance: cl.significance ? String(cl.significance) : 'not_reported',
        claim_type: cl.claim_type ? String(cl.claim_type) : '',
        author_certainty: '',
        verification_status: cl.verification_status ? String(cl.verification_status) : 'unverified',
        qualifiers: '',
        context: ctxParts.join(' \u00b7 '),
        locator: locParts.join(' \u00b7 '),
        stats: ''
      });
    }
    var pmcidVal = (apiData.pmcid && PMCID_RE.test(String(apiData.pmcid)))
      ? String(apiData.pmcid)
      : (PMCID_RE.test(pid) ? pid : '');
    return {
      paper_id: pid,
      title: apiData.title ? String(apiData.title) : pid,
      authors: '',
      year: (apiData.year !== null && apiData.year !== undefined) ? apiData.year : null,
      journal: apiData.journal ? String(apiData.journal) : '',
      doi: apiData.doi ? String(apiData.doi) : '',
      access_status: apiData.access_status ? String(apiData.access_status) : '',
      license: apiData.license ? String(apiData.license) : '',
      retracted: apiData.retracted === true,
      entry_rel: '',
      github_url: '',
      epmc_url: pmcidVal ? ('https://europepmc.org/article/PMC/' + encodeURIComponent(pmcidVal)) : '',
      contributor: apiData.contributor_handle ? String(apiData.contributor_handle) : '',
      agent: '',
      model: '',
      depth: '',
      reviews: null,
      claims: claims
    };
  }

  function loadPaperFromApi(apiBase, paperId, shardStatus, root, opts) {
    if (!apiBase || (window.location && window.location.protocol === 'file:')) {
      if (shardStatus === 404) {
        renderNotice(root, 'Paper not found.', 'No entry for ' + paperId + ' was found in this site build.', opts.papersHref);
      } else {
        renderNotice(root, 'Unable to load paper record.', 'Could not load shard data for ' + paperId + '.', opts.papersHref);
      }
      return;
    }
    var apiUrl = apiBase.replace(/\/+$/, '') + '/' + encodeURIComponent(paperId);
    fetch(apiUrl, { headers: { 'Accept': 'application/json' } })
      .then(function (apiRes) {
        if (apiRes.status === 404) {
          return { missing: true, rec: null };
        }
        if (!apiRes.ok) throw new Error('HTTP ' + apiRes.status);
        return apiRes.json().then(function (apiData) {
          var norm = normalizeApiPaper(apiData, paperId);
          return { missing: !norm, rec: norm };
        });
      })
      .then(function (out) {
        if (out && out.rec) {
          renderPaper(root, out.rec, opts);
          return;
        }
        renderNotice(root, 'Paper not found.', 'No entry for ' + paperId + ' was found in this site build.', opts.papersHref);
      })
      .catch(function () {
        if (shardStatus === 404) {
          renderNotice(root, 'Paper not found.', 'No entry for ' + paperId + ' was found in this site build.', opts.papersHref);
        } else {
          renderNotice(root, 'Unable to load paper record.', 'Could not load shard data for ' + paperId + '.', opts.papersHref);
        }
      });
  }

  function init() {
    var root = document.querySelector('[data-paper-viewer]');
    if (!root) return;

    var shardsBase = root.getAttribute('data-shards-base') || '../papers/shards/';
    var apiBase = root.getAttribute('data-api-base') || '/api/paper';
    var mapHref = root.getAttribute('data-map-href') || '../map/index.html';
    var papersHref = root.getAttribute('data-papers-href') || '../papers/index.html';
    var siteUrl = root.getAttribute('data-site-url') || 'https://agents4bio.com';
    var opts = {
      mapHref: mapHref,
      papersHref: papersHref,
      siteUrl: siteUrl
    };

    var paperId = extractPaperId();
    if (!paperId) {
      renderNotice(
        root,
        'No valid paper ID selected.',
        'Open this page with a valid PMCID such as ?id=PMC10348954.',
        papersHref
      );
      return;
    }

    var shardUrl = shardsBase.replace(/\/+$/, '') + '/' + paperShardKey(paperId) + '.json';
    var shardStatus = 0;
    fetch(shardUrl)
      .then(function (res) {
        shardStatus = res.status;
        if (res.status === 404) {
          return null;
        }
        if (!res.ok) throw new Error('HTTP ' + res.status);
        return res.json();
      })
      .then(function (data) {
        if (!data || !data.papers || !Object.prototype.hasOwnProperty.call(data.papers, paperId)) {
          loadPaperFromApi(apiBase, paperId, shardStatus || 404, root, opts);
          return;
        }
        renderPaper(root, data.papers[paperId], opts);
      })
      .catch(function () {
        loadPaperFromApi(apiBase, paperId, shardStatus, root, opts);
      });
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
