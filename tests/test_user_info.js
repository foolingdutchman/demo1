const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const frontend = path.join(__dirname, "..", "frontend");
const app = fs.readFileSync(path.join(frontend, "app.js"), "utf8");
const userInfo = fs.readFileSync(path.join(frontend, "user_info.js"), "utf8");
const page = fs.readFileSync(path.join(frontend, "user_info.html"), "utf8");

function element(tag = "") {
	const node = {
		tag, children: [], events: {}, textContent: "", value: "", href: "",
		disabled: false, hidden: false, dataset: {}, attributes: {},
		append(...items) { this.children.push(...items); },
		replaceChildren(...items) { this.children = items; },
		addEventListener(name, callback) { this.events[name] = callback; },
		setAttribute(name, value) { this.attributes[name] = String(value); },
		remove() { this.removed = true; },
		querySelector(selector) {
			if (selector === ".editor") {
				return this.children.find((item) => item.className === "editor") || null;
			}
			return null;
		},
		reset() {},
	};
	return node;
}

test("profile navigation manages account, companies, suppliers and sales customers", async () => {
	assert.match(page, /data-profile-tab="account"/);
	assert.match(page, /data-profile-tab="companies"/);
	assert.match(page, /data-profile-tab="suppliers"/);
	assert.match(page, /data-profile-tab="customers"/);
	const elements = new Map();
	const tabs = ["account", "companies", "suppliers", "customers"].map((name) => {
		const tab = element("button");
		tab.dataset.profileTab = name;
		return tab;
	});
	const document = {
		documentElement: { lang: "zh-CN" },
		addEventListener() {},
		createElement: element,
		querySelectorAll(selector) {
			return selector === "[data-profile-tab]" ? tabs : [];
		},
		getElementById(id) {
			if (!elements.has(id)) elements.set(id, element());
			return elements.get(id);
		},
	};
	const calls = [];
	let companies = [
		{
			id: "default", company_name: "Default Company",
			company_name_zh: "默认公司", company_address: "Default Address",
		},
		{
			id: "8", company_name: "Extra Company",
			company_address: "Extra Address",
		},
	];
	let suppliers = [
		{
			id: 4, short_name: "SUP", company_name: "Supplier Company",
			company_address: "Supplier Address",
		},
		{
			id: 5, short_name: "CUS", company_name: "Customer Company",
			company_address: "Customer Address",
		},
	];
	const context = vm.createContext({
		document,
		window: { document, location: { href: "" } },
		location: { search: "" },
		FormData: class {
			constructor(form) { this.form = form; }
			entries() {
				return [
					["current_password", "OldPass123"],
					["new_password", "NewPass123"],
					["confirm_password", "NewPass123"],
				];
			}
		},
		App: {
			t(key) { return key; },
			setNotice() {},
			async api(path, options = {}) {
				calls.push({ path, options });
				if (path === "/api/session") {
					return { authenticated: true, user: { username: "tester" } };
				}
				if (path === "/api/user-profile" && !options.method) {
					return { profile: {
						username: "tester",
						company_name: "Default Company",
						company_address: "Default Address",
					} };
				}
				if (path === "/api/company-profiles" && !options.method) {
					return { profiles: companies };
				}
				if (path === "/api/suppliers" && !options.method) return { suppliers };
				if (path === "/api/sales") return {
					sales: [{ id: 2, buyer_id: 5, seller_id: "default" }],
				};
				if (path === "/api/user-password" && options.method === "PATCH") return { ok: true };
				if (path === "/api/user-profile" && options.method === "PATCH") {
					companies[0] = { ...companies[0], ...JSON.parse(options.body) };
					return { ok: true };
				}
				if (path.startsWith("/api/company-profiles/") && options.method === "PATCH") {
					companies[1] = { ...companies[1], ...JSON.parse(options.body) };
					return { id: 8 };
				}
				if (path.startsWith("/api/suppliers/") && options.method === "PATCH") {
					const id = Number(path.split("/").at(-1));
					suppliers = suppliers.map((item) => item.id === id
						? { ...item, ...JSON.parse(options.body) } : item);
					return { supplier: suppliers.find((item) => item.id === id) };
				}
				return { ok: true };
			},
		},
	});
	vm.runInContext(app, context);
	vm.runInContext(userInfo, context);
	vm.runInContext("initAuthenticatedPage = async () => true", context);
	await vm.runInContext("initUserInfoPage()", context);

	const panel = elements.get("profile-panel");
	assert.equal(panel.children[1].children[0].children[1].value, "tester");
	panel.children[2].children[0].events.click();
	assert.equal(panel.children.at(-1).className, "editor");
	await panel.children.at(-1).events.submit({ preventDefault() {} });
	assert.equal(calls.some((call) => call.path === "/api/user-password"), true);

	tabs[1].events.click();
	assert.equal(panel.children[1].children.length, 2);
	panel.children[1].children[0].children[1].children[0].events.click();
	const companyEditor = panel.children.at(-1);
	companyEditor.children[1].children[0].children[1].value = "Default Edited";
	await companyEditor.events.submit({ preventDefault() {} });
	assert.equal(
		JSON.parse(calls.find((call) => call.path === "/api/user-profile"
			&& call.options.method === "PATCH").options.body).company_name,
		"Default Edited",
	);

	tabs[2].events.click();
	assert.equal(panel.children[1].children.length, 2);
	panel.children[1].children[0].children[1].children[0].events.click();
	const supplierEditor = panel.children.at(-1);
	supplierEditor.children[1].children[1].children[1].value = "Supplier Edited";
	await supplierEditor.events.submit({ preventDefault() {} });
	assert.equal(
		JSON.parse(calls.find((call) => call.path === "/api/suppliers/4"
			&& call.options.method === "PATCH").options.body).company_name,
		"Supplier Edited",
	);

	tabs[3].events.click();
	assert.equal(panel.children[1].children.length, 1);
	assert.equal(panel.children[1].children[0].children[0].children[0].textContent, "Customer Company");
});
