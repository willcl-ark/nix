for (const nav of document.querySelectorAll('header nav')) {
  const menu = document.createElement('select');
  menu.className = 'mobile-menu';
  menu.setAttribute('aria-label', nav.getAttribute('aria-label'));
  const scope = nav.getAttribute('aria-label') === 'Repositories';
  const links = [...nav.querySelectorAll('a')];
  for (const link of links) {
    menu.add(new Option(link.textContent, link.href, false, link.hasAttribute('aria-current')));
  }
  function destination(link) {
    const url = new URL(link.href);
    if (scope && location.hash) {
      const filters = new URLSearchParams(location.hash.slice(1));
      filters.delete('page');
      filters.delete('repository');
      url.hash = filters.toString();
    }
    return url.href;
  }
  if (scope) nav.addEventListener('click', event => {
    const link = event.target.closest('a');
    if (link) link.href = destination(link);
  });
  menu.addEventListener('change', () => { location.href = destination(links[menu.selectedIndex]); });
  nav.after(menu);
}
const freshness = document.querySelector('[data-stats-freshness]');
if (freshness) {
  fetch(freshness.dataset.statsFreshness, {cache: 'no-store'})
    .then(response => response.ok ? response.json() : Promise.reject())
    .then(data => {
      if (typeof data.generated_at === 'string') {
        freshness.textContent = 'Updated ' + data.generated_at.slice(0, 16).replace('T', ' ') + ' UTC';
      }
    }).catch(() => {});
}
const leaderboard = document.querySelector('#leaderboard table');
if (leaderboard) {
  const headers = [...leaderboard.querySelectorAll('th')];
  headers.forEach((header, column) => {
    const button = document.createElement('button');
    button.className = 'sort-button';
    button.type = 'button';
    button.textContent = header.textContent;
    header.textContent = '';
    header.append(button);
    button.addEventListener('click', () => {
      const ascending = header.getAttribute('aria-sort') === 'descending';
      headers.forEach(h => h.removeAttribute('aria-sort'));
      header.setAttribute('aria-sort', ascending ? 'ascending' : 'descending');
      const rows = [...leaderboard.tBodies[0].rows];
      rows.sort((a, b) => {
        const x = a.cells[column].textContent.trim();
        const y = b.cells[column].textContent.trim();
        const nx = Number.parseFloat(x.replaceAll(',', ''));
        const ny = Number.parseFloat(y.replaceAll(',', ''));
        if (column && (Number.isNaN(nx) || Number.isNaN(ny))) {
          return Number.isNaN(nx) - Number.isNaN(ny);
        }
        return (ascending ? 1 : -1) * (column ? nx - ny : x.localeCompare(y));
      });
      leaderboard.tBodies[0].append(...rows);
      leaderboard.dispatchEvent(new Event('sorted'));
    });
  });
}
document.querySelectorAll('.data-list').forEach(list => {
  const index = list.querySelector('[data-outcomes]');
  const rows = index ? JSON.parse(index.textContent).map(([filter, text, markup]) =>
    ({dataset: {filter}, text, markup})) : [...list.querySelector('tbody').children];
  if (index) {
    list.addEventListener('toggle', async event => {
      const details = event.target;
      if (!details.open || !details.dataset.file || details.dataset.loaded) return;
      details.dataset.loaded = '1';
      const content = document.createElement('div');
      details.append(content);
      content.textContent = 'Loading evidence…';
      try {
        const response = await fetch(details.dataset.file);
        if (!response.ok) throw new Error();
        const item = (await response.json())[details.dataset.index];
        content.textContent = item.reason;
        for (const text of [item.evidence, [item.assessed_at, item.model].filter(Boolean).join(' · ')]) {
          if (!text) continue;
          const note = document.createElement('p');
          note.textContent = text;
          content.append(note);
        }
        if (item.source_evidence?.length) {
          const raw = document.createElement('details');
          const label = document.createElement('summary');
          label.textContent = 'Source evidence (JSON)';
          const pre = document.createElement('pre');
          pre.textContent = JSON.stringify(item.source_evidence, null, 2);
          raw.append(label, pre);
          content.append(raw);
        }
      } catch {
        content.textContent = 'Evidence unavailable. Refresh the page to retry.';
      }
    }, true);
  }
  const search = list.querySelector('[data-search]');
  const filter = list.querySelector('select[data-filter]');
  const runs = list.querySelector('[data-runs]');
  const warning = list.querySelector('[data-warning-filter]');
  const severity = list.querySelector('[data-severity]');
  const sort = list.querySelector('[data-review-sort]');
  const counts = !severity && !sort ? null : new Map(rows.map(row => [row, JSON.parse(row.dataset.severities || '{}')]));
  const top = list.querySelector('.pagination');
  const bottom = top.cloneNode(true);
  list.querySelector('.list-controls').after(top);
  list.append(bottom);
  top.hidden = bottom.hidden = false;
  top.tabIndex = -1;
  const params = new URLSearchParams(location.hash.slice(1));
  const stage = list.querySelector('[data-stage-filter]');
  const model = list.querySelector('[data-model-filter]');
  const role = list.querySelector('[data-role-filter]');
  const controls = {q: search, status: filter, warning, severity, runs, sort, stage, model, role};
  for (const [name, control] of Object.entries(controls)) {
    if (!control || !params.has(name)) continue;
    control.value = params.get(name);
    if (control.selectedIndex === -1) control.selectedIndex = 0;
  }
  const searchable = new Map(rows.map(row => [row, index ? row.text.toLocaleLowerCase() : row.dataset.pr
    ? row.querySelector('.review-title').textContent.toLocaleLowerCase()
    : (row.textContent + ' ' + [...row.querySelectorAll('[data-search-text]')]
    .map(cell => cell.dataset.searchText).join(' ')).toLocaleLowerCase()]));
  const size = __LIST_PAGE_SIZE__;
  const bySeverity = !sort ? rows : [...rows].sort((a, b) => {
    for (const level of ['critical', 'major', 'minor', 'suggestion', 'unknown']) {
      const difference = (counts.get(b)[level] || 0) - (counts.get(a)[level] || 0);
      if (difference) return difference;
    }
    return 0;
  });
  let order = rows;
  let page = Math.max(0, (parseInt(params.get('page'), 10) || 1) - 1);
  function render() {
    const query = search.value.trim().toLocaleLowerCase();
    const sorted = sort && sort.value === 'severity' ? bySeverity : rows;
    if (sorted !== order) {
      list.querySelector('tbody').append(...sorted);
      order = sorted;
    }
    const reference = reviewReference(query);
    const commit = runs && !reference && /^[a-f0-9]{4,40}$/.test(query);
    const candidates = sorted.filter(row => {
      if (!row.dataset.pr) return searchable.get(row).includes(query);
      if (reference) return row.dataset.pr === reference.number
        && (!reference.repo || row.dataset.repository === reference.repo);
      if (/^[a-f0-9]{4,40}$/.test(query)) return row.querySelector('code').dataset.searchText.startsWith(query);
      return searchable.get(row).includes(query);
    });
    if (commit && candidates.length && !candidates.some(row => row.dataset.latest === '1')) {
      runs.value = 'all';
    }
    const matches = candidates.filter(row => (!runs || runs.value === 'all' || row.dataset.latest === '1')
      && (!filter || !filter.value || (filter.value === 'saved'
        ? row.dataset.status !== 'skipped'
        : (row.dataset.status || row.dataset.filter) === filter.value))
      && (!role || !role.value || row.dataset.role === role.value)
      && (!stage || !stage.value || row.dataset.stage === stage.value)
      && (!model || !model.value || row.dataset.model === model.value)
      && (!warning || !warning.value || row.dataset.warning.split(' ').includes(warning.value))
      && (!severity || !severity.value || counts.get(row)[severity.value] > 0));
    page = Math.min(page, Math.max(0, Math.ceil(matches.length / size) - 1));
    const shown = new Set(matches.slice(page * size, (page + 1) * size));
    if (index) list.querySelector('tbody').innerHTML = [...shown].map(row => row.markup).join('');
    else rows.forEach(row => {
      const hidden = !shown.has(row);
      if (row.hidden !== hidden) row.hidden = hidden;
    });
    const range = matches.length
      ? `${page * size + 1}–${Math.min((page + 1) * size, matches.length)} of ${matches.length}`
      : 'No matching results';
    for (const bar of [top, bottom]) {
      bar.querySelector('[data-page]').textContent = range;
      bar.querySelector('[data-prev]').disabled = page === 0;
      bar.querySelector('[data-next]').disabled = (page + 1) * size >= matches.length;
    }
    const queryState = new URLSearchParams();
    for (const [name, control] of Object.entries(controls)) {
      if (control && control.value && control.selectedIndex !== 0) queryState.set(name, control.value);
    }
    const sortedColumn = list.querySelector('th[aria-sort]');
    if (sortedColumn) {
      queryState.set('column', sortedColumn.cellIndex);
      if (sortedColumn.getAttribute('aria-sort') === 'ascending') queryState.set('ascending', '1');
    }
    if (page) queryState.set('page', page + 1);
    if (queryState.size || location.hash.includes('=')) {
      history.replaceState(null, '', location.pathname + location.search + (queryState.size ? '#' + queryState : ''));
    }
    if (runs) {
      try { sessionStorage.setItem('ralph-reviews', location.pathname + location.hash); } catch {}
    }
  }
  if (list.closest('#leaderboard')) {
    const column = Number.parseInt(params.get('column'), 10);
    const header = leaderboard.tHead.rows[0].cells[column];
    if (header) {
      if (params.get('ascending') === '1') header.setAttribute('aria-sort', 'descending');
      header.querySelector('button').click();
      rows.splice(0, rows.length, ...leaderboard.tBodies[0].rows);
    }
    leaderboard.addEventListener('sorted', () => {
      rows.splice(0, rows.length, ...leaderboard.tBodies[0].rows);
      page = 0;
      render();
    });
  }
  const tbody = list.querySelector('tbody');
  tbody.addEventListener('click', event => {
    const row = event.target.closest('tr[data-href]');
    if (!row || event.target.closest('a, button, input, select, summary')) return;
    if (window.getSelection && window.getSelection().toString()) return;
    const href = row.dataset.href;
    if (event.metaKey || event.ctrlKey) window.open(href, '_blank', 'noopener');
    else window.location.href = href;
  });
  tbody.addEventListener('auxclick', event => {
    if (event.button !== 1) return;
    const row = event.target.closest('tr[data-href]');
    if (!row || event.target.closest('a')) return;
    window.open(row.dataset.href, '_blank', 'noopener');
  });
  if (index) {
    for (const link of document.querySelectorAll('#addressed a')) {
      link.addEventListener('click', event => {
        event.preventDefault();
        filter.value = new URLSearchParams(link.hash.slice(1)).get('status');
        page = 0;
        render();
        top.scrollIntoView();
      });
    }
  }
  for (const control of Object.values(controls)) {
    if (control) control.addEventListener(control === search ? 'input' : 'change', () => { page = 0; render(); });
  }
  for (const bar of [top, bottom]) {
    bar.addEventListener('click', event => {
      if (!event.target.matches('button')) return;
      page += event.target.hasAttribute('data-prev') ? -1 : 1;
      render();
      top.focus();
      top.scrollIntoView({block: 'start'});
    });
  }
  list.querySelector('.list-controls').hidden = false;
  render();
});
