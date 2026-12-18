async function initNewSalePage() {
	const idText = new URLSearchParams(location.search).get("id");
	const saleText = new URLSearchParams(location.search).get("sale");
	const id = idText === null ? null : Number(idText);
	const saleId = saleText === null ? null : Number(saleText);
	if ((idText !== null && (!/^[1-9]\d*$/.test(idText) || !Number.isSafeInteger(id)))
		|| (saleText !== null && (!/^[1-9]\d*$/.test(saleText) || !Number.isSafeInteger(saleId)))) {
		App.setNotice(App.t("order.not_found"));
		return;
	}
	const next = `new_sale.html${id === null ? "" : `?id=${id}`}${saleId === null
		? "" : `${id === null ? "?" : "&"}sale=${saleId}`}`;
	if (!await initAuthenticatedPage(next)) return;
	document.title = `${App.t("sale.title")} - ${App.t("site.title")}`;
	const back = document.getElementById("sale-back");
	back.href = id === null ? "assets.html" : `order_docs.html?id=${id}`;
	back.textContent = App.t("site.back");
	document.getElementById("sale-order").textContent = id === null
		? App.t("sale.no_order") : App.t("order.number", { id });
	const form = document.getElementById("sale-form");
	const save = document.getElementById("sale-save");
	const generateContract = document.getElementById("sale-generate-contract");
	const buyer = document.getElementById("sale-buyer");
	const seller = document.getElementById("sale-seller");
	const status = document.getElementById("sale-status");
	const waybillList = document.getElementById("sale-waybills");
	const currentInfo = document.getElementById("sale-current-info");
	const orderSummary = document.getElementById("sale-order-summary");
	const priceTerm = document.getElementById("sale-price-term");
	const product = document.getElementById("sale-product");
	const fxInput = document.getElementById("sale-fx");
	let fxManual = false;
	fxInput.addEventListener("input", () => { fxManual = true; });
	let suppliers = [];
	let profiles = [];
	let waybillInputs = [];
	let loadedWaybills = [];
	let loadedSales = [];
	let loadedOrders = [];
	let editingSale = null;
	let currentSaleId = saleId;
	if (saleId !== null) {
		document.title = `${App.t("sale.edit")} - ${App.t("site.title")}`;
		document.querySelector("h1").textContent = App.t("sale.edit");
	}
	save.disabled = true;
	generateContract.disabled = true;

	function addOption(select, value, label, disabled = false) {
		const option = document.createElement("option");
		option.value = String(value);
		option.textContent = label;
		option.disabled = disabled;
		select.append(option);
	}
	const termKeys = {
		CIF: "cif", EXW_BONDED: "exw_bonded", EXW_CLEARED: "exw_cleared",
	};
	addOption(priceTerm, "", App.t("sale.select_price_term"));
	for (const [value, key] of Object.entries(termKeys)) {
		addOption(priceTerm, value, `${App.t(`sale.term_${key}_en`, { place: "…" })} / ${App.t(`sale.term_${key}_zh`, { place: "…" })}`);
	}

	function describePriceTerm(term, place, placeZh) {
		const key = termKeys[term];
		if (!key || !place || !placeZh) return "";
		return `${App.t(`sale.term_${key}_en`, { place })} / ${App.t(`sale.term_${key}_zh`, { place: placeZh })}`;
	}

	function weightInteger(value, unit) {
		value = String(value || "").replaceAll(",", "");
		unit = normalizeWeightUnit(unit);
		if (!unit || !/^\d+(?:\.\d{1,6})?$/.test(value) || value.length > 20) return null;
		const factors = { MT: 100000000000n, KG: 100000000n, LB: 45359237n };
		if (!(unit in factors)) return null;
		const [whole, fraction = ""] = value.split(".");
		const amount = BigInt(whole) * 1000000n + BigInt(fraction.padEnd(6, "0"));
		return amount > 0n ? amount * factors[unit] : null;
	}

	function normalizeWeightUnit(unit) {
		const aliases = {
			KG: "KG", KGS: "KG", KILOGRAM: "KG", KILOGRAMS: "KG",
			MT: "MT", TON: "MT", TONS: "MT", T: "MT",
			LB: "LB", LBS: "LB",
		};
		return aliases[String(unit || "").trim().toUpperCase()] || "";
	}

	function formatWeight(value) {
		const scaled = value / 1000000n;
		const remainder = value % 1000000n;
		if (!remainder) return scaled.toString();
		return `${scaled}.${remainder.toString().padStart(6, "0").replace(/0+$/, "")}`;
	}

	function availableStockWeight(number, stockWeight) {
		let availableWeight = stockWeight;
		for (const sale of loadedSales) {
			if (sale.id === saleId) continue;
			for (const allocation of sale.waybills || []) {
				if (allocation.bl_number !== number) continue;
				const soldWeight = weightInteger(allocation.quantity, allocation.quantity_unit);
				if (soldWeight !== null) availableWeight -= soldWeight;
			}
		}
		return availableWeight > 0n ? availableWeight : 0n;
	}

	function normalizeProduct(value) {
		const normalized = String(value || "").trim().toLocaleLowerCase();
		const aliases = {
			"棉花": "cotton", cotton: "cotton",
			"芝麻": "sesame", sesame: "sesame",
			"花生": "peanut", peanut: "peanut",
			"花生粕": "peanut_meal", peanut_meal: "peanut_meal",
		};
		return aliases[normalized] || normalized;
	}

	function waybillsForProduct(waybills, order = null) {
		const products = new Set(
			[order?.product, order?.source_quotation_product, order?.product_type, product.value]
				.map(normalizeProduct).filter(Boolean),
		);
		return waybills.filter((waybill) => products.has(normalizeProduct(waybill.product)));
	}

	function selectProduct(value) {
		const normalized = normalizeProduct(value);
		if (![...product.children].some((option) => option.value === normalized)) {
			addOption(product, normalized, String(value || normalized));
		}
		product.value = normalized;
	}

	function selectedAllocations() {
		return waybillInputs.filter((item) => item.checkbox.checked).map((item) => ({
			bl_number: item.number,
			quantity: item.quantity.value,
			quantity_unit: item.unit.value,
		}));
	}

	function renderOrderSummary(allocations = selectedAllocations()) {
		orderSummary.replaceChildren();
		const heading = document.createElement("h3");
		heading.textContent = App.t("sale.related_orders");
		orderSummary.append(heading);
		const byWaybill = new Map(loadedWaybills.map((waybill) => [waybill.BL_NUMBER, waybill]));
		const sale = editingSale || loadedSales.find((item) => item.id === currentSaleId);
		if (!allocations.length && sale?.waybills?.length) allocations = sale.waybills;
		const totals = new Map();
		for (const allocation of allocations) {
			const waybill = byWaybill.get(allocation.bl_number);
			const weight = weightInteger(allocation.quantity, allocation.quantity_unit);
			if (!waybill || weight === null) continue;
			totals.set(waybill.order_id, (totals.get(waybill.order_id) || 0n) + weight);
		}
		const associatedIds = new Set([...totals.keys()]);
		for (const orderId of sale?.order_ids || []) associatedIds.add(orderId);
		if (!associatedIds.size) {
			const empty = document.createElement("p");
			empty.textContent = App.t("sale.related_orders_empty");
			orderSummary.append(empty);
			return;
		}
		for (const orderId of associatedIds) {
			const order = loadedOrders.find((item) => item.id === orderId);
			const row = document.createElement("div");
			row.className = "sale-order-row";
			const title = document.createElement("strong");
			title.textContent = `${App.t("order.number_heading")} #${orderId}`;
			const details = document.createElement("p");
			details.textContent = [
				order?.product, order?.batch_number, order?.origin,
				order?.quantity_tons != null ? `${order.quantity_tons} MT` : "",
				order?.supplier_company_name,
			].filter(Boolean).join(" · ") || App.t("order.not_found");
			const allocated = document.createElement("p");
			const weightKg = totals.get(orderId) || 0n;
			allocated.textContent = `${App.t("sale.allocated_weight")}: ${formatWeight(weightKg / 100000000n)} KG`;
			row.append(title, details, allocated);
			orderSummary.append(row);
		}
	}

	function refreshWaybillAvailability() {
		for (const item of waybillInputs) {
			if (item.stockWeight === null) continue;
			item.availableWeight = availableStockWeight(item.number, item.stockWeight);
			item.available.textContent = `${App.t("sale.available_quantity")}: ${formatWeight(
				item.availableWeight / item.stockFactor,
			)} ${item.stockUnit}`;
		}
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
			const available = document.createElement("span");
			available.className = "sale-waybill-available";
			const stockWeight = weightInteger(waybill.BL_NET_WEIGHT || "", waybill.WEIGHT_UNIT);
			let availableWeight = null;
			let stockFactor = null;
			if (stockWeight !== null) {
				const stockUnit = normalizeWeightUnit(waybill.WEIGHT_UNIT);
				stockFactor = { MT: 100000000000n, KG: 100000000n, LB: 45359237n }[stockUnit];
				availableWeight = availableStockWeight(waybill.BL_NUMBER, stockWeight);
				available.textContent = `${App.t("sale.available_quantity")}: ${formatWeight(
					availableWeight / stockFactor,
				)} ${stockUnit}`;
			} else {
				available.textContent = `${App.t("sale.available_quantity")}: ${App.t("sale.available_quantity_unknown")}`;
			}
			choice.append(checkbox, number, available);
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
				renderOrderSummary();
			});
			quantity.addEventListener("input", () => renderOrderSummary());
			unit.addEventListener("change", () => renderOrderSummary());
			row.append(choice, quantityLabel, unitLabel);
			waybillList.append(row);
			waybillInputs.push({
				checkbox, quantity, unit, number: waybill.BL_NUMBER,
				stockUnit: normalizeWeightUnit(waybill.WEIGHT_UNIT), stockFactor, stockWeight,
				availableWeight, available,
			});
		}
	}

	async function loadSales() {
		const data = await App.api(id === null ? "/api/sales" : `/api/orders/${id}/sales`);
		if (!Array.isArray(data.sales)) throw new Error(App.t("sale.invalid"));
		loadedSales = data.sales;
		return data.sales;
	}

	function setBuyerOptions(selected = "") {
		buyer.replaceChildren();
		addOption(buyer, "", App.t("sale.select_buyer"));
		for (const item of suppliers) {
			addOption(buyer, item.id, `${item.short_name} · ${item.company_name}`);
		}
		addOption(buyer, "__new__", `+ ${App.t("sale.add_buyer")}`);
		buyer.value = selected;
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
		renderCurrentInfo();
	}

	function currentFields() {
		const [priceCurrency, priceUnit] = document.getElementById("sale-unit").value.split("/");
		const fields = {
			buyer_id: buyer.value, seller_id: seller.value,
			product: product.value.trim(),
			currency: priceCurrency === "USC" ? "USD" : priceCurrency,
			price_currency: priceCurrency,
			price_unit: priceUnit,
			unit_price: document.getElementById("sale-price").value,
			price_term: priceTerm.value,
			delivery_place: document.getElementById("sale-delivery-place").value,
			delivery_place_zh: document.getElementById("sale-delivery-place-zh").value,
			quantity: document.getElementById("sale-quantity").value,
			quantity_unit: document.getElementById("sale-quantity-unit").value,
			delivery_date: document.getElementById("sale-delivery").value,
			waybills: waybillInputs.filter((item) => item.checkbox.checked).map((item) => ({
				bl_number: item.number,
				quantity: item.quantity.value,
				quantity_unit: item.unit.value,
			})),
		};
		if (fxInput.value) fields.fx_cny_per_usd = fxInput.value;
		return fields;
	}

	function isSavedSaleUnchanged(fields) {
		return currentSaleId !== null && editingSale
			&& !fields.unit_price && !fields.quantity
			&& !fields.delivery_date && !fields.waybills.length
			&& fields.price_term === editingSale.price_term
			&& fields.delivery_place.trim() === editingSale.delivery_place
			&& fields.delivery_place_zh.trim() === editingSale.delivery_place_zh;
	}

	function renderCurrentInfo() {
		const fields = currentFields();
		if (isSavedSaleUnchanged(fields)) {
			currentInfo.textContent = [
				`${App.t("sale.seller")}: ${[editingSale.seller_name, editingSale.seller_address].filter(Boolean).join(" · ")}`,
				`${App.t("sale.buyer")}: ${[editingSale.buyer_name, editingSale.buyer_address].filter(Boolean).join(" · ")}`,
				`${App.t("sale.price")}: ${editingSale.unit_price} ${(editingSale.price_currency || editingSale.currency)}/${editingSale.price_unit}`,
				editingSale.price_term_en && editingSale.price_term_zh
					? `${App.t("sale.price_term")}: ${editingSale.price_term_en} / ${editingSale.price_term_zh}` : "",
				`${App.t("sale.quantity")}: ${editingSale.quantity} ${editingSale.quantity_unit}`,
				`${App.t("sale.waybills")}: ${(editingSale.waybills || []).map((item) =>
					`${item.bl_number}: ${item.quantity} ${item.quantity_unit}`).join(", ")}`,
				`${App.t("sale.delivery")}: ${editingSale.delivery_date}`,
			].filter(Boolean).join("\n");
			return;
		}
		const selectedBuyer = suppliers.find((item) => String(item.id) === fields.buyer_id)
			|| (editingSale && String(editingSale.buyer_id) === fields.buyer_id
				? { company_name: editingSale.buyer_name, company_address: editingSale.buyer_address }
				: null);
		const selectedSeller = profiles.find((item) => String(item.id) === fields.seller_id)
			|| (editingSale && String(editingSale.seller_id) === fields.seller_id
				? { company_name: editingSale.seller_name, company_address: editingSale.seller_address }
				: null);
		const values = [
			selectedSeller ? `${App.t("sale.seller")}: ${[selectedSeller.company_name, selectedSeller.company_address].filter(Boolean).join(" · ")}` : "",
			selectedBuyer ? `${App.t("sale.buyer")}: ${[selectedBuyer.company_name, selectedBuyer.company_address].filter(Boolean).join(" · ")}` : "",
			fields.unit_price ? `${App.t("sale.price")}: ${fields.unit_price} ${fields.price_currency}/${fields.price_unit}` : "",
			describePriceTerm(fields.price_term, fields.delivery_place, fields.delivery_place_zh)
				? `${App.t("sale.price_term")}: ${describePriceTerm(fields.price_term, fields.delivery_place, fields.delivery_place_zh)}` : "",
			fields.quantity ? `${App.t("sale.quantity")}: ${fields.quantity} ${fields.quantity_unit}` : "",
			fields.waybills.length ? `${App.t("sale.waybills")}: ${fields.waybills.map((item) =>
				`${item.bl_number}: ${item.quantity} ${item.quantity_unit}`).join(", ")}` : "",
			fields.delivery_date ? `${App.t("sale.delivery")}: ${fields.delivery_date}` : "",
		].filter(Boolean);
		currentInfo.textContent = values.length ? values.join("\n") : App.t("sale.current_information_empty");
		renderOrderSummary();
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
		priceTerm.value = editingSale.price_term || "";
		document.getElementById("sale-delivery-place").value = editingSale.delivery_place || "";
		document.getElementById("sale-delivery-place-zh").value = editingSale.delivery_place_zh || "";
		document.getElementById("sale-quantity").value = editingSale.quantity;
		document.getElementById("sale-quantity-unit").value = editingSale.quantity_unit;
		selectProduct(editingSale.product || "");
		document.getElementById("sale-delivery").value = editingSale.delivery_date;
		fxInput.value = editingSale.fx_cny_per_usd || "";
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
		else if (!editingSale.price_term) App.setNotice(App.t("sale.legacy_price_term"));
		showParties();
		renderCurrentInfo();
	}
	buyer.addEventListener("change", () => {
		if (buyer.value === "__new__") {
			buyer.value = "";
			openBuyerDialog();
			return;
		}
		showParties();
	});
	seller.addEventListener("change", showParties);
	form.addEventListener("input", renderCurrentInfo);
	form.addEventListener("change", renderCurrentInfo);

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

	async function saveCurrentSale(downloadContract = false) {
		App.setNotice("");
		status.textContent = "";
		const fields = currentFields();
		const totalWeight = weightInteger(fields.quantity, fields.quantity_unit);
		let allocated = 0n;
		for (const item of fields.waybills) {
			const weight = weightInteger(item.quantity, item.quantity_unit);
			if (weight === null) {
				App.setNotice(App.t("sale.waybill_invalid"));
				return;
			}
			const allocation = waybillInputs.find((input) => input.number === item.bl_number);
			if (allocation?.availableWeight !== null
				&& allocation?.availableWeight !== undefined
				&& weight > allocation.availableWeight) {
				App.setNotice(App.t("sale.insufficient_stock"));
				return;
			}
			allocated += weight;
		}
		if (fields.waybills.length && (totalWeight === null || allocated !== totalWeight)) {
			App.setNotice(App.t("sale.waybill_invalid"));
			return null;
		}
		save.disabled = true;
		generateContract.disabled = true;
		try {
			if (saleId === null && !fxManual) {
				if (!await loadCurrentExchangeRate(true)) {
					fxInput.value = "";
					return null;
				}
				fields.fx_cny_per_usd = fxInput.value;
			}
			const endpoint = id === null
				? `/api/sales${saleId === null ? "" : `/${saleId}`}`
				: `/api/orders/${id}/sales${saleId === null ? "" : `/${saleId}`}`;
			const result = await App.api(endpoint, {
				method: saleId === null ? "POST" : "PATCH", headers: { "Content-Type": "application/json" },
				body: JSON.stringify(fields),
			});
			status.textContent = App.t("sale.saved");
			const savedSaleId = result.sale?.id || saleId;
			currentSaleId = savedSaleId;
			if (downloadContract) {
				await App.download(`/api/orders/${id}/sales/${savedSaleId}/contract`);
				status.textContent = App.t("sale.contract_generated");
			}
			const sales = await loadSales();
			editingSale = sales.find((item) => item.id === currentSaleId) || editingSale;
			if (saleId === null) {
				document.getElementById("sale-price").value = "";
				document.getElementById("sale-quantity").value = "";
				document.getElementById("sale-delivery").value = "";
				fxInput.value = "";
				fxManual = false;
				await loadCurrentExchangeRate();
				for (const item of waybillInputs) {
					item.checkbox.checked = false;
					item.quantity.value = "";
					item.quantity.disabled = true;
					item.quantity.required = false;
					item.unit.disabled = true;
				}
			}
			refreshWaybillAvailability();
			renderCurrentInfo();
			renderOrderSummary();
			return savedSaleId;
		} catch (error) {
			handleUnauthorized(error, next);
			return null;
		} finally {
			save.disabled = false;
			generateContract.disabled = id === null;
		}
	}

	async function loadCurrentExchangeRate(refresh = false) {
		try {
			const result = await App.api("/api/usd-cny-rate");
			const rate = Number(result?.usd_cny);
			if (!Number.isFinite(rate) || rate <= 0) throw new Error("Invalid exchange rate");
			if (!fxManual && (refresh || !fxInput.value)) fxInput.value = String(rate);
			return true;
		} catch (error) {
			App.setNotice(App.t("market.fx_unavailable"));
			return false;
		}
	}

	form.addEventListener("submit", async (event) => {
		event.preventDefault();
		await saveCurrentSale(false);
	});

	generateContract.addEventListener("click", async () => {
		const fields = currentFields();
		if (id !== null && saleId === null && isSavedSaleUnchanged(fields)) {
			generateContract.disabled = true;
			try {
				await App.download(`/api/orders/${id}/sales/${currentSaleId}/contract`);
				status.textContent = App.t("sale.contract_generated");
			} catch (error) {
				handleUnauthorized(error, next);
			} finally {
				generateContract.disabled = false;
			}
			return;
		}
		if (id !== null && (!form.reportValidity || form.reportValidity())) {
			await saveCurrentSale(true);
		}
	});

	function openBuyerDialog() {
		const overlay = document.createElement("div");
		overlay.className = "app-dialog-overlay";
		const dialog = document.createElement("div");
		dialog.className = "app-dialog";
		const title = document.createElement("h2");
		title.textContent = App.t("sale.add_buyer");
		const form = document.createElement("form");
		const inputs = [];
		const fields = [
			["short_name", "supplier.short_name", 200],
			["company_name", "supplier.company_name", 500],
			["company_address", "supplier.address", 2000],
			["bank_account", "supplier.bank_account", 2000],
		];
		for (const [name, labelKey, maxLength] of fields) {
			const label = document.createElement("label");
			label.className = "review-field";
			const text = document.createElement("span");
			text.textContent = App.t(labelKey);
			const input = document.createElement(
				["company_address", "bank_account"].includes(name) ? "textarea" : "input",
			);
			input.name = name;
			input.maxLength = maxLength;
			input.required = name !== "bank_account";
			label.append(text, input);
			form.append(label);
			inputs.push(input);
		}
		const actions = document.createElement("div");
		actions.className = "app-dialog-actions";
		const cancel = document.createElement("button");
		cancel.type = "button";
		cancel.className = "app-dialog-cancel";
		cancel.textContent = App.t("site.cancel");
		const submit = document.createElement("button");
		submit.type = "submit";
		submit.className = "app-dialog-confirm";
		submit.textContent = App.t("sale.add_buyer");
		actions.append(cancel, submit);
		form.append(actions);
		dialog.append(title, form);
		overlay.append(dialog);
		document.body.append(overlay);
		const close = () => overlay.remove();
		cancel.addEventListener("click", close);
		overlay.addEventListener("click", (event) => {
			if (event.target === overlay) close();
		});
		form.addEventListener("submit", async (event) => {
			event.preventDefault();
			App.setNotice("");
			submit.disabled = true;
			try {
				const values = Object.fromEntries(inputs.map((item) => [item.name, item.value]));
				const result = await App.api("/api/suppliers", {
					method: "POST",
					headers: { "Content-Type": "application/json" },
					body: JSON.stringify(values),
				});
				suppliers.push(result.supplier);
				setBuyerOptions(String(result.supplier.id));
				showParties();
				status.textContent = App.t("sale.buyer_saved");
				close();
			} catch (error) {
				handleUnauthorized(error, next);
			} finally {
				submit.disabled = false;
			}
		});
	}

	try {
		const [orderData, supplierData, waybillData, ordersData] = await Promise.all([
			id === null ? Promise.resolve({ order: null }) : App.api(`/api/orders/${id}`),
			App.api("/api/suppliers"),
			App.api("/api/waybills"), App.api("/api/orders"), loadProfiles(),
		]);
		if ((id !== null && !orderData.order) || !Array.isArray(supplierData.suppliers)
			|| !Array.isArray(waybillData.waybills)
			|| !Array.isArray(ordersData.orders)
			|| waybillData.waybills.some((item) => typeof item.BL_NUMBER !== "string" || !item.BL_NUMBER)) {
			throw new Error(App.t("sale.invalid"));
		}
		loadedWaybills = waybillsForProduct(waybillData.waybills, orderData.order);
		loadedOrders = ordersData.orders;
		if (orderData.order) selectProduct(
			orderData.order.source_quotation_product || orderData.order.product_type || orderData.order.product
		);
		suppliers = supplierData.suppliers;
		setBuyerOptions();
		const sales = await loadSales();
		if (saleId !== null) {
			const sale = sales.find((item) => item.id === saleId);
			if (sale) {
				selectProduct(sale.product || product.value);
				loadedWaybills = waybillsForProduct(waybillData.waybills, orderData.order);
			}
		}
		renderWaybills(loadedWaybills);
		if (saleId !== null) prefillSale(sales);
		else await loadCurrentExchangeRate();
		renderCurrentInfo();
		save.disabled = false;
		generateContract.disabled = id === null;
		product.addEventListener("change", () => {
			loadedWaybills = waybillsForProduct(waybillData.waybills, orderData.order);
			renderWaybills(waybillsForProduct(waybillData.waybills, orderData.order));
			renderOrderSummary([]);
		});
	} catch (error) {
		handleUnauthorized(error, next);
	}
}
