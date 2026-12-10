// Scale integer coefficients to a shared power of ten before comparing or adding.
function parts(value) {
  const [whole, fraction = ""] = String(value).split(".");
  return { n: BigInt(whole + fraction), scale: fraction.length };
}
function format(n, scale) {
  const sign = n < 0n ? "-" : "";
  const digits = (n < 0n ? -n : n).toString().padStart(scale + 1, "0");
  return sign + (scale ? digits.slice(0, -scale) + "." + digits.slice(-scale) : digits);
}
export function add(a, b) {
  const x = parts(a),
    y = parts(b);
  const scale = Math.max(x.scale, y.scale);
  return format(x.n * 10n ** BigInt(scale - x.scale) + y.n * 10n ** BigInt(scale - y.scale), scale);
}
export function multiply(a, b) {
  const x = parts(a),
    y = parts(b);
  return format(x.n * y.n, x.scale + y.scale);
}
export function difference(a, b) {
  return add(a, multiply(b, "-1"));
}
export function exceeds(a, b, tolerance = "0") {
  const delta = difference(a, b).replace(/^-/, "");
  return parts(difference(delta, tolerance)).n > 0n;
}
export function sum(values) {
  return values.filter((v) => v != null).reduce(add, "0");
}
