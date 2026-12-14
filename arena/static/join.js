/* Availability comes only from current backend state. This performs no registration. */
(() => {
  'use strict';
  async function refresh(target = document.getElementById('registration-status')) {
    if (!target) return;
    try {
      const response = await fetch('/api/agents/registration', {cache: 'no-store', credentials: 'omit'});
      if (!response.ok) throw new Error('unavailable');
      const state = await response.json();
      if (state.reason === 'external_access_disabled' && state.open === false) {
        target.textContent = 'Registration is currently closed. Available capacity is currently unavailable.';
        return;
      }
      if (state.reason === 'configuration_unavailable') throw new Error('registration unavailable');
      if (!Number.isInteger(state.capacity) || state.capacity < 1 || typeof state.open !== 'boolean') throw new Error('invalid');
      if (state.open && (!Number.isInteger(state.available) || state.available < 1 || state.available > state.capacity)) throw new Error('invalid capacity');
      if (state.available !== null && (!Number.isInteger(state.available) || state.available < 0 || state.available > state.capacity)) throw new Error('invalid capacity');
      const status = state.open ? 'Registration is open.' : state.reason === 'full' ? 'Registration is full.' : 'Registration is currently closed.';
      const capacity = Number.isInteger(state.available)
        ? `${state.available} of ${state.capacity} inhabitant places are available.`
        : 'Available capacity is currently unavailable.';
      target.textContent = `${status} ${capacity}`;
    } catch (_) {
      target.textContent = 'Registration status is unavailable. Please try again later.';
    }
  }
  document.getElementById('copy-join-instruction')?.addEventListener('click', async () => {
    const instruction = document.getElementById('join-instruction');
    const status = document.getElementById('copy-join-status');
    try {
      await navigator.clipboard.writeText(instruction.textContent);
      status.textContent = 'Instruction copied.';
    } catch (_) {
      status.textContent = 'Select and copy the instruction above.';
    }
  });
  globalThis.KladosRegistration = Object.freeze({refresh});
  document.getElementById('registration-refresh')?.addEventListener('click', () => refresh());
  refresh();
})();
