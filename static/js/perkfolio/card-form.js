const productSelect = document.querySelector("#pf-product-select");
const productDetails = document.querySelectorAll(".pf-product-info");

function showProductDetails() {
  for (const panel of productDetails) {
    panel.hidden = panel.dataset.product !== productSelect.value;
  }
}

productSelect.addEventListener("change", showProductDetails);
showProductDetails();
