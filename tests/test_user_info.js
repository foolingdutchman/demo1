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
		contains(target) {
			return this === target || this.children.some((item) => item.contains?.(target));
		},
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
	let profile = {
		username: "tester", mail_address: "old@example.com",
		company_name: "Default Company", company_address: "Default Address",
	};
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
					return { profile };
				}
				if (path === "/api/company-profiles" && !options.method) {
					return { profiles: companies };
				}
				if (path === "/api/suppliers" && !options.method) return { suppliers };
				if (path === "/api/sales") return {
					sales: [{ id: 2, buyer_id: 5, seller_id: "default" }],
				};
				if (path === "/api/mail-verification" && options.method === "POST") {
					profile = { ...profile, pending_mail_address: JSON.parse(options.body).mail_address };
					return { ok: true };
				}
				if (path === "/api/mail-verification/confirm" && options.method === "POST") {
					profile = { ...profile, mail_address: profile.pending_mail_address,
						mail_address_verified: true, pending_mail_address: null };
					return { ok: true };
				}
				if (path === "/api/mail-reading-key" && options.method === "POST") return { ok: true };
				if (path === "/api/mail-reading-key/reveal" && options.method === "POST") {
					if (JSON.parse(options.body).code !== "87654321") throw new Error("invalid code");
					return { mail_read_key: "test-only-reading-key" };
				}
				if (path === "/api/user-password" && options.method === "PATCH") return { ok: true };
				if (path === "/api/user-profile" && options.method === "PATCH") {
					const values = JSON.parse(options.body);
					profile = { ...profile, ...values };
					if (values.company_name !== undefined) companies[0] = { ...companies[0], ...values };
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
	assert.equal(panel.children[1].className, "fields account-fields");
	assert.match(page, /\.account-fields\s*\{\s*grid-template-columns:\s*1fr;/);
	assert.equal(panel.children[1].children[0].children[1].value, "tester");
	assert.equal(panel.children[1].children[2].children[1].type, "password");
	assert.equal(panel.children[1].children[2].children[1].value, "********");
	assert.equal(panel.children[1].children[2].children[2].disabled, true);
	panel.children[2].children[0].events.click();
	assert.equal(panel.children.at(-1).className, "editor");
	await panel.children.at(-1).events.submit({ preventDefault() {} });
	assert.equal(calls.some((call) => call.path === "/api/user-password"), true);
	assert.equal(panel.children[1].children[1].children[1].value, "old@example.com");
	panel.children[2].children[1].events.click();
	const mailEditor = panel.children.at(-1);
	assert.equal(mailEditor.children[0].children[1].type, "email");
	mailEditor.children[0].children[1].value = "new@example.com";
	await mailEditor.events.submit({ preventDefault() {} });
	assert.equal(panel.children[1].children[1].children[1].value, "old@example.com");
	const verificationEditor = panel.children.at(-1);
	verificationEditor.children[1].children[1].value = "12345678";
	await verificationEditor.events.submit({ preventDefault() {} });
	assert.equal(panel.children[1].children[1].children[1].value, "new@example.com");
	const keyInput = panel.children[1].children[2].children[1];
	const viewKey = panel.children[1].children[2].children[2];
	assert.equal(viewKey.disabled, false);
	await viewKey.events.click();
	assert.equal(keyInput.value, "********");
	const keyEditor = panel.children.at(-1);
	keyEditor.children[1].children[1].value = "wrong";
	await keyEditor.events.submit({ preventDefault() {} });
	assert.equal(keyInput.value, "********");
	keyEditor.children[1].children[1].value = "87654321";
	await keyEditor.events.submit({ preventDefault() {} });
	assert.equal(keyInput.type, "text");
	assert.equal(keyInput.value, "test-only-reading-key");
	assert.equal(keyEditor.removed, true);
	await viewKey.events.click();
	assert.equal(keyInput.type, "password");
	assert.equal(keyInput.value, "********");
	assert.deepEqual(
		JSON.parse(calls.find((call) => call.path === "/api/mail-verification").options.body),
		{ mail_address: "new@example.com" },
	);
	assert.deepEqual(JSON.parse(calls.find((call) => call.path === "/api/mail-verification/confirm").options.body),
		{ code: "12345678" });

	tabs[1].events.click();
	assert.equal(panel.children[1].children.length, 2);
	panel.children[1].children[0].children[1].children[0].events.click();
	const companyEditor = panel.children.at(-1);
	companyEditor.children[1].children[0].children[1].value = "Default Edited";
	await companyEditor.events.submit({ preventDefault() {} });
	assert.equal(
		JSON.parse(calls.find((call) => call.path === "/api/user-profile"
			&& call.options.method === "PATCH" && JSON.parse(call.options.body).company_name).options.body).company_name,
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
