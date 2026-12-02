async function initNewSalePage() {
	const idText = new URLSearchParams(location.search).get("id") || "";
	const id = Number(idText);
	if (!/^[1-9]\d*$/.test(idText) || !Number.isSafeInteger(id)) {
		App.setNotice(App.t("order.not_found"));
		return;
	}
	const next = `new_sale.html?id=${id}`;
	if (!await initAuthenticatedPage(next)) return;
	document.title = `${App.t("sale.title")} - ${App.t("site.title")}`;
	document.getElementById("sale-back").href = `order_docs.html?id=${id}`;
	document.getElementById("sale-order").textContent = App.t("order.number", { id });
	const form = document.getElementById("sale-form");
	const buyerForm = document.getElementById("sale-buyer-form");
	const save = document.getElementById("sale-save");
	const buyerSave = document.getElementById("sale-buyer-save");
	const buyer = document.getElementById("sale-buyer");
	const seller = document.getElementById("sale-seller");
	const status = document.getElementById("sale-status");
	const list = document.getElementById("sale-list");
	let suppliers = [];
	let profiles = [];
	save.disabled = true;
	buyerSave.disabled = true;

	function addOption(select, value, label, disabled = false) {
		const option = document.createElement("option");
		option.value = String(value);
		option.textContent = label;
		option.disabled = disabled;
		select.append(option);
	}

	async function loadSales() {
		const data = await App.api(`/api/orders/${id}/sales`);
		if (!Array.isArray(data.sales)) throw new Error(App.t("sale.invalid"));
		list.replaceChildren();
		if (!data.sales.length) {
			list.textContent = App.t("sale.empty");
			return;
		}
		list.textContent = "";
		for (const sale of data.sales) {
			const row = document.createElement("div");
			row.className = "sale-row";
			row.textContent = [
				`#${sale.id}`, sale.seller_name, sale.seller_address,
				sale.buyer_name, sale.buyer_address, sale.product,
				`${sale.unit_price} ${sale.currency}/${sale.price_unit}`,
				`${sale.quantity} ${sale.quantity_unit}`,
				`${App.t("sale.total_amount")}: ${sale.total_amount} ${sale.currency}`,
				sale.delivery_date,
			].filter(Boolean).join(" · ");
			list.append(row);
		}
	}

	function showParties() {
		const selectedBuyer = suppliers.find((item) => String(item.id) === buyer.value);
		const selectedSeller = profiles.find((item) => String(item.id) === seller.value);
		document.getElementById("sale-buyer-details").textContent = selectedBuyer
			? `${App.t("sale.buyer")}: ${selectedBuyer.company_name} · ${selectedBuyer.company_address}`
			: "";
		document.getElementById("sale-seller-details").textContent = selectedSeller
			? `${App.t("sale.seller")}: ${selectedSeller.company_name} · ${selectedSeller.company_address}`
			: "";
	}
	buyer.addEventListener("change", showParties);
	seller.addEventListener("change", showParties);

	async function loadProfiles() {
		const profileData = await App.api("/api/company-profiles");
		if (!Array.isArray(profileData.profiles)) throw new Error(App.t("sale.invalid"));
		profiles = profileData.profiles;
		const selected = seller.value;
		seller.replaceChildren();
		addOption(seller, "", App.t("sale.select_seller"));
		for (const item of profileData.profiles) {
			addOption(seller, item.id, item.company_name || App.t("sale.incomplete_profile"),
				!item.company_name || !item.company_address);
		}
		seller.value = selected;
		showParties();
	}

	document.getElementById("sale-refresh-profiles").addEventListener("click", async () => {
		try {
			await loadProfiles();
		} catch (error) {
			handleUnauthorized(error, next);
		}
	});

	form.addEventListener("submit", async (event) => {
		event.preventDefault();
		App.setNotice("");
		status.textContent = "";
		const [currency, priceUnit] = document.getElementById("sale-unit").value.split("/");
		const fields = {
			buyer_id: buyer.value, seller_id: seller.value,
			currency,
			price_unit: priceUnit,
			unit_price: document.getElementById("sale-price").value,
			quantity: document.getElementById("sale-quantity").value,
			quantity_unit: document.getElementById("sale-quantity-unit").value,
			delivery_date: document.getElementById("sale-delivery").value,
		};
		save.disabled = true;
		try {
			await App.api(`/api/orders/${id}/sales`, {
				method: "POST", headers: { "Content-Type": "application/json" },
				body: JSON.stringify(fields),
			});
			status.textContent = App.t("sale.saved");
			document.getElementById("sale-price").value = "";
			document.getElementById("sale-quantity").value = "";
			await loadSales();
		} catch (error) {
			handleUnauthorized(error, next);
		} finally {
			save.disabled = false;
		}
	});

	buyerForm.addEventListener("submit", async (event) => {
		event.preventDefault();
		App.setNotice("");
		buyerSave.disabled = true;
		try {
			const result = await App.api("/api/suppliers", {
				method: "POST", headers: { "Content-Type": "application/json" },
				body: JSON.stringify(Object.fromEntries(new FormData(buyerForm).entries())),
			});
			addOption(buyer, result.supplier.id, `${result.supplier.short_name} · ${result.supplier.company_name}`);
			suppliers.push(result.supplier);
			buyer.value = String(result.supplier.id);
			showParties();
			buyerForm.reset();
			status.textContent = App.t("sale.buyer_saved");
		} catch (error) {
			handleUnauthorized(error, next);
		} finally {
			buyerSave.disabled = false;
		}
	});

	try {
		const [orderData, supplierData] = await Promise.all([
			App.api(`/api/orders/${id}`), App.api("/api/suppliers"), loadProfiles(),
		]);
		if (!orderData.order || !Array.isArray(supplierData.suppliers)) {
			throw new Error(App.t("sale.invalid"));
		}
		addOption(buyer, "", App.t("sale.select_buyer"));
		suppliers = supplierData.suppliers;
		for (const item of supplierData.suppliers) {
			addOption(buyer, item.id, `${item.short_name} · ${item.company_name}`);
		}
		buyer.value = "";
		await loadSales();
		save.disabled = false;
		buyerSave.disabled = false;
	} catch (error) {
		handleUnauthorized(error, next);
	}
}
