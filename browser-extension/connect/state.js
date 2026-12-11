// Only these deployment origins can receive requests or initiate a connection.
export const stage = "https://pwindynasty.pythonanywhere.com";
export const profileKey = (origin, id) => `connect:${origin}:${id}`;
export async function read(key) {
  return (await chrome.storage.local.get(key))[key];
}
export async function activeProfile() {
  return (await read("connectedProfile")) || null;
}
export async function assertActive(key) {
  if (await activeProfile() !== key) throw Error("Connection changed. Reopen the extension.");
}
export async function api(profile, endpoint, options) {
  if (profile.origin !== stage || !Number.isSafeInteger(profile.id)) throw Error("Unknown Perkfolio connection.");
  const response = await fetch(`${stage}/perkfolio/api/households/${profile.id}/connect/${endpoint}`, {
    credentials: "include", redirect: "error", cache: "no-store", ...options
  }).catch(() => {throw Error("Could not reach Perkfolio. Check your connection and sign in on staging, then retry.");});
  const body = await response.json().catch(() => ({}));
  if (!response.ok || !response.headers.get("Content-Type")?.includes("application/json"))
    throw Error(body.error || "Perkfolio session unavailable. Sign in and sync cards.");
  return body;
}
export async function refresh(origin, id) {
  const key = profileKey(origin, id);
  const dir = await api({origin, id}, "directory");
  if (dir.id !== id) throw Error("Household directory changed.");
  const previous = await read(key);
  const registryKey = key + ":registry";
  const registry = await read(registryKey) || [];
  const directoryCards = dir.cards.map(c => {
    const prior = registry.find(r => r.card_identity.perkfolio_card_id === c.id);
    return {...prior, card_id: prior?.card_id || crypto.randomUUID(), card_identity: c.identity,
      nickname: prior?.nickname || "", history: prior?.history || {}};
  });
  const profile = {...previous, ...dir, origin, refreshed: new Date().toISOString()};
  if (previous && previous.generation !== dir.generation) {
    delete profile.pending;
    delete profile.confirmed;
  }
  await chrome.storage.local.set({[key]: profile, [registryKey]: [
    ...directoryCards, ...registry.filter(c => !c.card_identity.perkfolio_card_id)
  ], connectedProfile: key});
  return profile;
}

export function guidance(checkpoint, capture, overlap) {
  if (!checkpoint) return "Initial capture — load available history. No confirmed import checkpoint.";
  const day = new Date(checkpoint.through + "T00:00:00Z");
  day.setUTCDate(day.getUTCDate() - overlap);
  const target = day.toISOString().slice(0, 10);
  const gaps = checkpoint.coverage.gaps;
  const enough = !gaps.length && capture?.record_count > 0 && capture.oldest_date && capture.oldest_date <= target &&
    capture.newest_date >= checkpoint.through && !["preview_only", "filtered_history", "completeness_unknown"].includes(capture.completeness);
  return [gaps.length ? "Potential coverage gap: " + gaps.map(g => g.join(" to ")).join(", ") + "." : "",
    enough ? "Sufficient history for incremental import." : "Additional history recommended.",
    `Load back to ${target}. Last confirmed import ${checkpoint.imported_at.slice(0,10)}.`].filter(Boolean).join(" ");
}
