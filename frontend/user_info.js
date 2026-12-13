async function initUserInfoPage() {
	const next = "user_info.html";
	if (!await initAuthenticatedPage(next)) return;
	document.title = `${App.t("profile.title")} - ${App.t("site.title")}`;
	const panel = document.getElementById("profile-panel");
	const status = document.getElementById("profile-status");
	let profile = null;
	let companies = [];
	let suppliers = [];
	let sales = [];
	let activeTab = "account";
	let hideReadKey = () => {};
	document.addEventListener("visibilitychange", () => {
		if (document.hidden) hideReadKey();
	});
	window.addEventListener?.("pagehide", () => hideReadKey());

	function element(tag, className = "", text = "") {
		const node = document.createElement(tag);
		if (className) node.className = className;
		if (text) node.textContent = text;
		return node;
	}

	function button(text, className = "") {
		const node = element("button", className, text);
		node.type = "button";
		return node;
	}

	function field(labelKey, name, value = "", options = {}) {
		const label = element("label");
		label.append(element("span", "", App.t(labelKey)));
		const input = element(options.multiline ? "textarea" : "input");
		input.name = name;
		input.value = value ?? "";
		input.maxLength = options.maxLength || 2000;
		input.required = Boolean(options.required);
		input.type = options.type || "text";
		if (options.autocomplete) input.autocomplete = options.autocomplete;
		if (options.readonly) input.readOnly = true;
		label.append(input);
		return { label, input };
	}

	function formActions(saveText, onCancel) {
		const actions = element("div", "actions");
		const save = element("button", "", App.t(saveText));
		save.type = "submit";
		actions.append(save);
		if (onCancel) {
			const cancel = button(App.t("site.cancel"), "secondary");
			cancel.addEventListener("click", onCancel);
			actions.append(cancel);
		}
		return { actions, save };
	}

	function resetNotice(message = "") {
		App.setNotice("");
		status.textContent = message;
	}

	function renderCompanyList(items, onEdit, onAdd) {
		const list = element("div", "entity-list");
		for (const item of items) {
			const row = element("div", "entity-item");
			const info = element("div");
			info.append(element(
				"div",
				"entity-name",
				item.company_name || item.short_name || "—",
			));
			info.append(element("div", "entity-detail", [
				item.company_name_zh,
				item.company_address,
				item.company_address_zh,
				item.foreign_bank_account
					? `${App.t("profile.foreign_bank_account")}: ${item.foreign_bank_account}`
					: "",
				item.cny_bank_account
					? `${App.t("profile.cny_bank_account")}: ${item.cny_bank_account}`
					: "",
				item.bank_account ? `${App.t("supplier.bank_account")}: ${item.bank_account}` : "",
			].filter(Boolean).join("\n")));
			const actions = element("div", "entity-actions");
			const edit = button(App.t("profile.edit"));
			edit.addEventListener("click", () => onEdit(item));
			actions.append(edit);
			row.append(info, actions);
			list.append(row);
		}
		if (!items.length) list.append(element("div", "empty", App.t("profile.empty")));
		const add = button(App.t(onAdd.label), "secondary");
		add.addEventListener("click", onAdd.action);
		return { list, add };
	}

	function renderAccount() {
		hideReadKey();
		panel.replaceChildren();
		const header = element("div", "profile-panel-header");
		header.append(element("h2", "", App.t("profile.account")));
		panel.append(header);
		const username = field("auth.username", "username", profile.username, { readonly: true });
		const mailAddress = field("profile.mail_address", "mail_address", profile.mail_address, { readonly: true });
		if (profile.mail_address) {
			mailAddress.label.append(element("span", "meta", App.t(
				profile.mail_address_verified ? "mail.verified" : "mail.unverified",
			)));
		}
		const details = element("div", "fields account-fields");
		details.append(username.label, mailAddress.label);
		const readKey = field("mail.read_key", "mail_read_key", "********", {
			readonly: true, type: "password", autocomplete: "off",
		});
		const viewKey = button(App.t("mail.view_key"), "secondary");
		viewKey.disabled = !profile.mail_address_verified;
		hideReadKey = () => {
			readKey.input.type = "password";
			readKey.input.value = "********";
			viewKey.textContent = App.t("mail.view_key");
		};
		viewKey.addEventListener("click", async () => {
			if (readKey.input.type === "text") {
				hideReadKey();
				return;
			}
			viewKey.disabled = true;
			resetNotice();
			try {
				await App.api("/api/mail-reading-key", {
					method: "POST", headers: { "Content-Type": "application/json" }, body: "{}",
				});
				status.textContent = App.t("mail.key_code_sent");
				if (panel.contains(readKey.input) && !document.hidden) {
					renderKeyVerification(readKey.input, viewKey);
				}
			} catch (error) {
				handleUnauthorized(error, next);
			} finally {
				viewKey.disabled = false;
			}
		});
		readKey.label.append(viewKey, element("span", "meta", App.t("mail.read_key_hint")));
		details.append(readKey.label);
		const editPassword = button(App.t("profile.change_password"));
		editPassword.addEventListener("click", renderPasswordEditor);
		const editMail = button(App.t("profile.edit_mail_address"), "secondary");
		editMail.addEventListener("click", renderMailEditor);
		const actions = element("div", "actions");
		actions.append(editPassword, editMail);
		if (profile.pending_mail_address) {
			const verify = button(App.t("mail.verify"), "secondary");
			verify.addEventListener("click", renderMailVerification);
			actions.append(verify);
		}
		if (profile.mail_address) {
			const unbind = button(App.t("mail.unbind"), "secondary");
			unbind.addEventListener("click", async () => {
				if (!await App.confirm(App.t("mail.confirm_unbind"))) return;
				unbind.disabled = true;
				try {
					await App.api("/api/user-profile", {
						method: "PATCH",
						headers: { "Content-Type": "application/json" },
						body: JSON.stringify({ mail_address: "" }),
					});
					await loadProfile();
					resetNotice(App.t("profile.saved"));
					renderAccount();
				} catch (error) {
					handleUnauthorized(error, next);
				} finally {
					unbind.disabled = false;
				}
			});
			actions.append(unbind);
		}
		panel.append(details, actions);
	}

	function renderKeyVerification(keyInput, viewButton) {
		panel.querySelector?.(".editor")?.remove();
		const editor = element("form", "editor");
		editor.append(element("p", "meta", App.t("mail.code_for", { address: profile.mail_address })));
		const code = field("mail.key_view_code", "code", "", { required: true, maxLength: 8 });
		code.input.inputMode = "numeric";
		code.input.autocomplete = "one-time-code";
		const { actions, save } = formActions("mail.view_key", renderAccount);
		editor.append(code.label, actions);
		editor.addEventListener("submit", async (event) => {
			event.preventDefault();
			save.disabled = true;
			resetNotice();
			try {
				const result = await App.api("/api/mail-reading-key/reveal", {
					method: "POST", headers: { "Content-Type": "application/json" },
					body: JSON.stringify({ code: code.input.value }),
				});
				if (typeof result.mail_read_key !== "string" || !result.mail_read_key) {
					throw new Error(App.t("mail.key_view_failed"));
				}
				if (panel.contains(keyInput) && !document.hidden) {
					keyInput.type = "text";
					keyInput.value = result.mail_read_key;
					viewButton.textContent = App.t("mail.hide_key");
				}
				code.input.value = "";
				editor.remove();
			} catch (error) {
				handleUnauthorized(error, next);
			} finally {
				save.disabled = false;
			}
		});
		panel.append(editor);
	}

	function renderMailEditor() {
		panel.querySelector?.(".editor")?.remove();
		const editor = element("form", "editor");
		const mailAddress = field("profile.mail_address", "mail_address", profile.mail_address, {
			type: "email", maxLength: 254, autocomplete: "email", required: true,
		});
		const { actions, save } = formActions("mail.send_code", renderAccount);
		editor.append(mailAddress.label, actions);
		editor.addEventListener("submit", async (event) => {
			event.preventDefault();
			resetNotice();
			save.disabled = true;
			try {
				await App.api("/api/mail-verification", {
					method: "POST",
					headers: { "Content-Type": "application/json" },
					body: JSON.stringify({ mail_address: mailAddress.input.value }),
				});
				await loadProfile();
				status.textContent = App.t("mail.code_sent");
				renderAccount();
				renderMailVerification();
			} catch (error) {
				handleUnauthorized(error, next);
			} finally {
				save.disabled = false;
			}
		});
		panel.append(editor);
	}

	function renderMailVerification() {
		panel.querySelector?.(".editor")?.remove();
		const editor = element("form", "editor");
		editor.append(element("p", "meta", App.t("mail.code_for", {
			address: profile.pending_mail_address,
		})));
		const code = field("mail.code", "code", "", { required: true, maxLength: 8 });
		code.input.inputMode = "numeric";
		code.input.autocomplete = "one-time-code";
		const { actions, save } = formActions("mail.verify", renderAccount);
		editor.append(code.label, actions);
		editor.addEventListener("submit", async (event) => {
			event.preventDefault();
			resetNotice();
			save.disabled = true;
			try {
				await App.api("/api/mail-verification/confirm", {
					method: "POST",
					headers: { "Content-Type": "application/json" },
					body: JSON.stringify({ code: code.input.value }),
				});
				await loadProfile();
				status.textContent = App.t("mail.bound");
				renderAccount();
			} catch (error) {
				handleUnauthorized(error, next);
			} finally {
				save.disabled = false;
			}
		});
		panel.append(editor);
	}

	function renderPasswordEditor() {
		const existing = panel.querySelector?.(".editor");
		existing?.remove();
		const editor = element("form", "editor");
		editor.id = "password-form";
		const fields = element("div", "fields");
		fields.append(
			field("profile.current_password", "current_password", "", {
				type: "password", required: true, autocomplete: "current-password",
			}).label,
			field("profile.new_password", "new_password", "", {
				type: "password", required: true, autocomplete: "new-password",
			}).label,
			field("profile.confirm_password", "confirm_password", "", {
				type: "password", required: true, autocomplete: "new-password",
			}).label,
		);
		const { actions, save } = formActions("profile.change_password", renderAccount);
		editor.append(fields, actions);
		editor.addEventListener("submit", async (event) => {
			event.preventDefault();
			resetNotice();
			save.disabled = true;
			try {
				await App.api("/api/user-password", {
					method: "PATCH",
					headers: { "Content-Type": "application/json" },
					body: JSON.stringify(Object.fromEntries(new FormData(editor).entries())),
				});
				status.textContent = App.t("profile.password_changed");
				renderAccount();
			} catch (error) {
				handleUnauthorized(error, next);
			} finally {
				save.disabled = false;
			}
		});
		panel.append(editor);
	}

	function companyValues(item) {
		return {
			company_name: item?.company_name || "",
			company_name_zh: item?.company_name_zh || "",
			company_address: item?.company_address || "",
			company_address_zh: item?.company_address_zh || "",
			foreign_bank_account: item?.foreign_bank_account || "",
			cny_bank_account: item?.cny_bank_account || "",
		};
	}

	function renderCompanyEditor(item = null) {
		const editor = element("form", "editor");
		editor.append(element("h2", "", App.t(item ? "profile.edit_company" : "sale.new_profile")));
		const fields = element("div", "fields");
		const values = companyValues(item);
		const inputs = [
			field("profile.company_name", "company_name", values.company_name, { required: true, maxLength: 500 }),
			field("profile.company_name_zh", "company_name_zh", values.company_name_zh, { maxLength: 500 }),
			field("profile.company_address", "company_address", values.company_address, { required: true, multiline: true }),
			field("profile.company_address_zh", "company_address_zh", values.company_address_zh, { multiline: true }),
			field("profile.foreign_bank_account", "foreign_bank_account", values.foreign_bank_account, { multiline: true }),
			field("profile.cny_bank_account", "cny_bank_account", values.cny_bank_account, { multiline: true }),
		];
		for (const input of inputs) fields.append(input.label);
		const { actions, save } = formActions("profile.save", renderCompanies);
		editor.append(fields, actions);
		editor.addEventListener("submit", async (event) => {
			event.preventDefault();
			resetNotice();
			save.disabled = true;
			const values = Object.fromEntries(inputs.map(({ input }) => [input.name, input.value]));
			const isDefault = item?.id === "default";
			const path = isDefault
				? "/api/user-profile"
				: item
					? `/api/company-profiles/${item.id}`
					: "/api/company-profiles";
			try {
				const result = await App.api(path, {
					method: isDefault || item ? "PATCH" : "POST",
					headers: { "Content-Type": "application/json" },
					body: JSON.stringify(values),
				});
				status.textContent = App.t("profile.saved");
				await Promise.all([loadProfile(), loadCompanies()]);
				renderCompanies(result?.id ? String(result.id) : item?.id);
			} catch (error) {
				handleUnauthorized(error, next);
			} finally {
				save.disabled = false;
			}
		});
		panel.querySelector?.(".editor")?.remove();
		panel.append(editor);
	}

	function renderCompanies() {
		activeTab = "companies";
		panel.replaceChildren();
		panel.append(element("h2", "", App.t("profile.companies")));
		const rendered = renderCompanyList(companies, renderCompanyEditor, {
			label: "profile.add_company",
			action: () => renderCompanyEditor(),
		});
		panel.append(rendered.list);
		const actions = element("div", "actions");
		actions.append(rendered.add);
		panel.append(actions);
	}

	function supplierValues(item) {
		return {
			short_name: item?.short_name || "",
			company_name: item?.company_name || "",
			company_address: item?.company_address || "",
			bank_account: item?.bank_account || "",
		};
	}

	function renderSupplierEditor(item = null, returnToCustomers = false) {
		const editor = element("form", "editor");
		editor.append(element("h2", "", App.t(item
			? "profile.edit_supplier"
			: returnToCustomers ? "profile.add_customer" : "profile.add_supplier")));
		const values = supplierValues(item);
		const fields = element("div", "fields");
		const inputs = [
			field("supplier.short_name", "short_name", values.short_name, { required: true, maxLength: 200 }),
			field("supplier.company_name", "company_name", values.company_name, { required: true, maxLength: 500 }),
			field("supplier.address", "company_address", values.company_address, { required: true, multiline: true }),
			field("supplier.bank_account", "bank_account", values.bank_account, { multiline: true }),
		];
		for (const input of inputs) fields.append(input.label);
		const returnRenderer = returnToCustomers ? renderCustomers : renderSuppliers;
		const { actions, save } = formActions("supplier.save", returnRenderer);
		editor.append(fields, actions);
		editor.addEventListener("submit", async (event) => {
			event.preventDefault();
			resetNotice();
			save.disabled = true;
			const values = Object.fromEntries(inputs.map(({ input }) => [input.name, input.value]));
			try {
				await App.api(item ? `/api/suppliers/${item.id}` : "/api/suppliers", {
					method: item ? "PATCH" : "POST",
					headers: { "Content-Type": "application/json" },
					body: JSON.stringify(values),
				});
				status.textContent = App.t("supplier.saved");
				await loadSuppliers();
				returnRenderer();
			} catch (error) {
				handleUnauthorized(error, next);
			} finally {
				save.disabled = false;
			}
		});
		panel.querySelector?.(".editor")?.remove();
		panel.append(editor);
	}

	function renderSuppliers() {
		activeTab = "suppliers";
		panel.replaceChildren();
		panel.append(element("h2", "", App.t("profile.suppliers")));
		const rendered = renderCompanyList(suppliers, (item) => renderSupplierEditor(item), {
			label: "profile.add_supplier",
			action: () => renderSupplierEditor(),
		});
		panel.append(rendered.list);
		const actions = element("div", "actions");
		actions.append(rendered.add);
		panel.append(actions);
	}

	function renderCustomers() {
		activeTab = "customers";
		panel.replaceChildren();
		panel.append(element("h2", "", App.t("profile.customers")));
		const customerIds = new Set(sales.map((sale) => String(sale.buyer_id)));
		const customers = suppliers.filter((supplier) => customerIds.has(String(supplier.id)));
		const rendered = renderCompanyList(customers, (item) => renderSupplierEditor(item, true), {
			label: "profile.add_customer",
			action: () => renderSupplierEditor(null, true),
		});
		panel.append(rendered.list);
		const actions = element("div", "actions");
		actions.append(rendered.add);
		panel.append(actions);
	}

	function render() {
		hideReadKey();
		for (const tab of document.querySelectorAll("[data-profile-tab]")) {
			tab.setAttribute("aria-current", tab.dataset.profileTab === activeTab ? "page" : "false");
		}
		({ account: renderAccount, companies: renderCompanies,
			suppliers: renderSuppliers, customers: renderCustomers }[activeTab])();
	}

	async function loadProfile() {
		const data = await App.api("/api/user-profile");
		if (!data.profile) throw new Error(App.t("profile.invalid"));
		profile = data.profile;
	}

	async function loadCompanies() {
		const data = await App.api("/api/company-profiles");
		if (!Array.isArray(data.profiles)) throw new Error(App.t("sale.profile_invalid"));
		companies = data.profiles;
	}

	async function loadSuppliers() {
		const [supplierData, salesData] = await Promise.all([
			App.api("/api/suppliers"), App.api("/api/sales"),
		]);
		if (!Array.isArray(supplierData.suppliers) || !Array.isArray(salesData.sales)) {
			throw new Error(App.t("supplier.list_invalid"));
		}
		suppliers = supplierData.suppliers;
		sales = salesData.sales;
	}

	for (const tab of document.querySelectorAll("[data-profile-tab]")) {
		tab.addEventListener("click", () => {
			activeTab = tab.dataset.profileTab;
			render();
		});
	}

	try {
		await Promise.all([loadProfile(), loadCompanies(), loadSuppliers()]);
		render();
	} catch (error) {
		handleUnauthorized(error, next);
	}
}
