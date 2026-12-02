async function initUserInfoPage() {
	const next = "user_info.html";
	if (!await initAuthenticatedPage(next)) return;
	document.title = `${App.t("profile.title")} - ${App.t("site.title")}`;
	const form = document.getElementById("profile-form");
	const save = document.getElementById("profile-save");
	const passwordForm = document.getElementById("password-form");
	const passwordSave = document.getElementById("profile-password-save");
	const status = document.getElementById("profile-status");
	const fields = {
		company_name: document.getElementById("profile-company-name"),
		company_address: document.getElementById("profile-company-address"),
		company_name_zh: document.getElementById("profile-company-name-zh"),
		company_address_zh: document.getElementById("profile-company-address-zh"),
		foreign_bank_account: document.getElementById("profile-foreign-bank"),
		cny_bank_account: document.getElementById("profile-cny-bank"),
	};
	const profileForm = document.getElementById("company-profile-form");
	const profileSelect = document.getElementById("company-profile-select");
	const profileSave = document.getElementById("company-profile-save");
	const companyFields = {
		company_name: document.getElementById("company-profile-name"),
		company_address: document.getElementById("company-profile-address"),
		company_name_zh: document.getElementById("company-profile-name-zh"),
		company_address_zh: document.getElementById("company-profile-address-zh"),
		foreign_bank_account: document.getElementById("company-profile-foreign-bank"),
		cny_bank_account: document.getElementById("company-profile-cny-bank"),
	};
	let profiles = [];

	function displayCompanyProfile() {
		const selected = profiles.find((item) => String(item.id) === profileSelect.value);
		for (const [key, input] of Object.entries(companyFields)) input.value = selected?.[key] || "";
	}

	async function loadCompanyProfiles(selected = "") {
		const data = await App.api("/api/company-profiles");
		if (!Array.isArray(data.profiles)) throw new Error(App.t("sale.profile_invalid"));
		profiles = data.profiles.filter((item) => item.id !== "default");
		profileSelect.replaceChildren();
		const create = document.createElement("option");
		create.value = "";
		create.textContent = App.t("sale.new_profile");
		profileSelect.append(create);
		for (const item of profiles) {
			const option = document.createElement("option");
			option.value = String(item.id);
			option.textContent = item.company_name;
			profileSelect.append(option);
		}
		profileSelect.value = selected;
		displayCompanyProfile();
		profileSave.disabled = false;
	}

	profileSelect.addEventListener("change", displayCompanyProfile);
	profileForm.addEventListener("submit", async (event) => {
		event.preventDefault();
		App.setNotice("");
		status.textContent = "";
		profileSave.disabled = true;
		try {
			const id = profileSelect.value;
			const result = await App.api(id ? `/api/company-profiles/${id}` : "/api/company-profiles", {
				method: id ? "PATCH" : "POST",
				headers: { "Content-Type": "application/json" },
				body: JSON.stringify(Object.fromEntries(
					Object.entries(companyFields).map(([key, input]) => [key, input.value]),
				)),
			});
			status.textContent = App.t("profile.saved");
			await loadCompanyProfiles(String(result.id));
		} catch (error) {
			handleUnauthorized(error, next);
		} finally {
			profileSave.disabled = false;
		}
	});

	async function load() {
		const data = await App.api("/api/user-profile");
		if (!data.profile || typeof data.profile !== "object") {
			throw new Error(App.t("profile.invalid"));
		}
		document.getElementById("profile-username").value = data.profile.username || "";
		for (const [name, input] of Object.entries(fields)) {
			input.value = data.profile[name] || "";
		}
	}

	form.addEventListener("submit", async (event) => {
		event.preventDefault();
		App.setNotice("");
		status.textContent = "";
		save.disabled = true;
		try {
			await App.api("/api/user-profile", {
				method: "PATCH",
				headers: { "Content-Type": "application/json" },
				body: JSON.stringify(Object.fromEntries(
					Object.entries(fields).map(([name, input]) => [name, input.value]),
				)),
			});
			status.textContent = App.t("profile.saved");
		} catch (error) {
			handleUnauthorized(error, next);
		} finally {
			save.disabled = false;
		}
	});

	passwordForm.addEventListener("submit", async (event) => {
		event.preventDefault();
		App.setNotice("");
		status.textContent = "";
		passwordSave.disabled = true;
		const values = Object.fromEntries(
			new FormData(passwordForm).entries(),
		);
		try {
			await App.api("/api/user-password", {
				method: "PATCH",
				headers: { "Content-Type": "application/json" },
				body: JSON.stringify(values),
			});
			passwordForm.reset();
			status.textContent = App.t("profile.password_changed");
		} catch (error) {
			handleUnauthorized(error, next);
		} finally {
			passwordSave.disabled = false;
		}
	});

	try {
		await Promise.all([load(), loadCompanyProfiles()]);
	} catch (error) {
		handleUnauthorized(error, next);
	}
}
