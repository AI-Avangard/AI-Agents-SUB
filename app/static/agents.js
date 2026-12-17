/* ARCH Agent Control Center v0.1 — раздел «Агенты». Работает поверх /api/agent-core/* и сессии ARCH. */
(() => {
  const S = { taskId: null, tab: 'tasks', timer: null, projects: [], preview: null, busy: false };
  const q = (s) => document.querySelector(s);
  const h = (v) => String(v ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const say = (t) => (typeof toast === 'function' ? toast(t) : alert(t));
  const visible = () => !q('#agentsView').classList.contains('hidden');
  const when = (s) => (s ? new Date(s).toLocaleString('ru-RU', { day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit' }) : '');
  const FINAL = ['COMPLETED', 'FAILED', 'CANCELLED'];
  const CLS = {
    COMPLETED: 'ok', RUNNING: 'run', QUEUED: 'run', ANALYZING: 'run', PLANNING: 'run', VERIFYING: 'run',
    WAITING_APPROVAL: 'wait', WAITING_AGENT: 'wait', PENDING: 'idle', CREATED: 'idle', BLOCKED: 'bad',
    FAILED: 'bad', CANCELLED: 'idle', SKIPPED: 'idle', IDLE: 'idle', ERROR: 'bad', DISABLED: 'idle',
    APPROVED: 'ok', REJECTED: 'bad', EXPIRED: 'idle', PASS: 'ok', FAIL: 'bad',
  };
  const LABEL = {
    CREATED: 'Создана', ANALYZING: 'Анализ', PLANNING: 'Планирование', WAITING_APPROVAL: 'Ждёт решения',
    QUEUED: 'В очереди', RUNNING: 'Выполняется', WAITING_AGENT: 'Ждёт агента', VERIFYING: 'Проверка',
    BLOCKED: 'Заблокирована', COMPLETED: 'Готово', FAILED: 'Ошибка', CANCELLED: 'Отменена', PENDING: 'Ожидает',
    SKIPPED: 'Пропущена', IDLE: 'Свободен', ERROR: 'Ошибка', DISABLED: 'Отключён', APPROVED: 'Подтверждено',
    REJECTED: 'Отклонено', EXPIRED: 'Неактуально',
  };
  const KIND = { plan: 'План', result: 'Результат', patch: 'Изменения кода', merge: 'Изменения кода', action: 'Действие' };
  const EVIDENCE = { model_claim: 'утверждение модели', tool_result: 'инструмент', action: 'действие', independent_check: 'проверка' };
  const pill = (s, label) => `<span class="ac-pill ${CLS[s] || 'idle'}">${h(label || LABEL[s] || s)}</span>`;

  async function req(url, opts = {}) {
    const r = await fetch(url, { credentials: 'same-origin', ...opts, headers: { 'Content-Type': 'application/json', ...(opts.headers || {}) } });
    let d = {};
    try { d = await r.json(); } catch { /* пустой ответ */ }
    if (!r.ok) throw Error(d.detail || `Ошибка ${r.status}`);
    return d;
  }

  // ------------------------------------------------------------------ состояние ядра
  async function loadStatus() {
    try {
      const s = await req('/api/agent-core/status');
      const llm = s.llm || {};
      const health = llm.health || {};
      const model = health.ok ? (health.model_available ? 'доступна' : 'модель не загружена') : 'недоступна';
      q('#acStatus').className = 'ac-status' + (s.running && health.ok ? '' : ' warn');
      q('#acStatus').innerHTML = [
        `Agent Core v${h(s.version)}: <b>${s.running ? (s.leader ? 'работает' : 'резервный процесс') : 'остановлен'}</b>`,
        `Модель ${h(llm.model)}: <b>${model}</b>`,
        `Очередь модели: активно ${llm.active ?? 0} из ${llm.max_active ?? 1}, ждут ${llm.queued ?? 0}`,
        `DEV TEAM: ${s.devteam_configured ? 'настроен' : 'не настроен'}`,
        s.last_error ? `<span class="ac-err">Сбой цикла: ${h(s.last_error)}</span>` : '',
      ].filter(Boolean).join(' · ');
      const badge = q('#acApprovalCount');
      badge.textContent = s.pending_approvals || 0;
      badge.classList.toggle('hidden', !s.pending_approvals);
    } catch (e) {
      q('#acStatus').className = 'ac-status warn';
      q('#acStatus').textContent = e.message;
    }
  }

  // ------------------------------------------------------------------ проекты и DEV TEAM
  async function loadProjects() {
    S.projects = await req('/api/projects');
    const opts = S.projects.map((p) => `<option value="${p.id}">${h(p.name)}</option>`).join('');
    const sel = q('#acProject');
    const keep = sel.value;
    sel.innerHTML = opts || '<option value="">Нет проектов</option>';
    if (keep) sel.value = keep;
    const filter = q('#acFilter');
    const keepF = filter.value;
    filter.innerHTML = '<option value="">Все проекты</option>' + opts;
    filter.value = keepF;
    await loadDevTeam();
  }

  async function loadDevTeam() {
    const pid = q('#acProject').value;
    const box = q('#acDevTeam');
    if (!pid) { box.innerHTML = ''; return; }
    try {
      const d = await req(`/api/agent-core/projects/${pid}/devteam`);
      let html = d.link
        ? `DEV TEAM: связан с «${h(d.link.devteam_project_name || d.link.devteam_project_id)}» — доступны задачи на изменение кода`
        : (d.configured ? 'DEV TEAM: проект не связан — задачи на изменение кода недоступны' : 'DEV TEAM: интеграция не настроена');
      if (d.can_link) html += ` <button type="button" class="text-btn" id="acLinkBtn">${d.link ? 'Изменить' : 'Связать'}</button>`;
      box.innerHTML = html;
      const btn = q('#acLinkBtn');
      if (btn) btn.onclick = () => linkDevTeam(pid, d.link);
    } catch (e) { box.textContent = `DEV TEAM: ${e.message}`; }
  }

  async function linkDevTeam(pid, link) {
    const box = q('#acDevTeam');
    try {
      const list = await req(`/api/agent-core/projects/${pid}/devteam/projects`);
      const options = list.map((p) => `<option value="${h(p.id)}" ${link && link.devteam_project_id === p.id ? 'selected' : ''} ${p.linked_to && String(p.linked_to) !== String(pid) ? 'disabled' : ''}>${h(p.name)} (${h(p.test_profile || '')})${p.linked_to && String(p.linked_to) !== String(pid) ? ' — связан с другим проектом' : ''}</option>`).join('');
      box.innerHTML = `<select id="acDtSelect"><option value="">— без связи —</option>${options}</select> <button type="button" class="primary ac-small" id="acDtSave">Сохранить</button>`;
      q('#acDtSave').onclick = async () => {
        try {
          await req(`/api/agent-core/projects/${pid}/devteam`, { method: 'PUT', body: JSON.stringify({ devteam_project_id: q('#acDtSelect').value || null }) });
          say('Связь с DEV TEAM сохранена');
          await loadDevTeam();
        } catch (e) { say(e.message); }
      };
    } catch (e) { say(e.message); }
  }

  // ------------------------------------------------------------------ задачи
  async function loadTasks() {
    const pid = q('#acFilter').value;
    try {
      const tasks = await req('/api/agent-core/tasks' + (pid ? `?project_id=${pid}` : ''));
      q('#acTaskList').innerHTML = tasks.length ? tasks.map((t) => `
        <button class="ac-task ${t.id === S.taskId ? 'active' : ''}" data-task="${h(t.id)}">
          <div class="ac-task-top">${pill(t.status, t.status_label)}${t.pending_approval ? '<span class="ac-pill wait">нужно решение</span>' : ''}</div>
          <b>${h(t.title)}</b>
          <small>${h(t.project_name)} · ${h(t.author)} · ${when(t.created_at)}</small>
        </button>`).join('') : '<p class="muted">Задач пока нет. Поставьте первую задачу.</p>';
      q('#acTaskList').querySelectorAll('[data-task]').forEach((b) => { b.onclick = () => openTask(b.dataset.task); });
    } catch (e) { q('#acTaskList').innerHTML = `<p class="muted">${h(e.message)}</p>`; }
  }

  async function openTask(id) {
    S.taskId = id;
    S.preview = null;
    q('#acTaskList').querySelectorAll('[data-task]').forEach((b) => b.classList.toggle('active', b.dataset.task === id));
    await refreshTask();
  }

  async function refreshTask() {
    if (!S.taskId) return;
    try {
      const d = await req(`/api/agent-core/tasks/${S.taskId}`);
      renderTask(d);
    } catch (e) { q('#acTaskDetail').innerHTML = `<div class="kb-card"><p class="muted">${h(e.message)}</p></div>`; }
  }

  function renderApproval(a, taskId) {
    const det = a.details || {};
    let body = '';
    if (a.kind === 'plan' && det.subtasks) body = '<ol>' + det.subtasks.map((s) => `<li>${h(s.title)} <small>(${h(s.role)})</small></li>`).join('') + '</ol>';
    if (a.kind === 'patch') body = `<p>QA: <b>${h(det.qa_status || '—')}</b> · Reviewer: <b>${h(det.review_status || '—')}</b>. ${h(det.note || '')}</p>` + (det.artifact_id ? `<a href="/api/agent-core/tasks/${h(taskId)}/artifacts/${h(det.artifact_id)}" target="_blank">Отчёт DEV TEAM ↓</a>` : '');
    if (a.kind === 'merge') {
      const files = (det.files || []).map((f) => `<li><code>${h(f.status)}</code> ${h(f.path)}</li>`).join('');
      body = `<p>Ветка <code>${h(det.branch || '')}</code> · тесты ARCH: <b>${det.tests_passed ? 'прошли' : 'НЕ прошли'}</b>. ${h(det.note || '')}</p>`
        + (files ? `<ul class="ac-files">${files}</ul>` : '')
        + (det.artifact_id ? `<a href="/api/agent-core/tasks/${h(taskId)}/artifacts/${h(det.artifact_id)}" target="_blank">Отчёт и diff ↓</a>` : '');
    }
    if (a.kind === 'result' && det.artifact_id) body = `<a href="/api/agent-core/tasks/${h(taskId)}/artifacts/${h(det.artifact_id)}" target="_blank">Итоговый отчёт ↓</a>`;
    const actions = a.status === 'PENDING'
      ? (a.can_decide
        ? `<div class="kb-actions"><button class="primary" data-approve="${h(a.id)}">Подтвердить</button><button class="kb-reject" data-reject="${h(a.id)}">Отклонить</button></div>`
        : '<small>Решение принимает владелец проекта или администратор.</small>')
      : `<small>${pill(a.status)} ${a.decision_reason ? h(a.decision_reason) : ''}</small>`;
    return `<div class="ac-approval"><div class="ac-row"><b>${h(KIND[a.kind] || a.kind)}: ${h(a.title)}</b>${a.task_title ? `<small>${h(a.project_name)} · <a href="#" data-open="${h(a.task_id)}">${h(a.task_title)}</a></small>` : ''}</div>${body}${actions}</div>`;
  }

  function bindApprovals(root) {
    root.querySelectorAll('[data-approve]').forEach((b) => { b.onclick = () => decide(b.dataset.approve, 'approve'); });
    root.querySelectorAll('[data-reject]').forEach((b) => { b.onclick = () => decide(b.dataset.reject, 'reject'); });
    root.querySelectorAll('[data-open]').forEach((b) => { b.onclick = (ev) => { ev.preventDefault(); setTab('tasks'); openTask(b.dataset.open); }; });
  }

  async function decide(id, decision) {
    let reason = null;
    if (decision === 'reject') {
      reason = prompt('Причина отклонения (необязательно):');
      if (reason === null) return;
    }
    try {
      await req(`/api/agent-core/approvals/${id}/decision`, { method: 'POST', body: JSON.stringify({ decision, reason }) });
      say(decision === 'approve' ? 'Подтверждено' : 'Отклонено');
      await Promise.all([refreshTask(), loadTasks(), loadStatus(), S.tab === 'approvals' ? loadApprovals() : null]);
    } catch (e) { say(e.message); }
  }

  function renderTask(d) {
    const an = d.analysis || {};
    const verification = (d.phases || []).filter((p) => p.phase === 'verification').pop();
    const pending = (d.approvals || []).filter((a) => a.status === 'PENDING');
    const decided = (d.approvals || []).filter((a) => a.status !== 'PENDING');
    const actions = [];
    if (d.can_manage && !FINAL.includes(d.status)) actions.push('<button class="kb-reject" id="acCancel">Отменить</button>');
    if (d.can_manage && ['FAILED', 'BLOCKED'].includes(d.status)) actions.push('<button class="primary" id="acRetry">Повторить</button>');
    const subtaskRows = (d.subtasks || []).map((s, i) => {
      const r = s.result || {};
      const ev = (r.evidence || []).map((x) => `<span class="ac-ev ${h(x.kind)}" title="${h(x.description)}">${h(EVIDENCE[x.kind] || x.kind)}</span>`).join('');
      const warn = (r.warnings || []).map((w) => `<div class="ac-warn">⚠ ${h(w)}</div>`).join('');
      return `<tr><td>${i + 1}</td><td><b>${h(s.title)}</b><small>${h(s.description)}</small>${s.depends_on.length ? `<small>после: ${h(s.depends_on.join(', '))}</small>` : ''}</td>
        <td>${h(s.role)}<small>${h(s.agent_id || '—')}</small></td><td>${pill(s.status, s.status_label)}<small>попыток: ${s.attempt}</small></td>
        <td>${h(r.summary || s.error || '')}${ev ? `<div class="ac-evs">${ev}</div>` : ''}${warn}${s.error && r.summary ? `<div class="ac-warn">${h(s.error)}</div>` : ''}</td></tr>`;
    }).join('');
    const artifacts = (d.artifacts || []).map((a) => `<div class="ac-art"><span>▤ <b>${h(a.name)}</b> <small>${h(a.kind)} · ${(a.size / 1024).toFixed(1)} KB · ${h(a.agent_id)}</small></span>
      <span><button class="text-btn" data-preview="${h(a.id)}">Показать</button> <a href="/api/agent-core/tasks/${h(d.id)}/artifacts/${h(a.id)}" target="_blank">Скачать ↓</a></span></div>`).join('');
    const checks = verification && verification.data ? (verification.data.checks || []).map((c) => `<li>${c.passed ? '✅' : '❌'} ${h(c.name)} — <small>${h(c.detail)}</small></li>`).join('') : '';
    const transitions = (d.transitions || []).slice(-40).reverse().map((t) => `<li><small>${when(t.created_at)}</small> ${t.subtask_id ? '<i>этап</i> ' : ''}${h(t.from_status || '—')} → <b>${h(t.to_status)}</b> <small>${h(t.actor)}${t.reason ? ' · ' + h(t.reason) : ''}</small></li>`).join('');
    const events = (d.events || []).slice(-40).reverse().map((e) => `<li class="lvl-${h(e.level)}"><small>${when(e.created_at)}</small> <b>${h(e.agent_id || 'system')}</b> ${h(e.message || e.event)}</li>`).join('');

    q('#acTaskDetail').innerHTML = `
      <div class="kb-card ac-head">
        <div class="ac-row"><div><span class="eyebrow">ЗАДАЧА ${h(d.id)}</span><h2>${h(d.title)}</h2>
          <small>${h(d.project_name)} · автор ${h(d.author)} · ${when(d.created_at)} · приоритет ${d.priority}</small></div>
          <div class="ac-head-right">${pill(d.status, d.status_label)}${actions.join('')}</div></div>
        <p class="ac-request">${h(d.request)}</p>
        ${d.error ? `<div class="ac-error">${h(d.error)}</div>` : ''}
        ${d.summary && d.status === 'COMPLETED' ? `<div class="ac-summary"><b>Итог:</b> ${h(d.summary)}</div>` : ''}
      </div>
      ${pending.length ? `<div class="kb-card ac-pending"><h3>Ожидает вашего решения</h3>${pending.map((a) => renderApproval(a, d.id)).join('')}</div>` : ''}
      ${an.goal ? `<div class="kb-card"><h3>Анализ задачи · Task Analyst</h3>
        <p><b>Тип:</b> ${h(an.task_type)} · <b>Риск:</b> ${h(an.risk_level)} · <b>Цель:</b> ${h(an.goal)}</p>
        ${(an.acceptance_criteria || []).length ? `<p><b>Критерии приёмки:</b></p><ul>${an.acceptance_criteria.map((x) => `<li>${h(x)}</li>`).join('')}</ul>` : ''}
        ${(an.unsupported_needs || []).length ? `<div class="ac-warn">Пока не поддерживается: ${h(an.unsupported_needs.join('; '))}</div>` : ''}
        ${(an.clarifying_questions || []).length ? `<p><b>Уточняющие вопросы:</b> ${h(an.clarifying_questions.join(' '))}</p>` : ''}</div>` : ''}
      ${subtaskRows ? `<div class="kb-card"><h3>План и исполнение · Planner → Dispatcher → агенты</h3>
        <div class="ac-table-wrap"><table class="ac-table"><thead><tr><th>№</th><th>Этап</th><th>Роль / агент</th><th>Статус</th><th>Результат и доказательства</th></tr></thead><tbody>${subtaskRows}</tbody></table></div></div>` : ''}
      ${checks ? `<div class="kb-card"><h3>Независимая проверка · Verification Agent</h3><ul class="ac-checks">${checks}</ul></div>` : ''}
      ${artifacts ? `<div class="kb-card"><h3>Отчёты и артефакты</h3>${artifacts}<div id="acPreview"></div></div>` : ''}
      ${decided.length ? `<div class="kb-card"><h3>Решения</h3>${decided.map((a) => renderApproval(a, d.id)).join('')}</div>` : ''}
      <div class="ac-two">
        <div class="kb-card"><h3>Журнал событий</h3><ul class="ac-log">${events || '<li class="muted">Пока пусто</li>'}</ul></div>
        <div class="kb-card"><h3>История статусов</h3><ul class="ac-log">${transitions}</ul></div>
      </div>`;

    const root = q('#acTaskDetail');
    bindApprovals(root);
    const cancel = q('#acCancel');
    if (cancel) cancel.onclick = async () => {
      if (!confirm('Отменить задачу? Незавершённые этапы будут остановлены.')) return;
      try { const r = await req(`/api/agent-core/tasks/${d.id}/cancel`, { method: 'POST', body: '{}' }); (r.warnings || []).forEach(say); say('Задача отменена'); await Promise.all([refreshTask(), loadTasks()]); } catch (e) { say(e.message); }
    };
    const retry = q('#acRetry');
    if (retry) retry.onclick = async () => {
      try { await req(`/api/agent-core/tasks/${d.id}/retry`, { method: 'POST' }); say('Задача поставлена на повтор'); await Promise.all([refreshTask(), loadTasks()]); } catch (e) { say(e.message); }
    };
    root.querySelectorAll('[data-preview]').forEach((b) => {
      b.onclick = async () => {
        if (S.preview === b.dataset.preview) { S.preview = null; q('#acPreview').innerHTML = ''; return; }
        try {
          const r = await fetch(`/api/agent-core/tasks/${d.id}/artifacts/${b.dataset.preview}`, { credentials: 'same-origin' });
          if (!r.ok) throw Error(`Ошибка ${r.status}`);
          S.preview = b.dataset.preview;
          q('#acPreview').innerHTML = `<pre class="ac-preview">${h(await r.text())}</pre>`;
        } catch (e) { say(e.message); }
      };
    });
    if (S.preview && q('#acPreview')) {
      const id = S.preview; S.preview = null;
      const btn = root.querySelector(`[data-preview="${id}"]`);
      if (btn) btn.click();
    }
  }

  // ------------------------------------------------------------------ агенты и подтверждения
  async function loadAgents() {
    try {
      const agents = await req('/api/agent-core/agents');
      const isAdmin = typeof me !== 'undefined' && me && me.role === 'admin';
      const groups = { A: 'Группа A · Управление и планирование', B: 'Группа B · Аналитика и документы', D: 'Группа D · Разработка и контроль качества' };
      const byGroup = {};
      agents.forEach((a) => { (byGroup[a.group] = byGroup[a.group] || []).push(a); });
      q('#acAgents').innerHTML = Object.keys(byGroup).sort().map((g) => `<h3 class="ac-group">${h(groups[g] || g)}</h3><div class="ac-agent-grid">${byGroup[g].map((a) => `
        <div class="ac-agent ${a.enabled ? '' : 'off'}">
          <div class="ac-row"><b>${h(a.name)}</b>${pill(a.state)}</div>
          <small>${h(a.agent_id)} · роль ${h(a.role)} · v${h(a.version)}${a.model ? ' · ' + h(a.model) : ''}</small>
          <p>${h(a.description)}</p>
          ${a.tools.length ? `<div class="ac-tools">${a.tools.map((t) => `<span>${h(t)}</span>`).join('')}</div>` : ''}
          <small>Задач сейчас: ${a.current_tasks.length + a.hidden_tasks} · назначений за 24 ч: ${a.assignments_24h} · ошибок: ${a.errors_24h} · тайм-аут ${a.timeout} с · повторов ${a.max_retries}${a.allowed_project_roles.length === 1 ? ' · только ' + h(a.allowed_project_roles[0]) : ''}</small>
          ${a.note ? `<small class="ac-warn">${h(a.note)}</small>` : ''}
          ${a.current_tasks.map((t) => `<a href="#" class="ac-link" data-open="${h(t)}">Открыть задачу ${h(t.slice(-6))}</a>`).join(' ')}
          ${isAdmin && !a.core ? `<button class="text-btn" data-toggle="${h(a.agent_id)}" data-enabled="${a.enabled ? 1 : 0}">${a.enabled ? 'Отключить' : 'Включить'}</button>` : ''}
        </div>`).join('')}</div>`).join('');
      bindApprovals(q('#acAgents'));
      q('#acAgents').querySelectorAll('[data-toggle]').forEach((b) => {
        b.onclick = async () => {
          try { await req(`/api/agent-core/agents/${b.dataset.toggle}`, { method: 'PATCH', body: JSON.stringify({ enabled: b.dataset.enabled !== '1' }) }); await loadAgents(); } catch (e) { say(e.message); }
        };
      });
    } catch (e) { q('#acAgents').innerHTML = `<p class="muted">${h(e.message)}</p>`; }
  }

  async function loadApprovals() {
    try {
      const list = await req('/api/agent-core/approvals?status=PENDING');
      q('#acApprovals').innerHTML = list.length ? list.map((a) => renderApproval(a, a.task_id)).join('') : '<p class="muted">Нет запросов, ожидающих решения.</p>';
      bindApprovals(q('#acApprovals'));
    } catch (e) { q('#acApprovals').innerHTML = `<p class="muted">${h(e.message)}</p>`; }
  }

  function setTab(tab) {
    S.tab = tab;
    document.querySelectorAll('.ac-tab').forEach((b) => b.classList.toggle('active', b.dataset.actab === tab));
    ['tasks', 'agents', 'approvals'].forEach((t) => q(`#ac${t[0].toUpperCase()}${t.slice(1)}Tab`).classList.toggle('hidden', t !== tab));
    if (tab === 'agents') loadAgents();
    if (tab === 'approvals') loadApprovals();
  }

  async function poll() {
    if (!visible()) { clearInterval(S.timer); S.timer = null; return; }
    if (S.busy || document.hidden) return;
    S.busy = true;
    try {
      await loadStatus();
      if (S.tab === 'tasks') { await loadTasks(); await refreshTask(); }
      if (S.tab === 'agents') await loadAgents();
      if (S.tab === 'approvals') await loadApprovals();
    } finally { S.busy = false; }
  }

  async function openView() {
    q('#pageTitle').textContent = 'Агенты';
    try { await loadProjects(); } catch (e) { say(e.message); }
    await Promise.all([loadStatus(), loadTasks()]);
    if (S.tab !== 'tasks') setTab(S.tab);
    if (!S.timer) S.timer = setInterval(poll, 3000);
  }

  // ------------------------------------------------------------------ события формы
  q('#acTaskForm').onsubmit = async (ev) => {
    ev.preventDefault();
    const f = new FormData(ev.target);
    const btn = ev.target.querySelector('button.primary');
    btn.disabled = true;
    try {
      const t = await req('/api/agent-core/tasks', { method: 'POST', body: JSON.stringify({ project_id: Number(f.get('project_id')), request: f.get('request'), priority: Number(f.get('priority')) }) });
      ev.target.elements.request.value = '';
      say('Задача поставлена');
      await loadTasks();
      await openTask(t.id);
    } catch (e) { say(e.message); } finally { btn.disabled = false; }
  };
  q('#acProject').onchange = loadDevTeam;
  q('#acFilter').onchange = loadTasks;
  document.querySelectorAll('.ac-tab').forEach((b) => { b.onclick = () => setTab(b.dataset.actab); });

  const nav = document.querySelector('.nav[data-view="agents"]');
  const original = nav.onclick;
  nav.onclick = async (ev) => { if (original) await original.call(nav, ev); else if (typeof show === 'function') show('agents'); await openView(); };
})();
