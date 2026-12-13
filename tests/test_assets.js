const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const app = fs.readFileSync(path.join(__dirname, "..", "frontend", "app.js"), "utf8");
const assetsPage = fs.readFileSync(
	path.join(__dirname, "..", "frontend", "assets.html"),
	"utf8",
);
const mailDetailPage = fs.readFileSync(
	path.join(__dirname, "..", "frontend", "mail_detail.html"),
	"utf8",
);

function element() {
	return {
		children: [], dataset: {}, textContent: "", href: "",
		append(...items) { this.children.push(...items); },
		replaceChildren(...items) { this.children = items; },
		addEventListener(name, callback) { this[name] = callback; },
	};
}

test("mail attachments show status and support manual links, new orders and retries", async () => {
	const requests = [];
	const dialogs = [];
	const elements = new Map();
	function node(tag) {
		const item = element();
		item.tag = tag;
		item.setAttribute = () => {};
		item.showModal = () => { dialogs.push(item); };
		item.close = () => { item.closed = true; item.closeEvent?.(); };
		item.remove = () => {};
		item.addEventListener = (name, callback) => {
			item[name === "close" ? "closeEvent" : name] = callback;
		};
		return item;
	}
	let failLink = true;
	let confirmRetry = false;
	const context = vm.createContext({
		window: { location: {} },
		document: {
			body: node("body"), documentElement: { lang: "en" },
			addEventListener() {}, createElement: node,
			getElementById(id) {
				if (!elements.has(id)) elements.set(id, node("div"));
				return elements.get(id);
			},
		},
		App: {
			t: (key, values = {}) => key + (values.id || ""),
			async confirm() { return confirmRetry; },
			async api(url, options) {
				requests.push({ url, options });
				if (url === "/api/waybills") return { waybills: [{ order_id: 7, BL_NUMBER: "CHOSEN" }] };
				if (url === "/api/orders") return { orders: [{ id: 7, product: "cotton", batch_number: "B1" }, { id: 8, product: "sesame" }] };
				if (url.endsWith("/associate") && failLink) throw new Error("locked");
				if (url === "/api/mail") return { emails: [] };
				return { ok: true };
			},
		},
	});
	vm.runInContext(app, context);
	const container = node("div");
	context.container = container;
	vm.runInContext(`appendMailAttachments(container, 4, [
		{ id: 8, filename: "linked.pdf", status: "linked", category: "bill_of_lading", order_id: 7 },
		{ id: 9, filename: "unlinked.pdf", status: "unlinked", category: "bill_of_lading", bl_number: "RECOGNIZED" }
	])`, context);
	assert.equal(container.children[1].href, "order_docs.html?id=7");
	const associate = container.children.find((item) => item.textContent === "mail.associate");
	await associate.click();
	const dialog = dialogs[0];
	const select = dialog.children[1];
	assert.equal(dialog.children[0].textContent, "mail.select_order");
	assert.equal(select.children.length, 3);
	assert.match(select.children[0].textContent, /order.number7 · cotton · B1/);
	assert.equal(select.children[2].textContent, "mail.new_order_waybill");
	assert.equal(requests.some((item) => item.url === "/api/waybills"), false);
	select.value = "0";
	await dialog.children[3].click();
	assert.equal(dialog.children[2].textContent, "locked");
	assert.equal(dialog.closed, undefined);
	failLink = false;
	await dialog.children[3].click();
	assert.equal(dialog.closed, true);
	assert.deepEqual(JSON.parse(requests.find((item) => item.url.endsWith("/associate")).options.body),
		{ order_id: "7" });
	await associate.click();
	dialogs[1].children[1].value = "new";
	await dialogs[1].children[3].click();
	assert.equal(context.window.location.href, "book_order.html?mail_attachment_id=9");
	await container.children.find((item) => item.textContent === "mail.retry").click();
	assert.ok(requests.some((item) => item.url === "/api/mail/4/attachments/9/retry" && item.options.body === "{}"));
	await vm.runInContext(`selectMailAttachmentOrder('/api/mail/4/attachments/10', {
		id: 10, category: 'certificate_of_origin', bl_number: 'RECOGNIZED'
	})`, context);
	assert.equal(dialogs[2].children[0].textContent, "mail.select_waybill");
	dialogs[2].children[1].value = "0";
	await dialogs[2].children[3].click();
	assert.deepEqual(JSON.parse(requests.find((item) => item.url === "/api/mail/4/attachments/10/associate").options.body),
		{ order_id: "7", bl_number: "CHOSEN" });
	await vm.runInContext(`selectMailAttachmentOrder('/api/mail/4/attachments/11', {
		id: 11, category: 'bill_of_lading'
	})`, context);
	assert.equal(dialogs[3].children[2].textContent, "mail.missing_bl_number");
	assert.equal(dialogs[3].children[3].disabled, true);
	assert.equal(dialogs[3].children[1].children.at(-1).disabled, true);
	const blocked = node("div");
	context.blocked = blocked;
	vm.runInContext(`appendMailAttachments(blocked, 4, [
		{ id: 8, filename: "legacy.pdf", status: "blocked", category: "bill_of_lading", processing_allowed: false }
	], false)`, context);
	assert.equal(blocked.children[0].textContent, "mail.key_required");
	assert.equal(blocked.children.some((item) => ["mail.retry", "mail.associate"].includes(item.textContent)), false);
	const edited = node("div");
	context.edited = edited;
	vm.runInContext(`appendMailAttachments(edited, 4, [
		{ id: 12, filename: "edited.pdf", status: "unlinked", manually_reviewed: true }
	])`, context);
	const editedRetry = edited.children.find((item) => item.textContent === "mail.retry");
	await editedRetry.click();
	assert.equal(requests.some((item) => item.url === "/api/mail/4/attachments/12/retry"), false);
	confirmRetry = true;
	await editedRetry.click();
	assert.equal(requests.some((item) => item.url === "/api/mail/4/attachments/12/retry"), true);
});

test("recognized attachment editor saves corrections and refreshes the current page", async () => {
	const requests = [];
	let dialog;
	let refreshed = 0;
	function node() {
		const item = element();
		item.setAttribute = () => {};
		item.showModal = () => { dialog = item; };
		item.close = () => { item.closed = true; };
		item.remove = () => {};
		item.addEventListener = (name, callback) => {
			item[name === "close" ? "closeEvent" : name] = callback;
		};
		return item;
	}
	const context = vm.createContext({
		document: { addEventListener() {}, createElement: node, body: node() },
		App: {
			t: (key) => key,
			async api(url, options) {
				requests.push([url, options]);
				return options ? { ok: true } : { analysis: {
					revision: "rev", category: "bill_of_lading", text: "original",
					fields: { BL_NUMBER: "", BL_NET_WEIGHT: "10" }, warehouse_receipt: null,
					suggested_fields: { BL_NUMBER: "BL-CORRECTED" },
				} };
			},
		},
		refresh: async () => { refreshed++; },
	});
	vm.runInContext(app, context);
	const container = node();
	context.container = container;
	vm.runInContext(`appendMailAttachments(container, 4, [
		{ id: 8, filename: "bill.pdf", category: "bill_of_lading", status: "unlinked" }
	], true, refresh, "mail_detail.html?id=4")`, context);
	const actions = container.children.map((item) => item.textContent);
	assert.equal(actions.indexOf("mail.view_analysis"), actions.indexOf("mail.associate") + 1);
	await container.children.find((item) => item.textContent === "mail.view_analysis").click();
	const billInput = dialog.children[2].children[0].children[0];
	assert.equal(billInput.value, "");
	dialog.children[2].children[1].children[1].click();
	assert.equal(billInput.value, "BL-CORRECTED");
	assert.equal(dialog.children[3].children[0].value, "original");
	assert.equal(dialog.children[3].children[0].readOnly, true);
	await dialog.children[5].click();
	assert.deepEqual(JSON.parse(requests[1][1].body), {
		revision: "rev", fields: { BL_NUMBER: "BL-CORRECTED", BL_NET_WEIGHT: "10" },
		warehouse_receipt: {},
	});
	assert.equal(dialog.closed, true);
	assert.equal(refreshed, 1);
});

test("manifest editor submits changed and added container rows", async () => {
	let dialog;
	let sent;
	function node() {
		const item = element();
		item.setAttribute = () => {};
		item.showModal = () => { dialog = item; };
		item.close = () => {};
		item.remove = () => {};
		item.addEventListener = (name, callback) => {
			item[name === "close" ? "closeEvent" : name] = callback;
		};
		return item;
	}
	const context = vm.createContext({
		document: { addEventListener() {}, createElement: node, body: node() },
		App: {
			t: (key) => key,
			async api(url, options) {
				if (options) { sent = JSON.parse(options.body); return {}; }
				return { analysis: { revision: "rev", category: "warehouse_manifest", text: "",
					fields: { BL_NUMBER: "BL-1" }, warehouse_receipt: {
						weight_unit: "KG", weighing_place: "Port",
						containers: [{ container_number: "A1", net_weight: "10" }],
					} } };
			},
		},
		refresh: async () => {},
	});
	vm.runInContext(app, context);
	await vm.runInContext('editMailAttachmentAnalysis("/api/mail/4/attachments/8", refresh, "assets.html")', context);
	const body = dialog.children[7].children[0].children[1];
	body.children[0].children[3].children[0].value = "12";
	dialog.children[8].click();
	body.children[1].children[0].children[0].value = "B2";
	body.children[1].children[3].children[0].value = "8";
	await dialog.children[11].click();
	assert.equal(sent.warehouse_receipt.containers[0].net_weight, "12");
	assert.equal(sent.warehouse_receipt.containers[1].container_number, "B2");
	assert.equal(sent.warehouse_receipt.containers[1].net_weight, "8");
});

test("waybill list table keeps cells on one line and scrolls horizontally", () => {
	assert.match(assetsPage, /href="new_sale\.html" data-i18n="sale\.create"/);
	assert.match(assetsPage, /\.table-wrap\s*\{\s*overflow-x: auto;\s*\}/);
	assert.match(assetsPage, /\.waybill-list-table\s*\{\s*width: max-content;\s*min-width: 100%;\s*\}/);
	assert.match(
		assetsPage,
		/\.waybill-list-table th,\s*\.waybill-list-table td\s*\{\s*white-space: nowrap;\s*\}/,
	);
});

test("assets page renders every user order and waybill", async () => {
	const progress = { shipment_percent: 10, documents_percent: 20, warehouse_percent: 30,
		sales_percent: 40, missing_waybill_weights: 0, uncounted_documents: 0,
		invalid_warehouse_weights: 0, invalid_sales: 0 };
	const elements = new Map([
		["assets-orders-list", element()],
		["assets-waybills-list", element()],
	]);
	const document = {
		documentElement: { lang: "zh-CN" },
		body: { dataset: {} },
		addEventListener() {},
		createElement: element,
		getElementById(id) {
			if (!elements.has(id)) elements.set(id, element());
			return elements.get(id);
		},
	};
	const requests = [];
	const downloads = [];
	const context = vm.createContext({
		document,
		Intl,
		App: {
			t(key, values = {}) { return values.id ? `${key}${values.id}` : key; },
			setNotice() {},
			async download(url) { downloads.push(url); },
			async api(url) {
				requests.push(url);
				if (url === "/api/sales") return { sales: [] };
				if (url === "/api/accounts") return { accounts: [{
					payable_amount: "1,500.00", payable_currency: "CNY",
					paid_amount: "600.00", receivable_amount: "1,260.00",
					received_amount: "240.00", receiveable_currency: "CNY",
					orders: [], sales: [],
					inventory_summary: [{
						product: "棉花", order_quantity_tons: "11.000",
						order_amount_cny: "2,100.00", waybill_quantity_tons: "6.000",
						waybill_amount_cny: "420.00", warehouse_quantity_tons: "4.000",
						warehouse_amount_cny: "280.00",
					}],
					sales_summary: [{
						product: "棉花", sales_quantity_tons: "10.000",
						sales_amount_cny: "700.00", fulfilled_quantity_tons: "6.000",
						fulfilled_amount_cny: "420.00", delivered_quantity_tons: "3.000",
						delivered_amount_cny: "210.00",
					}],
				}] };
				if (url === "/api/mail") return { emails: [{
					id: 42, sender: "Sender <sender@example.com>", subject: "<unsafe>",
					sent_at: "2026-12-01", attachment_count: 2,
					attachments: [{ id: 9, filename: "file.txt" }, { id: 10, filename: "other.pdf" }],
				}] };
				if (url === "/api/mail/42") return { email: {
					id: 42, sender: "Sender <sender@example.com>", subject: "<unsafe>",
					body: "<script>unsafe</script>", attachments: [{ id: 9, filename: "file.txt" }],
				} };
				if (url === "/api/orders") return {
					orders: [
						{ id: 2, created_at: "2026-11-02", batch_number: "B2",
							product: "棉花", origin: "苏丹",
							quantity_tons: 20, package_unit: "BALES", supplier_price_usd_per_ton: 1100,
							supplier_quote_basis: "CIF", progress },
						{ id: 1, created_at: "2026-11-01", batch_number: "B1",
							product: "棉花", origin: "新疆",
							quantity_tons: 10, package_unit: "CARTONS", supplier_price_usd_per_ton: 1000,
							supplier_quote_basis: "FOB", progress },
					],
				};
				if (url === "/api/waybills") return {
					waybills: [
						{ order_id: 2, product: "棉花", origin: "苏丹",
							BL_NUMBER: "BL-2", BL_NET_WEIGHT: "20000",
							GROSS_WEIGHT: "21000",
							WEIGHT_UNIT: "KGS", DEPARTURE_DATE: "2026-11-10",
							ARRIVAL_DATE: "2026-12-01", VOYAGE_NUMBER: "V2" },
						{ order_id: 1, product: "棉花", origin: "新疆",
							BL_NUMBER: "BL-1", BL_NET_WEIGHT: "10000",
							GROSS_WEIGHT: "11000",
							WEIGHT_UNIT: "KGS", DEPARTURE_DATE: "2026-11-09",
							ARRIVAL_DATE: "2026-11-30", VOYAGE_NUMBER: "V1" },
					],
				};
				throw new Error(`Unexpected API request: ${url}`);
			},
		},
	});

	await test("sales list edits and only deletes after confirmation", async () => {
		const container = element();
		const document = { addEventListener() {}, createElement: element };
		let sales = [{
			id: 7, order_id: 5, seller_name: "Seller", buyer_name: "Buyer", product: "Cotton",
			currency: "USD", price_currency: "USC", price_unit: "LB", unit_price: "100",
			quantity: "10", quantity_unit: "LB", total_amount: "10.00", delivery_date: "2027-01-10",
			waybills: [],
		}];
		let confirmed = false;
		const calls = [];
		const context = vm.createContext({
			document,
			App: {
				t(key) { return key; },
				async confirm() { return confirmed; },
				async api(url, options = {}) {
					calls.push([url, options.method]);
					if (options.method === "DELETE") { sales = []; return { ok: true }; }
					return { sales };
				},
			},
			container,
		});
		vm.runInContext(app, context);
		await vm.runInContext('loadSalesList(container, "/api/orders/5/sales", "order_docs.html?id=5")', context);
		const row = container.children[0].children[0].children[1].children[0];
		assert.equal(row.children[5].textContent, "100 USC/LB");
		const actions = row.children[10].children[0].children;
		assert.equal(actions[0].href, "sale_detail.html?id=7");
		assert.equal(actions[0].textContent, "sale.view_details");
		await actions[1].click();
		assert.equal(calls.length, 1);
		confirmed = true;
		await actions[1].click();
		assert.deepEqual(calls[1], ["/api/orders/5/sales/7", "DELETE"]);
		assert.equal(container.children[0].textContent, "sale.empty");
	});
	await test("standalone sales use global edit and delete endpoints", async () => {
		const container = element();
		const calls = [];
		const context = vm.createContext({
			document: { addEventListener() {}, createElement: element },
			App: {
				t(key) { return key; },
				async confirm() { return true; },
				async api(url, options = {}) {
					calls.push([url, options.method]);
					return options.method === "DELETE" ? { ok: true } : { sales: [{
						id: 8, order_id: null, order_ids: [], seller_name: "Seller",
						buyer_name: "Buyer", product: "Cotton", currency: "USD",
						price_unit: "MT", price_currency: "USD", unit_price: "1500",
						quantity: "10", quantity_unit: "MT", total_amount: "15000.00",
						delivery_date: "2027-01-10", waybills: [],
					}] };
				},
			},
			container,
		});
		vm.runInContext(app, context);
		await vm.runInContext('loadSalesList(container, "/api/sales", "assets.html")', context);
		const actions = container.children[0].children[0].children[1].children[0]
			.children[10].children[0].children;
		assert.equal(actions[0].href, "sale_detail.html?id=8");
		await actions[1].click();
		assert.equal(calls.some((call) =>
			call[0] === "/api/sales/8" && call[1] === "DELETE"), true);
	});
	vm.runInContext(app, context);
	vm.runInContext(
		`initAuthenticatedPage = async () => true;
		initMarketBoard = () => {};
		handleUnauthorized = (error) => { throw error; };`,
		context,
	);

	await vm.runInContext("initAssetsPage()", context);

	assert.deepEqual(requests.sort(), [
		"/api/accounts", "/api/mail", "/api/orders", "/api/sales", "/api/waybills",
	]);
	const ordersTable = elements.get("assets-orders-list").children[0].children[0];
	const waybillsTable = elements.get("assets-waybills-list").children[0].children[0];
	assert.equal(ordersTable.children[1].children.length, 2);
	assert.equal(waybillsTable.children[1].children.length, 2);
	assert.equal(ordersTable.children[0].children[0].children[6].textContent, "order.package_unit");
	assert.equal(ordersTable.children[1].children[0].children[6].textContent, "BALES");
	assert.equal(ordersTable.children[1].children[1].children[6].textContent, "CARTONS");
	assert.equal(elements.get("accounts-payable").textContent, " 1,500.00 CNY");
	assert.equal(elements.get("accounts-paid").textContent, " 600.00 CNY");
	assert.equal(elements.get("accounts-receiveable").textContent, " 1,260.00 CNY");
	assert.equal(elements.get("accounts-received").textContent, " 240.00 CNY");
	const inventorySummary = elements.get("payable-inventory-summary").children[0].children[0];
	const inventoryRow = inventorySummary.children[1].children[0];
	assert.equal(inventoryRow.children[0].textContent, "棉花");
	assert.equal(inventoryRow.children[3].textContent, "6.000 MT");
	assert.equal(inventoryRow.children[6].textContent, "280.00 CNY");
	const salesSummary = elements.get("receiveable-sales-summary").children[0].children[0];
	const salesRow = salesSummary.children[1].children[0];
	assert.equal(salesRow.children[3].textContent, "6.000 MT");
	assert.equal(salesRow.children[5].textContent, "3.000 MT");
	assert.equal(salesRow.children[6].textContent, "210.00 CNY");
	assert.equal(ordersTable.children[0].children[0].children[8].textContent, "order.progress");
	assert.match(ordersTable.children[1].children[0].children[8].textContent, /order\.progress_warehouse: 30%/);
	assert.equal(ordersTable.children[1].children[0].children[9].children[0].href, "order_detail.html?id=2");
	assert.equal(waybillsTable.children[1].children[0].children[5].textContent, "21000");
	assert.equal(waybillsTable.children[1].children[0].children[10].children[0].href, "order_docs.html?id=2");
	const mailList = elements.get("assets-mail-list");
	const mailRow = mailList.children[0].children[0].children[1].children[0];
	assert.equal(mailRow.children[1].textContent, "<unsafe>");
	const listedAttachments = mailRow.children[3].children[0].children;
	assert.equal(listedAttachments[0].textContent, "file.txt");
	assert.equal(listedAttachments[1].textContent, "other.pdf");
	await listedAttachments[1].click();
	assert.deepEqual(downloads, ["/api/mail/42/attachments/10"]);
	assert.equal(mailRow.children[4].children[0].href, "mail_detail.html?id=42");
	assert.doesNotMatch(assetsPage, /id="assets-mail-detail"/);
	assert.match(mailDetailPage, /href="assets\.html#assets-mail"/);
	await vm.runInContext('showAssetMail(42, "mail_detail.html?id=42")', context);
	const detail = elements.get("mail-detail");
	assert.equal(detail.children[3].textContent, "<script>unsafe</script>");
	assert.equal(detail.children[5].children[0].textContent, "file.txt");
	await detail.children[5].children[0].click();
	assert.deepEqual(downloads, ["/api/mail/42/attachments/10", "/api/mail/42/attachments/9"]);
});

test("mail detail validates ID, preserves login return and refreshes attachment actions", async () => {
	const requests = [];
	const notices = [];
	const elements = new Map([["mail-detail", element()]]);
	const context = vm.createContext({
		URLSearchParams,
		location: { search: "?id=42" },
		document: {
			addEventListener() {},
			createElement: element,
			getElementById(id) { return elements.get(id); },
		},
		App: {
			t: (key) => key,
			setNotice: (message) => notices.push(message),
			async api(url, options) {
				requests.push([url, options?.method]);
				if (url === "/api/mail/42") return { email: {
					sender: "sender@example.com", body: "body",
					attachments: [{ id: 9, filename: "file.pdf", status: "failed" }],
				} };
				if (url === "/api/mail/42/attachments/9/retry") return {};
				throw new Error(`Unexpected API request: ${url}`);
			},
		},
	});
	vm.runInContext(app, context);
	vm.runInContext('initAuthenticatedPage = async (next) => { globalThis.loginNext = next; return true; }', context);
	await vm.runInContext("initMailDetailPage()", context);
	assert.equal(context.loginNext, "mail_detail.html?id=42");
	assert.equal(elements.get("mail-detail").children[0].textContent, "mail.no_subject");
	const attachments = elements.get("mail-detail").children[5];
	await attachments.children.find((item) => item.textContent === "mail.retry").click();
	assert.deepEqual(requests, [
		["/api/mail/42", undefined], ["/api/mail/42/attachments/9/retry", "POST"],
		["/api/mail/42", undefined],
	]);
	context.location.search = "?id=invalid";
	await vm.runInContext("initMailDetailPage()", context);
	assert.equal(notices.at(-1), "mail.not_found");
	assert.equal(requests.length, 3);
});

test("login returns to the requested mail detail without allowing external redirects", async () => {
	const elements = new Map();
	const document = {
		addEventListener() {},
		getElementById(id) {
			if (!elements.has(id)) {
				const item = element();
				item.setAttribute = () => {};
				elements.set(id, item);
			}
			return elements.get(id);
		},
	};
	const context = vm.createContext({
		document, URLSearchParams,
		location: { search: "?next=mail_detail.html%3Fid%3D42" },
		window: { location: {} },
		App: { t: (key) => key, setNotice() {}, async api() { return {}; } },
	});
	vm.runInContext(app, context);
	await vm.runInContext("initLoginPage()", context);
	await elements.get("auth-form").submit({ preventDefault() {} });
	assert.equal(context.window.location.href, "mail_detail.html?id=42");
	context.location.search = "?next=https%3A%2F%2Fexample.com";
	await vm.runInContext("initLoginPage()", context);
	await elements.get("auth-form").submit({ preventDefault() {} });
	assert.equal(context.window.location.href, "assets.html");
});
