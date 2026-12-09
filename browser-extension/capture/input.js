// Never insert supplied markup into the live document. Template contents are inert.
const omit =
  "script,style,template,noscript,svg,iframe,object,embed,link,meta,head,input,textarea,[hidden],[inert],[aria-hidden='true'],[type='hidden']";
const sensitive =
  /\b(?:membership|member|mileageplus|account|credit card|card|loyalty)(?:®|℠)?\s*(?:number\b|no\.?\b|#|id\b)|\b(?:password|authentication token|access token|cookie)\b/i;
export function safeText(text) {
  return text
    .normalize("NFKC")
    .replace(/https?:\/\/\S+/gi, "[URL removed]")
    .replace(
      /\b(UNITED(?: AIRLINES)?|AMERICAN(?: AIRLINES)?|SOUTHWEST?)\s*((?:016|001|526)(?: *\d){10})(?!\d)/gi,
      (_, carrier, ticket) => carrier + " TICKET ••••" + ticket.replaceAll(" ", "").slice(-4),
    )
    .replace(/\b(?:\d[ -]?){12,18}\d\b/g, "[identifier removed]")
    .replace(/\b[A-Z]{2}\d{6}\b/gi, "[identifier removed]")
    .trim();
}
export function inertContent(input) {
  if (!input.trim()) throw Error("Supply a fixture, a file, or pasted content.");
  if (input.length > 1_000_000) throw Error("Supply up to one million characters per capture.");
  const template = document.createElement("template");
  template.innerHTML = input;
  const root = template.content;
  root.querySelectorAll(omit).forEach((el) => el.remove());
  root.querySelectorAll("[style]").forEach((el) => {
    if (
      /display\s*:\s*none|visibility\s*:\s*(?:hidden|collapse)|opacity\s*:\s*0(?:\D|$)/i.test(
        el.getAttribute("style"),
      )
    )
      el.remove();
  });
  // Eliminate private label/value pairs before collecting text or issuer descriptions.
  for (const label of root.querySelectorAll("dt,th")) {
    if (!sensitive.test(label.textContent)) continue;
    label.nextElementSibling?.remove();
    label.remove();
  }
  root.querySelectorAll("select").forEach((select) => {
    const selected = select.querySelector("option[selected]") ?? select.querySelector("option");
    select.replaceWith(document.createTextNode(selected?.textContent ?? ""));
  });
  return root;
}
export function lines(node, { keepBoundaries = false } = {}) {
  const walker = document.createTreeWalker(node, NodeFilter.SHOW_TEXT);
  const result = [];
  let privateValueFollows = false;
  while (walker.nextNode()) {
    for (const raw of walker.currentNode.data.split(/\n/)) {
      const line = safeText(raw.replace(/\s+/g, " "));
      if (!line) continue;
      if (privateValueFollows) {
        privateValueFollows = false;
        continue;
      }
      if (sensitive.test(line)) {
        privateValueFollows = /(?:number|no\.?|id|#|token|password|cookie)\s*:?$/i.test(line);
        continue;
      }
      if (keepBoundaries || !/^show more transaction details$/i.test(line)) result.push(line);
    }
  }
  return result;
}
export function field(data, ...labels) {
  for (const label of labels) {
    const i = data.findIndex((s) => s.toLowerCase().replace(/:$/, "") === label);
    if (i >= 0) return data[i + 1] || null;
    const inline = data.find((s) => s.toLowerCase().startsWith(label + ":"));
    if (inline) return inline.slice(label.length + 1).trim() || null;
  }
  return null;
}
