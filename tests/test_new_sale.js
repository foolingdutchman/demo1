const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const app = fs.readFileSync(path.join(__dirname, "..", "frontend", "app.js"), "utf8");
const sale = fs.readFileSync(path.join(__dirname, "..", "frontend", "new_sale.js"), "utf8");
const page = fs.readFileSync(path.join(__dirname, "..", "frontend", "new_sale.html"), "utf8");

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
	for (const unit of ["USD/MT", "CNY/MT", "USD/LB", "CNY/LB", "USD/KG", "CNY/KG"]) {
		assert.ok(page.includes(`value="${unit}"`));
	}
	const elements = new Map();
	const document = {
		addEventListener() {},
		createElement: element,
		getElementById(id) {
			if (!elements.has(id)) elements.set(id, element());
			return elements.get(id);
		},
	};
	const calls = [];
	const sales = [];
	const context = vm.createContext({
		document, window: {}, location: { search: "?id=5" }, URLSearchParams,
		FormData: class {
			entries() { return Object.entries({
				short_name: "BUY", company_name: "Buyer", company_address: "Address", bank_account: "",
			}); }
		},
		App: {
			t(key) { return key; },
			setNotice(message) { if (message) throw new Error(message); },
			async api(url, options = {}) {
				calls.push({ url, options });
				if (url === "/api/orders/5") return { order: { id: 5 } };
				if (url === "/api/company-profiles") return { profiles: [
					{ id: "default", company_name: null, company_address: null },
					{ id: "9", company_name: "Seller", company_address: "Seller Address" },
				] };
				if (url === "/api/suppliers" && options.method === "POST") {
					return { supplier: { id: 4, short_name: "BUY", company_name: "Buyer", company_address: "Address" } };
				}
				if (url === "/api/suppliers") return { suppliers: [] };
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
	vm.runInContext(app, context);
	vm.runInContext(sale, context);
	vm.runInContext("initAuthenticatedPage = async () => true", context);
	await vm.runInContext("initNewSalePage()", context);
	assert.equal(elements.get("sale-back").href, "order_docs.html?id=5");
	assert.equal(elements.get("sale-seller").children[1].disabled, true);
	await elements.get("sale-buyer-form").events.submit({ preventDefault() {} });
	assert.equal(elements.get("sale-buyer").value, "4");
	elements.get("sale-seller").value = "9";
	elements.get("sale-seller").events.change();
	assert.match(document.getElementById("sale-seller-details").textContent, /Seller Address/);
	assert.match(document.getElementById("sale-buyer-details").textContent, /Address/);
	document.getElementById("sale-unit").value = "USD/KG";
	document.getElementById("sale-price").value = "1.25";
	document.getElementById("sale-quantity").value = "200";
	document.getElementById("sale-quantity-unit").value = "MT";
	document.getElementById("sale-delivery").value = "2027-01-10";
	await elements.get("sale-form").events.submit({ preventDefault() {} });
	const payload = JSON.parse(calls.find((item) => item.url === "/api/orders/5/sales" && item.options.method === "POST").options.body);
	assert.equal(payload.buyer_id, "4");
	assert.equal(payload.seller_id, "9");
	assert.equal(payload.price_unit, "KG");
	assert.equal(payload.currency, "USD");
	assert.equal(payload.quantity, "200");
	assert.equal(payload.quantity_unit, "MT");
	assert.equal(elements.get("sale-status").textContent, "sale.saved");
	assert.match(elements.get("sale-list").children[0].textContent, /Buyer.*1.25 USD\/KG.*200 MT.*sale.total_amount: 250000.00 USD/);
	assert.equal(elements.get("sale-price").value, "");
	document.getElementById("sale-price").value = "1.50";
	document.getElementById("sale-quantity").value = "100";
	await elements.get("sale-form").events.submit({ preventDefault() {} });
	assert.equal(elements.get("sale-list").children.length, 2);
});
