/* Organizer dashboard */
(() => {
  const { api, esc, toast, fmt } = KP;
  const view = document.getElementById('view');
  const selector = document.getElementById('selector');
  document.getElementById('logo').innerHTML = KP.BRAND_SVG;
  document.getElementById('logout').addEventListener('click', KP.logout);

  const S = { gen: 0, tab: 'campaigns', campaigns: [], cid: Number(KP.store.get('kp_cid')) || null, config: null, timer: null, newCampaign: null };

  const tabs = [...document.querySelectorAll('nav.tabs button')];
  tabs.forEach((b) => b.addEventListener('click', () => go(b.dataset.tab)));

  function go(tab) {
    S.tab = tab;
    tabs.forEach((b) => b.setAttribute('aria-selected', String(b.dataset.tab === tab)));
    render();
  }

  const current = () => S.campaigns.find((c) => c.id === S.cid) || null;

  async function loadCampaigns() {
    S.campaigns = await api('GET', '/api/campaigns');
    if (!current() && S.campaigns.length) S.cid = S.campaigns[0].id;
    if (!S.campaigns.length) S.cid = null;
    KP.store.set('kp_cid', String(S.cid || ''));
  }

  function renderSelector() {
    if (S.tab === 'campaigns' || !S.campaigns.length) { selector.innerHTML = ''; return; }
    selector.innerHTML = `<label for="csel" style="margin:0">Campaign</label>
      <select id="csel" style="width:auto;max-width:100%">${S.campaigns.map((c) => `<option value="${c.id}" ${c.id === S.cid ? 'selected' : ''}>#${c.id} ${esc(c.name)} (${esc(c.status)})</option>`).join('')}</select>`;
    selector.querySelector('#csel').addEventListener('change', (e) => { S.cid = Number(e.target.value); KP.store.set('kp_cid', String(S.cid)); render(); });
  }

  // Every render gets a generation number. An async view that finishes after the user has moved on
  // (tab switch, new render) sees a stale generation and leaves the page alone.
  async function render() {
    clearInterval(S.timer);
    const gen = ++S.gen;
    renderSelector();
    try {
      if (S.tab === 'campaigns') await viewCampaigns(gen);
      else if (!current()) view.innerHTML = '<div class="card empty">Create a campaign first (Campaigns tab).</div>';
      else if (S.tab === 'metrics') await viewMetrics(gen);
      else if (S.tab === 'respondents') await viewRespondents(gen);
      else if (S.tab === 'export') viewExport();
      else if (S.tab === 'whatsapp') await viewWhatsapp(gen);
    } catch (e) { if (e.status !== 401) toast(e.message, true); }
  }

  // ---------------------------------------------------------------- campaigns
  async function viewCampaigns(gen = S.gen) {
    await loadCampaigns();
    if (gen !== S.gen) return;
    const rows = S.campaigns.map((c) => {
      const n = c.respondent_counts || {};
      return `<tr>
        <td><strong>#${c.id} ${esc(c.name)}</strong><div class="muted small">${esc(c.survey_title)}</div></td>
        <td><span class="chip ${esc(c.status)}">${esc(c.status)}</span></td>
        <td>${fmt.num(c.respondents_total)}<div class="muted small">${n.completed || 0} done, ${n.pending || 0} waiting, ${n.failed || 0} failed</div></td>
        <td class="small">${c.max_attempts} tries, ${c.retry_gap_minutes} min gap${c.window_start ? `<br>${esc(c.window_start)}-${esc(c.window_end)}` : ''}</td>
        <td><div class="row">
          <button class="small" data-act="open" data-id="${c.id}">Open</button>
          ${c.status === 'draft' || c.status === 'paused' ? `<button class="small primary" data-act="launch" data-id="${c.id}">${c.status === 'paused' ? 'Resume' : 'Launch'}</button>` : ''}
          ${c.status === 'running' ? `<button class="small" data-act="pause" data-id="${c.id}">Pause</button>` : ''}
          ${['draft', 'running', 'paused'].includes(c.status) ? `<button class="small danger" data-act="cancel" data-id="${c.id}">Cancel</button>` : ''}
          ${['draft', 'paused'].includes(c.status) ? `<button class="small" data-act="addcsv" data-id="${c.id}">Add respondents</button>` : ''}
        </div></td></tr>`;
    }).join('');
    view.innerHTML = `
      <div class="card">
        <div class="row"><h2 style="margin:0">Campaigns</h2><span class="spacer"></span><button class="primary" id="newbtn">New campaign</button></div>
        ${S.campaigns.length ? `<div class="scroll"><table><thead><tr><th>Campaign</th><th>Status</th><th>Respondents</th><th>Calling rules</th><th></th></tr></thead><tbody>${rows}</tbody></table></div>`
          : '<div class="empty">No campaigns yet. Create one, add a respondent list and launch it.</div>'}
      </div>
      <div id="newform"></div>`;
    view.querySelector('#newbtn').addEventListener('click', () => showNewForm());
    view.querySelectorAll('button[data-act]').forEach((b) => b.addEventListener('click', () => campaignAction(b.dataset.act, Number(b.dataset.id))));
    if (S.newCampaign) showNewForm(S.newCampaign);
    if (S.campaigns.some((c) => c.status === 'running')) S.timer = setInterval(() => { if (!document.querySelector('#newform form')) viewCampaigns(gen).catch(() => {}); }, 4000);
  }

  async function campaignAction(act, id) {
    try {
      if (act === 'open') { S.cid = id; KP.store.set('kp_cid', String(id)); go('metrics'); return; }
      if (act === 'addcsv') { showAddRespondents(id); return; }
      if (act === 'cancel' && !confirm('Cancel this campaign? Waiting respondents will not be called.')) return;
      await api('POST', `/api/campaigns/${id}/${act}`);
      toast(act === 'launch' ? 'Campaign running' : `Campaign ${act === 'cancel' ? 'cancelled' : 'paused'}`);
      render();
    } catch (e) { toast(e.message, true); }
  }

  function showAddRespondents(id) {
    const box = view.querySelector('#newform');
    box.innerHTML = `<form class="card" id="addf"><h2>Add respondents to campaign #${id}</h2>
      <p class="muted small">CSV columns: <code>phone</code> (required), <code>name</code>, <code>language</code>, <code>whatsapp</code>.</p>
      <input type="file" id="addfile" accept=".csv,text/csv">
      <label for="addtext">or paste CSV</label><textarea id="addtext" placeholder="phone,name,language,whatsapp"></textarea>
      <div class="row" style="margin-top:10px"><button class="primary" type="submit">Import</button><button type="button" id="addcancel">Close</button></div><div id="addres"></div></form>`;
    box.querySelector('#addcancel').addEventListener('click', () => { box.innerHTML = ''; });
    box.querySelector('#addf').addEventListener('submit', async (e) => {
      e.preventDefault();
      const f = box.querySelector('#addfile').files[0];
      const text = f ? await f.text() : box.querySelector('#addtext').value;
      try {
        const r = await api('POST', `/api/campaigns/${id}/respondents`, text, { contentType: 'text/csv' });
        box.querySelector('#addres').innerHTML = importReport(r);
      } catch (err) { box.querySelector('#addres').innerHTML = `<div class="warnbox">${esc(err.message)}</div>`; }
    });
    box.scrollIntoView({ behavior: 'smooth' });
  }

  function importReport(r) {
    const errs = (r.errors || []).map((x) => `<li>Line ${x.line}: ${esc(x.error)}</li>`).join('');
    return `<div class="okbox">${r.added} respondents added${r.duplicates ? `, ${r.duplicates} duplicates skipped` : ''}${r.error_count ? `, ${r.error_count} rows rejected` : ''}.</div>${errs ? `<ul class="errlist">${errs}</ul>` : ''}`;
  }

  async function showNewForm(state) {
    const box = view.querySelector('#newform');
    const gen = S.gen;
    const surveys = await api('GET', '/api/surveys');
    if (gen !== S.gen) return;
    S.newCampaign = state || {};
    box.innerHTML = `<form class="card" id="nf"><h2>New campaign</h2>
      <div class="grid g2">
        <div><label for="nname">Campaign name</label><input id="nname" required maxlength="120" placeholder="e.g. Coimbatore customer pulse">
          <div class="grid g2" style="gap:8px"><div><label for="natt">Max call attempts</label><input id="natt" type="number" min="1" max="10" value="3"></div>
          <div><label for="ngap">Retry gap (minutes)</label><input id="ngap" type="number" min="0" max="10080" value="120"></div>
          <div><label for="nconc">Calls at once</label><input id="nconc" type="number" min="1" max="100" value="5"></div>
          <div><label for="nring">Ring timeout (s)</label><input id="nring" type="number" min="10" max="120" value="45"></div>
          <div><label for="nws">Calling window start</label><input id="nws" type="time"></div>
          <div><label for="nwe">Calling window end</label><input id="nwe" type="time"></div></div>
          <p class="muted small">Window times are in India Standard Time. Leave empty to call any time.</p></div>
        <div><label for="nsurvey">Survey</label>
          <select id="nsurvey"><option value="new">Write or paste a new survey (JSON)</option>${surveys.map((s) => `<option value="${s.id}">#${s.id} ${esc(s.title)} (${s.questions} questions)</option>`).join('')}</select>
          <div id="surveyedit"><div class="row" style="margin:6px 0"><button type="button" class="small" id="loadsample">Load sample survey</button><button type="button" class="small" id="validate">Check survey</button></div>
            <textarea id="njson" spellcheck="false" placeholder='{"title": "...", "languages": ["en"], "questions": [...]}'></textarea><div id="vres"></div></div></div>
      </div>
      <label for="nfile">Respondent list (CSV)</label><input type="file" id="nfile" accept=".csv,text/csv">
      <div class="row" style="margin:6px 0"><button type="button" class="small" id="loadcsv">Load sample list</button><span class="muted small">Columns: phone, name, language, whatsapp</span></div>
      <textarea id="ncsv" style="min-height:110px" spellcheck="false" placeholder="phone,name,language,whatsapp"></textarea>
      <div class="row" style="margin-top:12px"><button class="primary" type="submit" id="nsubmit">Create campaign</button><button type="button" id="ncancel">Cancel</button></div>
      <div id="nres"></div></form>`;
    const $ = (id) => box.querySelector('#' + id);
    $('nsurvey').addEventListener('change', () => { $('surveyedit').classList.toggle('hidden', $('nsurvey').value !== 'new'); });
    $('ncancel').addEventListener('click', () => { S.newCampaign = null; box.innerHTML = ''; });
    $('loadsample').addEventListener('click', async () => { $('njson').value = JSON.stringify(await api('GET', '/api/samples/survey'), null, 2); });
    $('loadcsv').addEventListener('click', async () => {
      const r = await fetch('/api/samples/respondents', { headers: { 'X-Admin-Token': KP.token } });
      $('ncsv').value = await r.text();
      toast('Sample list loaded. Replace the placeholder numbers before calling real phones.');
    });
    $('nfile').addEventListener('change', async (e) => { if (e.target.files[0]) $('ncsv').value = await e.target.files[0].text(); });
    $('validate').addEventListener('click', async () => {
      try {
        const r = await api('POST', '/api/surveys/validate', JSON.parse($('njson').value));
        $('vres').innerHTML = `<div class="okbox">Valid: ${r.questions} questions, about ${r.estimated_minutes} min.</div>${r.warnings.map((w) => `<div class="warnbox">${esc(w)}</div>`).join('')}`;
      } catch (err) {
        const list = (err.details || []).map((d) => `<li>${esc(d)}</li>`).join('');
        $('vres').innerHTML = `<ul class="errlist">${list || `<li>${esc(err.message)}</li>`}</ul>`;
      }
    });
    $('nf').addEventListener('submit', async (e) => {
      e.preventDefault();
      $('nsubmit').disabled = true;
      const out = $('nres');
      try {
        let surveyId = $('nsurvey').value === 'new' ? null : Number($('nsurvey').value);
        if (surveyId === null) {
          let def;
          try { def = JSON.parse($('njson').value); } catch (x) { throw new Error('The survey is not valid JSON: ' + x.message); }
          surveyId = (await api('POST', '/api/surveys', def)).id;
        }
        const num = (id) => Number($(id).value);
        const camp = await api('POST', '/api/campaigns', {
          survey_id: surveyId, name: $('nname').value, max_attempts: num('natt'), retry_gap_minutes: num('ngap'),
          concurrency: num('nconc'), ring_timeout_s: num('nring'), window_start: $('nws').value || null, window_end: $('nwe').value || null,
        });
        let report = '';
        if ($('ncsv').value.trim()) {
          report = importReport(await api('POST', `/api/campaigns/${camp.id}/respondents`, $('ncsv').value, { contentType: 'text/csv' }));
        }
        out.innerHTML = `<div class="okbox">Campaign #${camp.id} created.</div>${report}<div class="row" style="margin-top:8px"><button type="button" class="primary" id="gonow">Launch now</button><button type="button" id="gotolist">Back to campaigns</button></div>`;
        out.querySelector('#gonow').addEventListener('click', async () => { try { await api('POST', `/api/campaigns/${camp.id}/launch`); S.newCampaign = null; toast('Campaign running'); S.cid = camp.id; render(); } catch (x) { toast(x.message, true); } });
        out.querySelector('#gotolist').addEventListener('click', () => { S.newCampaign = null; S.cid = camp.id; render(); });
      } catch (err) {
        const list = (err.details || []).map((d) => `<li>${esc(d)}</li>`).join('');
        out.innerHTML = `<div class="warnbox">${esc(err.message)}</div>${list ? `<ul class="errlist">${list}</ul>` : ''}`;
        $('nsubmit').disabled = false;
      }
    });
    box.scrollIntoView({ behavior: 'smooth' });
  }

  // ---------------------------------------------------------------- live metrics
  function distHtml(dist, total) {
    const max = Math.max(1, ...Object.values(dist));
    return `<div class="dist">${Object.entries(dist).map(([k, v]) => `<span class="lab" title="${esc(k)}">${esc(k)}</span><div class="bar"><span style="width:${(v / max) * 100}%"></span></div><span class="val">${v}</span>`).join('')}</div>`;
  }

  async function viewMetrics(gen = S.gen) {
    const draw = async () => {
      const m = await api('GET', `/api/campaigns/${S.cid}/metrics`);
      if (gen !== S.gen) return;
      const c = m.calls, r = m.respondents, q = m.quality, inp = m.input;
      const stat = (n, l, cls = '') => `<div class="stat ${cls}"><div class="n">${fmt.num(n)}</div><div class="l">${l}</div></div>`;
      const voicePct = inp.voice_share === null ? 0 : inp.voice_share * 100;
      view.innerHTML = `
        <div class="card"><div class="row"><h2 style="margin:0">#${m.campaign.id} ${esc(m.campaign.name)}</h2><span class="chip ${esc(m.campaign.status)}">${esc(m.campaign.status)}</span>
          <span class="spacer"></span><span class="muted small">Updates every 3 s</span></div>
          <div class="grid g4" style="margin-top:12px">
            ${stat(c.placed, 'Calls placed')}${stat(c.answered, 'Answered')}${stat(c.completed, 'Completed', 'good')}${stat(c.declined, 'Declined')}
            ${stat(c.no_answer + c.busy, 'No answer / busy', 'warn')}${stat(c.dropped + c.no_response, 'Dropped / no response', 'warn')}${stat(c.failed, 'Failed to place', c.failed ? 'bad' : '')}${stat(c.active, 'On the line now')}
          </div></div>
        <div class="grid g2">
          <div class="card"><h3>Respondents (${fmt.num(r.total)})</h3>
            <div class="bar" style="margin:8px 0">${r.total ? `<span style="width:${(r.completed / r.total) * 100}%"></span><span class="alt" style="width:${(r.declined / r.total) * 100}%;background:var(--saffron)"></span><span style="width:${(r.failed / r.total) * 100}%;background:var(--bad)"></span>` : ''}</div>
            <div class="small muted">${r.completed} completed, ${r.declined} declined, ${r.failed} gave up after all attempts, ${r.pending} waiting, ${r.calling} calling</div>
            <div class="row small" style="margin-top:10px"><span>Answer rate <strong>${fmt.pct(m.rates.answer_rate)}</strong></span><span>Completion of answered calls <strong>${fmt.pct(m.rates.completion_rate)}</strong></span></div></div>
          <div class="card"><h3>Voice vs keypad</h3>
            <div class="bar" style="margin:8px 0"><span style="width:${voicePct}%"></span><span class="alt" style="width:${inp.voice_share === null ? 0 : 100 - voicePct}%"></span></div>
            <div class="small"><span class="chip info">Voice ${fmt.num(inp.voice)}</span> <span class="chip" style="background:var(--saffron-soft);color:var(--saffron)">Keypad ${fmt.num(inp.keypad)}</span></div>
            <div class="small muted" style="margin-top:8px">${fmt.num(inp.keypad_only_respondents)} respondents answered entirely on the keypad</div>
            <div class="row small" style="margin-top:8px"><span>Low confidence <strong>${q.low_confidence}</strong></span><span>Corrected <strong>${q.corrected}</strong></span><span>Skipped <strong>${q.skipped}</strong></span><span>Avg voice confidence <strong>${q.avg_voice_confidence ?? '-'}</strong></span></div></div>
        </div>
        <div class="grid g2">${m.questions.map((x) => `<div class="card"><h3>${esc(x.id)} <span class="chip">${esc(x.type)}</span></h3><div>${esc(x.text)}</div>
          <div class="small muted" style="margin-top:4px">${x.answered} answered, ${x.skipped} skipped, ${x.voice} by voice, ${x.keypad} by keypad${x.low_confidence ? `, <span class="chip low">${x.low_confidence} low confidence</span>` : ''}${x.mean !== undefined && x.mean !== null ? `, mean <strong>${x.mean}</strong>` : ''}</div>
          ${x.distribution ? distHtml(x.distribution) : '<div class="muted small" style="margin-top:6px">Open answers are in the Respondents tab, with transcripts and audio.</div>'}</div>`).join('')}</div>`;
    };
    await draw();
    S.timer = setInterval(() => draw().catch(() => {}), 3000);
  }

  // ---------------------------------------------------------------- respondents
  const R = { status: '', low: false, open: new Set() };

  function confBar(c) {
    if (c === null || c === undefined) return '<span class="muted">-</span>';
    const cls = c >= 0.75 ? '' : c >= 0.6 ? 'mid' : 'lo';
    return `<span class="conf ${cls}"><i style="width:${Math.round(c * 100)}%"></i></span>${c.toFixed(2)}`;
  }

  async function viewRespondents(gen = S.gen) {
    const qs = new URLSearchParams({ limit: '500' });
    if (R.status) qs.set('status', R.status);
    if (R.low) qs.set('low', '1');
    const data = await api('GET', `/api/campaigns/${S.cid}/respondents?${qs}`);
    if (gen !== S.gen) return;
    const rows = data.items.map((p) => {
      const open = R.open.has(p.id);
      const detail = open ? `<tr><td colspan="7" style="background:var(--bg)">${answersHtml(p)}</td></tr>` : '';
      return `<tr class="click" data-id="${p.id}"><td>${esc(p.name || '-')}</td><td>${esc(p.phone)}</td><td>${esc(p.language)}</td>
        <td><span class="chip ${esc(p.status)}">${esc(p.status)}</span> ${p.low_confidence ? '<span class="chip low">Low confidence</span>' : ''}</td>
        <td>${p.attempts}</td><td>${esc(p.last_outcome || '-')}</td><td>${p.answers.filter((a) => !a.skipped).length}</td></tr>${detail}`;
    }).join('');
    view.innerHTML = `<div class="card"><div class="row"><h2 style="margin:0">Respondents (${data.total})</h2><span class="spacer"></span>
      <select id="rstat" style="width:auto"><option value="">All statuses</option>${['pending', 'calling', 'completed', 'declined', 'failed'].map((s) => `<option ${R.status === s ? 'selected' : ''}>${s}</option>`).join('')}</select>
      <label class="row small" style="margin:0"><input type="checkbox" id="rlow" style="width:auto" ${R.low ? 'checked' : ''}> Low confidence only</label></div>
      ${data.items.length ? `<div class="scroll"><table><thead><tr><th>Name</th><th>Phone</th><th>Language</th><th>Status</th><th>Tries</th><th>Last outcome</th><th>Answers</th></tr></thead><tbody>${rows}</tbody></table></div>` : '<div class="empty">No respondents match.</div>'}</div>`;
    view.querySelector('#rstat').addEventListener('change', (e) => { R.status = e.target.value; viewRespondents(); });
    view.querySelector('#rlow').addEventListener('change', (e) => { R.low = e.target.checked; viewRespondents(); });
    view.querySelectorAll('tr.click').forEach((tr) => tr.addEventListener('click', () => {
      const id = Number(tr.dataset.id);
      R.open.has(id) ? R.open.delete(id) : R.open.add(id);
      viewRespondents();
    }));
    view.querySelectorAll('button[data-audio]').forEach((b) => b.addEventListener('click', async (e) => {
      e.stopPropagation();
      try {
        const blob = await api('GET', '/api/audio/' + b.dataset.audio, null, { blob: true });
        const audio = new Audio(URL.createObjectURL(blob));
        audio.play();
      } catch (err) { toast(err.message, true); }
    }));
    view.querySelectorAll('button[data-log]').forEach((b) => b.addEventListener('click', async (e) => {
      e.stopPropagation();
      try {
        const calls = (await api('GET', `/api/respondents/${b.dataset.log}/calls`)).items;
        if (!calls.length) { toast('No calls yet'); return; }
        const log = await api('GET', `/api/calls/${calls[calls.length - 1].id}/log`);
        const lines = log.events.map((ev) => `${new Date(ev.ts * 1000).toLocaleTimeString()}  ${ev.kind.padEnd(9)} ${JSON.stringify(ev.data)}`).join('\n');
        const pre = b.parentElement.querySelector('pre');
        pre.textContent = lines; pre.classList.remove('hidden');
      } catch (err) { toast(err.message, true); }
    }));
  }

  function answersHtml(p) {
    if (!p.answers.length) return '<div class="muted small">No answers captured yet.</div>';
    const rows = p.answers.map((a) => `<tr>
      <td><strong>${esc(a.qid)}</strong><div class="muted small">${esc(a.question)}</div></td>
      <td>${a.skipped ? '<span class="muted">skipped</span>' : esc(a.type === 'open' ? '' : (a.display || a.value))}${a.transcript ? `<div dir="auto">${esc(a.transcript)}</div>` : ''}</td>
      <td>${esc(a.detected_lang || a.lang || '-')}<div class="muted small">call in ${esc(a.lang)}</div></td>
      <td>${a.skipped ? '-' : confBar(a.confidence)}</td>
      <td>${esc(a.method)}${a.corrections ? ` <span class="chip info">corrected x${a.corrections}</span>` : ''}</td>
      <td>${a.low_confidence ? '<span class="chip low">Low confidence</span>' : ''}${!a.confirmed && !a.skipped ? ' <span class="chip">unconfirmed</span>' : ''}</td>
      <td>${a.audio ? `<button class="small" data-audio="${esc(a.audio)}">Play</button>` : ''}</td></tr>`).join('');
    return `<div class="scroll"><table><thead><tr><th>Question</th><th>Answer</th><th>Language</th><th>Confidence</th><th>Input</th><th>Flags</th><th>Audio</th></tr></thead><tbody>${rows}</tbody></table></div>
      <div style="margin-top:8px"><button class="small" data-log="${p.id}">Show latest call log</button><pre class="log hidden"></pre></div>`;
  }

  // ---------------------------------------------------------------- export
  function viewExport() {
    const c = current();
    view.innerHTML = `<div class="card"><h2>Export #${c.id} ${esc(c.name)}</h2>
      <p class="muted">Files include every answer's transcript, language, confidence, input method (voice or keypad), correction count and low-confidence flag. CSV files open correctly in Excel, including Tamil, Hindi and other Indian scripts.</p>
      <div class="grid g2">
        <div class="card" style="margin:0"><h3>CSV, one row per respondent</h3><p class="muted small">Best for spreadsheets: one column group per question.</p><button class="primary" data-dl="csv-wide">Download CSV</button></div>
        <div class="card" style="margin:0"><h3>CSV, one row per answer</h3><p class="muted small">Best for analysis tools and pivot tables.</p><button class="primary" data-dl="csv-long">Download CSV</button></div>
        <div class="card" style="margin:0"><h3>JSON</h3><p class="muted small">Survey definition, metrics and every respondent with answers.</p><button class="primary" data-dl="json">Download JSON</button></div>
      </div></div>`;
    view.querySelectorAll('button[data-dl]').forEach((b) => b.addEventListener('click', async () => {
      const t = b.dataset.dl;
      try {
        if (t === 'json') await KP.download(`/api/campaigns/${c.id}/export.json`, `kuralpulse-campaign-${c.id}.json`);
        else await KP.download(`/api/campaigns/${c.id}/export.csv?layout=${t === 'csv-long' ? 'long' : 'wide'}`, `kuralpulse-campaign-${c.id}-${t === 'csv-long' ? 'answers' : 'respondents'}.csv`);
      } catch (e) { toast(e.message, true); }
    }));
  }

  // ---------------------------------------------------------------- whatsapp
  async function viewWhatsapp(gen = S.gen) {
    const data = await api('GET', `/api/campaigns/${S.cid}/whatsapp`);
    if (gen !== S.gen) return;
    const unsent = data.items.filter((m) => m.direction === 'out' && m.status !== 'sent').length;
    const note = S.config && !S.config.whatsapp_configured ? '<div class="warnbox">WhatsApp sending is not configured (needs the Twilio provider and TWILIO_WHATSAPP_FROM). Summaries are queued here so nothing is lost; use Retry after configuring.</div>' : '';
    view.innerHTML = `<div class="card"><div class="row"><h2 style="margin:0">WhatsApp follow-ups</h2><span class="spacer"></span>${unsent ? `<button id="wretry">Retry ${unsent} unsent</button>` : ''}</div>${note}
      ${data.items.length ? `<div class="scroll"><table><thead><tr><th>When</th><th>Direction</th><th>Phone</th><th>Message</th><th>Status</th></tr></thead><tbody>${data.items.map((m) => `<tr><td class="small">${fmt.time(m.created_at)}</td><td>${m.direction === 'out' ? 'Sent to respondent' : 'Reply from respondent'}</td><td>${esc(m.phone)}</td><td dir="auto" style="white-space:pre-wrap">${esc(m.body)}${m.media_url ? '<div class="chip info">has media</div>' : ''}</td><td><span class="chip ${m.status === 'sent' || m.status === 'received' ? 'completed' : 'pending'}">${esc(m.status)}</span>${m.error ? `<div class="small muted">${esc(m.error)}</div>` : ''}</td></tr>`).join('')}</tbody></table></div>` : '<div class="empty">Messages appear after respondents with the WhatsApp flag complete their call.</div>'}</div>`;
    const b = view.querySelector('#wretry');
    if (b) b.addEventListener('click', async () => { const r = await api('POST', `/api/campaigns/${S.cid}/whatsapp/retry`); toast(`${r.sent} sent`); viewWhatsapp(); });
  }

  KP.boot().then(async (cfg) => {
    if (!cfg) return;
    S.config = cfg;
    document.getElementById('provider').textContent = cfg.provider === 'twilio' ? 'Twilio phone calls' : 'Browser test line';
    await render();
  });
})();
