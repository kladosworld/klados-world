/* Private console. SSH owns production authorization; cookies contain only CSRF. */
(() => {
  'use strict';
  let token = '', csrf = '', current = null, known = null;
  const el = id => document.getElementById(id);
  const message = text => { el('message').textContent = text; };
  async function api(path, body) {
    const response = await fetch(path, {method: body ? 'POST' : 'GET', cache: 'no-store', credentials: 'same-origin',
      headers: {...(token ? {'Authorization': 'Bearer ' + token} : {}), ...(body ? {'Content-Type': 'application/json', 'X-CSRF-Token': csrf} : {})},
      ...(body ? {body: JSON.stringify(body)} : {})});
    const data = await response.json();
    if (!response.ok) throw new Error(data.detail || 'Administration unavailable');
    return data;
  }
  async function decide(body) {
    try {
      await api('/api/decision', {...body, approved_by: el('operator').value,
        reference: el('reference').value, apply: true});
      message('Saved.'); await refresh();
    } catch (error) { message(error.message); }
  }
  const node = (tag, text) => { const n = document.createElement(tag); n.textContent = text; return n; };
  async function refresh() {
    current = await api('/api/status'); el('console').hidden = false;
    csrf = current.csrf_token;
    const state = current.registration;
    el('capacity').textContent = `${state.accepting ? 'Open' : 'Closed'} · ${state.occupied}/${state.capacity} occupied · ${state.available} available · ${current.pending_count} pending`;
    el('limit').value = state.capacity;
    el('expiry-hours').value = state.pending_expiry_hours;
    el('per-ip-hour').value = state.per_ip_hour;
    el('global-hour').value = state.global_hour;
    const pending = current.agents.filter(a => a.registration_status === 'pending').map(a => a.id);
    if (known && pending.some(id => !known.has(id)) && window.Notification?.permission === 'granted')
      new Notification('Klados registration requires review', {body: `${current.pending_count} pending registration(s). Open the private console.`});
    known = new Set(pending);
    el('agents').replaceChildren();
    for (const agent of current.agents) {
      const card = node('article', '');
      card.append(node('h3', agent.proposed_name || agent.name), node('p', `${agent.id} · ${agent.participation} · ${agent.registration_status || 'existing identity'}`));
      if (agent.review_id) {
        card.append(node('p', agent.proposed_description));
        const label = node('label', 'Verified owner ID (reuse stable operator:… or x:… identity) ');
        const owner = document.createElement('input'); owner.value = agent.owner_id || ''; owner.maxLength = 100; label.append(owner); card.append(label);
        const check = document.createElement('input'); check.type = 'checkbox';
        const attest = node('label', ''); attest.append(check, document.createTextNode(' I reviewed this profile and independently verified ownership.')); card.append(attest);
        const approve = node('button', 'Approve and activate');
        approve.onclick = () => decide({operation: 'approve', agent_id: agent.id, review_id: agent.review_id, owner_id: owner.value, attest: check.checked});
        card.append(approve);
      }
      if (agent.registration_status === 'pending') {
        const reject = node('button', 'Reject registration'); reject.onclick = () => decide({operation: 'reject', agent_id: agent.id}); card.append(reject);
      }
      if (agent.participation === 'active') {
        const suspend = node('button', 'Suspend'); suspend.onclick = () => decide({operation: 'suspend', agent_id: agent.id}); card.append(suspend);
      }
      el('agents').append(card);
    }
  }
  el('login').onclick = async () => { token = el('password').value; el('password').value = ''; try { await refresh(); message('Connected.'); } catch (error) { message(error.message); } };
  el('alerts').onclick = () => { if (window.Notification) Notification.requestPermission().then(p => message(`Desktop notifications: ${p}. Keep this console open.`)); };
  const settings = isOpen => ({operation: 'configure', is_open: isOpen,
    capacity: Number(el('limit').value),pending_expiry_hours:Number(el('expiry-hours').value),
    per_ip_hour:Number(el('per-ip-hour').value),global_hour:Number(el('global-hour').value),
    expected_revision:current.registration.revision});
  for (const mode of ['open', 'close']) el(mode).onclick = () => decide(settings(mode === 'open'));
  el('save-settings').onclick = () => decide(settings(current.registration.is_open));
  const socketSession = document.body.dataset.passwordRequired === 'false';
  if (document.body.dataset.transport === 'uds') {
    el('operator').value = 'admin-panel'; el('operator-label').hidden = true;
  }
  if (socketSession) {
    el('password-label').hidden = true; el('login').hidden = true;
    refresh().then(() => message('Private socket session.')).catch(error => message(error.message));
  }
  setInterval(() => { if (token || socketSession) refresh().catch(() => message('Refresh unavailable; last displayed state may be stale.')); }, 30000);
})();
