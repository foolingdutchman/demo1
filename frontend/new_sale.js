async function initNewSalePage() {
	const idText = new URLSearchParams(location.search).get("id") || "";
	const saleText = new URLSearchParams(location.search).get("sale");
	const id = Number(idText);
	const saleId = saleText === null ? null : Number(saleText);
	if (!/^[1-9]\d*$/.test(idText) || !Number.isSafeInteger(id)
		|| (saleText !== null && (!/^[1-9]\d*$/.test(saleText) || !Number.isSafeInteger(saleId)))) {
		App.setNotice(App.t("order.not_found"));
		return;
	}
	const next = `new_sale.html?id=${id}${saleId === null ? "" : `&sale=${saleId}`}`;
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
	const waybillList = document.getElementById("sale-waybills");
	let suppliers = [];
	let profiles = [];
	let waybillInputs = [];
	let editingSale = null;
	if (saleId !== null) {
		document.title = `${App.t("sale.edit")} - ${App.t("site.title")}`;
		document.querySelector("h1").textContent = App.t("sale.edit");
	}
	save.disabled = true;
	buyerSave.disabled = true;

	function addOption(select, value, label, disabled = false) {
		const option = document.createElement("option");
		option.value = String(value);
		option.textContent = label;
		option.disabled = disabled;
		select.append(option);
	}

	function weightInteger(value, unit) {
		if (!/^\d+(?:\.\d{1,6})?$/.test(value) || value.length > 20) return null;
		const factors = { MT: 100000000000n, KG: 100000000n, LB: 45359237n };
		if (!(unit in factors)) return null;
		const [whole, fraction = ""] = value.split(".");
		const amount = BigInt(whole) * 1000000n + BigInt(fraction.padEnd(6, "0"));
		return amount > 0n ? amount * factors[unit] : null;
	}

	function renderWaybills(waybills) {
		waybillList.replaceChildren();
		waybillInputs = [];
		if (!waybills.length) {
			waybillList.textContent = App.t("sale.waybills_empty");
			return;
		}
		waybillList.textContent = "";
		for (const waybill of waybills) {
			const row = document.createElement("div");
			row.className = "sale-waybill-row";
			const choice = document.createElement("label");
			choice.className = "sale-waybill-choice";
			const checkbox = document.createElement("input");
			checkbox.type = "checkbox";
			const number = document.createElement("span");
			const weight = [waybill.BL_NET_WEIGHT, waybill.WEIGHT_UNIT]
				.filter((value) => value !== null && value !== undefined && value !== "")
				.join(" ");
			number.textContent = weight
				? `${waybill.BL_NUMBER} · ${App.t("waybill.bl_net_weight")}: ${weight}`
				: waybill.BL_NUMBER;
			choice.append(checkbox, number);
			const quantityLabel = document.createElement("label");
			const quantityTitle = document.createElement("span");
			quantityTitle.textContent = App.t("sale.waybill_quantity");
			const quantity = document.createElement("input");
			quantity.type = "number";
			quantity.min = "0.000001";
			quantity.step = "0.000001";
			quantity.disabled = true;
			quantityLabel.append(quantityTitle, quantity);
			const unitLabel = document.createElement("label");
			const unitTitle = document.createElement("span");
			unitTitle.textContent = App.t("sale.quantity_unit");
			const unit = document.createElement("select");
			for (const name of ["MT", "KG", "LB"]) addOption(unit, name, name);
			unit.value = document.getElementById("sale-quantity-unit").value || "MT";
			unit.disabled = true;
			unitLabel.append(unitTitle, unit);
			checkbox.addEventListener("change", () => {
				quantity.disabled = !checkbox.checked;
				quantity.required = checkbox.checked;
				unit.disabled = !checkbox.checked;
			});
			row.append(choice, quantityLabel, unitLabel);
			waybillList.append(row);
			waybillInputs.push({ checkbox, quantity, unit, number: waybill.BL_NUMBER });
		}
	}

	async function loadSales() {
		const data = await App.api(`/api/orders/${id}/sales`);
		if (!Array.isArray(data.sales)) throw new Error(App.t("sale.invalid"));
		list.replaceChildren();
		if (!data.sales.length) {
			list.textContent = App.t("sale.empty");
			return data.sales;
		}
		list.textContent = "";
		for (const sale of data.sales) {
			const row = document.createElement("div");
			row.className = "sale-row";
			row.textContent = [
				`#${sale.id}`, sale.seller_name, sale.seller_address,
				sale.buyer_name, sale.buyer_address, sale.product,
				`${sale.unit_price} ${sale.price_currency || sale.currency}/${sale.price_unit}`,
				`${sale.quantity} ${sale.quantity_unit}`,
				(sale.waybills || []).map((item) =>
					`${item.bl_number}: ${item.quantity} ${item.quantity_unit}`).join(", "),
				`${App.t("sale.total_amount")}: ${sale.total_amount} ${sale.currency}`,
				sale.delivery_date,
			].filter(Boolean).join(" · ");
			list.append(row);
		}
		return data.sales;
	}

	function showParties() {
		const selectedBuyer = editingSale && String(editingSale.buyer_id) === buyer.value
			? { company_name: editingSale.buyer_name, company_address: editingSale.buyer_address }
			: suppliers.find((item) => String(item.id) === buyer.value);
		const selectedSeller = editingSale && editingSale.seller_id === seller.value
			? { company_name: editingSale.seller_name, company_address: editingSale.seller_address }
			: profiles.find((item) => String(item.id) === seller.value);
		document.getElementById("sale-buyer-details").textContent = selectedBuyer
			? `${App.t("sale.buyer")}: ${selectedBuyer.company_name} · ${selectedBuyer.company_address}`
			: "";
		document.getElementById("sale-seller-details").textContent = selectedSeller
			? `${App.t("sale.seller")}: ${selectedSeller.company_name} · ${selectedSeller.company_address}`
			: "";
	}

	function prefillSale(sales) {
		editingSale = sales.find((item) => item.id === saleId);
		if (!editingSale) throw new Error(App.t("sale.not_found"));
		if (editingSale.seller_id && !profiles.some((item) => String(item.id) === editingSale.seller_id)) {
			addOption(seller, editingSale.seller_id, editingSale.seller_name);
		}
		for (const option of seller.children) {
			if (option.value === editingSale.seller_id) option.disabled = false;
		}
		if (!suppliers.some((item) => String(item.id) === String(editingSale.buyer_id))) {
			addOption(buyer, editingSale.buyer_id, editingSale.buyer_name);
		}
		seller.value = editingSale.seller_id || "";
		buyer.value = String(editingSale.buyer_id);
		const legacyDollarPounds = editingSale.currency === "USD" && editingSale.price_unit === "LB"
			&& editingSale.price_currency !== "USC";
		document.getElementById("sale-unit").value = `${legacyDollarPounds ? "USC" : editingSale.price_currency}/${editingSale.price_unit}`;
		let price = editingSale.unit_price;
		if (legacyDollarPounds) {
			const [whole, fraction = ""] = price.split(".");
			const cents = fraction.padEnd(2, "0");
			const remainder = cents.slice(2).replace(/0+$/, "");
			price = BigInt(whole + cents.slice(0, 2)).toString() + (remainder ? `.${remainder}` : "");
		}
		document.getElementById("sale-price").value = price;
		document.getElementById("sale-quantity").value = editingSale.quantity;
		document.getElementById("sale-quantity-unit").value = editingSale.quantity_unit;
		document.getElementById("sale-delivery").value = editingSale.delivery_date;
		for (const allocation of editingSale.waybills || []) {
			const item = waybillInputs.find((entry) => entry.number === allocation.bl_number);
			if (!item) throw new Error(App.t("sale.waybill_invalid"));
			item.checkbox.checked = true;
			item.quantity.disabled = false;
			item.quantity.required = true;
			item.quantity.value = allocation.quantity;
			item.unit.disabled = false;
			item.unit.value = allocation.quantity_unit;
		}
		if (!editingSale.seller_id) App.setNotice(App.t("sale.legacy_seller"));
		showParties();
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
		if (editingSale?.seller_id && !profileData.profiles.some((item) => String(item.id) === editingSale.seller_id)) {
			addOption(seller, editingSale.seller_id, editingSale.seller_name);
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
		const [priceCurrency, priceUnit] = document.getElementById("sale-unit").value.split("/");
		const fields = {
			buyer_id: buyer.value, seller_id: seller.value,
			currency: priceCurrency === "USC" ? "USD" : priceCurrency,
			price_currency: priceCurrency,
			price_unit: priceUnit,
			unit_price: document.getElementById("sale-price").value,
			quantity: document.getElementById("sale-quantity").value,
			quantity_unit: document.getElementById("sale-quantity-unit").value,
			delivery_date: document.getElementById("sale-delivery").value,
			waybills: waybillInputs.filter((item) => item.checkbox.checked).map((item) => ({
				bl_number: item.number,
				quantity: item.quantity.value,
				quantity_unit: item.unit.value,
			})),
		};
		const totalWeight = weightInteger(fields.quantity, fields.quantity_unit);
		let allocated = 0n;
		for (const item of fields.waybills) {
			const weight = weightInteger(item.quantity, item.quantity_unit);
			if (weight === null) {
				App.setNotice(App.t("sale.waybill_invalid"));
				return;
			}
			allocated += weight;
		}
		if (!fields.waybills.length || totalWeight === null || allocated !== totalWeight) {
			App.setNotice(App.t("sale.waybill_invalid"));
			return;
		}
		save.disabled = true;
		try {
			await App.api(`/api/orders/${id}/sales${saleId === null ? "" : `/${saleId}`}`, {
				method: saleId === null ? "POST" : "PATCH", headers: { "Content-Type": "application/json" },
				body: JSON.stringify(fields),
			});
			status.textContent = App.t("sale.saved");
			if (saleId === null) {
				document.getElementById("sale-price").value = "";
				document.getElementById("sale-quantity").value = "";
				for (const item of waybillInputs) {
					item.checkbox.checked = false;
					item.quantity.value = "";
					item.quantity.disabled = true;
					item.quantity.required = false;
					item.unit.disabled = true;
				}
			}
			const sales = await loadSales();
			if (saleId !== null) editingSale = sales.find((item) => item.id === saleId);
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
		const [orderData, supplierData, documentData] = await Promise.all([
			App.api(`/api/orders/${id}`), App.api("/api/suppliers"),
			App.api(`/api/orders/${id}/documents`), loadProfiles(),
		]);
		if (!orderData.order || !Array.isArray(supplierData.suppliers)
			|| !Array.isArray(documentData.waybills)
			|| documentData.waybills.some((item) => typeof item.BL_NUMBER !== "string" || !item.BL_NUMBER)) {
			throw new Error(App.t("sale.invalid"));
		}
		renderWaybills(documentData.waybills);
		addOption(buyer, "", App.t("sale.select_buyer"));
		suppliers = supplierData.suppliers;
		for (const item of supplierData.suppliers) {
			addOption(buyer, item.id, `${item.short_name} · ${item.company_name}`);
		}
		buyer.value = "";
		const sales = await loadSales();
		if (saleId !== null) prefillSale(sales);
		save.disabled = false;
		buyerSave.disabled = false;
	} catch (error) {
		handleUnauthorized(error, next);
	}
}
