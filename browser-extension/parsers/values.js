export const numeric = "[+−-]?(?:\\d{1,3}(?:,\\d{3})+|\\d+)(?:\\.\\d+)?";
const reward = new RegExp("^(" + numeric + ")\\s*(points?|pts?|miles?)$", "i");
const cash = new RegExp("^([+−-]?)\\$\\s*(" + numeric + ")$");
const earn = /^(\d+(?:\.\d+)?)\s*[×x](?:\s+earn)?$/i;
export function decimal(s) {
  return s && new RegExp("^" + numeric + "$").test(s)
    ? s.replaceAll(",", "").replace("−", "-").replace(/^\+/, "")
    : null;
}
export function rewards(s) {
  const m = reward.exec(s);
  return m ? { value: decimal(m[1]), unit: /^mil/i.test(m[2]) ? "miles" : "points" } : null;
}
export function amount(s) {
  const m = cash.exec(s);
  return m ? decimal(m[1] + m[2]) : null;
}
export function rate(s) {
  return earn.exec(s)?.[1] ?? null;
}
export function date(s) {
  if (!s || !/^(?:[a-z]{3,9} \d{1,2}, \d{4}|\d{4}-\d{2}-\d{2})$/i.test(s)) return null;
  const value = new Date(s + (/^\d/.test(s) ? "T00:00:00Z" : " 00:00:00 GMT"));
  if (!Number.isFinite(+value)) return null;
  const iso = value.toISOString().slice(0, 10);
  if (/^\d/.test(s)) return iso === s ? iso : null;
  return value.getUTCDate() === Number(s.split(" ")[1].replace(",", "")) ? iso : null;
}
export function program(unit) {
  return { miles: "united_mileageplus", points: "ultimate_rewards" }[unit] ?? null;
}
export function kind(description, label, dollars, total) {
  const name = (description || "").toLowerCase();
  if (name === "combine points" || /^(internal points transfer|points transfer)$/.test(name))
    return "internal_transfer";
  if (/^transfer (?:points|miles) to partners$/.test(name)) return "partner_transfer";
  const text = (label || name).toLowerCase();
  if (/^(?:(?:welcome|sign-up|promotional|new cardmember) (?:points |miles )?)?bonus$/.test(text)) return "bonus";
  if (/^(?:(?:points?|miles?|rewards?) )?adjustment(?: to (?:points|miles|rewards))?$/.test(text)) return "adjustment";
  if (/^(?:(?:points?|miles?|rewards?|partner) )?redemption$/.test(text)) return "redemption";
  if (/^(?:refund|return)$/.test(text)) return "refund";
  if (text === "purchase") return "purchase";
  if (label || dollars == null || total == null) return "unknown";
  return dollars.startsWith("-") || total.startsWith("-") ? "refund" : "purchase";
}
