async function initSaleDetailPage() {
	const idText = new URLSearchParams(location.search).get("id") || "";
	const saleId = Number(idText);
	if (!/^[1-9]\d*$/.test(idText) || !Number.isSafeInteger(saleId)) {
		App.setNotice(App.t("sale.not_found"));
		return;
	}
	const next = `sale_detail.html?id=${saleId}`;
	if (!await initAuthenticatedPage(next)) return;
	const [salesData, ordersData, waybillsData] = await Promise.all([
		App.api("/api/sales"), App.api("/api/orders"), App.api("/api/waybills"),
	]);
	const sale = Array.isArray(salesData.sales)
		? salesData.sales.find((item) => item.id === saleId) : null;
	if (!sale || !Array.isArray(ordersData.orders) || !Array.isArray(waybillsData.waybills)) {
		App.setNotice(App.t("sale.not_found"));
		return;
	}
	document.title = `${App.t("sale.detail_title")} #${sale.id} - ${App.t("site.title")}`;
	const details = document.getElementById("sale-detail-fields");
	const values = [
		["sale.number", sale.id],
		["sale.product", sale.product],
		["sale.seller", sale.seller_name],
		["sale.buyer", sale.buyer_name],
		["sale.price", `${sale.unit_price} ${sale.price_currency || sale.currency}/${sale.price_unit}`],
		["sale.quantity", `${sale.quantity} ${sale.quantity_unit}`],
		["sale.total_amount", `${sale.total_amount} ${sale.currency}`],
		["sale.delivery", sale.delivery_date],
		["sale.price_term", [sale.price_term_en, sale.price_term_zh].filter(Boolean).join(" / ")],
		["sale.waybills", (sale.waybills || []).map((item) =>
			`${item.bl_number}: ${item.quantity} ${item.quantity_unit}`).join(", ")],
		["sale.delivered_weight", sale.delivered_weight_kg ?? "0"],
	];
	details.replaceChildren();
	for (const [label, value] of values) {
		const item = document.createElement("div");
		item.className = "detail";
		const title = document.createElement("span");
		title.textContent = App.t(label);
		const content = document.createElement("strong");
		content.textContent = value ?? "—";
		item.append(title, content);
		details.append(item);
	}
	const edit = document.getElementById("sale-detail-edit");
	edit.href = `new_sale.html?${sale.order_id == null ? "" : `id=${sale.order_id}&`}sale=${sale.id}`;
	const container = document.getElementById("sale-detail-orders");
	container.replaceChildren();
	const byWaybill = new Map(waybillsData.waybills.map((item) => [item.BL_NUMBER, item]));
	const linkedIds = new Set(sale.order_ids || (sale.order_id == null ? [] : [sale.order_id]));
	if (!linkedIds.size) {
		const empty = document.createElement("p");
		empty.textContent = App.t("sale.related_orders_empty");
		container.append(empty);
		await renderOperations(sale, next, ordersData.orders, waybillsData.waybills);
		return;
	}
	for (const orderId of linkedIds) {
		const order = ordersData.orders.find((item) => item.id === orderId);
		const card = document.createElement("article");
		card.className = "order-card";
		const heading = document.createElement("h3");
		heading.textContent = `${App.t("order.number_heading")} #${orderId}`;
		const fields = document.createElement("p");
		fields.textContent = [
			order?.product, order?.batch_number, order?.origin,
			order?.supplier_company_name,
		].filter(Boolean).join(" · ");
		const price = document.createElement("p");
		price.textContent = `${App.t("sale.order_price")}: ${order?.supplier_price_usd_per_ton ?? "—"} USD/MT`;
		const quantity = document.createElement("p");
		quantity.textContent = `${App.t("sale.order_quantity")}: ${order?.quantity_tons ?? "—"} MT`;
		card.append(heading, fields, price, quantity);
		const allocations = (sale.waybills || []).filter(
			(item) => byWaybill.get(item.bl_number)?.order_id === orderId
		);
		let allocatedKg = 0;
		for (const allocation of allocations) {
			const quantity = Number(String(allocation.quantity || "").replaceAll(",", ""));
			const factor = { MT: 1000, KG: 1, LB: 0.45359237 }[
				String(allocation.quantity_unit || "").toUpperCase()
			];
			if (Number.isFinite(quantity) && factor) allocatedKg += quantity * factor;
		}
		const allocated = document.createElement("p");
		allocated.textContent = `${App.t("sale.allocated_weight")}: ${allocatedKg.toLocaleString()} KG`;
		const table = document.createElement("div");
		table.className = "table-wrap";
		appendTable(table, [
			App.t("waybill.bl_number"), App.t("sale.waybill_quantity"),
			App.t("sale.quantity_unit"), App.t("waybill.bl_net_weight"),
		], allocations.map((item) => {
			const waybill = byWaybill.get(item.bl_number);
			return [
				item.bl_number, item.quantity, item.quantity_unit,
				[waybill?.BL_NET_WEIGHT, waybill?.WEIGHT_UNIT].filter(Boolean).join(" "),
			];
		}));
		card.append(allocated, table);
		container.append(card);
	}
	await renderOperations(sale, next, ordersData.orders, waybillsData.waybills);
}

async function renderOperations(sale, next, orders = [], allWaybills = []) {
	const linkedIds = sale.order_ids || (sale.order_id == null ? [] : [sale.order_id]);
	const orderDocuments = await Promise.all(linkedIds.map(async (orderId) => {
		const data = await App.api(`/api/orders/${orderId}/documents`);
		return { orderId, data };
	}));
	const refresh = async () => {
		await renderOperations(sale, next, orders, allWaybills);
	};
	const allocatedNumbers = new Set((sale.waybills || []).map((item) => item.bl_number));
	const waybillContainer = document.getElementById("sale-detail-waybills");
	waybillContainer.replaceChildren();
	for (const { orderId, data } of orderDocuments) {
		for (const waybill of (data.waybills || []).filter(
			(item) => allocatedNumbers.has(item.BL_NUMBER)
		)) {
			const section = renderSaleWarehouseReceipt(waybill, orderId, sale.id, refresh, next);
			waybillContainer.append(section);
		}
	}
	if (!waybillContainer.children.length) {
		waybillContainer.textContent = App.t("waybill.list_empty");
	}
	const transferContainer = document.getElementById("sale-detail-transfers");
	transferContainer.replaceChildren();
	const invoiceContainer = document.getElementById("sale-detail-invoices");
	invoiceContainer.replaceChildren();
	for (const { orderId, data } of orderDocuments) {
		const transfers = (data.goods_transfers || []).filter((item) => item.sale_id === sale.id);
		const invoices = (data.sale_invoices || []).filter((item) => item.sale_id === sale.id);
		if (transfers.length) {
			const wrapper = document.createElement("div");
			renderTransferRecords(wrapper, transfers, orderId, next, refresh);
			transferContainer.append(wrapper);
		}
		if (invoices.length) {
			const wrapper = document.createElement("div");
			renderSaleInvoiceRecords(wrapper, invoices, orderId, next, refresh);
			invoiceContainer.append(wrapper);
		}
	}
	if (!transferContainer.children.length) {
		transferContainer.textContent = App.t("transfer.empty");
	}
	if (!invoiceContainer.children.length) {
		invoiceContainer.textContent = App.t("sale_invoice.empty");
	}
	const receiptData = await renderSaleReceipts(sale, next, refresh);
	renderSaleProgress(sale, orderDocuments, receiptData.receipts || [], orders, allWaybills);
	renderRelatedDocuments(sale, next, orderDocuments);
}

function weightToKg(value, unit) {
	const amount = Number(String(value || "").replaceAll(",", ""));
	const factors = { MT: 1000, T: 1000, TON: 1000, TONS: 1000, KG: 1, KGS: 1, LB: 0.45359237, LBS: 0.45359237 };
	const factor = factors[String(unit || "").trim().toUpperCase()];
	return Number.isFinite(amount) && factor ? amount * factor : 0;
}

function saleExchangeRate(orders, sale) {
	for (const order of orders) {
		const rate = Number(
			order.sales_profit_inputs?.fx_cny_per_usd
			|| order.pricing_inputs?.fx_cny_per_usd
		);
		if (Number.isFinite(rate) && rate > 0) return rate;
	}
	return null;
}

function renderSaleProgress(sale, orderDocuments, receipts, orders = [], allWaybills = []) {
	const container = document.getElementById("sale-detail-progress");
	container.replaceChildren();
	const byNumber = new Map();
	for (const waybill of allWaybills) byNumber.set(waybill.BL_NUMBER, waybill);
	for (const { data } of orderDocuments) {
		for (const waybill of data.waybills || []) {
			if (!byNumber.has(waybill.BL_NUMBER) || waybill.BL_NET_WEIGHT != null) {
				byNumber.set(waybill.BL_NUMBER, waybill);
			}
		}
	}
	const contractKg = weightToKg(sale.quantity, sale.quantity_unit || sale.price_unit);
	let inventoryKg = 0;
	for (const allocation of sale.waybills || []) {
		const waybill = byNumber.get(allocation.bl_number);
		if (waybill) inventoryKg += weightToKg(waybill.BL_NET_WEIGHT, waybill.WEIGHT_UNIT);
	}
	let transferredKg = 0;
	let approvedKg = 0;
	for (const { data } of orderDocuments) {
		for (const transfer of (data.goods_transfers || []).filter((item) => item.sale_id === sale.id)) {
			const weight = Number(transfer.net_weight_kg);
			if (!Number.isFinite(weight)) continue;
			transferredKg += weight;
			if (transfer.approved) approvedKg += weight;
		}
	}
	const isCotton = ["cotton", "棉"].some((value) =>
		String(sale.product || "").toLowerCase().includes(value.toLowerCase())
	);
	const rate = saleExchangeRate(orders, sale);
	const saleCurrency = sale.currency || "CNY";
	const contractCurrency = isCotton ? "CNY" : saleCurrency;
	let contractAmount = Number(sale.total_amount);
	if (!Number.isFinite(contractAmount)) contractAmount = 0;
	if (isCotton && saleCurrency === "USD" && rate) contractAmount *= rate;
	let receivedAmount = 0;
	let paymentCurrencyValid = true;
	for (const receipt of receipts) {
		const amount = Number(receipt.amount);
		if (!Number.isFinite(amount)) continue;
		if (receipt.currency === contractCurrency) {
			receivedAmount += amount;
		} else if (rate && receipt.currency === "USD" && contractCurrency === "CNY") {
			receivedAmount += amount * rate;
		} else if (rate && receipt.currency === "CNY" && contractCurrency === "USD") {
			receivedAmount += amount / rate;
		} else {
			paymentCurrencyValid = false;
		}
	}
	const percentage = (part, total) => total > 0 ? Math.min(part / total * 100, 999) : null;
	const ring = (label, percent, caption, secondPercent = null) => {
		const item = document.createElement("div");
		item.className = "sale-progress-item";
		const graphic = document.createElement("div");
		graphic.className = "sale-progress-ring";
		const first = Math.min(percent ?? 0, 100);
		const second = Math.min(secondPercent ?? first, 100);
		graphic.style.background = percent === null
			? "#e1e9e7"
			: secondPercent === null
				? `conic-gradient(#087f70 ${first}%, #e1e9e7 0)`
				: `conic-gradient(#087f70 0 ${second}%, #d1a23c ${second}% ${first}%, #e1e9e7 ${first}% 100%)`;
		const center = document.createElement("span");
		center.className = "sale-progress-center";
		center.textContent = percent === null ? "—" : `${percent.toFixed(1)}%`;
		graphic.append(center);
		const title = document.createElement("strong");
		title.textContent = App.t(label);
		const detail = document.createElement("span");
		detail.className = "sale-progress-caption";
		detail.textContent = caption;
		item.append(graphic, title, detail);
		container.append(item);
	};
	ring(
		"sale.inventory_progress",
		percentage(inventoryKg, contractKg),
		`${inventoryKg.toLocaleString()} KG / ${contractKg.toLocaleString()} KG`,
	);
	ring(
		"sale.payment_progress",
		paymentCurrencyValid ? percentage(receivedAmount, contractAmount) : null,
		`${receivedAmount.toLocaleString()} / ${contractAmount.toLocaleString()} ${contractCurrency}`,
	);
	ring(
		"sale.transfer_progress",
		percentage(transferredKg, contractKg),
		`${App.t("sale.transferred")}: ${transferredKg.toLocaleString()} / ${contractKg.toLocaleString()} KG · ${App.t("sale.approved_transferred")}: ${approvedKg.toLocaleString()} / ${contractKg.toLocaleString()} KG`,
		percentage(approvedKg, contractKg),
	);
}

async function renderSaleReceipts(sale, next, refresh) {
	const upload = document.getElementById("sale-detail-receipt-upload");
	const input = document.getElementById("sale-detail-receipt-file");
	const container = document.getElementById("sale-detail-receipts");
	const data = await App.api(`/api/sales/${sale.id}/receipts`);
	if (!Array.isArray(data.receipts)) throw new Error(App.t("receipt.list_invalid"));
	container.replaceChildren();
	upload.onclick = () => input.click();
	input.onchange = async () => {
		const file = input.files?.[0];
		if (!file) return;
		upload.disabled = true;
		App.setNotice("");
		const body = new FormData();
		body.append("file", file);
		try {
			await App.api(`/api/sales/${sale.id}/receipts`, {
				method: "POST", body,
			});
			showReceiptAnalysisLoading();
			await pollSaleReceipts(sale, next, refresh);
		} catch (error) {
			App.setNotice(error.message);
			handleUnauthorized(error, next);
		} finally {
			upload.disabled = false;
			input.value = "";
		}
	};
	appendTable(container, [
		App.t("receipt.date"), App.t("receipt.amount"), App.t("receipt.currency"),
		App.t("receipt.payer"), App.t("receipt.payee"), App.t("receipt.file"),
		App.t("site.actions"),
	], data.receipts.map((receipt) => {
		const action = document.createElement("button");
		action.type = "button";
		action.textContent = App.t("order.document.download");
		action.addEventListener("click", async () => {
			try {
				await App.download(`/api/uploads/${receipt.source_upload_id}/content?download=1`);
			} catch (error) {
				handleUnauthorized(error, next);
			}
		});
		return [
			receipt.receipt_date, receipt.amount, receipt.currency,
			receipt.payer, receipt.payee, receipt.source_filename, action,
		];
	}));
	if (data.receipts.length) {
		for (const [index, receipt] of data.receipts.entries()) {
			const actionCell = container.children[0].children[0].children[1].children[index].children[6];
			actionCell.textContent = "";
			const button = document.createElement("button");
			button.type = "button";
			button.textContent = App.t("order.document.download");
			button.addEventListener("click", async () => {
				try {
					await App.download(`/api/uploads/${receipt.source_upload_id}/content?download=1`);
				} catch (error) {
					handleUnauthorized(error, next);
				}
			});
			actionCell.append(button);
		}
	} else {
		container.replaceChildren();
		container.textContent = App.t("receipt.empty");
	}
	for (const pending of (data.uploads || []).filter(
		(item) => item.analysis_status === "complete"
	)) {
		showReceiptReview(pending, sale, next, refresh);
	}
	if ((data.uploads || []).some((item) => item.analysis_status === "pending")) {
		showReceiptAnalysisLoading();
		setTimeout(() => pollSaleReceipts(sale, next, refresh), 1000);
	}
	return data;
}

function showReceiptAnalysisLoading() {
	document.getElementById("receipt-analysis-loading")?.remove();
	const overlay = document.createElement("div");
	overlay.id = "receipt-analysis-loading";
	overlay.className = "app-dialog-overlay";
	const dialog = document.createElement("div");
	dialog.className = "app-dialog";
	const title = document.createElement("h2");
	title.textContent = App.t("receipt.analyzing_title");
	const message = document.createElement("p");
	message.textContent = App.t("receipt.analyzing");
	dialog.append(title, message);
	overlay.append(dialog);
	document.body.append(overlay);
}

async function pollSaleReceipts(sale, next, refresh) {
	try {
		const data = await App.api(`/api/sales/${sale.id}/receipts`);
		const pending = (data.uploads || []).some((item) => item.analysis_status === "pending");
		const failed = (data.uploads || []).find((item) => item.analysis_status === "failed");
		const complete = (data.uploads || []).find((item) => item.analysis_status === "complete");
		if (pending) {
			setTimeout(() => pollSaleReceipts(sale, next, refresh), 1000);
			return;
		}
		document.getElementById("receipt-analysis-loading")?.remove();
		if (failed) {
			App.setNotice(App.t("receipt.analysis_failed"));
		} else if (complete) {
			showReceiptReview(complete, sale, next, refresh);
		}
	} catch (error) {
		document.getElementById("receipt-analysis-loading")?.remove();
		handleUnauthorized(error, next);
	}
}

function showReceiptReview(upload, sale, next, refresh) {
	if (document.getElementById(`receipt-review-${upload.id}`)) return;
	const overlay = document.createElement("div");
	overlay.id = `receipt-review-${upload.id}`;
	overlay.className = "app-dialog-overlay";
	const dialog = document.createElement("div");
	dialog.className = "app-dialog";
	const title = document.createElement("h2");
	title.textContent = App.t("receipt.review_title");
	const recognized = upload.analysis || {};
	const form = document.createElement("form");
	const fields = [];
	for (const [name, label] of [
		["receipt_date", "receipt.date"], ["amount", "receipt.amount"],
		["currency", "receipt.currency"], ["payer", "receipt.payer"],
		["payee", "receipt.payee"],
	]) {
		const labelElement = document.createElement("label");
		labelElement.className = "review-field";
		const text = document.createElement("span");
		text.textContent = App.t(label);
		const input = document.createElement("input");
		input.name = name;
		input.required = true;
		input.value = recognized[name] || "";
		if (name === "receipt_date") input.type = "date";
		if (name === "amount") input.type = "number";
		labelElement.append(text, input);
		form.append(labelElement);
		fields.push(input);
	}
	const textLabel = document.createElement("label");
	textLabel.className = "review-field";
	const textTitle = document.createElement("span");
	textTitle.textContent = App.t("order.document.recognized_text");
	const text = document.createElement("textarea");
	text.value = upload.recognized_text || "";
	text.readOnly = true;
	textLabel.append(textTitle, text);
	form.append(textLabel);
	const actions = document.createElement("div");
	actions.className = "app-dialog-actions";
	const cancel = document.createElement("button");
	cancel.type = "button";
	cancel.className = "app-dialog-cancel";
	cancel.textContent = App.t("site.cancel");
	cancel.onclick = () => overlay.remove();
	const save = document.createElement("button");
	save.type = "submit";
	save.className = "app-dialog-confirm";
	save.textContent = App.t("profile.save");
	actions.append(cancel, save);
	form.append(actions);
	form.addEventListener("submit", async (event) => {
		event.preventDefault();
		save.disabled = true;
		try {
			await App.api(`/api/sales/${sale.id}/receipts/${upload.id}`, {
				method: "PATCH",
				headers: { "Content-Type": "application/json" },
				body: JSON.stringify(Object.fromEntries(fields.map((field) => [
					field.name, field.value,
				]))),
			});
			overlay.remove();
			await refresh();
		} catch (error) {
			handleUnauthorized(error, next);
			save.disabled = false;
		}
	});
	dialog.append(title, form);
	overlay.append(dialog);
	document.body.append(overlay);
}

function renderSaleWarehouseReceipt(waybill, orderId, saleId, refresh, next) {
	const section = document.createElement("section");
	section.className = "warehouse-receipt";
	const heading = document.createElement("h3");
	heading.textContent = `${waybill.BL_NUMBER} · ${App.t("warehouse_receipt.title")}`;
	const actions = document.createElement("div");
	section.append(heading, actions);
	const receipt = waybill.warehouse_receipt;
	if (!receipt) {
		const empty = document.createElement("p");
		empty.textContent = App.t("waybill.list_empty");
		section.append(empty);
		return section;
	}
	const summary = document.createElement("div");
	summary.className = "warehouse-receipt-summary";
	for (const [field, label] of [
		["total_gross_weight", "warehouse_receipt.total_gross_weight"],
		["total_tare_weight", "warehouse_receipt.total_tare_weight"],
		["total_net_weight", "warehouse_receipt.total_net_weight"],
		["total_package_count", "warehouse_receipt.total_package_count"],
		["package_variance", "warehouse_receipt.package_variance"],
		["net_weight_variance", "warehouse_receipt.net_weight_variance"],
	]) {
		const item = document.createElement("span");
		item.textContent = `${App.t(label)}: ${receipt[field] ?? "—"}`;
		summary.append(item);
	}
	const tableContainer = document.createElement("div");
	tableContainer.className = "table-wrap";
	appendTable(tableContainer, [
		App.t("warehouse_receipt.container_number"),
		App.t("warehouse_receipt.gross_weight"), App.t("warehouse_receipt.tare_weight"),
		App.t("warehouse_receipt.net_weight"), App.t("warehouse_receipt.package_count"),
		App.t("warehouse_receipt.package_variance"), App.t("warehouse_receipt.net_weight_variance"),
	], (receipt.containers || []).map((entry) => [
		entry.container_number, entry.gross_weight, entry.tare_weight, entry.net_weight,
		entry.package_count, entry.package_variance, entry.net_weight_variance,
	]));
	const table = tableContainer.children[0].children[0];
	section.append(summary, tableContainer);
	setupTransferSelection(actions, table, waybill, orderId, refresh, next, "transfer", saleId);
	setupTransferSelection(actions, table, waybill, orderId, refresh, next, "sale_invoice", saleId);
	return section;
}

function renderRelatedDocuments(sale, next, orderDocuments) {
	const container = document.getElementById("sale-detail-documents");
	container.replaceChildren();
	const documents = [];
	const linkedIds = sale.order_ids || (sale.order_id == null ? [] : [sale.order_id]);
	for (const orderId of linkedIds) {
		documents.push({
			type: App.t("order.document.sales_contract"),
			number: `#${sale.id}`,
			orderId,
			download: () => App.download(`/api/orders/${orderId}/sales/${sale.id}/contract`),
		});
	}
	for (const { orderId, data } of orderDocuments) {
		for (const transfer of (data.goods_transfers || []).filter((item) => item.sale_id === sale.id)) {
			documents.push({
				type: App.t("transfer.title"),
				number: transfer.filename || transfer.BL_NUMBER,
				orderId,
				download: () => App.download(
					`/api/orders/${orderId}/related-documents/${transfer.document_id}/content`
				),
			});
		}
		for (const invoice of (data.sale_invoices || []).filter((item) => item.sale_id === sale.id)) {
			documents.push({
				type: App.t("sale_invoice.download_invoice"),
				number: invoice.invoice_no,
				orderId,
				download: () => App.download(
					`/api/orders/${orderId}/sale-invoices/${invoice.id}/invoice`
				),
			});
			documents.push({
				type: App.t("sale_invoice.download_packing"),
				number: invoice.invoice_no,
				orderId,
				download: () => App.download(
					`/api/orders/${orderId}/sale-invoices/${invoice.id}/packing-list`
				),
			});
		}
	}
	if (!documents.length) {
		container.textContent = App.t("sale.related_documents_empty");
		return;
	}
	const table = document.createElement("table");
	const head = document.createElement("thead");
	const heading = document.createElement("tr");
	for (const label of [
		App.t("order.document.related_documents"), App.t("sale.related_documents"),
		App.t("sale_invoice.number"), App.t("site.actions"),
	]) {
		const cell = document.createElement("th");
		cell.textContent = label;
		heading.append(cell);
	}
	head.append(heading);
	const body = document.createElement("tbody");
	for (const record of documents) {
		const row = document.createElement("tr");
		for (const value of [record.orderId, record.type, record.number]) {
			const cell = document.createElement("td");
			cell.textContent = value;
			row.append(cell);
		}
		const actionCell = document.createElement("td");
		const download = document.createElement("button");
		download.type = "button";
		download.textContent = App.t("order.document.download");
		download.addEventListener("click", async () => {
			download.disabled = true;
			try {
				await record.download();
			} catch (error) {
				handleUnauthorized(error, next);
			} finally {
				download.disabled = false;
			}
		});
		actionCell.append(download);
		row.append(actionCell);
		body.append(row);
	}
	table.append(head, body);
	container.append(table);
}
