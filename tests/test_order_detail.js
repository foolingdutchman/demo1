const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const frontend = path.join(__dirname, "..", "frontend");
const app = fs.readFileSync(path.join(frontend, "app.js"), "utf8");
const order = fs.readFileSync(path.join(frontend, "order.js"), "utf8");
const detail = fs.readFileSync(path.join(frontend, "order_detail.js"), "utf8");
const progress = {
	shipment_percent: 125, documents_percent: 33.3333, warehouse_percent: 75.5, sales_percent: 50,
	outbound_percent: 62.5, missing_waybill_weights: 1, uncounted_documents: 1,
	invalid_warehouse_weights: 0, invalid_sales: 0, invalid_outbound_receipts: 0, invalid_outbound_transfers: 0,
};

test("order detail renders snapshots, edits fields and confirms deletion", async () => {
	function element() {
		return {
			children: [], events: {}, textContent: "", value: "", hidden: false,
			style: {}, attributes: {},
			setAttribute(key, value) { this.attributes[key] = value; },
			append(...items) { this.children.push(...items); },
			replaceChildren(...items) { this.children = items; },
			addEventListener(name, callback) { this.events[name] = callback; },
			focus() {},
		};
	}
	const elements = new Map();
	const document = {
		body: element(),
		documentElement: { lang: "en" },
		addEventListener() {},
		createElement(tag) { return { ...element(), tagName: tag.toUpperCase() }; },
		getElementById(id) {
			if (!elements.has(id)) elements.set(id, element());
			return elements.get(id);
		},
	};
	let confirmed = false;
	const loadedProgress = { ...progress };
	const window = { location: { href: "" }, addEventListener() {}, removeEventListener() {} };
	const saved = {
		id: 5, source_quotation_product: "cotton", created_at: "2026-11-23 01:02:03",
		delivery_date: "2026-12-10", package_unit: "BALES",
		total_amount_usd: 1000,
		quotation_date: "2026-11-23", source_quotation_id: 4, batch_number: "<script>",
		quantity_tons: 120, supplier_price_usd_per_ton: 1102.31, supplier_quote_basis: "FOB",
		supplier_id: 3, supplier_short_name: "SUD",
		intermediary_id: 4, intermediary_short_name: "BROKER",
		benchmark_source: "manual", pricing_inputs: {
			quantity_tons: "100", supplier_quote_usd_per_ton: "1102.31",
			buyer_bid_vat_inclusive: "false", fx_cny_per_usd: "6.7",
		},
		pricing_result: {
			max_target_cif_usd_per_ton: 1200, break_even_cif_usd_per_ton: 1300,
			supplier_evaluation: { cif_usd_per_ton: 1200, profit_cny_per_ton: 400 },
			scenarios: { fx: [{ fx_cny_per_usd: 6.7 }] },
		},
		sales_profit: {
			sold_quantity_tons: 25, remaining_quantity_tons: 75,
			sold_profit_cny: 10000, remaining_profit_cny: 30000,
			total_profit_cny: 40000, latest_sale_id: 9, quantity_source: "waybills",
		},
	};
	const calls = [];
	const waybills = [
		{ BL_NUMBER: "<script>", BL_NET_WEIGHT: 0, WEIGHT_UNIT: "KG", ARRIVAL_DATE: "2026-12-01" },
		{ BL_NUMBER: "BL-2", product: "cotton", origin: "Sudan", BL_NET_WEIGHT: 5, WEIGHT_UNIT: "MT",
			outbound_containers: ["AAA"], invoiced_containers: ["AAA", "BBB"],
			warehouse_receipt: { containers: [
				{ container_number: "AAA", purchase_amount: { amount: "1100.00", currency: "USD" } },
				{ container_number: "BBB", purchase_amount: { error: "invalid_weight" } },
			] } },
	];
	const sales = [
		{ id: 8, seller_name: "Seller", buyer_name: "<img onerror=alert(1)>", currency: "USD",
			unit_price: "2.50", price_unit: "LB", quantity: "100", quantity_unit: "KG", price_term: "CIF",
			total_amount: "551.16", delivery_date: "2026-12-20",
			waybills: [{ bl_number: "BL-2", quantity: "100", quantity_unit: "KG" }] },
		{ id: 9, seller_name: "Other", currency: "CNY", price_unit: "MT", quantity: 0, quantity_unit: "MT" },
	];
	let notice = "";
	const downloads = [];
	let hasTransfer = true;
	let failProfitSave = false;
	let resolveOrder;
	let deferOrderResponse = true;
	const context = vm.createContext({
		document, window, location: { search: "?id=5" }, URLSearchParams, Intl,
		FormData: class { append() {} },
		App: {
			async confirm() { return confirmed; },
			t(key, values = {}) { return key + (values.id || ""); },
			setNotice(message) { notice = message; },
			async download(url) { downloads.push(url); },
			async api(url, options = {}) {
				if (url === "/api/suppliers") {
					return { suppliers: [
						{ id: 3, short_name: "SUD", company_name: "Supplier" },
						{ id: 4, short_name: "BROKER", company_name: "Broker" },
					] };
				}
				calls.push({ url, options });
				if (url === "/api/orders/5/payments") {
					if (options.method === "POST") return { upload: { id: 20 } };
					return { payments: [
						{ amount: "670", currency: "CNY", exchange_rate: 6.7 },
						{ amount: "100", currency: "USD", exchange_rate: 1 },
						{ amount: "900", currency: "EUR", exchange_rate: null },
					], uploads: [{ id: 19, analysis_status: "failed" }, {
						id: 20, analysis_status: "complete",
						analysis: {
							receipt_date: "2026-12-12", amount: "670",
							currency: "CNY", payer: "Buyer", payee: "Supplier",
						},
					}] };
				}
				if (url === "/api/orders/5/related-documents/42" && options.method === "DELETE") {
					hasTransfer = false;
					loadedProgress.outbound_percent = 0;
					waybills[1].outbound_containers = [];
					sales[0].delivered_weight_kg = "0";
					return { ok: true };
				}
				if (url === "/api/orders/5/documents") return { waybills, goods_transfers: hasTransfer ? [{
					created_at: "2026-12-06", BL_NUMBER: "BL-2", containers: ["AAA"],
					sale_id: 8, buyer_name: "Buyer", net_weight_kg: "100", document_id: 42, filename: "notice.pdf",
				}] : [] };
				if (url === "/api/orders/5/sales") return { sales };
				if (url === "/api/orders/5/sales-profit-inputs") {
					if (failProfitSave) throw new Error("profit save failed");
					saved.sales_profit_inputs = JSON.parse(options.body);
					saved.sales_profit.total_profit_cny = 42000;
					return { ok: true };
				}
				assert.equal(url, "/api/orders/5");
				if (options.method === "PATCH") {
					const payload = JSON.parse(options.body);
					saved.batch_number = payload.quotation_batch_number;
					saved.delivery_date = payload.delivery_date;
					saved.package_unit = payload.package_unit;
					return { ok: true };
				}
				if (options.method === "DELETE") return { ok: true };
				if (deferOrderResponse) {
					return new Promise((resolve) => { resolveOrder = resolve; });
				}
				return { order: saved, progress: loadedProgress };
			},
		},
	});
	vm.runInContext(app, context);
	vm.runInContext(order, context);
	vm.runInContext(detail, context);
	vm.runInContext("initAuthenticatedPage = async () => true", context);
	const initializing = vm.runInContext("initOrderDetailPage()", context);
	await new Promise((resolve) => setImmediate(resolve));
	const paymentUploadButton = elements.get("order-payment-upload");
	const paymentFileInput = elements.get("order-payment-file");
	let filePickerOpened = false;
	paymentFileInput.click = () => { filePickerOpened = true; };
	paymentUploadButton.onclick();
	assert.equal(filePickerOpened, true);
	deferOrderResponse = false;
	resolveOrder({ order: saved, progress: loadedProgress });
	await initializing;
	const waybillRows = elements.get("order-waybill-table").children[0].children[0].children[1].children;
	assert.equal(waybillRows.length, 2);
	assert.equal(waybillRows[0].children[0].textContent, "<script>");
	assert.equal(waybillRows[0].children[0].children.length, 0);
	assert.equal(waybillRows[0].children[1].textContent, "—");
	assert.equal(waybillRows[0].children[3].textContent, "0");
	assert.equal(waybillRows[0].children[5].textContent, "KG");
	assert.equal(waybillRows[1].children[0].textContent, "BL-2");
	const receipt = elements.get("order-waybill-table").children[1];
	assert.equal(receipt.children[1].children[0].disabled, false);
	assert.equal(elements.get("order-payment-list").children[0].tagName, "TABLE");
	const receiptRows = receipt.children[3].children[1].children;
	assert.equal(receipt.children[3].children[0].children[0].children[7].textContent, "warehouse_receipt.payable_amount");
	assert.equal(receiptRows[0].children[7].textContent, "1100.00 USD");
	assert.equal(receiptRows[1].children[7].textContent, "warehouse_receipt.amount_invalid_weight");
	assert.equal(receipt.children[3].children[0].children[0].children[8].textContent, "warehouse_receipt.outbound_status");
	assert.equal(receiptRows[0].children[8].textContent, "transfer.outbound");
	assert.equal(receiptRows[1].children[8].textContent, "transfer.not_outbound");
	receipt.children[1].children[0].events.click();
	assert.equal(receiptRows[0].children.at(-2).children[0].disabled, true);
	assert.equal(receiptRows[1].children.at(-2).children[0].disabled, false);
	const transferRow = elements.get("order-transfer-list").children[0].children[1].children[0];
	assert.equal(transferRow.children[2].textContent, "AAA");
	await transferRow.children[6].children[0].events.click();
	assert.deepEqual(downloads, ["/api/orders/5/related-documents/42/content"]);
	const saleRows = elements.get("order-sales-table").children[0].children[0].children[1].children;
	assert.equal(saleRows.length, 2);
	assert.equal(saleRows[0].children[3].textContent, "<img onerror=alert(1)>");
	assert.equal(saleRows[0].children[3].children.length, 0);
	assert.equal(saleRows[0].children[6].textContent, "2.50 USD/LB");
	assert.equal(saleRows[0].children[7].textContent, "100 KG");
	assert.equal(saleRows[0].children[8].textContent, "551.16 USD");
	assert.equal(saleRows[0].children[11].textContent, "BL-2: 100 KG");
	assert.equal(saleRows[1].children[7].textContent, "0 MT");
	const progressView = elements.get("order-progress");
	const rings = progressView.children[1].children;
	assert.equal(rings[0].children[0].children[0].textContent, "125%");
	assert.match(rings[0].children[0].style.background, /100%/);
	assert.equal(rings[0].children[0].attributes["aria-label"], "order.progress_shipment: 125%");
	assert.equal(rings[1].children[0].children[0].textContent, "20%");
	assert.equal(rings[1].children[0].attributes["aria-label"], "order.progress_payment: 20%");
	assert.equal(rings[2].children[0].children[0].textContent, "33.3%");
	assert.equal(rings[3].children[0].children[0].textContent, "75.5%");
	assert.equal(rings[3].children[0].attributes["aria-label"], "order.progress_warehouse: 75.5%");
	assert.equal(rings[4].children[0].children[0].textContent, "50%");
	assert.equal(rings[5].children[0].children[0].textContent, "62.5%");
	assert.equal(rings[5].children[0].attributes["aria-label"], "order.progress_outbound: 62.5%");
	assert.equal(progressView.children[2].textContent, "order.progress_missing_weights");
	assert.equal(progressView.children[3].textContent, "order.progress_uncounted_documents");
	assert.equal(document.body.children.length, 0);
	paymentFileInput.files = [{ name: "payment.pdf" }];
	await paymentFileInput.onchange();
	assert.equal(paymentFileInput.value, "");
	const reviewForm = document.body.children[0].children[0].children[1];
	const reviewField = (name) => reviewForm.children.find(
		(field) => field.children[1]?.name === name,
	).children[1];
	const exchangeRate = reviewField("exchange_rate");
	assert.equal(exchangeRate.value, "6.7");
	const currency = reviewField("currency");
	currency.value = "EUR";
	currency.events.change();
	assert.equal(exchangeRate.value, "");
	assert.equal(exchangeRate.readOnly, false);
	const content = elements.get("order-detail-content");
	const quoteFields = content.children[2].children;
	const extraQuote = content.children[3];
	const extraFields = extraQuote.children[1].children;
	const find = (fields, name) =>
		fields.find((field) => field.children[0].textContent === name).children[1];
	assert.equal(quoteFields.length, 8);
	assert.equal(find(quoteFields, "order.created_at").textContent, "2026-11-23 01:02:03");
	assert.equal(find(quoteFields, "supplier.select").textContent, "SUD");
	assert.equal(find(quoteFields, "supplier.intermediary_select").textContent, "BROKER");
	assert.equal(find(quoteFields, "order.supplier_price").textContent, "50");
	assert.equal(find(quoteFields, "order.purchase_quantity").textContent, "120");
	assert.equal(find(quoteFields, "market.sudan_quote_basis_label").textContent, "market.sudan_fob_basis");
	assert.equal(find(quoteFields, "market.cotton_column.quotation_date").textContent, "2026-11-23");
	assert.equal(find(quoteFields, "order.delivery_date").textContent, "2026-12-10");
	assert.equal(extraQuote.tagName, "DETAILS");
	assert.ok(!extraQuote.open);
	assert.equal(extraQuote.children[0].textContent, "order.more_quote_details");
	assert.equal(find(extraFields, "market.cotton_column.batch_number").textContent, "<script>");
	assert.equal(find(extraFields, "order.package_unit").textContent, "BALES");
	assert.equal(find(extraFields, "order.source_quotation").textContent, "4");
	assert.ok(!extraFields.some((field) => field.children[0].textContent === "market.cotton_column.quotation_date"));
	const profitFields = content.children[7].children;
	assert.equal(find(profitFields, "order.sales_profit_quantity_source").textContent,
		"order.sales_profit_source_waybills");
	assert.equal(find(profitFields, "order.sales_profit_sold").textContent, "10,000 CNY");
	assert.equal(find(profitFields, "order.sales_profit_remaining").textContent, "30,000 CNY");
	assert.equal(find(profitFields, "order.sales_profit_total").textContent, "40,000 CNY");
	assert.equal(find(profitFields, "order.sales_profit_latest_sale").textContent, "9");
	const settings = content.children[8];
	assert.equal(find(settings.children[1].children, "market.sudan_fx_label").textContent, "6.7");
	const saleParameters = settings.children[5].children[0].children[0].children[1].children;
	assert.equal(saleParameters[0].children[1].textContent, "CIF");
	assert.equal(saleParameters[0].children[2].textContent, "2.50 USD/LB");
	const editProfit = settings.children[3];
	editProfit.children[0].events.click();
	const profitForm = editProfit.children[0];
	assert.equal(profitForm.children[0].children.length, 13);
	const profitFx = find(profitForm.children[0].children, "market.sudan_fx_label");
	profitFx.value = "7.1";
	failProfitSave = true;
	await profitForm.events.submit({ preventDefault() {} });
	assert.equal(notice, "profit save failed");
	assert.equal(profitFx.value, "7.1");
	assert.equal(profitForm.children[1].children[0].disabled, false);
	failProfitSave = false;
	await profitForm.events.submit({ preventDefault() {} });
	const profitCall = calls.find((call) => call.url === "/api/orders/5/sales-profit-inputs");
	const profitPayload = JSON.parse(profitCall.options.body);
	assert.equal(profitPayload.fx_cny_per_usd, "7.1");
	assert.equal(profitPayload.supplier_quote_usd_per_ton, undefined);
	assert.equal(profitPayload.quantity_tons, undefined);
	assert.equal(find(content.children[8].children[1].children, "market.sudan_fx_label").textContent, "7.1");
	assert.equal(find(content.children[7].children, "order.sales_profit_total").textContent, "42,000 CNY");
	assert.equal(elements.get("order-detail-status").textContent, "order.sales_profit_saved");
	assert.match(content.children[10].children[1].textContent, /"fx_cny_per_usd": 6.7/);
	elements.get("order-documents").events.click();
	assert.equal(window.location.href, "order_docs.html?id=5");
	elements.get("order-new-sale").events.click();
	assert.equal(window.location.href, "new_sale.html?id=5");
	elements.get("order-edit").events.click();
	const groups = elements.get("order-edit-fields").children;
	const quoteInputs = groups[1].children;
	const pricingInputs = groups[3].children;
	assert.equal(pricingInputs.length, 3);
	assert.equal(find(quoteInputs, "order.delivery_date").required, true);
	const packageUnit = find(quoteInputs, "order.package_unit");
	assert.equal(packageUnit.value, "BALES");
	assert.deepEqual(packageUnit.children.map((option) => option.value),
		["BALES", "BAGS", "PACKAGES", "PALLETS", "CASES", "CARTONS"]);
	packageUnit.value = "CARTONS";
	assert.equal(find(quoteInputs, "market.cotton_column.quotation_date").required, true);
	assert.equal(find(quoteInputs, "supplier.select").value, "3");
	assert.equal(find(quoteInputs, "supplier.intermediary_select").value, "4");
	find(quoteInputs, "order.delivery_date").value = "2026-12-10";
	find(quoteInputs, "market.cotton_column.batch_number").value = "edited";
	find(pricingInputs, "order.price_required").value = "50";
	loadedProgress.shipment_percent = null;
	loadedProgress.warehouse_percent = null;
	loadedProgress.sales_percent = null;
	loadedProgress.outbound_percent = 125;
	loadedProgress.invalid_outbound_receipts = 1;
	loadedProgress.invalid_outbound_transfers = 1;
	waybills.push({ BL_NUMBER: "BL-3" });
	sales.push({ id: 10 });
	saved.sales_profit = { error: "invalid_weight" };
	await elements.get("order-edit-form").events.submit({ preventDefault() {} });
	assert.equal(find(content.children[7].children, "order.sales_profit_status").textContent,
		"order.sales_profit_error_invalid_weight");
	assert.equal(elements.get("order-waybill-table").children[0].children[0].children[1].children.length, 3);
	assert.equal(elements.get("order-sales-table").children[0].children[0].children[1].children.length, 3);
	const payload = JSON.parse(calls.find((call) => call.url === "/api/orders/5" && call.options.method === "PATCH").options.body);
	assert.equal(payload.delivery_date, "2026-12-10");
	assert.equal(payload.package_unit, "CARTONS");
	assert.equal(payload.product, "cotton");
	assert.equal(payload.supplier_id, "3");
	assert.equal(payload.intermediary_id, "4");
	assert.equal(payload.quotation_batch_number, "edited");
	assert.ok(Math.abs(Number(payload.pricing_supplier_quote_usd_per_ton) - 1102.31) < 1e-8);
	assert.equal(elements.get("order-detail-status").textContent, "order.updated");
	assert.equal(elements.get("order-edit-form").hidden, true);
	assert.equal(progressView.children[1].children[0].children[0].children[0].textContent, "—");
	assert.equal(progressView.children[4].textContent, "order.progress_invalid_quantity");
	const outboundRing = progressView.children[1].children[5].children[0];
	assert.equal(outboundRing.children[0].textContent, "125%");
	assert.match(outboundRing.style.background, /100%/);
	assert.equal(progressView.children[5].textContent, "order.progress_invalid_outbound_receipts");
	assert.equal(progressView.children[6].textContent, "order.progress_invalid_outbound_transfers");
	assert.equal(find(content.children[3].children[1].children, "market.cotton_column.batch_number").textContent, "edited");
	assert.equal(find(content.children[3].children[1].children, "order.package_unit").textContent, "CARTONS");
	const deleteButton = elements.get("order-delete");
	await deleteButton.events.click();
	assert.equal(calls.filter((call) => call.options.method === "DELETE").length, 0);
	confirmed = true;
	await deleteButton.events.click();
	assert.equal(calls.filter((call) => call.options.method === "DELETE").length, 1);
	assert.equal(window.location.href, "order.html");
	assert.equal(notice, "");
	const currentTransfer = elements.get("order-transfer-list").children[0].children[1].children[0];
	const previousSalesLoads = calls.filter((call) => call.url === "/api/orders/5/sales").length;
	await currentTransfer.children[6].children[1].events.click();
	assert.equal(calls.at(-4).url, "/api/orders/5/related-documents/42");
	assert.equal(calls.at(-4).options.method, "DELETE");
	assert.equal(calls.filter((call) => call.url === "/api/orders/5/sales").length, previousSalesLoads + 1);
	assert.equal(elements.get("order-transfer-list").textContent, "transfer.empty");
	assert.equal(elements.get("order-waybill-table").children[1].children[3]
		.children[1].children[0].children[8].textContent, "transfer.not_outbound");
	assert.equal(elements.get("order-waybill-table").children[1].children[1].children[0].disabled, false);
	assert.equal(elements.get("order-sales-table").children[0].children[0].children[1].children[0].children[12].textContent, "0");
	assert.equal(progressView.children[1].children[5].children[0].children[0].textContent, "0%");
	assert.equal(notice, "transfer.deleted");
});

test("purchase estimates can be edited, confirmed and saved without losing quotation fields", async () => {
	function element(tag) {
		return {
			tagName: tag?.toUpperCase(), children: [], events: {}, textContent: "", value: "", hidden: false,
			style: {}, setAttribute() {},
			append(...items) { this.children.push(...items); },
			replaceChildren(...items) { this.children = items; },
			addEventListener(name, callback) { this.events[name] = callback; },
		};
	}
	const elements = new Map();
	const document = {
		documentElement: { lang: "en" },
		addEventListener() {},
		createElement: element,
		getElementById(id) {
			if (!elements.has(id)) elements.set(id, element());
			return elements.get(id);
		},
	};
	const saved = {
		id: 5, source_quotation_product: "cotton", benchmark_source: "manual",
		supplier_id: 3, intermediary_id: 4, delivery_date: "2026-12-10", package_unit: "BALES",
		quotation_date: "2026-11-23", batch_number: "batch-1", net_weight_tons: 100,
		source_filename: "source.xlsx", source_sheet_name: "cotton",
		pricing_inputs: {
			quantity_tons: "100", supplier_quote_usd_per_ton: "1102.31",
			supplier_quote_basis: "CIF", fx_cny_per_usd: "6.7",
		},
		pricing_result: {
			max_target_cif_usd_per_ton: 1200, break_even_cif_usd_per_ton: 1300,
			supplier_evaluation: { cif_usd_per_ton: 1200, profit_cny_per_ton: 400 },
		},
	};
	let confirmed = false;
	let fail = false;
	let notice = "";
	let payload;
	let patches = 0;
	const context = vm.createContext({
		document, window: { location: { href: "" } }, location: { search: "?id=5" },
		URLSearchParams, Intl,
		App: {
			t(key) { return key; },
			setNotice(message) { notice = message; },
			async confirm(message) {
				assert.equal(message, "order.confirm_recalculate");
				return confirmed;
			},
			async api(url, options = {}) {
				if (url === "/api/suppliers") return { suppliers: [] };
				if (url === "/api/orders/5/documents") return { waybills: [] };
				if (url === "/api/orders/5/sales") return { sales: [] };
				if (options.method === "PATCH") {
					patches++;
					payload = JSON.parse(options.body);
					if (fail) throw new Error("save failed");
					saved.pricing_inputs = Object.fromEntries(
						Object.entries(payload).filter(([key]) => key.startsWith("pricing_"))
							.map(([key, value]) => [key.slice(8), value]),
					);
					saved.pricing_result.max_target_cif_usd_per_ton = 1500;
					return { ok: true, purchase_contract_deleted: true };
				}
				return { order: saved, progress };
			},
		},
	});
	vm.runInContext(app, context);
	vm.runInContext(order, context);
	vm.runInContext(detail, context);
	vm.runInContext("initAuthenticatedPage = async () => true", context);
	await vm.runInContext("initOrderDetailPage()", context);
	const content = elements.get("order-detail-content");
	const details = content.children[6];
	assert.equal(details.tagName, "DETAILS");
	assert.ok(!details.open);
	assert.equal(details.children[0].textContent, "order.pricing_details");
	assert.equal(content.children[4].textContent, "order.snapshot_result");
	const body = details.children[1];
	body.children[1].events.click();
	let form = body.children[0];
	const find = (name) => form.children[0].children.find(
		(field) => field.children[0].textContent === name,
	).children[1];
	assert.equal(form.children[0].children.length, 22);
	assert.equal(find("market.sudan_fx_label").value, "6.7");
	find("market.sudan_fx_label").value = "7.1";
	find("order.price_required").value = "55";
	await form.events.submit({ preventDefault() {} });
	assert.equal(patches, 0);
	assert.equal(find("market.sudan_fx_label").value, "7.1");
	confirmed = true;
	fail = true;
	await form.events.submit({ preventDefault() {} });
	assert.equal(notice, "save failed");
	assert.equal(find("market.sudan_fx_label").value, "7.1");
	assert.equal(form.children[1].children[0].disabled, false);
	fail = false;
	await form.events.submit({ preventDefault() {} });
	assert.equal(payload.quotation_net_weight_tons, "100");
	assert.equal(payload.quotation_source_filename, "source.xlsx");
	assert.equal(payload.delivery_date, "2026-12-10");
	assert.equal(payload.supplier_id, "3");
	assert.equal(payload.intermediary_id, "4");
	assert.equal(payload.pricing_fx_cny_per_usd, "7.1");
	assert.ok(Math.abs(Number(payload.pricing_supplier_quote_usd_per_ton) - 1212.541) < 1e-8);
	assert.equal(elements.get("order-detail-status").textContent, "order.updated_contract_deleted");
	assert.equal(content.children[5].children[0].children[1].textContent, "1,500 USD/t");
	const updatedBody = content.children[6].children[1];
	updatedBody.children[1].events.click();
	form = updatedBody.children[0];
	assert.equal(find("market.sudan_fx_label").value, "7.1");
	form.children[1].children[1].events.click();
	assert.equal(updatedBody.children[1].textContent, "order.recalculate");
});

test("saving an unchanged sparse order uses complete pricing defaults", async () => {
	function element() {
		return {
			children: [], events: {}, textContent: "", value: "", hidden: false,
			style: {}, setAttribute() {},
			append(...items) { this.children.push(...items); },
			replaceChildren(...items) { this.children = items; },
			addEventListener(name, callback) { this.events[name] = callback; },
			focus() {},
		};
	}
	const elements = new Map();
	const document = {
		documentElement: { lang: "en" },
		addEventListener() {},
		createElement: element,
		getElementById(id) {
			if (!elements.has(id)) elements.set(id, element());
			return elements.get(id);
		},
	};
	const orderData = {
		id: 7, source_quotation_product: "cotton",
		created_at: "2026-11-23 01:02:03", delivery_date: "2026-12-10",
		quotation_date: "2026-11-23", batch_number: "001",
		benchmark_source: "manual",
		pricing_inputs: {
			quantity_tons: "100",
			supplier_quote_usd_per_ton: "1102.31",
		},
		supplier_id: 3,
		intermediary_id: 4,
		pricing_result: {
			max_target_cif_usd_per_ton: 1200,
			break_even_cif_usd_per_ton: 1200,
			supplier_evaluation: {
				cif_usd_per_ton: 1200,
				profit_cny_per_ton: 0,
			},
		},
	};
	const context = vm.createContext({
		document,
		window: { location: { href: "" } },
		location: { search: "?id=7" },
		URLSearchParams,
		Intl,
		App: {
			t(key) { return key; },
			setNotice() {},
			async api(url, options = {}) {
				if (url === "/api/suppliers") {
					return { suppliers: [
						{ id: 3, short_name: "SUD", company_name: "Supplier" },
						{ id: 4, short_name: "BROKER", company_name: "Broker" },
					] };
				}
				if (url === "/api/orders/7/documents") return { waybills: [] };
				if (url === "/api/orders/7/sales") return { sales: [] };
				if (options.method === "PATCH") {
					context.payload = JSON.parse(options.body);
					return { ok: true };
				}
				return { order: orderData, progress };
			},
		},
	});
	vm.runInContext(app, context);
	vm.runInContext(order, context);
	vm.runInContext(detail, context);
	vm.runInContext("initAuthenticatedPage = async () => true", context);
	await vm.runInContext("initOrderDetailPage()", context);
	elements.get("order-edit").events.click();
	await elements.get("order-edit-form").events.submit({ preventDefault() {} });
	assert.equal(context.payload.product, "cotton");
	assert.equal(context.payload.pricing_supplier_quote_basis, "CIF");
	assert.equal(context.payload.pricing_domestic_sales_vat_percent, "9");
	assert.equal(context.payload.pricing_quantity_tons, "100");
	assert.equal(
		context.payload.pricing_supplier_quote_usd_per_ton,
		"1102.31",
	);
});

test("order detail uses quotation fields for the saved product", async () => {
	function element() {
		return {
			children: [], events: {}, textContent: "", value: "", hidden: false,
			style: {}, setAttribute() {},
			append(...items) { this.children.push(...items); },
			replaceChildren(...items) { this.children = items; },
			addEventListener(name, callback) { this.events[name] = callback; },
			focus() {},
		};
	}
	const elements = new Map();
	const document = {
		documentElement: { lang: "en" },
		addEventListener() {},
		createElement: element,
		getElementById(id) {
			if (!elements.has(id)) elements.set(id, element());
			return elements.get(id);
		},
	};
	const saved = {
		id: 6, source_quotation_product: "sesame", created_at: "2026-11-24 01:02:03",
		delivery_date: "2026-12-10", quotation_date: "2026-11-24",
		source_quotation_id: 2, batch_number: "sesame-1", oil_percent: 50,
		processor: "TUHAMA", origin: "SUDAN", benchmark_source: "manual",
		pricing_inputs: {
			quantity_tons: "100", supplier_quote_usd_per_ton: "1400",
		},
		pricing_result: {
			max_target_cif_usd_per_ton: 1400, break_even_cif_usd_per_ton: 1400,
			supplier_evaluation: { cif_usd_per_ton: 1400, profit_cny_per_ton: 0 },
		},
		supplier_id: 3,
		intermediary_id: 4,
	};
	const context = vm.createContext({
		document, window: { location: { href: "" } },
		location: { search: "?id=6" }, URLSearchParams, Intl,
		App: {
			t(key) { return key; },
			setNotice() {},
			async api(url, options = {}) {
				if (url === "/api/suppliers") {
					return { suppliers: [
						{ id: 3, short_name: "SUD", company_name: "Supplier" },
						{ id: 4, short_name: "BROKER", company_name: "Broker" },
					] };
				}
				if (url === "/api/orders/6/documents") return { waybills: [] };
				if (url === "/api/orders/6/sales") return { sales: [] };
				if (options.method === "PATCH") {
					context.lastPayload = JSON.parse(options.body);
					return { ok: true };
				}
				return { order: saved, progress };
			},
		},
	});
	vm.runInContext(app, context);
	vm.runInContext(order, context);
	vm.runInContext(detail, context);
	vm.runInContext("initAuthenticatedPage = async () => true", context);
	await vm.runInContext("initOrderDetailPage()", context);
	const content = elements.get("order-detail-content");
	const visibleFields = content.children[2].children;
	const visible = (name) => visibleFields.find((field) => field.children[0].textContent === name).children[1].textContent;
	assert.equal(visible("order.supplier_price_usd"), "1400");
	assert.equal(visible("order.purchase_quantity"), "100");
	assert.equal(visible("supplier.intermediary_select"), "—");
	const quoteFields = content.children[3].children[1].children;
	const labels = quoteFields.map((field) => field.children[0].textContent);
	assert.ok(labels.includes("market.cotton_column.oil_percent"));
	assert.ok(labels.includes("market.cotton_column.crop_year"));
	assert.ok(!labels.includes("market.cotton_column.micronaire"));
	elements.get("order-edit").events.click();
	const quoteInputs = elements.get("order-edit-fields").children[1].children;
	const inputLabels = quoteInputs.map((field) => field.children[0].textContent);
	assert.ok(inputLabels.includes("market.cotton_column.oil_percent"));
	assert.ok(!inputLabels.includes("market.cotton_column.micronaire"));
	assert.ok(inputLabels.includes("market.cotton_column.crop_year"));
	const pricingInputs = elements.get("order-edit-fields").children[3].children;
	const find = (fields, name) =>
		fields.find((field) => field.children[0].textContent === name).children[1];
	find(quoteInputs, "market.cotton_column.quotation_date").value = "2026-11-24";
	find(pricingInputs, "order.price_required_usd").value = "1400";
	find(pricingInputs, "order.quantity_required").value = "100";
	await elements.get("order-edit-form").events.submit({ preventDefault() {} });
	assert.equal(context.lastPayload.product, "sesame");
});

test("order tables distinguish empty lists, invalid responses and independent request errors", async () => {
	function element(tag) {
		return {
			tagName: tag?.toUpperCase(), children: [], events: {}, textContent: "", value: "", hidden: false,
			style: {}, setAttribute() {},
			append(...items) { this.children.push(...items); },
			replaceChildren(...items) { this.children = items; },
			addEventListener(name, callback) { this.events[name] = callback; },
		};
	}
	const unauthorized = new Error("session expired");
	unauthorized.status = 401;
	for (const scenario of [
		{ waybills: { waybills: [] }, sales: { sales: [] }, expectedWaybills: "waybill.list_empty", expectedSales: "sale.empty" },
		{ waybills: new Error("network error"), sales: { sales: [{ id: 8 }] }, expectedWaybills: "order.table_failed: network error" },
		{ waybills: { waybills: [{ BL_NUMBER: "BL-1" }] }, sales: null, expectedSales: "order.table_failed: sale.list_invalid" },
		{ waybills: unauthorized, sales: { sales: [] }, expectedWaybills: "order.table_failed: session expired", expectedSales: "sale.empty", redirect: true },
	]) {
		const elements = new Map();
		const document = {
			documentElement: { lang: "en" }, addEventListener() {}, createElement: element,
			getElementById(id) {
				if (!elements.has(id)) elements.set(id, element());
				return elements.get(id);
			},
		};
		const window = { location: { href: "" } };
		const context = vm.createContext({
			document, window, location: { search: "?id=5" }, URLSearchParams, Intl,
			App: {
				t(key, values = {}) { return key === "order.table_failed" ? `${key}: ${values.error}` : key; },
				setNotice() {},
				async api(url) {
					if (url === "/api/suppliers") return { suppliers: [] };
					if (url === "/api/orders/5") return {
						order: {
							id: 5, source_quotation_product: "cotton", pricing_inputs: {},
							pricing_result: {
								max_target_cif_usd_per_ton: 1200, break_even_cif_usd_per_ton: 1200,
								supplier_evaluation: { cif_usd_per_ton: 1200, profit_cny_per_ton: 0 },
							},
						}, progress,
					};
					const result = url === "/api/orders/5/documents" ? scenario.waybills : scenario.sales;
					if (result instanceof Error) throw result;
					return result;
				},
			},
		});
		vm.runInContext(app, context);
		vm.runInContext(order, context);
		vm.runInContext(detail, context);
		vm.runInContext("initAuthenticatedPage = async () => true", context);
		await vm.runInContext("initOrderDetailPage()", context);
		const waybillTable = elements.get("order-waybill-table");
		const salesTable = elements.get("order-sales-table");
		if (scenario.expectedWaybills) assert.equal(waybillTable.textContent, scenario.expectedWaybills);
		else assert.equal(waybillTable.children[0].children[0].children[1].children.length, 1);
		if (scenario.expectedSales) assert.equal(salesTable.textContent, scenario.expectedSales);
		else assert.equal(salesTable.children[0].children[0].children[1].children.length, 1);
		assert.ok(elements.get("order-detail-content").children.length);
		if (scenario.redirect) assert.equal(window.location.href, "login.html?next=order_detail.html%3Fid%3D5");
	}
});
