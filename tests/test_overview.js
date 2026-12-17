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

test("sticker scan shows editable searches and copies only a confirmed input", async () => {
  const start = template.indexOf("    async function scanOrangeSticker(");
  const end = template.indexOf("    function applyIntakeSuggestions(", start);
  assert.ok(start !== -1 && end !== -1);
  class Element {
    constructor(tag) { this.tag = tag; this.children = []; this.listeners = {}; this.style = {}; }
    append(...children) { this.children.push(...children); }
    appendChild(child) { this.children.push(child); return child; }
    replaceChildren(...children) { this.children = children; }
    addEventListener(name, callback) { this.listeners[name] = callback; }
    focus() {}
  }
  const field = new Element("input");
  field.value = "";
  const editor = new Element("div");
  editor.parentElement = { querySelector: () => field };
  const context = {
    $: () => editor,
    document: { createElement: (tag) => new Element(tag), createTextNode: (text) => text },
    api: async () => ({ warning: "", results: [{ number: "1001653734", crop: "abc" }] }),
    appendAction: (parent, label, handler) => {
      const button = new Element("button");
      button.textContent = label;
      button.click = handler;
      parent.appendChild(button);
    },
    notify: () => {},
    encodeURIComponent,
  };
  await vm.runInNewContext(`${template.slice(start, end)}\nscanOrangeSticker({id: "intake"}, {id: "photo"});`, context);
  const section = editor.children[1];
  const input = section.children[2].children[1];
  const links = section.children[3];
  assert.equal(links.children[1].href, "https://www.lowes.com/search?searchTerm=1001653734");
  assert.equal(field.value, "");
  input.value = "1001653735";
  input.listeners.input();
  assert.equal(links.children[1].href, "https://www.lowes.com/search?searchTerm=1001653735");
  section.children[4].click();
  assert.equal(field.value, "1001653735");
});
