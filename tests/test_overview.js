const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const template = fs.readFileSync(path.join(__dirname, "..", "app", "templates", "admin.html"), "utf8");
const start = template.indexOf("    function renderInventoryValues() {");
const end = template.indexOf("    function appendAction(", start);
assert.ok(start !== -1 && end !== -1, "Inventory value renderer not found");
const renderer = template.slice(start, end);

function render(items) {
  const elements = {};
  const context = {
    ui: { items },
    $: (id) => elements[id] ||= { textContent: "" },
  };
  vm.runInNewContext(`${renderer}\nrenderInventoryValues();`, context);
  return Object.fromEntries(Object.entries(elements).map(([id, element]) => [id, element.textContent]));
}

test("values count unsold units and overlapping categories at asking prices", () => {
  const result = render([
    { quantity: 5, sold_quantity: 1, reserved_quantity: 2, available_quantity: 2, asking_price: 10.25, is_published: true, availability: "reserved" },
    { quantity: 3, sold_quantity: 1, reserved_quantity: 1, available_quantity: 1, asking_price: 2.99, is_published: false, availability: "reserved" },
    { quantity: 2, sold_quantity: 0, reserved_quantity: 1, available_quantity: 1, asking_price: 1.10, is_published: false, availability: "hidden" },
    { quantity: 1, sold_quantity: 1, reserved_quantity: 0, available_quantity: 0, asking_price: 200, is_published: true, availability: "sold" },
    { quantity: 1, sold_quantity: 0, reserved_quantity: 0, available_quantity: 1, asking_price: 0, is_published: true, availability: "available" },
  ]);
  assert.deepEqual(result, {
    "value-total": "$49.18", "value-total-units": "9 units",
    "value-public": "$20.50", "value-public-units": "3 units",
    "value-draft": "$8.18", "value-draft-units": "4 units",
    "value-hidden": "$2.20", "value-hidden-units": "2 units",
    "value-reserved": "$24.59", "value-reserved-units": "4 units",
  });
});

test("empty inventory and large totals remain exact", () => {
  assert.equal(render([])["value-total"], "$0.00");
  assert.equal(render([])["value-total-units"], "0 units");
  const item = { quantity: 100000, sold_quantity: 0, reserved_quantity: 0, available_quantity: 100000, asking_price: 99999999.99, is_published: true, availability: "available" };
  const result = render(Array(10).fill(item));
  assert.equal(result["value-total"], "$99,999,999,990,000.00");
  assert.equal(result["value-total-units"], "1,000,000 units");
});
