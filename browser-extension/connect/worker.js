import {stage, activeProfile, profileKey, read, refresh} from "./state.js";

// Content scripts need only runtime messaging. Keep local financial data private.
const restricted = chrome.storage.local.setAccessLevel({accessLevel:"TRUSTED_CONTEXTS"});
chrome.runtime.onMessage.addListener((message, sender, reply) => {
  const url = new URL(sender.url);
  if (sender.frameId !== 0 || url.origin !== stage || sender.id !== chrome.runtime.id) return;
  navigator.locks.request("perkfolio-session", async () => {
    await restricted;
    if (message.action === "start" && url.pathname === "/perkfolio/imports" &&
        Number.isSafeInteger(message.id) && message.id > 0) {
      await refresh(url.origin, message.id);
      return;
    }
    if (message.action !== "receipt") return;
    const match = /^\/perkfolio\/households\/(\d+)\/connect\/(\d+)$/.exec(url.pathname);
    if (!match) return;
    const id = Number(match[1]), key = profileKey(url.origin, id);
    if (await activeProfile() !== key) return;
    const profile = await read(key);
    if (!profile?.pending?.includes(url.pathname)) return;
    // Verify the receipt independently using the current authenticated session.
    const res = await fetch(stage + url.pathname + "?format=checkpoints", {credentials:"include", redirect:"error", cache:"no-store"});
    if (!res.ok) return;
    const receipt = await res.json();
    if (receipt.import_id !== Number(match[2]) || receipt.generation !== profile.generation) return;
    const registryKey = key + ":registry";
    let registry = await read(registryKey) || [];
    for (const imported of receipt.cards) {
      const card = profile.cards.find(c => c.id === imported.id);
      if (!card) continue;
      if (imported.local_id && registry.some(r => r.card_id === imported.local_id)) {
        const local = registry.find(r => r.card_id === imported.local_id);
        if (!local.card_identity.perkfolio_card_id || local.card_identity.perkfolio_card_id === card.id) {
          registry = registry.filter(r => r === local || r.card_identity.perkfolio_card_id !== card.id);
          local.card_identity = {...card.identity};
        }
      }
      for (const dataset of ["financial", "rewards"]) {
        const old = card.checkpoints[dataset];
        if (old?.imported_at > receipt.imported_at) continue;
        const checkpoint = imported.checkpoints[dataset];
        if (checkpoint) {
          if (old && old.through > checkpoint.through) checkpoint.through = old.through;
          card.checkpoints[dataset] = checkpoint;
        } else if (old && imported.coverage[dataset]) old.coverage = imported.coverage[dataset];
      }
    }
    await chrome.storage.local.set({[registryKey]:registry, [key]:{...profile, pending:profile.pending.filter(path => path !== url.pathname),
      confirmed:[profile.confirmed || "", receipt.imported_at].sort().at(-1)}});
  }).then(() => reply({}), e => reply({error:e.message}));
  return true;
});
