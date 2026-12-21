/* komptine · shared dashboard UI utilities */
(function () {
  'use strict';

  var CCY_SYMBOLS = {
    EUR: '€', USD: '$', GBP: '£', CHF: 'CHF',
    JPY: '¥', SEK: 'kr', NOK: 'kr', DKK: 'kr', PLN: 'zł', CZK: 'Kč'
  };

  window.ccySymbol = function (code) {
    return CCY_SYMBOLS[code] || code || '';
  };

  window.fmtMsg = function (template, vars) {
    if (!template) return '';
    return String(template).replace(/\{(\w+)\}/g, function (m, k) {
      return vars && vars[k] !== undefined ? String(vars[k]) : m;
    });
  };

  window.formatEuros = function (value, currency) {
    if (value === null || value === undefined || value === '') return '—';
    var n = Number(value);
    if (isNaN(n)) return String(value);
    var neg = n < 0;
    var parts = Math.abs(n).toFixed(2).split('.');
    parts[0] = parts[0].replace(/\B(?=(\d{3})+(?!\d))/g, '\u202f');
    var formatted = parts.join('.');
    var out = neg ? '(' + formatted + ')' : formatted;
    if (currency) out += '\u00a0' + window.ccySymbol(currency);
    return out;
  };

  window.showToast = function (message, type, durationMs) {
    var container = document.getElementById('toast-container');
    if (!container) return;
    var kind = type || 'info';
    var el = document.createElement('div');
    el.className = 'toast toast-' + kind;
    el.setAttribute('role', kind === 'bad' ? 'alert' : 'status');

    var span = document.createElement('span');
    span.textContent = String(message || '');
    el.appendChild(span);

    var btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'toast-close';
    btn.setAttribute('aria-label', 'Close');
    btn.textContent = '×';
    btn.addEventListener('click', function () { el.remove(); });
    el.appendChild(btn);

    container.appendChild(el);
    var ms = durationMs !== undefined ? durationMs : (kind === 'bad' ? 7000 : 4000);
    if (ms > 0) {
      setTimeout(function () { if (el.parentNode) el.remove(); }, ms);
    }
  };

  window.apiFetch = function (url, options) {
    var opts = options || {};
    var headers = Object.assign({}, opts.headers || {});
    if (opts.json !== undefined) {
      headers['Content-Type'] = 'application/json';
      opts.body = JSON.stringify(opts.json);
      delete opts.json;
    }
    opts.headers = headers;
    return fetch(url, opts).then(function (resp) {
      var ct = resp.headers.get('content-type') || '';
      var parsed = ct.indexOf('application/json') !== -1
        ? resp.json().catch(function () { return {}; })
        : resp.text().then(function (t) { return { detail: t }; });
      return parsed.then(function (data) {
        if (!resp.ok) {
          var msg = typeof window.apiError === 'function'
            ? window.apiError(data, resp.statusText || 'Request failed')
            : (data && data.detail) || resp.statusText || 'Request failed';
          var err = new Error(msg);
          err.status = resp.status;
          err.data = data;
          throw err;
        }
        return data;
      });
    });
  };

  window.uiConfirm = function (opts) {
    var dlg = document.getElementById('ui-dialog');
    var labels = window.UI_LABELS || { ok: 'Confirm', cancel: 'Cancel', required: 'This field is required.' };
    if (!dlg || typeof dlg.showModal !== 'function') {
      if (opts.requireReason) {
        var r = window.prompt((opts.title ? opts.title + '\n\n' : '') + (opts.message || ''));
        if (r === null) return Promise.resolve({ confirmed: false, reason: '' });
        if (!r.trim()) {
          window.showToast(labels.required, 'bad');
          return Promise.resolve({ confirmed: false, reason: '' });
        }
        return Promise.resolve({ confirmed: true, reason: r.trim() });
      }
      var ok = window.confirm((opts.title ? opts.title + '\n\n' : '') + (opts.message || ''));
      return Promise.resolve({ confirmed: ok, reason: '' });
    }

    return new Promise(function (resolve) {
      dlg.innerHTML = '';
      var form = document.createElement('form');
      form.noValidate = true;

      var body = document.createElement('div');
      body.className = 'ui-dialog-body';

      if (opts.title) {
        var h = document.createElement('h3');
        h.className = 'ui-dialog-title';
        h.textContent = opts.title;
        body.appendChild(h);
      }

      if (opts.message) {
        var p = document.createElement('p');
        p.className = 'ui-dialog-msg';
        p.textContent = opts.message;
        body.appendChild(p);
      }

      var reasonInput = null;
      var typedInput = null;
      var errEl = null;

      if (opts.requireTyped) {
        var tf = document.createElement('div');
        tf.className = 'ui-dialog-field';
        var tl = document.createElement('label');
        tl.textContent = opts.typedLabel || '';
        typedInput = document.createElement('input');
        typedInput.type = 'text';
        typedInput.placeholder = opts.typedPlaceholder || opts.requireTyped;
        tf.appendChild(tl);
        tf.appendChild(typedInput);
        body.appendChild(tf);
      }

      if (opts.requireReason || opts.optionalReason) {
        var rf = document.createElement('div');
        rf.className = 'ui-dialog-field';
        var rl = document.createElement('label');
        rl.textContent = opts.reasonLabel || '';
        reasonInput = document.createElement('input');
        reasonInput.type = 'text';
        reasonInput.placeholder = opts.reasonPlaceholder || '';
        if (opts.defaultReason) reasonInput.value = opts.defaultReason;
        rf.appendChild(rl);
        rf.appendChild(reasonInput);
        body.appendChild(rf);
      }

      errEl = document.createElement('div');
      errEl.className = 'ui-dialog-error';
      body.appendChild(errEl);

      var actions = document.createElement('div');
      actions.className = 'ui-dialog-actions';

      var cancelBtn = document.createElement('button');
      cancelBtn.type = 'button';
      cancelBtn.className = 'btn-ghost';
      cancelBtn.textContent = opts.cancelLabel || labels.cancel;

      var confirmBtn = document.createElement('button');
      confirmBtn.type = 'submit';
      confirmBtn.className = opts.danger ? 'btn-danger' : 'btn-primary';
      confirmBtn.textContent = opts.confirmLabel || labels.ok;

      actions.appendChild(cancelBtn);
      actions.appendChild(confirmBtn);
      form.appendChild(body);
      form.appendChild(actions);
      dlg.appendChild(form);

      var finished = false;
      function finish(result) {
        if (finished) return;
        finished = true;
        if (dlg.open) dlg.close();
        resolve(result);
      }

      cancelBtn.addEventListener('click', function () {
        finish({ confirmed: false, reason: '' });
      });

      dlg.addEventListener('cancel', function (e) {
        e.preventDefault();
        finish({ confirmed: false, reason: '' });
      }, { once: true });

      dlg.addEventListener('click', function (e) {
        if (e.target === dlg) finish({ confirmed: false, reason: '' });
      });

      form.addEventListener('submit', function (e) {
        e.preventDefault();
        if (typedInput && typedInput.value.trim() !== String(opts.requireTyped)) {
          errEl.textContent = opts.typedError || labels.required;
          typedInput.focus();
          return;
        }
        var reasonVal = reasonInput ? reasonInput.value.trim() : '';
        if (opts.requireReason && !reasonVal) {
          errEl.textContent = opts.reasonError || labels.required;
          reasonInput.focus();
          return;
        }
        finish({ confirmed: true, reason: reasonVal });
      });

      dlg.showModal();
      if (typedInput) typedInput.focus();
      else if (reasonInput) reasonInput.focus();
      else confirmBtn.focus();
    });
  };

  window.initHubTabs = function (rootSelector) {
    var root = rootSelector ? document.querySelector(rootSelector) : document;
    if (!root) return;
    var tabs = root.querySelectorAll('[data-tab-target]');
    var panels = root.querySelectorAll('[data-tab-panel]');
    if (!tabs.length || !panels.length) return;

    function activate(id, pushHash) {
      var found = false;
      tabs.forEach(function (t) {
        var on = t.dataset.tabTarget === id;
        t.classList.toggle('is-active', on);
        t.setAttribute('aria-selected', on ? 'true' : 'false');
        if (on) found = true;
      });
      if (!found) {
        id = tabs[0].dataset.tabTarget;
        tabs[0].classList.add('is-active');
        tabs[0].setAttribute('aria-selected', 'true');
      }
      panels.forEach(function (p) {
        p.classList.toggle('hidden', p.dataset.tabPanel !== id);
      });
      if (pushHash && window.history && window.history.replaceState) {
        window.history.replaceState(null, '', '#' + id);
      }
    }

    tabs.forEach(function (t) {
      t.addEventListener('click', function (e) {
        e.preventDefault();
        activate(t.dataset.tabTarget, true);
      });
    });

    var initial = (window.location.hash || '').replace(/^#/, '');
    if (initial) activate(initial, false);
    else activate(tabs[0].dataset.tabTarget, false);
  };

  /* Global clickable row delegation for rows carrying data-href (without data-detail) */
  document.addEventListener('click', function (e) {
    var row = e.target.closest('tr.clickable[data-href]:not([data-detail])');
    if (!row) return;
    if (e.target.closest('a, button, input, select, textarea, label')) return;
    if (window.getSelection && window.getSelection().toString()) return;
    var href = row.dataset.href;
    if (href) window.location.assign(href);
  });

  /* Mobile navigation drawer toggle */
  document.addEventListener('click', function (e) {
    if (e.target.closest('[data-nav-toggle]')) {
      document.body.classList.toggle('nav-open');
    } else if (e.target.closest('.nav-backdrop')) {
      document.body.classList.remove('nav-open');
    }
  });
})();
