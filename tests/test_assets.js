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

function element() {
	return {
		children: [], dataset: {}, textContent: "", href: "",
		append(...items) { this.children.push(...items); },
		replaceChildren(...items) { this.children = items; },
		addEventListener(name, callback) { this[name] = callback; },
	};
}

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
	await mailRow.children[4].children[0].click();
	const detail = elements.get("assets-mail-detail");
	assert.equal(detail.hidden, false);
	assert.equal(detail.children[2].textContent, "<script>unsafe</script>");
	assert.equal(detail.children[3].children[0].textContent, "file.txt");
	await detail.children[3].children[0].click();
	assert.deepEqual(downloads, ["/api/mail/42/attachments/10", "/api/mail/42/attachments/9"]);
});
