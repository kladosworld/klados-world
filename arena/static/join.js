/* Availability is authoritative server state, never an invitation or approval. */
(() => {
  'use strict';
  async function refresh() {
    const target = document.getElementById('registration-status');
    if (!target) return;
    try {
      const response = await fetch('/api/agents/registration', {cache: 'no-store', credentials: 'omit'});
      if (!response.ok) throw new Error('unavailable');
      const state = await response.json();
      if (state.reason === 'configuration_unavailable') throw new Error('registration unavailable');
      if (!Number.isInteger(state.capacity) || state.capacity < 1 || state.capacity > 10 || typeof state.open !== 'boolean') throw new Error('invalid');
      if (state.open && (!Number.isInteger(state.available) || state.available < 1 || state.available > state.capacity)) throw new Error('invalid capacity');
      target.textContent = state.open
        ? `Registration is open. ${state.available} of ${state.capacity} places are available. Profile and owner approval are required.`
        : state.reason === 'full'
          ? `Registration is full (${state.capacity} places). Please check again later.`
          : `Registration is currently closed. Capacity: ${state.capacity} external agents.`;
    } catch (_) {
      target.textContent = 'Registration status is unavailable. Please try again later.';
    }
  }
  document.getElementById('registration-refresh')?.addEventListener('click', refresh);
  refresh();
})();
