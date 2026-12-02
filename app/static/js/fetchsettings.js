/* Settings → Admin → Private addresses: whether a server with several accounts fetches on its own network. */

import { api } from './api.js';
import { toast } from './dialogs.js';
import { $, esc } from './util.js';

export function fetchingSectionHTML() {
  return `
    <div data-fetching-section hidden>
      <h3>Private addresses</h3>
      <div data-fetching-body><p class="muted">Loading…</p></div>
    </div>`;
}

function body(info) {
  if (info.fixed) {
    return `<p class="muted">${info.public_only
      ? 'This server fetches feeds, saved pages and mailboxes only at public internet addresses.'
      : 'This server fetches feeds, saved pages and mailboxes on its own network too.'}
      Its <code>FETCH_PUBLIC_ONLY</code> setting decides that.</p>`;
  }
  const now = !info.shared
    ? "You have the only account, so feeds and saved pages on your own network work. Once someone else has an account or an invite, FeedStash fetches only public internet addresses unless you allow private ones here."
    : info.allow_private
      ? "Every account can follow feeds and save pages on this server's own network."
      : "This server has more than one account or an invite waiting, so it fetches only public internet addresses. Feeds on your own network stop updating and say why in Organize.";
  return `
    <p class="muted">${esc(now)}</p>
    <p class="muted">Allowing them lets anyone with an account read what answers on your network, like a
      router's page or another app.</p>
    <label class="check"><input type="checkbox" data-fetching="allow" ${info.allow_private ? 'checked' : ''}>
      Allow private addresses when there's more than one account</label>`;
}

/** Shows the section (admins of a server nobody else hosts) and fills it in. */
export async function loadFetching(root) {
  const section = $('[data-fetching-section]', root);
  if (!section) return;
  section.hidden = false;
  try {
    $('[data-fetching-body]', section).innerHTML = body(await api('GET', '/api/admin/fetching'));
  } catch (err) {
    $('[data-fetching-body]', section).innerHTML = `<p class="muted">${esc(err.message)}</p>`;
  }
}

export function wireFetching(root) {
  root.addEventListener('change', async (e) => {
    if (!e.target.matches('[data-fetching="allow"]')) return;
    const section = e.target.closest('[data-fetching-section]');
    e.target.disabled = true; // one change at a time: a second click can't race the first one's answer
    try {
      const info = await api('PUT', '/api/admin/fetching', { allow_private: e.target.checked });
      $('[data-fetching-body]', section).innerHTML = body(info);
      toast(info.allow_private ? 'Private addresses allowed' : 'Private addresses no longer allowed');
    } catch (err) {
      e.target.checked = !e.target.checked;
      e.target.disabled = false;
      toast(err.message, { error: true });
    }
  });
}
