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
  context.api = async () => ({ warning: "", results: [{
    number: "", alternatives: ["1014884161", "101488416"], crop: "abc",
  }] });
  await vm.runInNewContext(`${template.slice(start, end)}\nscanOrangeSticker({id: "intake"}, {id: "photo"});`, context);
  const ambiguous = editor.children[1];
  const ambiguousInput = ambiguous.children[2].children[1];
  assert.equal(ambiguousInput.value, "");
  ambiguous.children[5].click();
  assert.equal(ambiguousInput.value, "1014884161");
  assert.equal(ambiguous.children[3].children[1].href, "https://www.lowes.com/search?searchTerm=1014884161");
});

test("intake review offers a draft action without provider results", async () => {
  const start = template.indexOf("    function renderIntakeReview(");
  const end = template.indexOf("    async function openPhotoEditor(", start);
  assert.ok(start !== -1 && end !== -1);
  class Element {
    constructor(tag) { this.tag = tag; this.children = []; this.listeners = {}; this.dataset = {}; this.elements = {}; this.value = ""; }
    append(...children) { children.forEach((child) => this.appendChild(child)); }
    appendChild(child) {
      this.children.push(child);
      if (this.tag === "form" && child.children) {
        child.children.filter((input) => input.name).forEach((input) => { this.elements[input.name] = input; });
      }
      return child;
    }
    replaceChildren(...children) { this.children = children; }
    addEventListener(name, callback) { this.listeners[name] = callback; }
    querySelectorAll() { return []; }
  }
  const content = new Element("div");
  const elements = { "intake-review-content": content, "intake-review-meta": new Element("div") };
  const intake = { id: "intake", barcode: "", manufacturer_part_number: "", lowes_product_number: "", home_depot_product_number: "", photos: [], candidates: [], expires_at: 2000000000 };
  let started;
  const context = {
    $: (id) => elements[id],
    document: { createElement: (tag) => new Element(tag), createTextNode: (text) => text },
    ui: { items: [], providers: [] },
    formatDate: () => "date",
    startIntakeDraft: async (value) => { started = value; },
    appendAction: () => {},
    notify: () => {},
    encodeURIComponent,
    intake,
  };
  vm.runInNewContext(`${template.slice(start, end)}\nrenderIntakeReview(intake);`, context);
  const actions = content.children.find((child) => child.className === "intake-actions");
  const button = actions.children.find((child) => child.textContent === "Continue to private draft");
  assert.ok(button);
  await button.listeners.click();
  assert.equal(started, intake);
  intake.home_depot_product_number = "1001653734";
  vm.runInNewContext("renderIntakeReview(intake);", context);
  const descendants = (element) => [element, ...(element.children || []).flatMap((child) =>
    typeof child === "object" ? descendants(child) : []
  )];
  assert.ok(descendants(content).some((element) =>
    element.href === "https://www.lowes.com/search?searchTerm=1001653734"
  ));
});

test("intake draft saves edited identifiers and submits a checked retailer link", async () => {
  const start = template.indexOf("    function readIntakeIdentifiers(");
  const end = template.indexOf("    async function refreshData()", start);
  assert.ok(start !== -1 && end !== -1);
  const link = {
    dataset: { store: "lowes", identifier: "2887500" },
    closest: () => ({ querySelector: () => ({ value: "https://www.lowes.com/pd/example/2887500" }) }),
  };
  let submit;
  const elements = {
    "intake-review-content": {
      querySelectorAll: (selector) => selector === "input[data-product-match]:checked" ? [link] : [],
    },
    "item-form": { addEventListener: (event, handler) => { submit = handler; } },
    "item-id": { value: "" },
    "item-intake-id": {}, "item-legend": {}, "save-item": {},
    "barcode": {}, "manufacturer_part_number": {},
    "is_published": { checked: true },
    "item-editor-panel": { scrollIntoView() {} },
  };
  const calls = [];
  const intake = { id: "intake", barcode: "", manufacturer_part_number: "", lowes_product_number: "", home_depot_product_number: "", candidates: [] };
  const identifiers = { barcode: "12345678", manufacturer_part_number: "MP-1", lowes_product_number: "2887500", home_depot_product_number: "" };
  const context = {
    $: (id) => elements[id],
    ui: { activeIntake: null, selectedFieldSources: {} },
    FormData: class { constructor(form) { this.form = form; } get(name) { return this.form[name]; } },
    api: async (url, options) => {
      calls.push({ url, options });
      return options.method === "PATCH" ? { ...intake, ...JSON.parse(options.body) } : {};
    },
    resetItemForm: () => {},
    renderSubcategoryOptions: () => {},
    showView: (view) => calls.push({ view }),
    refreshData: async () => {},
    fieldNames: [],
    notify: () => {},
    encodeURIComponent,
  };
  const sandbox = { ...context, intake, identifiers };
  await vm.runInNewContext(`${template.slice(start, end)}\nstartIntakeDraft(intake, identifiers);`, sandbox);
  assert.equal(calls[0].url, "/api/admin/intakes/intake");
  assert.equal(JSON.parse(calls[0].options.body).lowes_product_number, "2887500");
  assert.equal(elements.barcode.value, "12345678");
  assert.equal(elements.manufacturer_part_number.value, "MP-1");
  assert.equal(elements["item-intake-id"].value, "intake");
  assert.equal(elements.is_published.checked, false);
  assert.equal(elements.is_published.disabled, true);
  assert.deepEqual(calls[1], { view: "inventory" });
  const submitStart = template.indexOf('    $("item-form").addEventListener("submit"');
  const submitEnd = template.indexOf("    const camera =", submitStart);
  assert.ok(submitStart !== -1 && submitEnd !== -1);
  vm.runInNewContext(template.slice(submitStart, submitEnd), sandbox);
  await submit({ preventDefault() {} });
  assert.equal(calls[2].url, "/api/admin/intakes/intake/create-draft");
  assert.deepEqual(JSON.parse(calls[2].options.body).selected_product_links, [{
    store: "lowes", identifier: "2887500", product_url: "https://www.lowes.com/pd/example/2887500",
  }]);
});

test("intake draft preserves selected provider fields and stops if identifier saving fails", async () => {
  const start = template.indexOf("    function readIntakeIdentifiers(");
  const end = template.indexOf("    async function refreshData()", start);
  const checkbox = { dataset: { candidateId: "candidate", fieldName: "barcode" } };
  const elements = {
    "intake-review-content": { querySelectorAll: () => [checkbox] },
    "item-intake-id": {}, "item-legend": {}, "save-item": {}, "barcode": {}, "manufacturer_part_number": {},
    "is_published": {}, "item-editor-panel": { scrollIntoView() {} },
  };
  const intake = { id: "intake", barcode: "manual", manufacturer_part_number: "", lowes_product_number: "", home_depot_product_number: "", candidates: [{ id: "candidate", fields: { barcode: "suggested" } }] };
  const ui = { activeIntake: null, selectedFieldSources: {} };
  const context = {
    $: (id) => elements[id], ui,
    FormData: class { constructor(form) { this.form = form; } get(name) { return this.form[name]; } },
    api: async () => { throw new Error("Save failed"); },
    resetItemForm: () => {}, renderSubcategoryOptions: () => {}, showView: () => {}, notify: () => {},
    encodeURIComponent, intake,
  };
  vm.runInNewContext(`${template.slice(start, end)}\napplyIntakeSuggestions(intake);`, context);
  assert.equal(elements.barcode.value, "suggested");
  assert.equal(ui.selectedFieldSources.barcode, "candidate");
  elements["item-intake-id"].value = "";
  context.identifiers = { barcode: "changed", manufacturer_part_number: "", lowes_product_number: "", home_depot_product_number: "" };
  await assert.rejects(vm.runInNewContext("startIntakeDraft(intake, identifiers);", context), /Save failed/);
  assert.equal(elements["item-intake-id"].value, "");
});
