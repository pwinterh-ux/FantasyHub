// Build-time input policy. All adapters require an explicit popup action.
export const enabledSources = Object.freeze({ fixture: true, paste: true, supplied_file: true });

export const fixtures = {
  "household-balances": "Household · Account balances",
  "ink-summary": "Ink Preferred · Earnings summary",
  "ink-activity": "Ink Preferred · Activity",
  "ink-detail": "Ink Preferred · Purchase detail",
  "internal-transfer": "Ink Preferred · Internal transfer",
  "sapphire-activity": "Sapphire Preferred · Activity",
  "sapphire-detail": "Sapphire Preferred · Purchase detail",
  "partner-transfer": "Sapphire Preferred · Partner transfer",
  "united-activity": "United Explorer · Activity",
  "united-detail": "United Explorer · Purchase detail",
};

export async function acquire(source, value) {
  if (!Object.hasOwn(enabledSources, source) || !enabledSources[source]) {
    throw Error("This input source is disabled.");
  }
  if (source === "fixture") {
    if (!Object.hasOwn(fixtures, value)) throw Error("Choose a bundled sample.");
    const response = await fetch(new URL("../fixtures/" + value + ".html", import.meta.url));
    if (!response.ok) throw Error("Sample could not be opened.");
    return response.text();
  }
  if (source === "supplied_file") {
    if (value.size > 4_000_000) throw Error("Choose a smaller text or HTML file.");
    return value.text();
  }
  return value;
}
