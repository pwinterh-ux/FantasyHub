for (const menu of document.querySelectorAll("[data-pf-menu]")) {
  const trigger = menu.querySelector("summary");
  document.addEventListener("click", (event) => {
    if (menu.open && !menu.contains(event.target)) {
      menu.open = false;
    }
  });
  menu.addEventListener("keydown", (event) => {
    if (menu.open && event.key === "Escape") {
      event.stopPropagation();
      menu.open = false;
      trigger.focus();
    }
  });
}

for (const trigger of document.querySelectorAll("[data-pf-dialog]")) {
  const dialog = document.getElementById(trigger.dataset.pfDialog);
  if (dialog && typeof dialog.showModal === "function") {
    trigger.hidden = false;
    trigger.addEventListener("click", () => dialog.showModal());
  }
}
