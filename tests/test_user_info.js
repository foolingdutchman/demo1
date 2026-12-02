const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const frontend = path.join(__dirname, "..", "frontend");
const app = fs.readFileSync(path.join(frontend, "app.js"), "utf8");
const userInfo = fs.readFileSync(path.join(frontend, "user_info.js"), "utf8");

function element() {
	return {
		children: [], events: {}, textContent: "", value: "", href: "", disabled: false,
		append(...items) { this.children.push(...items); },
		replaceChildren(...items) { this.children = items; },
		addEventListener(name, callback) { this.events[name] = callback; },
		reset() {},
	};
}

test("authenticated username links to profile and profile form saves values", async () => {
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
	const calls = [];
	let additionalProfiles = [];
	const window = { document, location: { href: "" } };
	const context = vm.createContext({
		document, window, location: { search: "" }, FormData: class {
			entries() { return []; }
		},
		App: {
			t(key, values = {}) { return values.username ? `${key}:${values.username}` : key; },
			setNotice() {},
			async api(path, options = {}) {
				calls.push({ path, options });
				if (path === "/api/session") {
					return { authenticated: true, user: { username: "tester" } };
				}
				if (path === "/api/company-profiles" && !options.method) {
					return { profiles: [{ id: "default", company_name: "Existing Company" }, ...additionalProfiles] };
				}
				if (path === "/api/company-profiles" && options.method === "POST") {
					additionalProfiles = [{ id: "8", ...JSON.parse(options.body) }];
					return { id: 8 };
				}
				if (path === "/api/company-profiles/8" && options.method === "PATCH") {
					additionalProfiles = [{ id: "8", ...JSON.parse(options.body) }];
					return { id: 8 };
				}
				if (!options.method) {
					return {
						profile: {
							username: "tester",
							company_name: "Existing Company",
							company_address: "",
							company_name_zh: "原公司",
							company_address_zh: "原地址",
							foreign_bank_account: "",
							cny_bank_account: "",
						},
					};
				}
				return { ok: true };
			},
		},
	});
	vm.runInContext(app, context);
	vm.runInContext(userInfo, context);
	assert.equal(
		await vm.runInContext("initAuthenticatedPage('user_info.html')", context),
		true,
	);
	assert.equal(elements.get("username").children[0].href, "user_info.html");
	assert.equal(elements.get("username").children[0].textContent, "site.logged_in:tester");
	await vm.runInContext("initUserInfoPage()", context);
	assert.equal(elements.get("profile-company-name-zh").value, "原公司");
	assert.equal(elements.get("profile-company-address-zh").value, "原地址");
	elements.get("profile-company-name").value = "Updated Company";
	elements.get("profile-company-name-zh").value = "新公司";
	elements.get("profile-company-address-zh").value = "新地址";
	await elements.get("profile-form").events.submit({ preventDefault() {} });
	const payload = JSON.parse(
		calls.find((call) => call.path === "/api/user-profile" && call.options.method === "PATCH")
			.options.body,
	);
	assert.equal(payload.company_name, "Updated Company");
	assert.equal(payload.company_name_zh, "新公司");
	assert.equal(payload.company_address_zh, "新地址");
	assert.equal(elements.get("profile-status").textContent, "profile.saved");
	elements.get("company-profile-name").value = "Second Company";
	elements.get("company-profile-address").value = "Second Address";
	elements.get("company-profile-name-zh").value = "第二公司";
	elements.get("company-profile-address-zh").value = "第二地址";
	await elements.get("company-profile-form").events.submit({ preventDefault() {} });
	const companyPayload = JSON.parse(
		calls.find((call) => call.path === "/api/company-profiles" && call.options.method === "POST").options.body,
	);
	assert.equal(companyPayload.company_name, "Second Company");
	assert.equal(companyPayload.company_address, "Second Address");
	assert.equal(companyPayload.company_name_zh, "第二公司");
	assert.equal(companyPayload.company_address_zh, "第二地址");
	assert.equal(elements.get("company-profile-select").value, "8");
	assert.equal(elements.get("company-profile-name-zh").value, "第二公司");
	assert.equal(elements.get("company-profile-address-zh").value, "第二地址");
	elements.get("company-profile-name").value = "Edited Company";
	elements.get("company-profile-address-zh").value = "";
	await elements.get("company-profile-form").events.submit({ preventDefault() {} });
	const update = calls.find((call) => call.path === "/api/company-profiles/8");
	assert.equal(update.options.method, "PATCH");
	assert.equal(JSON.parse(update.options.body).company_name, "Edited Company");
	assert.equal(JSON.parse(update.options.body).company_address_zh, "");
	elements.get("company-profile-select").value = "";
	elements.get("company-profile-select").events.change();
	assert.equal(elements.get("company-profile-name-zh").value, "");
	assert.equal(elements.get("company-profile-address-zh").value, "");
});
