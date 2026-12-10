// Only the synthetic page handles these actions, following a manual click.
document.querySelector("[data-more]")?.addEventListener("click", (event) => {
  const list = document.querySelector("#posted");
  const more = document.querySelector("#additional").content.querySelector("ul").cloneNode(true);
  list.append(...Array.from(more.children));
  const end = document.createElement("p");
  end.textContent = "You've reached the end of your transaction details";
  event.currentTarget.replaceWith(end);
});
for (const button of document.querySelectorAll("[data-open]")) {
  button.addEventListener("click", () => document.querySelector("dialog").showModal());
}
document
  .querySelector("[data-close]")
  ?.addEventListener("click", () => document.querySelector("dialog").close());
