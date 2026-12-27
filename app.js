(() => {
  const app = document.getElementById('app');
  const S = { all: [], q: '', f: { cuisine: '', type: '', uploaded_by: '' }, tags: new Set() };
  const DOT = ' \u00b7 ';
  const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const uniq = k => [...new Set(S.all.map(r => r[k]).filter(Boolean))].sort((a, b) => a.localeCompare(b));
  // Types nest: picking a group also shows the types under it (Dessert shows cookies, Cookie shows only cookies).
  // New types go in tools/ingest.py TYPES too.
  const TYPE_GROUPS = {
    'Dessert': ['Cake', 'Cheesecake', 'Pie', 'Cookie', 'Bar', 'Pastry', 'Candy'],
    'Main dish': ['Pasta', 'Casserole', 'Soup', 'Stew', 'Chili', 'Sandwich'],
    'Breakfast': ['Muffin'],
    'Sides & sauces': ['Side', 'Salad', 'Sauce', 'Dip'],
    'Snacks & appetizers': ['Snack', 'Appetizer'],
  };
  // Where each chart altitude is, for people who don't know their elevation.
  const ALT_PLACES = { 'sea level': 'Nebraska', '5,000 ft': 'Denver' };
  const altName = l => { const p = ALT_PLACES[String(l).toLowerCase()]; return `${esc(l)}${p ? ` <small>(${p})</small>` : ''}`; };
  const typeMatches = (t, f) => t === f || (TYPE_GROUPS[f] || []).includes(t);
  function typeOptions() {
    const have = new Set(S.all.map(r => r.type).filter(Boolean));
    const opts = [], used = new Set();
    Object.entries(TYPE_GROUPS).sort(([a], [b]) => a.localeCompare(b)).forEach(([g, kids]) => {
      const present = kids.filter(k => have.has(k)).sort((a, b) => a.localeCompare(b));
      if (!present.length && !have.has(g)) return;
      opts.push([g, g]); used.add(g);
      present.forEach(k => { opts.push([k, '\u00a0\u00a0\u00a0' + k]); used.add(k); });
    });
    [...have].filter(t => !used.has(t)).sort((a, b) => a.localeCompare(b)).forEach(t => opts.push([t, t]));
    return opts;
  }
  let wakeLock = null;

  async function init() {
    try {
      const r = await fetch('recipes/index.json', { cache: 'no-cache' });
      S.all = r.ok ? await r.json() : [];
    } catch { S.all = []; }
    addEventListener('hashchange', route);
    route();
  }

  function route() {
    releaseWake();
    const m = location.hash.match(/^#\/r\/([\w-]+)/);
    if (m) showRecipe(m[1]); else showList();
    scrollTo(0, 0);
  }

  function showList() {
    document.title = 'Recipe Box';
    if (!S.all.length) {
      app.innerHTML = '<div class="empty"><h1>The box is empty</h1><p>No recipes yet. <a href="add.html">Send one in</a>.</p></div>';
      return;
    }
    const select = (k, label) => `<select data-k="${k}" aria-label="${label}"><option value="">${label}</option>${(k === 'type' ? typeOptions() : uniq(k).map(v => [v, v])).map(([v, text]) => `<option value="${esc(v)}"${v === S.f[k] ? ' selected' : ''}>${esc(text)}</option>`).join('')}</select>`;
    const tags = [...new Set(S.all.flatMap(r => r.tags || []))].sort();
    app.innerHTML = `
      <div class="controls">
        <input type="search" id="q" placeholder="Search recipes or ingredients" value="${esc(S.q)}">
        ${select('cuisine', 'All cuisines')}${select('type', 'All types')}${uniq('uploaded_by').length ? select('uploaded_by', 'Added by anyone') : ''}
      </div>
      ${tags.length ? `<div class="tags" id="tags">${tags.map(t => `<button class="chip${S.tags.has(t) ? ' on' : ''}" data-t="${esc(t)}" aria-pressed="${S.tags.has(t)}">${esc(t)}</button>`).join('')}<button class="chip clear" id="cleartags"${S.tags.size ? '' : ' hidden'}>clear tags</button></div>` : ''}
      <p class="count" id="count"></p>
      <div class="grid" id="grid"></div>`;
    app.querySelector('#q').addEventListener('input', e => { S.q = e.target.value; renderGrid(); });
    app.querySelectorAll('select').forEach(s => s.addEventListener('change', () => { S.f[s.dataset.k] = s.value; renderGrid(); }));
    app.querySelector('#tags')?.addEventListener('click', e => {
      const b = e.target.closest('.chip');
      if (!b) return;
      if (b.id === 'cleartags') S.tags.clear();
      else if (S.tags.has(b.dataset.t)) S.tags.delete(b.dataset.t);
      else S.tags.add(b.dataset.t);
      app.querySelectorAll('#tags .chip[data-t]').forEach(c => { const on = S.tags.has(c.dataset.t); c.classList.toggle('on', on); c.setAttribute('aria-pressed', on); });
      app.querySelector('#cleartags').hidden = !S.tags.size;
      renderGrid();
    });
    renderGrid();
  }

  function renderGrid() {
    const words = S.q.toLowerCase().split(/\s+/).filter(Boolean);
    const base = S.all.filter(r =>
      Object.entries(S.f).every(([k, v]) => !v || (k === 'type' ? typeMatches(r[k], v) : r[k] === v)) &&
      words.every(w => (r.search || '').includes(w)));
    const list = base.filter(r => [...S.tags].every(t => (r.tags || []).includes(t)));
    // Only offer tags that would still leave something to show (selected ones always stay, so they can be undone).
    const avail = new Set(list.flatMap(r => r.tags || []));
    app.querySelectorAll('#tags .chip[data-t]').forEach(c => { c.hidden = !S.tags.has(c.dataset.t) && !avail.has(c.dataset.t); });
    app.querySelector('#count').textContent = `${list.length} of ${S.all.length} recipe${S.all.length === 1 ? '' : 's'}`;
    app.querySelector('#grid').innerHTML = list.map(card).join('') || '<p class="none">Nothing matches that.</p>';
  }

  function card(r) {
    const meta = [r.cuisine, r.type].filter(Boolean).join(DOT);
    const cover = r.photo
      ? `<img src="${esc(r.photo)}" alt="" loading="lazy">`
      : `<span>${esc(r.type || 'Recipe')}</span>`;
    return `<a class="card" href="#/r/${esc(r.id)}">
      <div class="cover${r.photo ? '' : ' blank'}">${cover}</div>
      <div class="body">
        <div class="meta">${esc(meta)}</div>
        <h3>${esc(r.title)}</h3>
        ${r.altitude ? `<span class="alt-badge">\u26f0 ${esc(r.altitude)}</span>` : r.altitude_chart ? `<span class="alt-badge">\u26f0 Any altitude</span>` : `<span class="alt-badge sea">Sea level</span>`}
        <p>${esc(r.description || '')}</p>
        ${r.uploaded_by ? `<span class="by">from ${esc(r.uploaded_by)}</span>` : ''}
      </div>
    </a>`;
  }

  async function showRecipe(id) {
    app.innerHTML = '<p class="loading">Loading&hellip;</p>';
    let r;
    try {
      const res = await fetch(`recipes/${id}.json`, { cache: 'no-cache' });
      if (!res.ok) throw new Error();
      r = await res.json();
    } catch {
      app.innerHTML = '<a class="back" href="#/">&larr; All recipes</a><p>Couldn\'t find that recipe.</p>';
      return;
    }
    document.title = `${r.title} - Recipe Box`;
    const levels = r.altitudes || [];
    let lv = Math.max(0, Math.min(levels.length - 1, +(localStorage.getItem('altitude') || 0)));
    const facts = [['Makes', r.yield], ['Prep', r.prep_time], ['Cook', levels.length ? '' : r.cook_time], ['Total', r.total_time], ['Oven', (levels.length && (r.altitude_oven || [])[lv]) || r.oven],
      ['Recipe by', r.author], ['Source', r.source || (r.source_url ? new URL(r.source_url).hostname.replace(/^www\./, '') : ''), r.source_url], ['Added by', r.uploaded_by]].filter(([, v]) => v);
    const link = u => /^https?:\/\//i.test(u || '') ? u : '';
    const PLURAL = new Set(['cup', 'stick', 'clove', 'can', 'package', 'slice', 'piece', 'pinch', 'dash']);
    const many = a => a && !/^(1|one|a|an|\d+\/\d+)$/i.test(a.trim());
    const unit = i => i.unit && PLURAL.has(i.unit) && many(i.amount) ? i.unit + (/(ch|sh)$/.test(i.unit) ? 'es' : 's') : i.unit;
    const amt = i => (levels.length && (i.by_altitude || [])[lv]) || [i.amount, unit(i)].filter(Boolean).join(' ');
    const ing = (r.ingredients || []).map(s => `
      ${s.section ? `<h3 class="sec">${esc(s.section)}</h3>` : ''}
      <ul>${s.items.map(i => `<li><label><input type="checkbox"><span>${amt(i) ? `<span class="amt">${esc(amt(i))}</span> ` : ''}${esc(i.item)}${i.note ? `<span class="note">, ${esc(i.note)}</span>` : ''}</span></label></li>`).join('')}</ul>`).join('');
    const steps = (r.instructions || []).map(s => `
      ${s.section ? `<h3 class="sec">${esc(s.section)}</h3>` : ''}
      <ol>${s.steps.map(t => `<li>${esc(t)}</li>`).join('')}</ol>`).join('');
    const notes = (r.notes || []).length ? `<aside class="notes"><h2>Notes</h2><ul>${r.notes.map(n => `<li>${esc(n)}</li>`).join('')}</ul></aside>` : '';
    const orig = [r.photo_raw, ...(r.images || [])].filter(Boolean);
    const imgs = orig.length ? `<details class="original"><summary>See the original${orig.length > 1 ? 's' : ''}</summary>${orig.map(src => `<img src="${esc(src)}" alt="Original of ${esc(r.title)}" loading="lazy">`).join('')}</details>` : '';
    // Version info (when and with what the card and picture were made): only in the page source, not shown.
    const made = r => Object.entries(r.made || { note: 'no version info' }).map(([k, v]) => `${k}: ${v}`).join('; ').replace(/--/g, '-');
    app.innerHTML = `
      <a class="back" href="#/">&larr; All recipes</a>
      <article class="recipe" data-made="${esc(JSON.stringify(r.made || {}))}">
      <!-- ${esc(made(r))} -->
        <header${r.photo ? ' class="has-photo"' : ''}>
          ${r.photo ? `<img class="hero" src="${esc(r.photo)}" alt="${esc(r.title)}">` : ''}${r.photo && r.photo_generated ? `<p class="hero-note">${r.photo_generated === 'photo' ? 'Picture recreated from the original photo, made with AI' : 'Picture from recipe instructions, made with AI'}</p>` : ''}
          <p class="kicker">${esc([r.cuisine, r.type].filter(Boolean).join(DOT))}</p>
          <h1>${esc(r.title)}</h1>
          ${r.description ? `<p class="desc">${esc(r.description)}</p>` : ''}
          ${!r.altitude && !levels.length ? `<p class="sea-flag">Sea level recipe <small>(like Nebraska). At high altitude it may need adjusting.</small></p>` : ''}
          ${r.altitude ? `<p class="alt-flag">\u26f0 ${esc(r.altitude)}: this recipe is written for baking at altitude, so the amounts and baking are already adjusted.</p>` : ''}
          ${(r.tags || []).length ? `<div class="tags">${r.tags.map(t => `<span class="chip static">${esc(t)}</span>`).join('')}</div>` : ''}
          ${facts.length ? `<dl class="facts">${facts.map(([k, v, u]) => `<div><dt>${k}</dt><dd>${link(u) ? `<a href="${esc(link(u))}" target="_blank" rel="noopener">${esc(v)}</a>` : esc(v)}</dd></div>`).join('')}</dl>` : ''}
          <div class="tools"><button class="btn" id="wake">Keep screen on</button><button class="btn" id="print">Print</button></div>
        </header>
        ${levels.length ? `<section class="alt-pick" role="group" aria-label="Your altitude">
          <h2>\u26f0 Pick your altitude</h2>
          <p>This recipe changes with elevation. Choose yours and the ingredients, oven, rack and baking time below switch to match.</p>
          <div class="alt-btns">${levels.map((l, k) => `<button class="${k === lv ? 'on' : ''}" data-lv="${k}" aria-pressed="${k === lv}">${altName(l)}</button>`).join('')}</div>
          ${(r.altitude_oven || [])[lv] ? `<p class="alt-oven"><strong>At ${altName(levels[lv])}:</strong> ${esc(r.altitude_oven[lv])}</p>` : ''}
        </section>` : ''}
        <div class="cols">
          <section class="ing"><h2>Ingredients${levels.length ? ` <span class="alt-at">at ${altName(levels[lv])}</span>` : ''}</h2>${ing}</section>
          <section class="steps"><h2>Instructions</h2>${steps}</section>
        </div>
        ${notes}${imgs}
      </article>`;
    app.querySelector('.alt-pick')?.addEventListener('click', e => {
      const b = e.target.closest('[data-lv]');
      if (!b) return;
      localStorage.setItem('altitude', b.dataset.lv);
      const y = scrollY; showRecipe(id).then(() => scrollTo(0, y));
    });
    app.querySelector('#print').onclick = () => print();
    const wb = app.querySelector('#wake');
    const wakeOff = () => { wb.classList.remove('primary'); wb.textContent = 'Keep screen on'; };
    if (!('wakeLock' in navigator)) wb.remove();
    else wb.onclick = async () => {
      if (wakeLock) { releaseWake(); wakeOff(); return; }
      try {
        wakeLock = await navigator.wakeLock.request('screen');
        wb.classList.add('primary'); wb.textContent = 'Screen staying on';
        wakeLock.addEventListener('release', () => { wakeLock = null; wakeOff(); });
      } catch { /* not allowed right now */ }
    };
    app.querySelector('.steps').addEventListener('click', e => e.target.closest('li')?.classList.toggle('done'));
  }

  function releaseWake() { if (wakeLock) { wakeLock.release(); wakeLock = null; } }

  init();
})();