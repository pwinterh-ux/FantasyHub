(() => {
  const form = document.querySelector('[data-playoff-refresh-url]');
  if (!form) return;
  const button = document.querySelector('#playoff-refresh');
  const status = document.querySelector('#playoff-progress');
  let running = false;

  async function post(url, payload) {
    const response = await fetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': form.dataset.csrf },
      body: JSON.stringify(payload),
    });
    const result = await response.json().catch(() => null);
    if (!response.ok || !result) {
      throw new Error(result?.message || 'The playoff refresh request could not be completed.');
    }
    return result;
  }

  async function refresh(payload, update = () => {}) {
    if (running) return '';
    running = true;
    if (button) button.disabled = true;
    try {
      update('Checking the latest finalized NFL week…');
      const plan = await post(form.dataset.playoffRefreshUrl, payload);
      if (!plan.jobs.length) return plan.message;
      let issues = 0;
      for (const [index, job] of plan.jobs.entries()) {
        const message = `Updating projections for ${job.name} (${index + 1}/${plan.jobs.length})`;
        const step = (action, week) => post(job.url, { refresh_token: plan.refresh_token, step: action, week });
        update(`${message}…`);
        try {
          const setup = await step('setup');
          if (!setup.ok) {
            issues += 1;
            continue;
          }
          if (setup.done) continue;
          async function refreshWeeks(weeks) {
            for (const week of weeks) {
              update(`${message} · Week ${week}…`);
              try { await step('week', week); }
              catch { /* Finish will validate persisted schedule and scoring coverage. */ }
            }
          }
          await refreshWeeks(setup.weeks);
          update(`${message} · Calculating…`);
          let finish = await step('finish');
          if (finish.recheck_weeks?.length) {
            await refreshWeeks(finish.recheck_weeks);
            finish = await step('finish');
          }
          if (!finish.ok) issues += 1;
        } catch {
          issues += 1;
        }
      }
      return issues
        ? `Playoff refresh finished with ${issues} of ${plan.jobs.length} leagues unavailable. See the league rows for details.`
        : 'Projections updated.';
    } finally {
      running = false;
      if (button) button.disabled = false;
    }
  }

  window.RosterDashPlayoffs = { refresh };

  async function updateLeagues(payload) {
    if (!status) return;
    let notice;
    try {
      notice = await refresh(payload, (message) => { status.textContent = message; });
      if (!notice) return;
    } catch (error) {
      notice = error.message;
    }
    status.textContent = notice;
    try {
      // Refresh the table in place so open roster details and asset diagnostics stay available.
      const response = await fetch(location.href, { cache: 'no-store' });
      if (!response.ok) throw new Error('The league table could not be updated.');
      const updated = new DOMParser().parseFromString(await response.text(), 'text/html');
      document.querySelector('#playoff-summary').replaceWith(updated.querySelector('#playoff-summary'));
      document.querySelector('#leagues-tbody').querySelectorAll('.league-row').forEach((row) => {
        const latest = updated.querySelector(`[data-league-row="${CSS.escape(row.dataset.leagueRow)}"]`);
        if (!latest) return;
        for (const key of ['top2', 'top6', 'finalRank']) {
          const selector = `[data-projection-cell="${key}"]`;
          row.querySelector(selector).replaceWith(latest.querySelector(selector));
          row.dataset[key] = latest.dataset[key];
        }
      });
      applySort();
    } catch {
      status.textContent = `${notice} Reload My Leagues to see saved results.`;
    }
  }

  button?.addEventListener('click', () => updateLeagues({ source: 'manual' }));
  document.addEventListener('rosterdash:assets-refreshed', ({ detail }) => {
    updateLeagues({ source: 'assets', leagues: detail });
  });

  const table = document.querySelector('#my-leagues-table');
  const dialog = document.querySelector('#playoff-dialog');
  if (!table || !dialog) return;
  table.addEventListener('click', (event) => {
    const trigger = event.target.closest('[data-playoff-trigger]');
    if (!trigger) return;
    const template = trigger.closest('.league-row').querySelector('[data-projection-cell] template');
    const content = dialog.querySelector('[data-playoff-content]');
    content.replaceChildren(template.content.cloneNode(true));
    content.querySelector('[data-projection-title]').id = 'playoff-dialog-title';
    const time = content.querySelector('[data-playoff-time]');
    if (time) time.textContent = new Date(time.dateTime).toLocaleString();
    dialog.showModal();
  });

  let sortKey;
  let direction;
  function applySort() {
    if (!sortKey) return;
    const body = table.tBodies[0];
    const rows = Array.from(body.querySelectorAll('.league-row'));
    const details = new Map(Array.from(body.querySelectorAll('[data-for-league]'),
      (row) => [row.dataset.forLeague, row]));
    rows.sort((a, b) => {
      const left = a.dataset[sortKey];
      const right = b.dataset[sortKey];
      if (left === right) return a.dataset.leagueName.localeCompare(b.dataset.leagueName);
      if (!left || !right) return left ? -1 : 1;
      return (direction === 'ascending' ? 1 : -1) * (Number(left) - Number(right));
    });
    for (const row of rows) {
      body.append(row);
      const detail = details.get(row.dataset.leagueRow);
      if (detail) body.append(detail);
    }
  }

  table.tHead.addEventListener('click', (event) => {
    const sort = event.target.closest('[data-playoff-sort]');
    if (!sort) return;
    const key = sort.dataset.playoffSort;
    direction = key === sortKey ? (direction === 'ascending' ? 'descending' : 'ascending')
      : key === 'finalRank' ? 'ascending' : 'descending';
    sortKey = key;
    table.tHead.querySelector('[aria-sort]')?.removeAttribute('aria-sort');
    sort.closest('th').setAttribute('aria-sort', direction);
    applySort();
  });
})();
