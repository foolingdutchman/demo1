const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const frontend = path.join(__dirname, "..", "frontend");
const app = fs.readFileSync(path.join(frontend, "app.js"), "utf8");
const docs = fs.readFileSync(path.join(frontend, "order_docs.js"), "utf8");
const page = fs.readFileSync(path.join(frontend, "order_docs.html"), "utf8");

function relatedDocumentRow(elements) {
	return elements.get("order-related-docs").children[0];
}

function element() {
	return {
		children: [], events: {}, dataset: {}, textContent: "", className: "", href: "", hidden: false,
		append(...items) { this.children.push(...items); },
		replaceChildren(...items) { this.children = items; },
		addEventListener(name, callback) { this.events[name] = callback; },
		setAttribute() {},
		focus() {},
		remove() { this.removed = true; },
	};
}

test("warehouse transfer selection submits available containers and refreshes", async () => {
	const document = { body: element(), addEventListener() {}, createElement: element };
	const calls = [];
	let refreshes = 0;
	let notice = "";
	const context = vm.createContext({
		document, window: { document, location: {} },
		App: {
			t(key) { return key; },
			setNotice(message) { notice = message; },
			async api(url, options = {}) {
				calls.push({ url, options });
				if (!options.method) return { sales: [
					{ id: 8, buyer_name: "Buyer", waybills: [{ bl_number: "BL/1", quantity: "10", quantity_unit: "MT" }] },
					{ id: 9, waybills: [{ bl_number: "OTHER" }] },
				] };
				return { document_id: 1 };
			},
		},
	});
	vm.runInContext(app, context);
	vm.runInContext(docs, context);
	const waybill = {
		BL_NUMBER: "BL/1", outbound_containers: ["AAA"],
		invoiced_containers: ["BBB", "CCC"],
		warehouse_receipt: { weighing_place: "Warehouse", containers: [
			{ container_number: "AAA" }, { container_number: "BBB" }, { container_number: "CCC" },
		] },
	};
	const wrapper = element();
	context.wrapper = wrapper;
	context.waybill = waybill;
	context.refresh = async () => { refreshes++; };
	vm.runInContext("appendWarehouseReceipt(wrapper, waybill.warehouse_receipt, waybill, 5, refresh, 'next')", context);
	const section = wrapper.children[0];
	const [start, button] = section.children[1].children;
	const headerCell = section.children[3].children[0].children[0].children.at(-2);
	const rows = section.children[3].children[1].children;
	assert.equal(headerCell.hidden, true);
	assert.equal(rows[0].children.at(-2).hidden, true);
	start.events.click();
	assert.equal(headerCell.hidden, false);
	assert.equal(rows[1].children.at(-2).hidden, false);
	assert.equal(rows[0].children.at(-2).children[0].disabled, true);
	assert.equal(button.disabled, true);
	rows[1].children.at(-2).children[0].checked = true;
	rows[1].children.at(-2).children[0].events.change();
	assert.equal(headerCell.children[0].indeterminate, true);
	headerCell.children[0].checked = true;
	headerCell.children[0].events.change();
	assert.equal(rows[0].children.at(-2).children[0].checked, undefined);
	assert.equal(rows[2].children.at(-2).children[0].checked, true);
	await button.events.click();
	assert.equal(button.disabled, true);
	const overlay = document.body.children[0];
	const form = overlay.children[0].children[2];
	const select = form.children[0].children[1];
	assert.equal(select.children.length, 2);
	select.value = "8";
	assert.equal(form.children[1].children[1].value, "Warehouse");
	form.children[2].children[1].value = "2026-12-06";
	await form.events.submit({ preventDefault() {} });
	assert.equal(overlay.removed, true);
	assert.equal(calls[1].url, "/api/orders/5/waybills/BL%2F1/goods-transfers");
	assert.deepEqual(JSON.parse(calls[1].options.body), {
		sale_id: "8", containers: [{ container_number: "BBB" }, { container_number: "CCC" }],
		custodian: "Warehouse", date: "2026-12-06",
	});
	assert.equal(refreshes, 1);
	assert.equal(notice, "transfer.saved");

	waybill.outbound_containers = [];
	waybill.invoiced_containers = ["AAA", "BBB", "CCC"];
	const wrapper2 = element();
	context.wrapper2 = wrapper2;
	vm.runInContext("appendWarehouseReceipt(wrapper2, waybill.warehouse_receipt, waybill, 5, async () => { throw new Error('offline'); }, 'next')", context);
	const wholeSection = wrapper2.children[0];
	const [wholeStart, wholeButton] = wholeSection.children[1].children;
	wholeStart.events.click();
	const all = wholeSection.children[3].children[0].children[0].children.at(-2).children[0];
	all.checked = true;
	all.events.change();
	assert.equal(wholeSection.children[3].children[1].children.every((row) => row.children.at(-2).children[0].checked), true);
	await wholeButton.events.click();
	const wholeOverlay = document.body.children.at(-1);
	const wholeForm = wholeOverlay.children[0].children[2];
	wholeForm.children[0].children[1].value = "8";
	await wholeForm.events.submit({ preventDefault() {} });
	assert.deepEqual(JSON.parse(calls.at(-1).options.body).containers,
		[{ container_number: "AAA" }, { container_number: "BBB" }, { container_number: "CCC" }]);
	assert.equal(wholeOverlay.removed, true);
	assert.match(notice, /transfer\.saved transfer\.refresh_failed offline/);
});

test("sales invoice selection ignores outbound status but excludes invoiced containers", async () => {
	const document = { body: element(), addEventListener() {}, createElement: element };
	const calls = [];
	const downloads = [];
	let refreshes = 0;
	const context = vm.createContext({
		document, window: { document, location: {} },
		App: {
			t(key) { return key; }, setNotice() {},
			async download(url) { downloads.push(url); },
			async api(url, options = {}) {
				calls.push({ url, options });
				return options.method ? {} : { sales: [
					{ id: 8, buyer_name: "Buyer", waybills: [{ bl_number: "BL-1", quantity: "1", quantity_unit: "KG" }] },
				] };
			},
		},
	});
	vm.runInContext(app, context);
	vm.runInContext(docs, context);
	context.wrapper = element();
	context.waybill = {
		BL_NUMBER: "BL-1", outbound_containers: [], invoiced_containers: ["BBB"],
		warehouse_receipt: { containers: [{ container_number: "AAA" }, { container_number: "BBB" }] },
	};
	context.refresh = async () => { refreshes++; };
	vm.runInContext("appendWarehouseReceipt(wrapper, waybill.warehouse_receipt, waybill, 5, refresh, 'next')", context);
	const section = context.wrapper.children[0];
	const actions = section.children[1].children;
	actions[3].events.click();
	assert.equal(actions[0].hidden, true);
	const table = section.children[3];
	const rows = table.children[1].children;
	assert.equal(rows[0].children.at(-1).children[0].disabled, false);
	assert.equal(rows[1].children.at(-1).children[0].disabled, true);
	const all = table.children[0].children[0].children.at(-1).children[0];
	all.checked = true;
	all.events.change();
	await actions[4].events.click();
	const form = document.body.children[0].children[0].children[2];
	form.children[0].children[1].value = "8";
	await form.events.submit({ preventDefault() {} });
	assert.equal(calls[1].url, "/api/orders/5/waybills/BL-1/sale-invoices");
	assert.deepEqual(JSON.parse(calls[1].options.body), {
		sale_id: "8", containers: [{ container_number: "AAA" }],
	});
	assert.equal(refreshes, 1);
	context.list = element();
	context.records = [{
		id: 3, created_at: "today", invoice_no: "INV-1", BL_NUMBER: "BL-1", containers: ["AAA"],
		sale_id: 8, buyer_name: "Buyer", payable_weight_kg: "300", payable_amount: "600.00", currency: "CNY",
	}];
	vm.runInContext("renderSaleInvoiceRecords(list, records, 5, 'next')", context);
	const buttons = context.list.children[0].children[1].children[0].children[8].children;
	await buttons[0].events.click();
	await buttons[1].events.click();
	assert.deepEqual(downloads, ["/api/orders/5/sale-invoices/3/invoice", "/api/orders/5/sale-invoices/3/packing-list"]);
});

test("transfer record deletion reports request and refresh failures distinctly", async () => {
	const document = { addEventListener() {}, createElement: element };
	const container = element();
	const record = {
		created_at: "2026-12-06", BL_NUMBER: "BL-1", containers: ["BOX"],
		sale_id: 8, buyer_name: "Buyer", net_weight_kg: "100", document_id: 77, filename: "notice.pdf",
	};
	let failDelete = true;
	let notice = "";
	let refreshes = 0;
	const context = vm.createContext({
		document, container, record, window: { document, location: {} },
		App: {
			t(key) { return key; },
			async confirm() { return true; },
			setNotice(message) { notice = message; },
			async api() { if (failDelete) throw new Error("delete failed"); },
		},
		refresh() { refreshes++; throw new Error("offline"); },
	});

	vm.runInContext(app, context);
	vm.runInContext("renderTransferRecords(container, [record], 5, 'next', refresh)", context);
	const remove = container.children[0].children[1].children[0].children[6].children[1];
	await remove.events.click();
	assert.equal(notice, "delete failed");
	assert.equal(remove.disabled, false);
	assert.equal(refreshes, 0);
	failDelete = false;
	await remove.events.click();
	assert.equal(remove.disabled, true);
	assert.equal(refreshes, 1);
	assert.equal(notice, "transfer.deleted transfer.refresh_failed offline");
});

test("transfer record approval previews and commits", async () => {
	const container = element();
	const calls = [];
	let confirmation = false;
	const document = { addEventListener() {}, createElement: element };
	const context = vm.createContext({
		document,
		App: {
			t(key) { return key; },
			async confirm() { return confirmation; },
			setNotice() {},
			async api(url, options = {}) {
				calls.push({ url, method: options.method });
				return { approval: {
					receipt_amount: "100.00", transferred_amount: "20.00",
					current_amount: "50.00", currency: "CNY",
				} };
			},
		},
	});
	vm.runInContext(app, context);
	context.container = container;
	context.record = {
		id: 9, document_id: 90, BL_NUMBER: "BL-1", containers: ["BOX1"],
		sale_id: 1, buyer_name: "Buyer", net_weight_kg: "50",
	};
	vm.runInContext(
		"renderTransferRecords(container, [record], 5, 'next', async () => {})",
		context,
	);
	const approve = container.children[0].children[1].children[0].children[6].children[2];
	await approve.events.click();
	assert.equal(calls.length, 1);
	confirmation = true;
	approve.disabled = false;
	await approve.events.click();
	assert.deepEqual(calls.slice(-2), [
		{ url: "/api/orders/5/goods-transfers/9/approve", method: undefined },
		{ url: "/api/orders/5/goods-transfers/9/approve", method: "POST" },
	]);
});

test("invoice deletion confirms and distinguishes request and refresh failures", async () => {
	const document = { addEventListener() {}, createElement: element };
	const container = element();
	const record = {
		id: 77, created_at: "today", invoice_no: "INV-77", BL_NUMBER: "BL-1",
		containers: ["BOX"], sale_id: 8, buyer_name: "Buyer", payable_weight_kg: "300",
		payable_amount: "600.00", currency: "CNY",
	};
	let confirmed = false;
	let failDelete = true;
	let failRefresh = true;
	let notice = "";
	let refreshes = 0;
	const requests = [];
	const context = vm.createContext({
		document, container, record, window: { document, location: {} },
		App: {
			t(key) { return key; },
			async confirm() { return confirmed; },
			setNotice(message) { notice = message; },
			async api(url, options) {
				requests.push({ url, options });
				if (failDelete) throw new Error("delete failed");
			},
		},
		refresh() { refreshes++; if (failRefresh) throw new Error("offline"); },
	});
	vm.runInContext(app, context);
	vm.runInContext("renderSaleInvoiceRecords(container, [record], 5, 'next', refresh)", context);
	const remove = container.children[0].children[1].children[0].children[8].children[2];
	await remove.events.click();
	assert.equal(requests.length, 0);
	assert.equal(remove.disabled, false);
	confirmed = true;
	await remove.events.click();
	assert.equal(notice, "delete failed");
	assert.equal(remove.disabled, false);
	assert.equal(refreshes, 0);
	failDelete = false;
	await remove.events.click();
	assert.equal(requests.at(-1).url, "/api/orders/5/sale-invoices/77");
	assert.equal(requests.at(-1).options.method, "DELETE");
	assert.equal(refreshes, 1);
	assert.equal(notice, "sale_invoice.deleted transfer.refresh_failed offline");
	failRefresh = false;
	vm.runInContext("renderSaleInvoiceRecords(container, [record], 5, 'next', refresh)", context);
	const retryRemove = container.children[0].children[1].children[0].children[8].children[2];
	await retryRemove.events.click();
	assert.equal(refreshes, 2);
	assert.equal(notice, "sale_invoice.deleted");
});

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
	assert.match(page, /order_docs\.js\?v=20261215-obl2/);
	assert.match(page, /id="order-sales-list"[^>]*><\/div>\s*<div[^>]*id="order-related-docs"/);
});

test("pending documents require confirmation to select or create a waybill", async () => {
	const elements = new Map();
	const document = {
		addEventListener() {}, createElement: element,
		getElementById(id) {
			if (!elements.has(id)) elements.set(id, element());
			return elements.get(id);
		},
	};
	const calls = [];
	let confirmed = false;
	const file = {
		id: 42, filename: "origin.pdf", analysis_status: "complete", binding_status: "pending",
		analysis: { category: "certificate_of_origin", fields: { BL_NUMBER: "OCR" } },
	};
	const context = vm.createContext({
		document, window: { document, location: {} }, location: { search: "?id=5" }, URLSearchParams,
		App: {
			t(key) { return key; }, setNotice() {}, async confirm() { return confirmed; },
			async api(url, options = {}) {
				if (options.method === "PATCH") calls.push([url, JSON.parse(options.body)]);
				return { documents: [], related_documents: [file], waybills: [{ BL_NUMBER: "BL/1" }], sales: [] };
			},
		},
	});
	vm.runInContext(app, context);
	vm.runInContext(docs, context);
	vm.runInContext("initAuthenticatedPage = async () => true", context);
	await vm.runInContext("initOrderDocumentsPage()", context);
	const controls = () => relatedDocumentRow(elements).children[1].children[0]
		.children.find(child => child.className.includes("waybill-binding")).children;
	const [select, input, bind] = controls();
	assert.equal(bind.disabled, true);
	select.value = "existing:BL/1";
	select.events.change();
	assert.equal(input.hidden, true);
	await bind.events.click();
	assert.equal(calls.length, 0);
	confirmed = true;
	await bind.events.click();
	const [choice, number, create] = controls();
	choice.value = "create";
	choice.events.change();
	assert.equal(number.value, "OCR");
	number.value = " NEW ";
	number.events.input();
	await create.events.click();
	assert.deepEqual(calls, [
		["/api/orders/5/related-documents/42/waybill", { mode: "existing", BL_NUMBER: "BL/1" }],
		["/api/orders/5/related-documents/42/waybill", { mode: "create", BL_NUMBER: "NEW" }],
	]);
});

test("warehouse receipt details are hidden only in related documents", async () => {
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
	const deletions = [];
	let confirmed = false;
	let confirmMessage = "";
	let hasTransfer = true;
	let salesLoads = 0;
	const receipt = {
		total_net_weight: "50000", weight_unit: "KG",
		containers: [{ container_number: "CONTAINER-1", net_weight: "50000" }],
	};
	const context = vm.createContext({
		document, window: { document, location: { href: "" } },
		location: { search: "?id=5" }, URLSearchParams,
		App: {
			t(key, values = {}) { return key + (values.filename ? `:${values.filename}` : ""); }, setNotice() {},
			async confirm(message) { confirmMessage = message; return confirmed; },
			async download(url) { downloads.push(url); },
			async api(url, options = {}) {
				if (options.method === "DELETE") {
					deletions.push(url);
					hasTransfer = false;
					return { ok: true };
				}
				if (url === "/api/orders/5/sales") { salesLoads++; return { sales: [] }; }
				return {
					documents: [], sales: [], goods_transfers: hasTransfer ? [{
						created_at: "2026-12-06", BL_NUMBER: "BL-1", containers: ["CONTAINER-1"],
						sale_id: 8, buyer_name: "Buyer", net_weight_kg: "50000", document_id: 77, filename: "notice.pdf",
					}] : [],
					related_documents: [{
						id: 42, filename: "warehouse.xlsx", analysis_status: "complete",
						summary: "recognized", analysis: { category: "warehouse_manifest", warehouse_receipt: receipt },
					}],
					waybills: [{ BL_NUMBER: "BL-1", warehouse_receipt: receipt,
						outbound_containers: hasTransfer ? ["CONTAINER-1"] : [],
						invoiced_containers: ["CONTAINER-1"] }],
				};
			},
		},
	});
	vm.runInContext(app, context);
	vm.runInContext(docs, context);
	vm.runInContext("initAuthenticatedPage = async () => true", context);
	await vm.runInContext("initOrderDocumentsPage()", context);
	const list = elements.get("order-docs-list");
	const item = relatedDocumentRow(elements).children[1].children[0];
	assert.equal(item.children[0].textContent, "warehouse.xlsx");
	assert.match(item.children[1].textContent, /recognized/);
	assert.equal(item.children.some((child) => child.className === "warehouse-receipt"), false);
	const actions = item.children.at(-1);
	assert.equal(actions.children.length, 2);
	await actions.children[0].events.click();
	assert.deepEqual(downloads, ["/api/orders/5/related-documents/42/content"]);
	const transferRow = elements.get("order-transfer-list").children[0].children[1].children[0];
	assert.equal(transferRow.children[2].textContent, "CONTAINER-1");
	await transferRow.children[6].children[0].events.click();
	assert.deepEqual(downloads, ["/api/orders/5/related-documents/42/content", "/api/orders/5/related-documents/77/content"]);
	const waybill = list.children.at(-1).children[1];
	assert.ok(waybill.children.some((child) => child.className === "warehouse-receipt"));
	const remove = transferRow.children[6].children[1];
	await remove.events.click();
	assert.equal(confirmMessage, "transfer.confirm_delete:notice.pdf");
	assert.deepEqual(deletions, []);
	assert.equal(remove.disabled, false);
	const priorSalesLoads = salesLoads;
	confirmed = true;
	await remove.events.click();
	assert.deepEqual(deletions, ["/api/orders/5/related-documents/77"]);
	assert.equal(elements.get("order-transfer-list").textContent, "transfer.empty");
	assert.equal(salesLoads, priorSalesLoads + 1);
	const refreshedReceipt = list.children.at(-1).children[1].children.find((child) => child.className === "warehouse-receipt");
	assert.equal(refreshedReceipt.children[1].children[0].disabled, false);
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
	const relatedRow = relatedDocumentRow(elements);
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
							analysis: { red_certificate_status: "ambiguous", phyto_parser: {
								template: "sudan_phyto_v1", conflicting_fields: ["BL_NUMBER"],
								raw_ocr_by_region: { manifest: "BL.NO:PSN0116984" },
							} } },
						{ id: 2, filename: "bill.pdf", analysis_status: "complete",
							category: "bill_of_lading", analysis: { obl_parser: {
								conflicting_fields: ["BL_NUMBER"], raw_ocr_by_region: { vessel: "FOLK YANBU" },
							} } },
						{ id: 3, filename: "totals.pdf", analysis_status: "complete",
							category: "bill_of_lading", analysis: { obl_parser: {
								withheld_fields: ["PACK_NUMBER"], package_candidates: ["2063 BAGS", "2400 BAGS"],
							} } },
						{ id: 4, filename: "continued.pdf", analysis_status: "complete",
							category: "bill_of_lading", analysis: { obl_parser: {
								withheld_fields: ["GROSS_WEIGHT"],
							} } },
					],
				};
			},
		},
	});
	vm.runInContext(app, context);
	vm.runInContext(docs, context);
	vm.runInContext("initAuthenticatedPage = async () => true", context);
	await vm.runInContext("initOrderDocumentsPage()", context);
	const items = relatedDocumentRow(elements).children[1].children;
	assert.equal(items[0].children[0].textContent, "plant.pdf");
	assert.equal(items[0].children[3].textContent, "order.document.phytosanitary_uploaded");
	assert.equal(items[0].children[4].textContent, "order.document.red_certificate_ambiguous");
	assert.equal(items[0].children[5].textContent, "order.document.phyto_conflict");
	const review = items[0].children.at(-1).children[0];
	assert.equal(review.textContent, "order.document.phyto_review");
	review.events.click();
	const dialog = document.body.children.at(-1).children[0];
	const details = dialog.children.find(child => child.textContent === "order.document.phyto_fields");
	assert.equal(JSON.parse(details.children[0].value).raw_ocr_by_region.manifest, "BL.NO:PSN0116984");
	dialog.children.at(-1).children[0].events.click();
	assert.equal(items[1].children.at(-2).textContent, "order.document.obl_conflict");
	assert.equal(items[2].children.at(-2).textContent, "order.document.obl_packages_conflict");
	assert.equal(items[3].children.at(-2).textContent, "order.document.obl_continued");
	const billReview = items[1].children.at(-1).children[0];
	assert.equal(billReview.textContent, "order.document.obl_review");
	billReview.events.click();
	const billDialog = document.body.children.at(-1).children[0];
	const billDetails = billDialog.children.find(child => child.textContent === "order.document.obl_fields");
	assert.equal(JSON.parse(billDetails.children[0].value).raw_ocr_by_region.vessel, "FOLK YANBU");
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
	const salesRow = elements.get("order-docs-list").children[1];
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
	assert.equal(relatedDocumentRow(elements).children[1]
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
	assert.equal(relatedDocumentRow(elements).children[1]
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
						analysis: {
							document_ai: {
								classification: { category: "certificate_of_origin", confidence: .9 },
								layout: { pages: [{ page: 1, blocks: [{}, {}], tables: [], visual_regions: [] }] },
								ocr: { average_confidence: .91 }, semantic: { fields: {} },
							},
							suggested_fields: { BL_NUMBER: "BL-12345" }, coo_parser: {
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
	const related = relatedDocumentRow(elements);
	assert.equal(related.children[1].children[0].children[3].textContent, "order.document.coo_review_warning");
	const button = related.children[1].children[0].children.at(-1).children[0];
	assert.equal(button.textContent, "order.document.coo_review");
	button.events.click();
	const dialog = document.body.children[0].children[0];
	assert.equal(dialog.children[3].children[0].value, "BL-12345");
	assert.equal(dialog.children[3].children[0].readOnly, true);
	assert.match(dialog.children[4].children[0].value, /certificate_of_origin/);
	assert.match(dialog.children[4].children[0].value, /0.91/);
	assert.match(dialog.children[5].children[0].value, /COO-123/);
	assert.match(dialog.children[5].children[0].value, /BL_NUMBER/);
	assert.doesNotMatch(dialog.children[5].children[0].value, /ocr_items_by_region/);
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
	const input = relatedDocumentRow(elements).children[2].children[0].children[0];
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
	const failedInfo = relatedDocumentRow(elements).children[1].children[1];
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
	const retryButton = () => relatedDocumentRow(elements)
		.children[1].children[0].children.at(-1).children[0];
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
	const retry = relatedDocumentRow(elements)
		.children[1].children[1].children.at(-1).children[0];
	await retry.events.click();
	resolveOldPoll({ documents: [], related_documents: [pending, failed], waybills: [] });
	await oldPoll;
	const row = relatedDocumentRow(elements)
		.children[1].children[1].children.at(-1);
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
	assert.equal(list.children.length, 2);
	assert.equal(list.children[0].children[2].children[0].textContent, "order.contract");
	assert.equal(
		relatedDocumentRow(elements).children[2].children[0].children[1].textContent,
		"order.document.upload",
	);
	assert.equal(list.children[1].children[0].textContent, "order.document.sales_contract");
	assert.equal(list.children[1].children[1].children[0].textContent, "order.document.empty");
	assert.equal(list.children[1].children[2].children[0].textContent, "sale.create_contract");
	list.children[1].children[2].children[0].events.click();
	assert.equal(window.location.href, "new_sale.html?id=5");
	await list.children[0].children[2].children[0].events.click();
	assert.equal(calls[2].options.method, "POST");
	assert.equal(
		list.children[0].children[1].children[0].children[0].textContent,
		"purchase-contract-5.pdf",
	);
	assert.equal(list.children.length, 2);
	assert.equal(list.children[1].children[1].children[0].textContent, "order.document.empty");
	assert.equal(list.children[1].children[2].children[0].textContent, "sale.create_contract");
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

	await test("related documents and waybill deletion refresh the order and sales", async () => {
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
		const relatedActions = relatedDocumentRow(elements).children[2];
		const relatedFileInfo = relatedDocumentRow(elements).children[1].children[0];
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
		const remove = displayRow.children[21].children.at(-1);
		assert.equal(remove.textContent, "waybill.delete");
		const calls = [];
		context.App.api = async (url, options = {}) => {
			calls.push([url, options.method]);
			return { documents: [], sales: [] };
		};
		await remove.events.click();
		assert.equal(calls.length, 0);
		context.App.confirm = async () => true;
		await remove.events.click();
		assert.deepEqual(calls, [
			["/api/orders/5/waybills/BL-777", "DELETE"],
			["/api/orders/5/documents", undefined],
			["/api/orders/5/sales", undefined],
		]);
	});
	vm.runInContext(app, context);
	vm.runInContext(docs, context);
	vm.runInContext("initAuthenticatedPage = async () => true", context);
	await vm.runInContext("initOrderDocumentsPage()", context);
	const list = elements.get("order-docs-list");
	assert.equal(list.children.length, 3);
	assert.equal(list.children[2].children[0].textContent, "order.document.sales_contract");
	assert.equal(list.children[2].children[2].children[0].textContent, "sale.create_contract");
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
