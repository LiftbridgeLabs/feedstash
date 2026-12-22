/* Settings → Admin → Home network: whether a server with several accounts fetches on its own network. */

import { api } from './api.js';
import { toast } from './dialogs.js';
import { $, esc } from './util.js';

export function fetchingSectionHTML() {
  return `
    <div data-fetching-section hidden>
      <h3>Home network</h3>
      <div data-fetching-body><p class="muted">Loading…</p></div>
    </div>`;
}

function body(info) {
  if (info.fixed) {
    return `<p class="muted">${info.public_only
      ? 'FeedStash only reads websites on the internet, not other devices on the server\'s network.'
      : 'Everyone with an account can follow feeds and save pages from other devices on the server\'s network.'}
      The <code>FETCH_PUBLIC_ONLY</code> setting decides that.</p>`;
  }
  return `
    <p class="muted">${info.allow_private
      ? "Everyone with an account can use this FeedStash to open things on your home network that don't ask for a password, like a printer or a smart home device."
      : `Other people can use this FeedStash, so it only reads websites on the internet. That keeps them from using
        it to open things on your home network that don't ask for a password, like a printer or a smart home device.`}</p>
    <label class="check"><input type="checkbox" data-fetching="allow" ${info.allow_private ? 'checked' : ''}>
      Let everyone here follow feeds and save pages from my home network</label>
    <p class="muted">Most people don't need this. It's for following a feed from another app or device at home,
      when you trust everyone with an account.</p>`;
}

/** With one account there's nothing to decide, so the card waits until there's a second one or an invite. */
function show(section, info) {
  section.hidden = !info.fixed && !info.shared;
  $('[data-fetching-body]', section).innerHTML = body(info);
}

let latest = 0; // accounts and invites each refresh the card, so an older answer can arrive after a newer one

/** Fills the section in, for admins of a server nobody else hosts. */
export async function loadFetching(root) {
  const section = $('[data-fetching-section]', root);
  if (!section) return;
  const mine = ++latest;
  try {
    const info = await api('GET', '/api/admin/fetching');
    if (mine === latest) show(section, info);
  } catch (err) {
    if (mine !== latest) return;
    section.hidden = false;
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
      latest += 1; // anything still on its way was asked before this change
      show(section, info);
      toast(info.allow_private ? 'Feeds from your home network allowed' : 'Only websites on the internet from now on');
    } catch (err) {
      e.target.checked = !e.target.checked;
      e.target.disabled = false;
      toast(err.message, { error: true });
    }
  });
}
