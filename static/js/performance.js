(() => {
  const page = document.querySelector('#performance');
  if (!page) return;

  const localTime = new Intl.DateTimeFormat(undefined, {
    month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit', timeZoneName: 'short',
  });
  page.querySelectorAll('[data-sync-time]').forEach((element) => {
    element.textContent = localTime.format(new Date(element.dateTime));
  });

  const refresh = document.querySelector('#perf-refresh');
  const status = document.querySelector('#perf-progress');
  const statusText = document.querySelector('#perf-progress-text');
  const progress = status.querySelector('progress');
  const noticeKey = 'rosterdash-performance-refresh';
  try {
    const notice = sessionStorage.getItem(noticeKey);
    if (notice) {
      sessionStorage.removeItem(noticeKey);
      status.hidden = false;
      progress.hidden = true;
      statusText.textContent = notice;
    }
  } catch {
    // Refresh remains available when the browser disables session storage.
  }

  async function post(url, payload = {}) {
    const response = await fetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': page.dataset.csrf },
      body: JSON.stringify(payload),
    });
    if (!response.headers.get('Content-Type')?.includes('application/json')) {
      throw new Error('The refresh request could not be completed. Try reloading the page.');
    }
    const result = await response.json();
    if (!response.ok) throw new Error(result.message || 'The refresh request failed.');
    return result;
  }

  refresh?.addEventListener('click', async () => {
    refresh.disabled = true;
    status.hidden = false;
    progress.hidden = false;
    progress.removeAttribute('value');
    statusText.textContent = 'Checking for completed NFL weeks…';
    try {
      const plan = await post(page.dataset.refreshUrl);
      if (!plan.jobs.length) {
        statusText.textContent = plan.message;
        return;
      }
      progress.max = plan.jobs.reduce((count, job) => count + 1 + (job.weeks?.length || 0), 0);
      progress.value = 0;
      const failed = new Set();
      const playoffLeagues = [];
      for (const job of plan.jobs) {
        for (const week of [null, ...(job.weeks || [])]) {
          statusText.textContent = `Refreshing ${job.name}${week ? ` · Week ${week}` : ''} (${progress.value + 1} of ${progress.max})…`;
          let ok = false;
          try {
            const result = await post(job.url, { refresh_token: plan.refresh_token, week });
            ok = result.ok;
            if (ok && week === null) playoffLeagues.push(job.key);
          } catch {
            // Preserve completed requests and continue to the next independent league.
          }
          progress.value += 1;
          if (!ok) {
            failed.add(job.url);
            if (week === null) {
              progress.value += job.weeks?.length || 0;
              break;
            }
          }
        }
      }
      const notice = failed.size
        ? `Refresh finished with issues in ${failed.size} ${failed.size === 1 ? 'league' : 'leagues'}. Available results are shown below.`
        : 'Results refreshed.';
      let playoffNotice;
      if (playoffLeagues.length && window.RosterDashPlayoffs) {
        try {
          playoffNotice = await window.RosterDashPlayoffs.refresh(
            { source: 'performance', leagues: playoffLeagues, performance_generation: plan.generation },
            (message) => { statusText.textContent = message; },
          );
        } catch {
          playoffNotice = 'Playoff odds could be refreshed from My Leagues.';
        }
      }
      try { sessionStorage.setItem(noticeKey, [notice, plan.message, playoffNotice].filter(Boolean).join(' ')); }
      catch { /* Reload will display stored results. */ }
      window.location.reload();
    } catch (error) {
      statusText.textContent = error.message || 'The refresh could not be started.';
    } finally {
      refresh.disabled = false;
      progress.hidden = true;
    }
  });

  page.querySelectorAll('.perf-strategy select').forEach((field) => {
    field.addEventListener('change', () => field.form.requestSubmit());
  });

  const mode = document.querySelector('#perf-mode');
  mode?.addEventListener('click', () => {
    const strategic = page.classList.toggle('strategy-colors');
    mode.setAttribute('aria-pressed', String(strategic));
    document.querySelector('#perf-legend').textContent = strategic
      ? 'Strategy colors. Green = success, red = failure, gray = tie or Neutral. BYE = no contest, — = awaiting results, ! = limited coverage.'
      : 'Actual colors. Green = win, red = loss, gray = tie. BYE = no contest, — = awaiting results, ! = limited coverage.';
  });

  const matrix = document.querySelector('#perf-matrix');
  matrix?.addEventListener('click', (event) => {
    const trigger = event.target.closest('[data-sort]');
    if (!trigger) return;
    const key = trigger.dataset.sort;
    const heading = trigger.closest('th');
    const previous = heading.getAttribute('aria-sort');
    const direction = previous === 'ascending' ? 'descending'
      : previous === 'descending' || key === 'name' ? 'ascending' : 'descending';
    const sign = direction === 'ascending' ? 1 : -1;
    matrix.querySelector('[aria-sort]')?.removeAttribute('aria-sort');
    heading.setAttribute('aria-sort', direction);
    const body = matrix.tBodies[0];
    const rows = Array.from(body.rows).sort((a, b) => {
      const left = a.dataset[key];
      const right = b.dataset[key];
      if (left === right) return a.dataset.name.localeCompare(b.dataset.name);
      if (!left || !right) return left ? -1 : 1;
      return sign * (key === 'name' ? left.localeCompare(right) : Number(left) - Number(right));
    });
    body.append(...rows);
  });

  const dialog = document.querySelector('#perf-dialog');
  const content = document.querySelector('#perf-dialog-content');
  page.addEventListener('click', async (event) => {
    const detail = event.target.closest('[data-detail]');
    if (!detail || !dialog.showModal || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    dialog.showModal();
    content.textContent = 'Loading matchup details…';
    try {
      const response = await fetch(detail.href, { headers: { 'X-Performance-Fragment': '1' } });
      if (!response.ok || response.redirected) throw new Error('Unavailable');
      content.innerHTML = await response.text();
    } catch {
      content.textContent = 'Matchup details are unavailable. Close this panel to try again.';
    }
  });
})();
