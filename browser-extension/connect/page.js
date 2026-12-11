// Isolated world, top-level Perkfolio pages only. No page message or token bridge.
const start = document.getElementById("start-connect");
if (start && location.pathname === "/perkfolio/imports") {
  start.disabled = false;
  const status = document.getElementById("connect-status");
  status.textContent = "Start or refresh the extension for the selected household.";
  start.addEventListener("click", async event => {
    if (!event.isTrusted || start.disabled) return;
    start.disabled = true;
    try {
      const reply = await chrome.runtime.sendMessage({action:"start", id:Number(start.dataset.household)});
      status.textContent = reply.error || "Connected. You can now capture pages in Chase.";
    } catch { status.textContent = "Reload this page to reconnect the extension."; }
    finally { start.disabled = false; }
  });
}
if (document.getElementById("connect-confirmed")) {
  chrome.runtime.sendMessage({action:"receipt"}).catch(() => {});
}
