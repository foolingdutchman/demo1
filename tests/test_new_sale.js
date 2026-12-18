const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const app = fs.readFileSync(path.join(__dirname, "..", "frontend", "app.js"), "utf8");
const sale = fs.readFileSync(path.join(__dirname, "..", "frontend", "new_sale.js"), "utf8");
const page = fs.readFileSync(path.join(__dirname, "..", "frontend", "new_sale.html"), "utf8");
const messages = JSON.parse(fs.readFileSync(path.join(__dirname, "..", "locales", "messages.json"), "utf8"));

function element() {
	return {
		children: [], events: {}, textContent: "", value: "", disabled: false,
		append(...items) { this.children.push(...items); },
		replaceChildren(...items) { this.children = items; },
		addEventListener(name, callback) { this.events[name] = callback; },
		reset() {},
	};
}

test("sales page creates buyers and saves multiple sales for the order", async () => {
	for (const locale of ["zh-CN", "en"]) {
		for (const term of ["bonded", "cleared"]) {
			assert.match(messages[locale][`sale.term_exw_${term}_zh`], /^仓库交货（EXW）/);
		}
	}
	for (const unit of ["USD/MT", "CNY/MT", "USC/LB", "CNY/LB", "USD/KG", "CNY/KG"]) {
		assert.ok(page.includes(`value="${unit}"`));
	}
	assert.ok(page.indexOf("sale.current_information") < page.indexOf("sale.generate_contract"));
	assert.ok(!page.includes('id="sale-list"'));
	assert.ok(!page.includes('data-i18n="sale.existing"'));
	assert.match(page, /id="sale-delivery-place" value="QINGDAO"/);
	assert.match(page, /id="sale-delivery-place-zh" value="青岛"/);
	const elements = new Map();
	const body = element();
	const document = {
		body,
		addEventListener() {},
		createElement: element,
		getElementById(id) {
			if (!elements.has(id)) elements.set(id, element());
			return elements.get(id);
		},
	};
	const calls = [];
	const sales = [];
	const downloads = [];
	let notice = "";
	const context = vm.createContext({
		document, window: {}, location: { search: "?id=5" }, URLSearchParams,
		FormData: class {
			entries() { return Object.entries({
				short_name: "BUY", company_name: "Buyer", company_address: "Address", bank_account: "",
			}); }
		},
		App: {
			t(key, values = {}) {
				if (!key.startsWith("sale.term_")) return key;
				return Object.entries(values).reduce(
					(text, [name, value]) => text.replaceAll(`{${name}}`, value),
					messages["zh-CN"][key],
				);
			},
			setNotice(message) { notice = message; },
			async download(url) { downloads.push(url); return "sales-contract.pdf"; },
			async api(url, options = {}) {
				calls.push({ url, options });
				if (url === "/api/usd-cny-rate") return { usd_cny: 6.7195 };
				if (url === "/api/orders/5") return { order: { id: 5, product: "Cotton" } };
				if (url === "/api/orders") return { orders: [
					{ id: 5, product: "Cotton", batch_number: "A1", quantity_tons: 500 },
					{ id: 6, product: "Cotton", batch_number: "A2", quantity_tons: 100 },
					{ id: 7, product: "Sesame", batch_number: "B1", quantity_tons: 50 },
				] };
				if (url === "/api/waybills") return {
					waybills: [
						{ BL_NUMBER: "BL-1", order_id: 5, product: "Cotton", BL_NET_WEIGHT: "400", WEIGHT_UNIT: "TONS" },
						{ BL_NUMBER: "BL-2", order_id: 6, product: "Cotton", BL_NET_WEIGHT: "50,000", WEIGHT_UNIT: "KGS" },
						{ BL_NUMBER: "BL-OTHER", order_id: 7, product: "Sesame", BL_NET_WEIGHT: "50", WEIGHT_UNIT: "TONS" },
					],
				};
				if (url === "/api/company-profiles") return { profiles: [
					{ id: "default", company_name: null, company_address: null },
					{ id: "9", company_name: "Seller", company_address: "Seller Address" },
				] };
				if (url === "/api/suppliers" && options.method === "POST") {
					return { supplier: { id: 4, short_name: "BUY", company_name: "Buyer", company_address: "Address" } };
				}
				if (url === "/api/suppliers") return { suppliers: [] };
				if (url === "/api/orders") return { orders: [] };
				if (url === "/api/orders/5/sales" && options.method === "POST") {
					const fields = JSON.parse(options.body);
					sales.push({ ...fields, total_amount: "250000.00", id: sales.length + 1, buyer_name: "Buyer", seller_name: "Seller" });
					return { sale: { id: sales.length } };
				}
				if (url === "/api/orders/5/sales") return { sales };
				throw new Error(url);
			},
		},
	});

	test("sales page creates a sale without an order", async () => {
		const elements = new Map();
		const document = {
			body: element(), title: "",
			addEventListener() {}, createElement: element,
			querySelector() { return element(); },
			getElementById(id) {
				if (!elements.has(id)) elements.set(id, element());
				return elements.get(id);
			},
		};
		const calls = [];
		let rateFailure = false;
		let notice = "";
		const context = vm.createContext({
			document, window: {}, location: { search: "" }, URLSearchParams,
			App: {
				t(key) { return key; }, setNotice(message) { notice = message; },
				async api(url, options = {}) {
					calls.push({ url, options });
					if (url === "/api/usd-cny-rate") {
						if (rateFailure) throw new Error("unavailable");
						return { usd_cny: 6.7195 };
					}
					if (url === "/api/orders") return { orders: [
						{ id: 5, product: "棉花" }, { id: 6, product: "芝麻" },
					] };
					if (url === "/api/suppliers") return { suppliers: [] };
					if (url === "/api/waybills") return { waybills: [
						{ BL_NUMBER: "BL-COTTON", order_id: 5, product: "棉花" },
						{ BL_NUMBER: "BL-SESAME", order_id: 6, product: "芝麻" },
					] };
					if (url === "/api/company-profiles") return { profiles: [
						{ id: "default", company_name: "Seller", company_address: "Address" },
					] };
					if (url === "/api/sales" && options.method === "POST") return { sale: { id: 8 } };
					if (url === "/api/sales") return { sales: [] };
					throw new Error(url);
				},
			},
		});
		vm.runInContext(app, context);
		vm.runInContext(sale, context);
		vm.runInContext("initAuthenticatedPage = async () => true", context);
		await vm.runInContext("initNewSalePage()", context);
		elements.get("sale-seller").value = "default";
		elements.get("sale-buyer").value = "4";
		elements.get("sale-product").value = "cotton";
		elements.get("sale-product").events.change();
		assert.equal(elements.get("sale-waybills").children.length, 1);
		assert.match(
			elements.get("sale-waybills").children[0].children[0].children[1].textContent,
			/BL-COTTON/,
		);
		elements.get("sale-price").value = "1500";
		elements.get("sale-quantity").value = "10";
		elements.get("sale-delivery").value = "2027-01-10";
		assert.equal(elements.get("sale-fx").value, "6.7195");
		rateFailure = true;
		await elements.get("sale-form").events.submit({ preventDefault() {} });
		assert.equal(notice, "market.fx_unavailable");
		assert.equal(calls.some((call) => call.url === "/api/sales" && call.options.method === "POST"), false);
		elements.get("sale-fx").value = "6.7188";
		elements.get("sale-fx").events.input();
		await elements.get("sale-form").events.submit({ preventDefault() {} });
		const created = calls.find((call) => call.url === "/api/sales" && call.options.method === "POST");
		assert.equal(created !== undefined, true);
		assert.equal(elements.get("sale-generate-contract").disabled, true);
		assert.equal(JSON.parse(created.options.body).product, "cotton");
		assert.equal(JSON.parse(created.options.body).fx_cny_per_usd, "6.7188");
		assert.deepEqual(JSON.parse(created.options.body).waybills, []);
	});

	await test("editing a legacy dollar-per-pound sale preloads cents and allocations without changing its value", async () => {
		const elements = new Map();
		const document = {
			addEventListener() {}, createElement: element,
			querySelector() { return element(); },
			getElementById(id) {
				if (!elements.has(id)) elements.set(id, element());
				return elements.get(id);
			},
		};
		const record = {
			id: 7, order_id: 5, seller_id: "default", seller_name: "Seller",
			buyer_id: 4, buyer_name: "Buyer", currency: "USD", price_currency: "USD",
			price_unit: "LB", unit_price: "0.123456", quantity: "1000", quantity_unit: "LB",
			delivery_date: "2027-01-10", total_amount: "123.46",
			price_term: "EXW_CLEARED", delivery_place: "SHANGHAI", delivery_place_zh: "上海",
			waybills: [{ bl_number: "BL-1", quantity: "1000", quantity_unit: "LB" }],
		};
		let payload;
		const context = vm.createContext({
			document, window: {}, location: { search: "?id=5&sale=7" }, URLSearchParams,
			App: {
				t(key) { return key; }, setNotice() {},
				async api(url, options = {}) {
					if (url === "/api/orders/5") return { order: { id: 5, product: "Cotton" } };
					if (url === "/api/orders") return { orders: [{ id: 5, product: "Cotton" }] };
					if (url === "/api/waybills") return {
						waybills: [{ BL_NUMBER: "BL-1", order_id: 5, product: "Cotton" }],
					};
					if (url === "/api/company-profiles") return { profiles: [{ id: "default", company_name: "Seller", company_address: "Address" }] };
					if (url === "/api/suppliers") return { suppliers: [{ id: 4, company_name: "Buyer", company_address: "Address" }] };
					if (url === "/api/orders/5/sales/7" && options.method === "PATCH") {
						payload = JSON.parse(options.body);
						return { sale: { id: 7 } };
					}
					if (url === "/api/orders/5/sales") return { sales: [record] };
					throw new Error(url);
				},
			},
		});
		vm.runInContext(app, context);
		vm.runInContext(sale, context);
		vm.runInContext("initAuthenticatedPage = async () => true", context);
		await vm.runInContext("initNewSalePage()", context);
		assert.equal(elements.get("sale-unit").value, "USC/LB");
		assert.equal(elements.get("sale-price").value, "12.3456");
		assert.equal(elements.get("sale-seller").value, "default");
		assert.equal(elements.get("sale-price-term").value, "EXW_CLEARED");
		assert.equal(elements.get("sale-delivery-place").value, "SHANGHAI");
		assert.equal(elements.get("sale-delivery-place-zh").value, "上海");
		assert.equal(elements.get("sale-waybills").children[0].children[0].children[0].checked, true);
		await elements.get("sale-form").events.submit({ preventDefault() {} });
		assert.equal(payload.currency, "USD");
		assert.equal(payload.price_currency, "USC");
		assert.equal(payload.unit_price, "12.3456");
		assert.equal(payload.price_term, "EXW_CLEARED");
		assert.equal(payload.delivery_place_zh, "上海");
		assert.deepEqual(payload.waybills, record.waybills);
	});
	vm.runInContext(app, context);
	vm.runInContext(sale, context);
	vm.runInContext("initAuthenticatedPage = async () => true", context);
	await vm.runInContext("initNewSalePage()", context);
	assert.equal(elements.get("sale-back").href, "order_docs.html?id=5");
	assert.equal(elements.get("sale-seller").children[1].disabled, true);
	elements.get("sale-buyer").value = "__new__";
	elements.get("sale-buyer").events.change();
	assert.equal(elements.get("sale-buyer").value, "");
	const buyerDialogForm = body.children[0].children[0].children[1];
	for (const [index, value] of ["BUY", "Buyer", "Address", ""].entries()) {
		buyerDialogForm.children[index].children[1].value = value;
	}
	await buyerDialogForm.events.submit({ preventDefault() {} });
	assert.equal(elements.get("sale-buyer").value, "4");
	elements.get("sale-seller").value = "9";
	elements.get("sale-seller").events.change();
	assert.match(document.getElementById("sale-seller-details").textContent, /Seller Address/);
	assert.match(document.getElementById("sale-buyer-details").textContent, /Address/);
	document.getElementById("sale-unit").value = "USD/KG";
	document.getElementById("sale-price-term").value = "EXW_BONDED";
	document.getElementById("sale-delivery-place").value = "QINGDAO";
	document.getElementById("sale-delivery-place-zh").value = "青岛";
	elements.get("sale-form").events.input();
	assert.match(elements.get("sale-current-info").textContent, /EXW QINGDAO BONDED WAREHOUSE.*青岛保税仓库/);
	document.getElementById("sale-price").value = "1.25";
	document.getElementById("sale-quantity").value = "200";
	document.getElementById("sale-quantity-unit").value = "MT";
	document.getElementById("sale-delivery").value = "2027-01-10";
	const rows = elements.get("sale-waybills").children;
	assert.equal(elements.get("sale-product").value, "cotton");
	const firstCheck = rows[0].children[0].children[0];
	const firstQuantity = rows[0].children[1].children[1];
	const firstUnit = rows[0].children[2].children[1];
	const secondCheck = rows[1].children[0].children[0];
	const secondQuantity = rows[1].children[1].children[1];
	const secondUnit = rows[1].children[2].children[1];
	firstCheck.checked = true;
	firstCheck.events.change();
	firstQuantity.value = "150";
	firstUnit.value = "MT";
	secondCheck.checked = true;
	secondCheck.events.change();
	secondQuantity.value = "49000";
	secondUnit.value = "KG";
	await elements.get("sale-form").events.submit({ preventDefault() {} });
	assert.equal(notice, "sale.waybill_invalid");
	assert.equal(calls.filter((item) => item.url === "/api/orders/5/sales" && item.options.method === "POST").length, 0);
	document.getElementById("sale-quantity").value = "451";
	firstQuantity.value = "401";
	secondQuantity.value = "50000";
	await elements.get("sale-form").events.submit({ preventDefault() {} });
	assert.equal(notice, "sale.insufficient_stock");
	document.getElementById("sale-quantity").value = "200";
	firstQuantity.value = "150";
	secondQuantity.value = "50000";
	await elements.get("sale-form").events.submit({ preventDefault() {} });
	const payload = JSON.parse(calls.find((item) => item.url === "/api/orders/5/sales" && item.options.method === "POST").options.body);
	assert.equal(payload.buyer_id, "4");
	assert.equal(payload.seller_id, "9");
	assert.equal(payload.price_unit, "KG");
	assert.equal(payload.price_term, "EXW_BONDED");
	assert.equal(payload.delivery_place, "QINGDAO");
	assert.equal(payload.delivery_place_zh, "青岛");
	assert.equal(payload.currency, "USD");
	assert.equal(payload.quantity, "200");
	assert.equal(payload.quantity_unit, "MT");
	assert.deepEqual(payload.waybills, [
		{ bl_number: "BL-1", quantity: "150", quantity_unit: "MT" },
		{ bl_number: "BL-2", quantity: "50000", quantity_unit: "KG" },
	]);
	const summaries = elements.get("sale-order-summary").children;
	assert.match(summaries[1].children[0].textContent, /#5/);
	assert.match(summaries[1].children[2].textContent, /150000 KG/);
	assert.match(summaries[2].children[0].textContent, /#6/);
	assert.match(summaries[2].children[2].textContent, /50000 KG/);
	assert.equal(elements.get("sale-status").textContent, "sale.saved");
	assert.equal(elements.get("sale-price").value, "");
	assert.match(elements.get("sale-current-info").textContent, /Seller[\s\S]*Buyer[\s\S]*200 MT/);
	assert.equal(elements.get("sale-generate-contract").disabled, false);
	await elements.get("sale-generate-contract").events.click();
	assert.equal(downloads.at(-1), "/api/orders/5/sales/1/contract");
	elements.get("sale-delivery-place").value = "SHANGHAI";
	elements.get("sale-form").reportValidity = () => false;
	await elements.get("sale-generate-contract").events.click();
	assert.equal(downloads.length, 1);
	elements.get("sale-delivery-place").value = "QINGDAO";
	delete elements.get("sale-form").reportValidity;
	document.getElementById("sale-price").value = "1.50";
	document.getElementById("sale-unit").value = "USC/LB";
	document.getElementById("sale-quantity").value = "100";
	firstCheck.checked = true;
	firstCheck.events.change();
	firstQuantity.value = "100";
	firstUnit.value = "MT";
	await elements.get("sale-form").events.submit({ preventDefault() {} });
	const centsPayload = JSON.parse(calls.filter((item) => item.options.method === "POST" && item.url === "/api/orders/5/sales")[1].options.body);
	assert.equal(centsPayload.currency, "USD");
	assert.equal(centsPayload.price_currency, "USC");
	document.getElementById("sale-price").value = "1";
	document.getElementById("sale-quantity").value = "453.59237";
	document.getElementById("sale-quantity-unit").value = "KG";
	firstCheck.checked = true;
	firstCheck.events.change();
	firstQuantity.value = "999";
	firstUnit.value = "LB";
	await elements.get("sale-form").events.submit({ preventDefault() {} });
	assert.equal(notice, "sale.waybill_invalid");
	firstCheck.checked = true;
	firstCheck.events.change();
	firstQuantity.value = "1000";
	firstUnit.value = "LB";
	await elements.get("sale-form").events.submit({ preventDefault() {} });
	secondCheck.checked = false;
	secondCheck.events.change();
	firstCheck.checked = false;
	firstCheck.events.change();
	document.getElementById("sale-price").value = "2";
	document.getElementById("sale-quantity").value = "10";
	document.getElementById("sale-quantity-unit").value = "MT";
	await elements.get("sale-form").events.submit({ preventDefault() {} });
	const unassigned = calls.filter((item) => item.options.method === "POST"
		&& item.url === "/api/orders/5/sales").at(-1);
	assert.deepEqual(JSON.parse(unassigned.options.body).waybills, []);
});
