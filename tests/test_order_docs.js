const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const frontend = path.join(__dirname, "..", "frontend");
const app = fs.readFileSync(path.join(frontend, "app.js"), "utf8");
const docs = fs.readFileSync(path.join(frontend, "order_docs.js"), "utf8");
const page = fs.readFileSync(path.join(frontend, "order_docs.html"), "utf8");

function element() {
	return {
		children: [], events: {}, textContent: "", className: "", href: "", hidden: false,
		append(...items) { this.children.push(...items); },
		replaceChildren(...items) { this.children = items; },
		addEventListener(name, callback) { this.events[name] = callback; },
		setAttribute() {},
	};
}

test("waybill detail table scrolls horizontally instead of wrapping fields", () => {
	assert.match(
		page,
		/\.waybill-editor \{ width: 100%; min-width: 0; max-width: 100%; margin-top: 12px; overflow-x: auto; \}/,
	);
	assert.match(page, /\.waybill-section \{ min-width: 0;/);
	assert.match(
		page,
		/\.waybill-table th, \.waybill-table td \{[^}]*white-space: nowrap;/,
	);
	assert.match(page, /order_docs\.js\?v=20261205-warehouse-excel/);
});

test("related document upload accepts Excel workbooks", async () => {
	const elements = new Map();
	const document = {
		body: element(), documentElement: { lang: "zh-CN" }, addEventListener() {},
		createElement: element,
		getElementById(id) {
			if (!elements.has(id)) elements.set(id, element());
			return elements.get(id);
		},
	};
	const context = vm.createContext({
		document, window: { document, location: { href: "" } },
		location: { search: "?id=5" }, URLSearchParams,
		App: {
			t(key) { return key; }, setNotice() {},
			async api() {
				return { documents: [], related_documents: [], waybills: [], sales: [] };
			},
		},
	});
	vm.runInContext(app, context);
	vm.runInContext(docs, context);
	vm.runInContext("initAuthenticatedPage = async () => true", context);
	await vm.runInContext("initOrderDocumentsPage()", context);
	const relatedRow = elements.get("order-docs-list").children[1];
	const input = relatedRow.children[2].children[0].children[0];
	assert.equal(input.accept, ".pdf,.xls,.xlsx,image/*");
});

test("recognized phytosanitary documents show uploaded status and red-number warning", async () => {
	const elements = new Map();
	const document = {
		body: element(), documentElement: { lang: "zh-CN" }, addEventListener() {},
		createElement: element,
		getElementById(id) {
			if (!elements.has(id)) elements.set(id, element());
			return elements.get(id);
		},
	};
	const context = vm.createContext({
		document, window: { document, location: { href: "" } },
		location: { search: "?id=5" }, URLSearchParams,
		App: {
			t(key) { return key; }, setNotice() {},
			async api() {
				return {
					documents: [], waybills: [],
					related_documents: [
						{ id: 1, filename: "plant.pdf", analysis_status: "complete",
							category: "phytosanitary_certificate",
							analysis: { red_certificate_status: "ambiguous" } },
						{ id: 2, filename: "bill.pdf", analysis_status: "complete",
							category: "bill_of_lading" },
					],
				};
			},
		},
	});
	vm.runInContext(app, context);
	vm.runInContext(docs, context);
	vm.runInContext("initAuthenticatedPage = async () => true", context);
	await vm.runInContext("initOrderDocumentsPage()", context);
	const items = elements.get("order-docs-list").children[1].children[1].children;
	assert.equal(items[0].children[0].textContent, "plant.pdf");
	assert.equal(items[0].children[3].textContent, "order.document.phytosanitary_uploaded");
	assert.equal(items[0].children[4].textContent, "order.document.red_certificate_ambiguous");
	assert.equal(items[1].children.length, 4);
});

test("sales contracts show every order sale and download its PDF", async () => {
	const elements = new Map();
	const document = {
		body: element(), documentElement: { lang: "zh-CN" }, addEventListener() {},
		createElement: element,
		getElementById(id) {
			if (!elements.has(id)) elements.set(id, element());
			return elements.get(id);
		},
	};
	const downloads = [];
	const sales = [
		{
			id: 7, order_id: 5, product: "Cotton", buyer_name: "Buyer One",
			unit_price: "75", price_currency: "USC", currency: "USD", price_unit: "LB",
			quantity: "10", quantity_unit: "MT", total_amount: "16534.70",
			delivery_date: "2027-01-10",
		},
		{
			id: 8, order_id: 5, product: "Sesame", buyer_name: "Buyer Two",
			unit_price: "15000", price_currency: "CNY", currency: "CNY", price_unit: "MT",
			quantity: "20", quantity_unit: "MT", total_amount: "300000.00",
			delivery_date: "2027-01-12",
		},
	];
	const context = vm.createContext({
		document, window: { document, location: { href: "" } },
		location: { search: "?id=5" }, URLSearchParams,
		App: {
			t(key) { return key; }, setNotice() {},
			async download(path) { downloads.push(path); },
			async api(path) {
				if (path === "/api/orders/5/sales") return { sales };
				return { documents: [], related_documents: [], waybills: [], sales };
			},
		},
	});
	vm.runInContext(app, context);
	vm.runInContext(docs, context);
	vm.runInContext("initAuthenticatedPage = async () => true", context);
	await vm.runInContext("initOrderDocumentsPage()", context);
	const salesRow = elements.get("order-docs-list").children[2];
	assert.equal(salesRow.children[1].children.length, 2);
	assert.match(salesRow.children[1].children[0].children[0].textContent, /#7/);
	assert.match(salesRow.children[1].children[1].children[0].textContent, /#8/);
	await salesRow.children[1].children[0].children[2].events.click();
	assert.deepEqual(downloads, ["/api/orders/5/sales/7/contract"]);
});

test("waybill scrolling survives polling, reordering and bill number edits", async () => {
	const elements = new Map();
	const document = {
		body: element(), documentElement: { lang: "en" }, addEventListener() {},
		createElement: element,
		getElementById(id) {
			if (!elements.has(id)) elements.set(id, element());
			return elements.get(id);
		},
	};
	let tick;
	let waybills = [{ BL_NUMBER: "BL-1" }, { BL_NUMBER: "BL-2" }];
	let related = [{ id: 1, filename: "pending.pdf", analysis_status: "pending" }];
	const context = vm.createContext({
		document, window: { document, location: { href: "" } },
		location: { search: "?id=5" }, URLSearchParams,
		setInterval(callback) { tick = callback; return 1; }, clearInterval() {},
		App: {
			t(key) { return key; }, setNotice() {},
			async api(path, options = {}) {
				if (options.method === "PATCH") {
					waybills = waybills.map((bill) => bill.BL_NUMBER === "BL-1"
						? { BL_NUMBER: "BL-NEW" } : bill);
					return { waybill: { BL_NUMBER: "BL-NEW" } };
				}
				return {
					documents: [], has_intermediary: false,
					related_documents: related, waybills,
				};
			},
		},
	});
	vm.runInContext(app, context);
	vm.runInContext(docs, context);
	vm.runInContext("initAuthenticatedPage = async () => true", context);
	await vm.runInContext("initOrderDocumentsPage()", context);
	const editors = () => elements.get("order-docs-list").children.at(-1).children.slice(1);
	let [first, second] = editors();
	first.scrollLeft = 850;
	second.scrollLeft = 430;
	await tick();
	assert.equal(editors()[0], first);
	assert.equal(editors()[1], second);

	waybills = [waybills[1], waybills[0]];
	related = [{ ...related[0], summary: "updated" }];
	await tick();
	[first, second] = editors();
	assert.equal(first.scrollLeft, 430);
	assert.equal(second.scrollLeft, 850);
	const row = second.children[1].children[1].children[0];
	row.children[21].children[0].events.click();
	assert.equal(second.scrollLeft, 850);
	await row.children[21].children[0].children[0].events.click();
	assert.equal(second.scrollLeft, 850);
	related = [{ ...related[0], summary: "updated again" }];
	await tick();
	assert.equal(editors()[1].scrollLeft, 850);
});

test("waybill invoice button saves the selected bill and reloads documents", async () => {
	const elements = new Map();
	const document = {
		body: element(), documentElement: { lang: "en" }, addEventListener() {},
		createElement: element,
		getElementById(id) {
			if (!elements.has(id)) elements.set(id, element());
			return elements.get(id);
		},
	};
	const calls = [];
	let saved = false;
	let notice = "";
	const context = vm.createContext({
		document, window: { document, location: { href: "" } },
		location: { search: "?id=5" }, URLSearchParams,
		App: {
			t(key) { return key; },
			setNotice(value) { notice = value; },
			async api(path, options = {}) {
				calls.push([path, options.method]);
				if (path === "/api/orders/5/sales") return { sales: [] };
				if (options.method === "POST") {
					if (saved) throw new Error("invoice error");
					saved = true;
					return { ok: true };
				}
				return {
					documents: [],
					related_documents: saved ? [{
						id: 8, filename: "invoice.pdf", analysis_status: "complete",
						analysis: { category: "commercial_invoice" },
					}] : [],
					waybills: [{ BL_NUMBER: "BL/42", related_document_ids: saved ? [8] : [] }],
				};
			},
		},
	});
	vm.runInContext(app, context);
	vm.runInContext(docs, context);
	vm.runInContext("initAuthenticatedPage = async () => true", context);
	await vm.runInContext("initOrderDocumentsPage()", context);
	let row = elements.get("order-docs-list").children.at(-1).children[1]
		.children[1].children[1].children[0];
	assert.equal(row.children[21].children[1].textContent, "waybill.create_invoice");
	await row.children[21].children[1].events.click();
	assert.deepEqual(calls[2], ["/api/orders/5/waybills/BL%2F42/invoices", "POST"]);
	assert.equal(elements.get("order-docs-status").textContent, "waybill.invoice_generated");
	assert.equal(elements.get("order-docs-list").children[1].children[1]
		.children[0].children[0].textContent, "invoice.pdf");
	row = elements.get("order-docs-list").children.at(-1).children[1]
		.children[1].children[1].children[0];
	await row.children[21].children[1].events.click();
	assert.equal(notice, "invoice error");
	assert.equal(row.children[21].children[1].disabled, false);
});

test("waybill packing list button saves and reloads the selected bill", async () => {
	const elements = new Map();
	const document = {
		body: element(), documentElement: { lang: "en" }, addEventListener() {},
		createElement: element,
		getElementById(id) {
			if (!elements.has(id)) elements.set(id, element());
			return elements.get(id);
		},
	};
	const calls = [];
	let saved = false;
	const context = vm.createContext({
		document, window: { document, location: { href: "" } },
		location: { search: "?id=5" }, URLSearchParams,
		App: {
			t(key) { return key; }, setNotice() {},
			async api(path, options = {}) {
				calls.push([path, options.method]);
				if (path === "/api/orders/5/sales") return { sales: [] };
				if (options.method === "POST") { saved = true; return { ok: true }; }
				return {
					documents: [],
					related_documents: saved ? [{
						id: 8, filename: "packing.pdf", analysis_status: "complete",
						analysis: { category: "packing_list" },
					}] : [],
					waybills: [{ BL_NUMBER: "BL/42", related_document_ids: saved ? [8] : [] }],
				};
			},
		},
	});
	vm.runInContext(app, context);
	vm.runInContext(docs, context);
	vm.runInContext("initAuthenticatedPage = async () => true", context);
	await vm.runInContext("initOrderDocumentsPage()", context);
	const row = elements.get("order-docs-list").children.at(-1).children[1]
		.children[1].children[1].children[0];
	assert.equal(row.children[21].children[2].textContent, "waybill.create_packing");
	await row.children[21].children[2].events.click();
	assert.deepEqual(calls[2], ["/api/orders/5/waybills/BL%2F42/packing-lists", "POST"]);
	assert.equal(elements.get("order-docs-status").textContent, "waybill.packing_generated");
	assert.equal(elements.get("order-docs-list").children[1].children[1]
		.children[0].children[0].textContent, "packing.pdf");
});

test("origin certificate results remain available for review", async () => {
	const elements = new Map();
	const document = {
		body: element(), documentElement: { lang: "en" }, addEventListener() {},
		createElement: element,
		getElementById(id) {
			if (!elements.has(id)) elements.set(id, element());
			return elements.get(id);
		},
	};
	const context = vm.createContext({
		document, window: { document, location: { href: "" } },
		location: { search: "?id=5" }, URLSearchParams,
		App: {
			t(key) { return key; }, setNotice() {},
			async api() {
				return {
					documents: [], waybills: [],
					related_documents: [{
						id: 8, filename: "coo.pdf", analysis_status: "complete",
						analysis: { coo_parser: {
							conflicting_fields: ["BL_NUMBER"],
							pages: [{ certificate: { certificate_no: "COO-123" }, ocr_items_by_region: { hidden: true } }],
						} },
					}],
				};
			},
		},
	});
	vm.runInContext(app, context);
	vm.runInContext(docs, context);
	vm.runInContext("initAuthenticatedPage = async () => true", context);
	await vm.runInContext("initOrderDocumentsPage()", context);
	const related = elements.get("order-docs-list").children[1];
	assert.equal(related.children[1].children[0].children[3].textContent, "order.document.coo_review_warning");
	const button = related.children[1].children[0].children.at(-1).children[0];
	assert.equal(button.textContent, "order.document.coo_review");
	button.events.click();
	const dialog = document.body.children[0].children[0];
	assert.match(dialog.children[3].children[0].value, /COO-123/);
	assert.match(dialog.children[3].children[0].value, /BL_NUMBER/);
	assert.doesNotMatch(dialog.children[3].children[0].value, /ocr_items_by_region/);
});

test("background recognition closes the loading dialog on failure and retains completed reviews", async () => {
	const elements = new Map();
	const body = element();
	const document = {
		body,
		documentElement: { lang: "zh-CN" },
		addEventListener() {},
		createElement() {
			const node = element();
			node.remove = () => {
				body.children = body.children.filter((child) => child !== node);
			};
			return node;
		},
		getElementById(id) {
			if (id === "document-analysis-loading") {
				return body.children.find((child) => child.id === id) || null;
			}
			if (!elements.has(id)) elements.set(id, element());
			return elements.get(id);
		},
	};
	const pending = [
		{ id: 1, filename: "good.pdf", analysis_status: "pending" },
		{ id: 2, filename: "bad.png", analysis_status: "pending" },
		{ id: 3, filename: "other.pdf", analysis_status: "pending" },
	];
	let files = [];
	let timer;
	let notice = "";
	const context = vm.createContext({
		document, window: { document, location: { href: "" } },
		location: { search: "?id=5" }, URLSearchParams,
		FormData: class { append() {} },
		setInterval(callback) { timer = callback; return 1; },
		clearInterval() { timer = null; },
		App: {
			t(key, values = {}) { return values.filename ? `${key}:${values.filename}` : key; },
			setNotice(value) { notice = value; },
			async api(path, options = {}) {
				if (options.method === "POST") {
					files = pending;
					return { documents: pending };
				}
				return { documents: [], related_documents: files, waybills: [] };
			},
		},
	});
	vm.runInContext(app, context);
	vm.runInContext(docs, context);
	vm.runInContext("initAuthenticatedPage = async () => true", context);
	await vm.runInContext("initOrderDocumentsPage()", context);
	const input = elements.get("order-docs-list").children[1].children[2].children[0].children[0];
	input.files = [{ name: "good.pdf" }, { name: "bad.png" }, { name: "other.pdf" }];
	await input.events.change();
	assert.ok(document.getElementById("document-analysis-loading"));
	assert.equal(typeof timer, "function");
	files = [
		{ ...pending[0], analysis_status: "complete", analysis: { text: "recognized" } },
		pending[1],
		pending[2],
	];
	await timer();
	assert.ok(document.getElementById("document-analysis-loading"));
	files = [files[0], { ...pending[1], analysis_status: "failed" }, pending[2]];
	await timer();
	assert.equal(document.getElementById("document-analysis-loading"), null);
	assert.equal(typeof timer, "function");
	assert.equal(notice, "order.document.analysis_failed_files:bad.png");
	const failedInfo = elements.get("order-docs-list").children[1].children[1].children[1];
	assert.equal(failedInfo.children[3].textContent, "order.document.analysis_failed");
	files = [files[0], files[1], { ...pending[2], analysis_status: "complete", analysis: { text: "recognized" } }];
	await timer();
	assert.equal(timer, null);
	assert.equal(body.children[0].children[0].children[0].textContent, "order.document.review_title");
});

test("reopening a page with pending recognition resumes polling", async () => {
	const elements = new Map();
	const document = {
		documentElement: { lang: "zh-CN" },
		addEventListener() {},
		createElement: element,
		getElementById(id) {
			if (id === "document-analysis-loading") return null;
			if (!elements.has(id)) elements.set(id, element());
			return elements.get(id);
		},
	};
	let timer;
	const context = vm.createContext({
		document, window: { document, location: { href: "" } },
		location: { search: "?id=5" }, URLSearchParams,
		setInterval(callback) { timer = callback; return 1; },
		clearInterval() { timer = null; },
		App: {
			t(key) { return key; },
			setNotice() {},
			async api() {
				return { documents: [], related_documents: [
					{ id: 1, filename: "pending.pdf", analysis_status: "pending" },
				] };
			},
		},
	});
	vm.runInContext(app, context);
	vm.runInContext(docs, context);
	vm.runInContext("initAuthenticatedPage = async () => true", context);
	await vm.runInContext("initOrderDocumentsPage()", context);
	assert.equal(typeof timer, "function");
});

test("failed recognition retries the stored document and supports another retry", async () => {
	const elements = new Map();
	const body = element();
	const document = {
		body,
		documentElement: { lang: "zh-CN" },
		addEventListener() {},
		createElement() {
			const node = element();
			node.remove = () => { body.children = body.children.filter((child) => child !== node); };
			return node;
		},
		getElementById(id) {
			if (id === "document-analysis-loading") {
				return body.children.find((child) => child.id === id) || null;
			}
			if (!elements.has(id)) elements.set(id, element());
			return elements.get(id);
		},
	};
	let file = { id: 7, filename: "bill.png", analysis_status: "failed" };
	let timer;
	let retries = 0;
	const requests = [];
	const context = vm.createContext({
		document, window: { document, location: { href: "" } },
		location: { search: "?id=5" }, URLSearchParams,
		setInterval(callback) { timer = callback; return 1; },
		clearInterval() { timer = null; },
		App: {
			t(key) { return key; },
			setNotice() {},
			async api(path, options = {}) {
				requests.push({ path, method: options.method });
				if (options.method === "POST") {
					retries += 1;
					file = { ...file, analysis_status: "pending" };
					return { ok: true };
				}
				if (retries === 2) {
					file = { ...file, analysis_status: "complete", analysis: { text: "recognized" } };
				}
				return { documents: [], related_documents: [file], waybills: [] };
			},
		},
	});
	vm.runInContext(app, context);
	vm.runInContext(docs, context);
	vm.runInContext("initAuthenticatedPage = async () => true", context);
	await vm.runInContext("initOrderDocumentsPage()", context);
	const retryButton = () => elements.get("order-docs-list")
		.children[1].children[1].children[0].children.at(-1).children[0];
	assert.equal(retryButton().textContent, "order.document.retry_analysis");
	await retryButton().events.click();
	assert.equal(typeof timer, "function");
	assert.ok(document.getElementById("document-analysis-loading"));
	file = { ...file, analysis_status: "failed" };
	await timer();
	assert.equal(timer, null);
	assert.equal(document.getElementById("document-analysis-loading"), null);
	assert.equal(retryButton().textContent, "order.document.retry_analysis");
	await retryButton().events.click();
	assert.equal(timer, null);
	assert.equal(body.children[0].children[0].children[0].textContent, "order.document.review_title");
	assert.deepEqual(
		requests.filter((request) => request.method === "POST").map((request) => request.path),
		["/api/orders/5/related-documents/7/analysis", "/api/orders/5/related-documents/7/analysis"],
	);
});

test("stale polling responses do not restore failure after a retry", async () => {
	const elements = new Map();
	const body = element();
	const document = {
		body,
		documentElement: { lang: "zh-CN" },
		addEventListener() {},
		createElement() {
			const node = element();
			node.remove = () => { body.children = body.children.filter((child) => child !== node); };
			return node;
		},
		getElementById(id) {
			if (id === "document-analysis-loading") {
				return body.children.find((child) => child.id === id) || null;
			}
			if (!elements.has(id)) elements.set(id, element());
			return elements.get(id);
		},
	};
	const pending = { id: 1, filename: "pending.pdf", analysis_status: "pending" };
	const failed = { id: 2, filename: "failed.png", analysis_status: "failed" };
	let timer;
	let resolveOldPoll;
	let getCount = 0;
	const context = vm.createContext({
		document, window: { document, location: { href: "" } },
		location: { search: "?id=5" }, URLSearchParams,
		setInterval(callback) { timer = callback; return 1; },
		clearInterval() { timer = null; },
		App: {
			t(key) { return key; },
			setNotice() {},
			async api(path, options = {}) {
				if (options.method === "POST") return { ok: true };
				if (path === "/api/orders/5/sales") return { sales: [] };
				getCount += 1;
				if (getCount === 2) {
					return new Promise((resolve) => { resolveOldPoll = resolve; });
				}
				return { documents: [], related_documents: [
					pending, getCount === 1 ? failed : { ...failed, analysis_status: "pending" },
				], waybills: [] };
			},
		},
	});
	vm.runInContext(app, context);
	vm.runInContext(docs, context);
	vm.runInContext("initAuthenticatedPage = async () => true", context);
	await vm.runInContext("initOrderDocumentsPage()", context);
	const oldPoll = timer();
	const retry = elements.get("order-docs-list")
		.children[1].children[1].children[1].children.at(-1).children[0];
	await retry.events.click();
	resolveOldPoll({ documents: [], related_documents: [pending, failed], waybills: [] });
	await oldPoll;
	const row = elements.get("order-docs-list")
		.children[1].children[1].children[1].children.at(-1);
	assert.equal(row.children[0].textContent, "order.document.download");
	assert.ok(document.getElementById("document-analysis-loading"));
	await timer();
});

test("order documents lists categories, generates, and downloads purchase contract", async () => {
	assert.equal((page.match(/class="document-row"/g) || []).length, 3);
	assert.doesNotMatch(page, /<button[^>]+disabled/);
	const elements = new Map();
	const document = {
		documentElement: { lang: "zh-CN" },
		addEventListener() {},
		createElement: element,
		getElementById(id) {
			if (!elements.has(id)) elements.set(id, element());
			return elements.get(id);
		},
	};
	const window = { document, location: { href: "" }, FormData: class {} };
	const calls = [];
	const downloads = [];
	let stored = [];
	const context = vm.createContext({
		document, window, location: { search: "?id=5" }, URLSearchParams,
		App: {
			t(key, values = {}) { return values.filename ? `${key}:${values.filename}` : key; },
			setNotice() {},
			async api(path, options = {}) {
				calls.push({ path, options });
				if (path === "/api/orders/5/sales") return { sales: [] };
				if (options.method === "POST") {
					stored = [
						{
							id: 1,
							document_type: "purchase_contract",
							filename: "purchase-contract-5.pdf",
							created_at: "2026-11-24 03:00:00",
						},
						{ document_type: "sales_contract", filename: "sales-contract-5.pdf" },
						{ document_type: "order_contract", filename: "order-contract-5.pdf" },
					];
					return { documents: stored, document: stored[0] };
				}
				return { documents: stored };
			},
			async download(path) { downloads.push(path); },
		},
	});
	vm.runInContext(app, context);
	vm.runInContext(docs, context);
	vm.runInContext("initAuthenticatedPage = async () => true", context);
	await vm.runInContext("initOrderDocumentsPage()", context);
	const list = elements.get("order-docs-list");
	assert.equal(list.children.length, 3);
	assert.equal(list.children[0].children[2].children[0].textContent, "order.contract");
	assert.equal(
		list.children[1].children[2].children[0].children[1].textContent,
		"order.document.upload",
	);
	assert.equal(list.children[2].children[0].textContent, "order.document.sales_contract");
	assert.equal(list.children[2].children[1].children[0].textContent, "order.document.empty");
	assert.equal(list.children[2].children[2].children[0].textContent, "sale.create_contract");
	list.children[2].children[2].children[0].events.click();
	assert.equal(window.location.href, "new_sale.html?id=5");
	await list.children[0].children[2].children[0].events.click();
	assert.equal(calls[2].options.method, "POST");
	assert.equal(
		list.children[0].children[1].children[0].children[0].textContent,
		"purchase-contract-5.pdf",
	);
	assert.equal(list.children.length, 3);
	assert.equal(list.children[2].children[1].children[0].textContent, "order.document.empty");
	assert.equal(list.children[2].children[2].children[0].textContent, "sale.create_contract");
	await list.children[0].children[2].children[0].events.click();
	assert.deepEqual(
		downloads,
		["/api/orders/5/documents/purchase_contract/content"],
	);
});

test("intermediary documents display two generated contracts", async () => {
	const elements = new Map();
	const document = {
		documentElement: { lang: "zh-CN" },
		addEventListener() {},
		createElement: element,
		getElementById(id) {
			if (!elements.has(id)) elements.set(id, element());
			return elements.get(id);
		},
	};
	const window = { document, location: { href: "" }, FormData: class {} };
	const downloads = [];
	let generated = false;
	const generatedDocuments = [
		{
			document_type: "supplier_intermediary_contract",
			filename: "supplier-intermediary-contract-5.pdf",
			created_at: "2026-11-25 04:00:00",
		},
		{
			document_type: "intermediary_user_contract",
			filename: "intermediary-user-contract-5.pdf",
			created_at: "2026-11-25 04:00:00",
		},
	];
	const context = vm.createContext({
		document, window, location: { search: "?id=5" }, URLSearchParams,
		App: {
			t(key) { return key; },
			setNotice() {},
			async api(path, options = {}) {
				if (options.method === "POST") {
					generated = true;
					return { documents: generatedDocuments };
				}
				return {
					documents: generated ? generatedDocuments : [],
					has_intermediary: true,
				};
			},
			async download(path) { downloads.push(path); },
		},
	});

	test("related documents align filename download and delete with upload below", async () => {
		const elements = new Map();
		const document = {
			documentElement: { lang: "zh-CN" },
			addEventListener() {},
			createElement: element,
			getElementById(id) {
				if (!elements.has(id)) elements.set(id, element());
				return elements.get(id);
			},
		};
		const window = { document, location: { href: "" }, FormData: class {} };
		const file = {
			id: 7,
			filename: "bill.pdf",
			analysis_status: "complete",
			analysis: {
				category: "bill_of_lading",
				fields: { BL_NUMBER: "BL-777" },
				text: "B/L",
			},
			summary: "Cotton shipment from Sudan",
			created_at: "2026-11-25",
		};
		const waybill = {
			related_document_id: 7,
			BL_NUMBER: "BL-777",
			BL_NET_WEIGHT: "100000",
			GROSS_WEIGHT: "120000",
			WEIGHT_UNIT: "KGS",
			DEPARTURE_DATE: "",
			ARRIVAL_DATE: "",
			PACK_NUMBER: "500",
			PACK_UNIT: "BALES",
			VOYAGE_NUMBER: "V777",
			COO_INOVICE_NUMBER: "INV-77",
			COO_INVOICE_DATE: "2026-10-20",
		};
		const context = vm.createContext({
			document, window, location: { search: "?id=5" }, URLSearchParams,
			App: {
				t(key) { return key; },
				setNotice() {},
				async confirm() { return false; },
				async api(path, options = {}) {
					if (options.method === "PATCH") return { ok: true };
					return {
						documents: [],
						related_documents: [file],
						waybills: [waybill],
					};
				},
				async download() {},
			},
		});
		vm.runInContext(app, context);
		vm.runInContext(docs, context);
		vm.runInContext("initAuthenticatedPage = async () => true", context);
		await vm.runInContext("initOrderDocumentsPage()", context);
		const relatedActions = elements.get("order-docs-list").children[1].children[2];
		const relatedFileInfo = elements.get("order-docs-list")
			.children[1].children[1].children[0];
		assert.equal(relatedFileInfo.children.length, 4);
		assert.equal(relatedFileInfo.children[0].textContent, "bill.pdf");
		assert.equal(
			relatedFileInfo.children[1].textContent,
			"order.document.summary: Cotton shipment from Sudan",
		);
		assert.equal(
			relatedFileInfo.children[2].textContent,
			"site.uploaded_at: 2026-11-25",
		);
		const fileActions = relatedFileInfo.children[3];
		assert.equal(fileActions.className, "actions related-file-actions");
		assert.equal(fileActions.children[0].textContent, "order.document.download");
		assert.equal(fileActions.children[1].textContent, "order.document.delete");
		assert.equal(relatedActions.children[0].className, "related-upload-row");
		const waybillEditor = elements.get("order-docs-list")
			.children.at(-1).children[1];
		assert.equal(waybillEditor.className, "waybill-editor");
		assert.equal(waybillEditor.children[0].className, "waybill-caption");
		assert.equal(waybillEditor.children[1].className, "waybill-table");
		const table = waybillEditor.children[1];
		const displayRow = table.children[1].children[0];
		assert.equal(displayRow.children.length, 22);
		assert.equal(displayRow.children[4].textContent, "120000");
		displayRow.children[21].children[0].events.click();
		assert.ok(displayRow.children[2].children[0]);
		assert.equal(displayRow.children[21].children[0].children[0].textContent, "waybill.confirm");
		assert.equal(displayRow.children[21].children[0].children[1].textContent, "waybill.cancel");
		displayRow.children[21].children[0].children[1].events.click();
		assert.equal(displayRow.children[2].textContent, "BL-777");
		assert.equal(displayRow.children[21].children[0].textContent, "waybill.edit");
	});
	vm.runInContext(app, context);
	vm.runInContext(docs, context);
	vm.runInContext("initAuthenticatedPage = async () => true", context);
	await vm.runInContext("initOrderDocumentsPage()", context);
	const list = elements.get("order-docs-list");
	assert.equal(list.children.length, 4);
	assert.equal(list.children[3].children[0].textContent, "order.document.sales_contract");
	assert.equal(list.children[3].children[2].children[0].textContent, "sale.create_contract");
	await list.children[0].children[2].children[0].events.click();
	assert.equal(
		list.children[0].children[1].children[0].children[0].textContent,
		generatedDocuments[0].filename,
	);
	assert.equal(
		list.children[1].children[1].children[0].children[0].textContent,
		generatedDocuments[1].filename,
	);
	await list.children[0].children[2].children[0].events.click();
	await list.children[1].children[2].children[0].events.click();
	assert.deepEqual(downloads, [
		"/api/orders/5/documents/supplier_intermediary_contract/content",
		"/api/orders/5/documents/intermediary_user_contract/content",
	]);
});
