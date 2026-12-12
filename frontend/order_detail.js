const ORDER_BENCHMARK_SOURCES = [
	["cc_index_2227b", "market.cc_index_2227b"],
	["cc_index_3128b", "market.cc_index_3128b"],
	["cc_index_2129b", "market.cc_index_2129b"],
	["zce_cotton", "market.zce_cotton"],
	["manual", "market.sudan_manual_benchmark"],
];
const SALES_PROFIT_EDITABLE_FIELDS = new Set([
	"fx_cny_per_usd", "ocean_freight_usd_per_ton", "insurance_usd_per_ton",
	"other_cif_cost_usd_per_ton", "other_nonrecoverable_cost_cny_per_ton",
	"other_recoverable_vat_cny_per_ton", "quota_cost_cny_per_ton",
	"quota_recoverable_vat_cny_per_ton", "buyer_bid_vat_inclusive",
	"domestic_sales_vat_percent", "duty_percent", "import_vat_percent",
	"import_vat_recoverable_percent",
]);

async function initOrderDetailPage() {
	const idText = new URLSearchParams(location.search).get("id") || "";
	const id = Number(idText);
	if (!/^[1-9]\d*$/.test(idText) || !Number.isSafeInteger(id)) {
		App.setNotice(App.t("order.not_found"));
		return;
	}
	const next = `order_detail.html?id=${id}`;
	if (!await initAuthenticatedPage(next)) return;
	document.title = `${App.t("order.detail_title")} - ${App.t("site.title")}`;
	const content = document.getElementById("order-detail-content");
	const progressContainer = document.getElementById("order-progress");
	const waybillTable = document.getElementById("order-waybill-table");
	const salesTable = document.getElementById("order-sales-table");
	const actions = document.getElementById("order-detail-actions");
	const form = document.getElementById("order-edit-form");
	const fields = document.getElementById("order-edit-fields");
	const status = document.getElementById("order-detail-status");
	const edit = document.getElementById("order-edit");
	const documents = document.getElementById("order-documents");
	const remove = document.getElementById("order-delete");
	const update = document.getElementById("order-update");
	const cancel = document.getElementById("order-cancel-edit");
	let order;
	let pricingInputs;
	let quotationInputs;
	let benchmark;
	let delivery;
	let packageUnit;
	let supplierSelect;
	let intermediarySelect;
	let suppliers = [];
	let salesProfitSaleParams;
	let paymentRecords = null;
	let currentProgress;

	async function renderPayments() {
		const data = await App.api(`/api/orders/${id}/payments`);
		paymentRecords = data.payments || [];
		renderPaymentTable(paymentRecords);
		if (currentProgress) renderProgress(currentProgress);
		const complete = (data.uploads || []).find((item) => item.analysis_status === "complete");
		const pending = (data.uploads || []).some((item) => item.analysis_status === "pending");
		if (pending) {
			App.setNotice(App.t("payment.analyzing"));
			setTimeout(pollPayments, 1000);
		} else if (complete) {
			showPaymentReview(complete);
		}
	}

	function bindPaymentUpload() {
		const upload = document.getElementById("order-payment-upload");
		const input = document.getElementById("order-payment-file");
		upload.onclick = () => input.click();
		input.onchange = async () => {
			const file = input.files?.[0];
			if (!file) return;
			upload.disabled = true;
			const body = new FormData();
			body.append("file", file);
			try {
				await App.api(`/api/orders/${id}/payments`, { method: "POST", body });
				if (!order) await load();
				await pollPayments();
			} catch (error) {
				handleUnauthorized(error, next);
			} finally {
				upload.disabled = false;
				input.value = "";
			}
		};
	}

	function renderPaymentTable(payments) {
		const container = document.getElementById("order-payment-list");
		if (!payments.length) {
			container.textContent = App.t("payment.empty");
			return;
		}
		container.replaceChildren();
		const table = document.createElement("table");
		table.className = "order-table";
		const head = document.createElement("thead");
		const headerRow = document.createElement("tr");
		for (const key of [
			"payment.date", "payment.amount", "payment.currency", "payment.exchange_rate", "payment.payer",
			"payment.payee", "payment.file", "site.actions",
		]) {
			const cell = document.createElement("th");
			cell.textContent = App.t(key);
			headerRow.append(cell);
		}
		head.append(headerRow);
		const body = document.createElement("tbody");
		for (const payment of payments) {
			const row = document.createElement("tr");
			for (const value of [
				payment.payment_date, payment.amount, payment.currency,
				payment.exchange_rate ?? "—",
				payment.payer, payment.payee, payment.source_filename,
			]) {
				const cell = document.createElement("td");
				cell.textContent = value ?? "—";
				row.append(cell);
			}
			const action = document.createElement("td");
			const download = document.createElement("button");
			download.type = "button";
			download.textContent = App.t("order.document.download");
			download.addEventListener("click", async () => {
				try {
					await App.download(
						`/api/uploads/${payment.source_upload_id}/content?download=1`
					);
				} catch (error) {
					handleUnauthorized(error, next);
				}
			});
			action.append(download);
			row.append(action);
			body.append(row);
		}
		table.append(head, body);
		container.append(table);
	}

	async function pollPayments() {
		const data = await App.api(`/api/orders/${id}/payments`);
		if ((data.uploads || []).some((item) => item.analysis_status === "pending")) {
			setTimeout(pollPayments, 1000);
			return;
		}
		App.setNotice("");
		paymentRecords = data.payments || [];
		renderPaymentTable(paymentRecords);
		if (currentProgress) renderProgress(currentProgress);
		const complete = (data.uploads || []).find((item) => item.analysis_status === "complete");
		const failed = (data.uploads || []).find((item) => item.analysis_status === "failed");
		if (failed) App.setNotice(App.t("payment.analysis_failed"));
		else if (complete) showPaymentReview(complete);
	}

	function showPaymentReview(upload) {
		const overlay = document.createElement("div");
		overlay.className = "app-dialog-overlay";
		const dialog = document.createElement("div");
		dialog.className = "app-dialog";
		const title = document.createElement("h2");
		title.textContent = App.t("payment.review_title");
		const form = document.createElement("form");
		const fields = [];
		const analysis = upload.analysis || {};
		const initialCurrency = String(analysis.currency || "").toUpperCase();
		for (const [name, label] of [
			["receipt_date", "payment.date"], ["amount", "payment.amount"],
			["currency", "payment.currency"], ["payer", "payment.payer"],
			["payee", "payment.payee"], ["exchange_rate", "payment.exchange_rate"],
		]) {
			const wrapper = document.createElement("label");
			wrapper.className = "review-field";
			const text = document.createElement("span");
			text.textContent = App.t(label);
			const input = document.createElement("input");
			input.name = name;
			input.required = name !== "exchange_rate";
			input.value = name === "exchange_rate"
				? analysis.exchange_rate || (
					initialCurrency === "USD" ? "1"
						: initialCurrency === "CNY"
							? order?.pricing_inputs?.fx_cny_per_usd ?? "" : ""
				)
				: analysis[name] || "";
			if (name === "receipt_date") input.type = "date";
			if (name === "amount" || name === "exchange_rate") {
				input.type = "number";
				input.min = "0";
				input.step = "any";
			}
			wrapper.append(text, input);
			form.append(wrapper);
			fields.push(input);
		}
		const currencyInput = fields.find((field) => field.name === "currency");
		const exchangeRateInput = fields.find((field) => field.name === "exchange_rate");
		exchangeRateInput.readOnly = initialCurrency === "USD";
		currencyInput.addEventListener("change", () => {
			const currency = currencyInput.value.trim().toUpperCase();
			exchangeRateInput.readOnly = currency === "USD";
			exchangeRateInput.value = currency === "USD" ? "1"
				: currency === "CNY" ? order?.pricing_inputs?.fx_cny_per_usd ?? "" : "";
		});
		const recognized = document.createElement("textarea");
		recognized.value = upload.recognized_text || "";
		recognized.readOnly = true;
		form.append(recognized);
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
				await App.api(`/api/orders/${id}/payments/${upload.id}`, {
					method: "PATCH",
					headers: { "Content-Type": "application/json" },
					body: JSON.stringify(Object.fromEntries(
						fields.map((field) => [field.name, field.value])
					)),
				});
				overlay.remove();
				await renderPayments();
			} catch (error) {
				handleUnauthorized(error, next);
				save.disabled = false;
			}
		});
		dialog.append(title, form);
		overlay.append(dialog);
		document.body.append(overlay);
	}

	function quotationConfig(product) {
		const key = product === "cotton" ? "quotation_summary" : product;
		return PRODUCT_QUOTATION_TABLES.find((item) => item.key === key)
			|| PRODUCT_QUOTATION_TABLES[0];
	}

	function addFields(parent, title, values) {
		const list = document.createElement("dl");
		list.className = "fields";
		for (const [label, value] of values) {
			const field = document.createElement("div");
			field.className = "field";
			const term = document.createElement("dt");
			term.textContent = App.t(label);
			const description = document.createElement("dd");
			description.textContent = value === null || value === undefined || value === "" ? "—" : String(value);
			field.append(term, description);
			list.append(field);
		}
		if (title) {
			const heading = document.createElement("h2");
			heading.textContent = App.t(title);
			parent.append(heading);
		}
		parent.append(list);
	}
	function optionLabel(options, value) {
		const option = options.find(([key]) => key === value);
		return option ? App.t(option[1]) : value;
	}
	function displayParts(...parts) {
		return parts.filter((value) => value !== null && value !== undefined && value !== "").join(" ");
	}
	function renderTable(container, rows, columns, emptyKey) {
		container.replaceChildren();
		if (!rows.length) {
			container.textContent = App.t(emptyKey);
			return;
		}
		container.textContent = "";
		const wrapper = document.createElement("div");
		wrapper.className = "table-scroll";
		const table = document.createElement("table");
		table.className = "order-table";
		const head = document.createElement("thead");
		const headerRow = document.createElement("tr");
		for (const [label] of columns) {
			const header = document.createElement("th");
			header.scope = "col";
			header.textContent = App.t(label);
			headerRow.append(header);
		}
		head.append(headerRow);
		const body = document.createElement("tbody");
		for (const row of rows) {
			const tableRow = document.createElement("tr");
			for (const [, getValue] of columns) {
				const cell = document.createElement("td");
				const value = getValue(row);
				cell.textContent = value === null || value === undefined || value === "" ? "—" : String(value);
				tableRow.append(cell);
			}
			body.append(tableRow);
		}
		table.append(head, body);
		wrapper.append(table);
		container.append(wrapper);
	}
	function renderWarehouseReceipts(container, rows) {
		const receipts = rows.filter((row) => row.warehouse_receipt);
		for (const row of receipts) {
			const receipt = row.warehouse_receipt;
			const section = document.createElement("section");
			section.className = "warehouse-receipt";
			const heading = document.createElement("h3");
			heading.textContent = `${row.BL_NUMBER} · ${App.t("warehouse_receipt.title")}`;
			section.append(heading);
			const transferActions = document.createElement("div");
			section.append(transferActions);
			const summary = document.createElement("div");
			summary.className = "warehouse-receipt-summary";
			const totals = [
				["total_gross_weight", "warehouse_receipt.total_gross_weight"],
				["total_tare_weight", "warehouse_receipt.total_tare_weight"],
				["total_net_weight", "warehouse_receipt.total_net_weight"],
				["total_package_count", "warehouse_receipt.total_package_count"],
				["package_variance", "warehouse_receipt.package_variance"],
				["net_weight_variance", "warehouse_receipt.net_weight_variance"],
			];
			for (const [field, label] of totals) {
				const item = document.createElement("span");
				item.textContent = `${App.t(label)}: ${receipt[field] ?? "—"}`;
				summary.append(item);
			}
			section.append(summary);
			const table = document.createElement("table");
			const thead = document.createElement("thead");
			const head = document.createElement("tr");
			const columns = [
				["container_number", "warehouse_receipt.container_number"],
				["gross_weight", "warehouse_receipt.gross_weight"],
				["tare_weight", "warehouse_receipt.tare_weight"],
				["net_weight", "warehouse_receipt.net_weight"],
				["package_count", "warehouse_receipt.package_count"],
				["package_variance", "warehouse_receipt.package_variance"],
				["net_weight_variance", "warehouse_receipt.net_weight_variance"],
			];
			for (const [, label] of columns) {
				const th = document.createElement("th");
				th.textContent = App.t(label);
				head.append(th);
			}
			thead.append(head);
			const tbody = document.createElement("tbody");
			for (const entry of receipt.containers || []) {
				const tr = document.createElement("tr");
				for (const [field] of columns) {
					const td = document.createElement("td");
					td.textContent = entry[field] ?? "—";
					tr.append(td);
				}
				tbody.append(tr);
			}
			table.append(thead, tbody);
			section.append(table);
			setupTransferSelection(transferActions, table, row, id, refreshAfterTransfer, next);
			setupTransferSelection(transferActions, table, row, id, loadTables, next, "sale_invoice");
			container.append(section);
		}
	}
	async function loadTable(container, url, key, columns, emptyKey, invalidKey, afterRender = null, throwOnError = false) {
		container.replaceChildren();
		container.textContent = App.t("order.table_loading");
		try {
			const data = await App.api(url);
			if (!data || !Array.isArray(data[key])) throw new Error(App.t(invalidKey));
			renderTable(container, data[key], columns, emptyKey);
			if (afterRender) afterRender(container, data[key], data);
		} catch (error) {
			container.textContent = App.t("order.table_failed", { error: error.message });
			if (key === "sales" && salesProfitSaleParams) {
				salesProfitSaleParams.textContent = container.textContent;
			}
			if (throwOnError) throw error;
			if (error.status === 401) handleUnauthorized(error, next);
		}
	}
	async function refreshAfterTransfer() {
		await loadTables(true);
		const data = await App.api(`/api/orders/${id}`);
		renderProgress(data.progress);
	}
	function loadTables(throwOnError = false) {
		const waybillColumns = [
			["BL_NUMBER", "waybill.bl_number"], ["product", "market.cotton_column.product"],
			["origin", "market.cotton_column.origin"], ["BL_NET_WEIGHT", "waybill.bl_net_weight"],
			["GROSS_WEIGHT", "waybill.gross_weight"], ["WEIGHT_UNIT", "waybill.weight_unit"],
			["DEPARTURE_DATE", "waybill.departure_date"], ["ARRIVAL_DATE", "waybill.arrival_date"],
			["PACK_NUMBER", "waybill.pack_number"], ["PACK_UNIT", "waybill.pack_unit"],
			["VOYAGE_NUMBER", "waybill.voyage_number"], ["COO_INOVICE_NUMBER", "waybill.coo_inovice_number"],
			["COO_INVOICE_DATE", "waybill.coo_invoice_date"], ["COO_NUMBER", "waybill.coo_number"],
			["PHYTOSANITARY_NUMBER", "waybill.phytosanitary_number"], ["VESSEL", "waybill.vessel"],
			["PORT_OF_LOADING", "waybill.port_of_loading"], ["PORT_OF_DISCHARGE", "waybill.port_of_discharge"],
			["COUNTRY_OF_ORIGIN", "waybill.country_of_origin"], ["ISSUE_DATE", "waybill.issue_date"],
			["CONSIGNEE", "waybill.consignee"],
			["warehouse_receipt.total_gross_weight", "warehouse_receipt.total_gross_weight"],
			["warehouse_receipt.total_tare_weight", "warehouse_receipt.total_tare_weight"],
			["warehouse_receipt.total_net_weight", "warehouse_receipt.total_net_weight"],
			["warehouse_receipt.total_package_count", "warehouse_receipt.total_package_count"],
			["warehouse_receipt.package_variance", "warehouse_receipt.package_variance"],
			["warehouse_receipt.net_weight_variance", "warehouse_receipt.net_weight_variance"],
		].map(([name, label]) => [
			label,
			(row) => name.startsWith("warehouse_receipt.")
				? row.warehouse_receipt?.[name.slice("warehouse_receipt.".length)]
				: row[name],
		]);
		const saleColumns = [
			["sale.number", (row) => row.id],
			["sale.seller", (row) => row.seller_name],
			["sale.seller_address", (row) => row.seller_address],
			["sale.buyer", (row) => row.buyer_name],
			["sale.buyer_address", (row) => row.buyer_address],
			["market.cotton_column.product", (row) => row.product],
			["sale.price", (row) => displayParts(row.unit_price, [row.price_currency || row.currency, row.price_unit].filter(Boolean).join("/"))],
			["sale.quantity", (row) => displayParts(row.quantity, row.quantity_unit)],
			["sale.total_amount", (row) => displayParts(row.total_amount, row.currency)],
			["sale.delivery", (row) => row.delivery_date],
			["order.created_at", (row) => row.created_at],
			["sale.waybills", (row) => (row.waybills || []).map((item) =>
				`${item.bl_number}: ${item.quantity} ${item.quantity_unit}`).join(", ")],
			["sale.delivered_weight", (row) => row.delivered_weight_kg ?? "0"],
		];
		return Promise.all([
			loadTable(waybillTable, `/api/orders/${id}/documents`, "waybills", waybillColumns, "waybill.list_empty", "waybill.list_invalid", (container, rows, data) => {
				renderWarehouseReceipts(container, rows);
				renderTransferRecords(document.getElementById("order-transfer-list"), data.goods_transfers || [], id, next, refreshAfterTransfer);
				renderSaleInvoiceRecords(document.getElementById("order-invoice-list"), data.sale_invoices || [], id, next, () => loadTables(true));
			}, throwOnError),
			loadTable(salesTable, `/api/orders/${id}/sales`, "sales", saleColumns, "sale.empty", "sale.list_invalid", (_container, rows) => {
				if (salesProfitSaleParams) {
					renderTable(salesProfitSaleParams, rows, [
						["sale.number", (row) => row.id],
						["sale.price_term", (row) => row.price_term],
						["sale.price", (row) => displayParts(row.unit_price, [row.price_currency || row.currency, row.price_unit].filter(Boolean).join("/"))],
						["sale.quantity", (row) => displayParts(row.quantity, row.quantity_unit || row.price_unit)],
						["sale.waybills", (row) => (row.waybills || []).map((item) =>
							`${item.bl_number}: ${item.quantity} ${item.quantity_unit}`).join(", ")],
					], "sale.empty");
				}
			}, throwOnError),
		]);
	}
	function renderProgress(progress) {
		currentProgress = progress;
		const metrics = orderProgressMetrics(progress, true);
		const contractAmount = Number(order?.total_amount_usd);
		let paidAmountUsd = 0;
		for (const payment of paymentRecords || []) {
			const amount = Number(payment.amount);
			const currency = String(payment.currency || "").toUpperCase();
			const rate = currency === "USD" ? 1 : Number(payment.exchange_rate);
			if (Number.isFinite(amount) && amount > 0 && Number.isFinite(rate) && rate > 0) {
				paidAmountUsd += amount / rate;
			}
		}
		const paymentPercent = paymentRecords === null || !Number.isFinite(contractAmount)
			|| contractAmount <= 0 ? null : paidAmountUsd / contractAmount * 100;
		metrics.splice(1, 0, ["order.progress_payment", paymentPercent]);
		progressContainer.replaceChildren();
		const heading = document.createElement("h2");
		heading.textContent = App.t("order.progress");
		const rings = document.createElement("div");
		rings.className = "progress-rings";
		const formatter = new Intl.NumberFormat(document.documentElement.lang, { maximumFractionDigits: 1 });
		for (const [label, value] of metrics) {
			const item = document.createElement("div");
			item.className = "progress-item";
			const ring = document.createElement("div");
			ring.className = "progress-ring";
			const percentage = value === null ? "—" : `${formatter.format(value)}%`;
			ring.style.background = value === null ? "#e1e9e7"
				: `conic-gradient(#087f70 ${Math.min(value, 100)}%, #e1e9e7 0)`;
			ring.setAttribute("role", "img");
			ring.setAttribute("aria-label", `${App.t(label)}: ${percentage}`);
			const center = document.createElement("span");
			center.className = "progress-value";
			center.textContent = percentage;
			const title = document.createElement("span");
			title.textContent = App.t(label);
			ring.append(center);
			item.append(ring, title);
			rings.append(item);
		}
		progressContainer.append(heading, rings);
		for (const message of orderProgressWarnings(progress, true)) {
			const warning = document.createElement("p");
			warning.className = "progress-warnings";
			warning.textContent = message;
			progressContainer.append(warning);
		}
	}
	function render() {
		const product = order.product_type || order.source_quotation_product || "cotton";
		const quoteConfig = quotationConfig(product);
		const pricing = order.pricing_inputs;
		const result = order.pricing_result;
		if (!pricing || typeof pricing !== "object" || !result || typeof result !== "object" ||
			!Number.isFinite(result.max_target_cif_usd_per_ton) ||
			!Number.isFinite(result.break_even_cif_usd_per_ton) || !result.supplier_evaluation ||
			!Number.isFinite(result.supplier_evaluation.cif_usd_per_ton) ||
			!Number.isFinite(result.supplier_evaluation.profit_cny_per_ton)) {
			throw new Error(App.t("order.list_invalid"));
		}
		content.replaceChildren();
		salesProfitSaleParams = null;
		const heading = document.createElement("p");
		heading.textContent = App.t("order.number", { id: order.id });
		content.append(heading);
		addFields(content, "order.quote_details", [
			["order.created_at", order.created_at],
			["supplier.select", order.supplier_short_name],
			["supplier.intermediary_select", order.intermediary_short_name],
			[product === "cotton" ? "order.supplier_price" : "order.supplier_price_usd",
				supplierPriceToDisplay(order.supplier_price_usd_per_ton ?? pricing.supplier_quote_usd_per_ton, product)],
			["order.purchase_quantity", order.quantity_tons ?? pricing.quantity_tons],
			["market.sudan_quote_basis_label", optionLabel(ORDER_SELECT_OPTIONS.basis, order.supplier_quote_basis ?? pricing.supplier_quote_basis)],
			["market.cotton_column.quotation_date", order.quotation_date],
			["order.delivery_date", order.delivery_date],
		]);
		const extraQuote = document.createElement("details");
		extraQuote.className = "quotation-extra";
		const quoteSummary = document.createElement("summary");
		quoteSummary.textContent = App.t("order.more_quote_details");
		extraQuote.append(quoteSummary);
		addFields(extraQuote, null, [
			["order.package_unit", order.package_unit],
			["order.source_quotation", order.source_quotation_id],
			...quoteConfig.columns.filter((name) => name !== "quotation_date").map((name) =>
				[`market.cotton_column.${name}`, order[name]]),
		]);
		content.append(extraQuote);
		const formatter = new Intl.NumberFormat(document.documentElement.lang, { maximumFractionDigits: 2 });
		addFields(content, "order.snapshot_result", [
			["market.sudan_max_target_price", `${formatter.format(result.max_target_cif_usd_per_ton)} USD/t`],
			["market.sudan_break_even_price", `${formatter.format(result.break_even_cif_usd_per_ton)} USD/t`],
			["market.sudan_quote_cif", `${formatter.format(result.supplier_evaluation.cif_usd_per_ton)} USD/t`],
			["market.sudan_profit_per_ton_header", `${formatter.format(result.supplier_evaluation.profit_cny_per_ton)} CNY/t`],
		]);
		if (order.sales_profit) {
			const profit = order.sales_profit;
			if (profit.error) {
				addFields(content, "order.sales_profit", [
					["order.sales_profit_status", App.t(`order.sales_profit_error_${profit.error}`)],
				]);
			} else {
				addFields(content, "order.sales_profit", [
					...(profit.quantity_source ? [["order.sales_profit_quantity_source",
						App.t(`order.sales_profit_source_${profit.quantity_source}`)]] : []),
					["order.sales_profit_sold_quantity", `${formatter.format(profit.sold_quantity_tons)} MT`],
					["order.sales_profit_sold", `${formatter.format(profit.sold_profit_cny)} CNY`],
					["order.sales_profit_remaining_quantity", `${formatter.format(profit.remaining_quantity_tons)} MT`],
					["order.sales_profit_remaining", `${formatter.format(profit.remaining_profit_cny)} CNY`],
					["order.sales_profit_total", `${formatter.format(profit.total_profit_cny)} CNY`],
					["order.sales_profit_latest_sale", profit.latest_sale_id],
				]);
			}
			const settings = document.createElement("section");
			const effective = { ...pricing, ...(order.sales_profit_inputs || {}) };
			const editableFields = ORDER_PRICING_FIELDS.filter(([name]) => SALES_PROFIT_EDITABLE_FIELDS.has(name));
			addFields(settings, "order.sales_profit_parameters", [
				["order.sales_profit_purchase_price", `${order.supplier_price_usd_per_ton ?? pricing.supplier_quote_usd_per_ton ?? "—"} USD/t`],
				["market.sudan_quote_basis_label", optionLabel(ORDER_SELECT_OPTIONS.basis, order.supplier_quote_basis ?? pricing.supplier_quote_basis)],
				["order.purchase_quantity", `${order.quantity_tons ?? pricing.quantity_tons ?? "—"} MT`],
				...editableFields.map(([name, label, type]) =>
					[label, type ? optionLabel(ORDER_SELECT_OPTIONS[type], effective[name]) : effective[name]]),
			]);
			const hint = document.createElement("p");
			hint.textContent = App.t("order.sales_profit_parameters_hint");
			settings.append(hint);
			const inputsContainer = document.createElement("div");
			settings.append(inputsContainer);
			function showProfitEditButton() {
				inputsContainer.replaceChildren();
				const button = document.createElement("button");
				button.type = "button";
				button.textContent = App.t("order.sales_profit_edit");
				button.addEventListener("click", editProfitParameters);
				inputsContainer.append(button);
			}
			function editProfitParameters() {
				inputsContainer.replaceChildren();
				const editForm = document.createElement("form");
				const inputFields = document.createElement("div");
				inputFields.className = "fields";
				const inputs = new Map();
				for (const [name, label, type] of editableFields) {
					const options = type ? [["", "order.sales_profit_inherit"], ...ORDER_SELECT_OPTIONS[type]] : null;
					const input = addInput(inputFields, label, effective[name] ?? "", type ? null : "number", options);
					if (name.endsWith("_percent")) input.max = "100";
					inputs.set(name, input);
				}
				const buttons = document.createElement("div");
				buttons.className = "actions";
				const save = document.createElement("button");
				save.type = "submit";
				save.textContent = App.t("order.sales_profit_save");
				const cancelEdit = document.createElement("button");
				cancelEdit.type = "button";
				cancelEdit.className = "secondary";
				cancelEdit.textContent = App.t("order.cancel_edit");
				cancelEdit.addEventListener("click", showProfitEditButton);
				buttons.append(save, cancelEdit);
				editForm.append(inputFields, buttons);
				inputsContainer.append(editForm);
				editForm.addEventListener("submit", async (event) => {
					event.preventDefault();
					save.disabled = true;
					cancelEdit.disabled = true;
					for (const input of inputs.values()) input.disabled = true;
					try {
						const payload = Object.fromEntries([...inputs].map(([name, input]) => [name, input.value]));
						App.setNotice("");
						await App.api(`/api/orders/${id}/sales-profit-inputs`, {
							method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload),
						});
						await load();
						status.textContent = App.t("order.sales_profit_saved");
					} catch (error) {
						handleUnauthorized(error, next);
					} finally {
						save.disabled = false;
						cancelEdit.disabled = false;
						for (const input of inputs.values()) input.disabled = false;
					}
				});
			}
			showProfitEditButton();
			const saleHeading = document.createElement("h3");
			saleHeading.textContent = App.t("order.sales_profit_sales_parameters");
			salesProfitSaleParams = document.createElement("div");
			salesProfitSaleParams.textContent = App.t("order.table_loading");
			settings.append(saleHeading, salesProfitSaleParams);
			content.append(settings);
		}
		const pricingDetails = document.createElement("details");
		pricingDetails.className = "pricing-details";
		const pricingSummary = document.createElement("summary");
		pricingSummary.textContent = App.t("order.pricing_details");
		const pricingBody = document.createElement("div");
		pricingDetails.append(pricingSummary, pricingBody);
		content.append(pricingDetails);

		function showPricing() {
			pricingBody.replaceChildren();
			addFields(pricingBody, null, [
				["market.sudan_benchmark_source_label", optionLabel(ORDER_BENCHMARK_SOURCES, order.benchmark_source)],
				...ORDER_PRICING_FIELDS.map(([name, label, type]) => {
					const value = name === "supplier_quote_usd_per_ton"
						? supplierPriceToDisplay(pricing[name], product)
						: pricing[name];
					const fieldLabel = name === "supplier_quote_usd_per_ton"
						? supplierPriceLabel(product)
						: label;
					return [fieldLabel, type ? optionLabel(ORDER_SELECT_OPTIONS[type], value) : value];
				}),
			]);
			const button = document.createElement("button");
			button.type = "button";
			button.textContent = App.t("order.recalculate");
			button.addEventListener("click", editPricing);
			pricingBody.append(button);
		}

		function editPricing() {
			pricingBody.replaceChildren();
			const pricingForm = document.createElement("form");
			const inputFields = document.createElement("div");
			inputFields.className = "fields";
			const inputs = new Map();
			const originalPrice = supplierPriceToDisplay(pricing.supplier_quote_usd_per_ton, product);
			for (const [name, label, type] of ORDER_PRICING_FIELDS) {
				const value = name === "supplier_quote_usd_per_ton"
					? originalPrice
					: pricing[name] ?? SUDAN_COTTON_DEFAULTS[name] ?? "";
				const input = addInput(
					inputFields, name === "supplier_quote_usd_per_ton" ? supplierPriceLabel(product) : label,
					value, type ? null : "number", type ? ORDER_SELECT_OPTIONS[type] : null,
				);
				input.required = name === "supplier_quote_usd_per_ton" || name === "quantity_tons";
				inputs.set(name, input);
			}
			const buttons = document.createElement("div");
			buttons.className = "actions";
			const savePricing = document.createElement("button");
			savePricing.type = "submit";
			savePricing.textContent = App.t("order.recalculate_save");
			const cancelPricing = document.createElement("button");
			cancelPricing.type = "button";
			cancelPricing.className = "secondary";
			cancelPricing.textContent = App.t("order.cancel_edit");
			cancelPricing.addEventListener("click", showPricing);
			buttons.append(savePricing, cancelPricing);
			pricingForm.append(inputFields, buttons);
			pricingBody.append(pricingForm);
			pricingForm.addEventListener("submit", async (event) => {
				event.preventDefault();
				savePricing.disabled = true;
				cancelPricing.disabled = true;
				for (const input of inputs.values()) input.disabled = true;
				try {
					if (!await App.confirm(App.t("order.confirm_recalculate"))) return;
					const payload = {
						product,
						benchmark_source: order.benchmark_source,
						delivery_date: order.delivery_date || "",
						package_unit: order.package_unit || "BAGS",
						supplier_id: String(order.supplier_id ?? ""),
						intermediary_id: String(order.intermediary_id ?? ""),
					};
					for (const name of quoteConfig.columns) {
						payload[`quotation_${name}`] = String(order[name] ?? "");
					}
					for (const [name, input] of inputs) {
						payload[`pricing_${name}`] = name === "supplier_quote_usd_per_ton"
							? input.value === originalPrice && pricing[name] != null
								? String(pricing[name])
								: supplierPriceToUsdPerTon(input.value, product)
							: input.value;
					}
					App.setNotice("");
					status.textContent = "";
					const response = await App.api(`/api/orders/${id}`, {
						method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload),
					});
					await load();
					status.textContent = response.purchase_contract_deleted
						? App.t("order.updated_contract_deleted")
						: App.t("order.recalculated");
				} catch (error) {
					handleUnauthorized(error, next);
				} finally {
					savePricing.disabled = false;
					cancelPricing.disabled = false;
					for (const input of inputs.values()) input.disabled = false;
				}
			});
		}
		showPricing();
		const details = document.createElement("details");
		const summary = document.createElement("summary");
		summary.textContent = App.t("order.full_result");
		const pre = document.createElement("pre");
		pre.textContent = JSON.stringify(result, null, 2);
		details.append(summary, pre);
		content.append(details);
		actions.hidden = false;
	}
	async function load() {
		const data = await App.api(`/api/orders/${id}`);
		if (!data.order) throw new Error(App.t("order.list_invalid"));
		order = data.order;
		renderProgress(data.progress);
		render();
		await loadTables();
	}
	async function loadSuppliers() {
		const data = await App.api("/api/suppliers");
		if (!Array.isArray(data.suppliers)) {
			throw new Error(App.t("supplier.list_invalid"));
		}
		suppliers = data.suppliers;
	}
	function renderSupplierOptions() {
		const supplierOptions = (items, placeholderKey) => {
			const placeholder = document.createElement("option");
			placeholder.value = "";
			placeholder.textContent = App.t(placeholderKey);
			const result = [placeholder];
			for (const supplier of items) {
				const option = document.createElement("option");
				option.value = String(supplier.id);
				option.textContent = `${supplier.short_name} · ${supplier.company_name}`;
				result.push(option);
			}
			return result;
		};
		supplierSelect.replaceChildren(...supplierOptions(
			suppliers,
			"supplier.select_placeholder",
		));
		supplierSelect.value = suppliers.some(
			(item) => String(item.id) === String(order.supplier_id),
		) ? String(order.supplier_id) : "";
		renderIntermediaryOptions();
	}
	function renderIntermediaryOptions() {
		if (!intermediarySelect) return;
		const options = suppliers.filter(
			(item) => String(item.id) !== supplierSelect.value,
		);
		intermediarySelect.replaceChildren();
		const placeholder = document.createElement("option");
		placeholder.value = "";
		placeholder.textContent = App.t("supplier.intermediary_optional");
		intermediarySelect.append(placeholder);
		for (const supplier of options) {
			const option = document.createElement("option");
			option.value = String(supplier.id);
			option.textContent = `${supplier.short_name} · ${supplier.company_name}`;
			intermediarySelect.append(option);
		}
		intermediarySelect.value = options.some(
			(item) => String(item.id) === String(order.intermediary_id),
		) ? String(order.intermediary_id) : "";
	}
	function addInput(parent, key, value, type, options) {
		const label = document.createElement("label");
		const title = document.createElement("span");
		title.textContent = App.t(key);
		const input = document.createElement(options ? "select" : "input");
		if (options) {
			for (const [optionValue, optionLabelKey] of options) {
				const option = document.createElement("option");
				option.value = optionValue;
				option.textContent = App.t(optionLabelKey);
				input.append(option);
			}
		} else {
			input.type = type || "text";
			if (type === "number") {
				input.min = "0";
				input.step = "any";
			}
		}
		input.value = value ?? "";
		label.append(title, input);
		parent.append(label);
		return input;
	}
	function editOrder() {
		const product = order.product_type || order.source_quotation_product || "cotton";
		const quoteConfig = quotationConfig(product);
		fields.replaceChildren();
		pricingInputs = new Map();
		quotationInputs = new Map();
		const quoteFields = document.createElement("div");
		quoteFields.className = "fields";
		const quoteHeading = document.createElement("h2");
		quoteHeading.textContent = App.t("order.quote_details");
		fields.append(quoteHeading, quoteFields);
		delivery = addInput(quoteFields, "order.delivery_date", order.delivery_date, "date");
		delivery.required = true;
		packageUnit = addInput(quoteFields, "order.package_unit", order.package_unit, null,
			ORDER_PACKAGE_UNITS.map((unit) => [unit, unit]));
		packageUnit.required = true;
		supplierSelect = addInput(
			quoteFields,
			"supplier.select",
			"",
			null,
			[],
		);
		supplierSelect.required = true;
		intermediarySelect = addInput(
			quoteFields,
			"supplier.intermediary_select",
			"",
			null,
			[],
		);
		renderSupplierOptions();
		supplierSelect.addEventListener("change", renderIntermediaryOptions);
		for (const name of quoteConfig.columns) {
			const input = addInput(quoteFields, `market.cotton_column.${name}`, order[name], name === "quotation_date" ? "date" : "text");
			input.required = name === "quotation_date";
			quotationInputs.set(name, input);
		}
		const pricingHeading = document.createElement("h2");
		pricingHeading.textContent = App.t("order.pricing");
		const pricingFields = document.createElement("div");
		pricingFields.className = "fields";
		fields.append(pricingHeading, pricingFields);
		benchmark = { value: order.benchmark_source, disabled: false };
		const visiblePricingFields = new Set([
			"supplier_quote_usd_per_ton",
			"supplier_quote_basis",
			"quantity_tons",
		]);
		for (const [name, label, type] of ORDER_PRICING_FIELDS) {
			const stored = order.pricing_inputs[name];
			const resolved = stored ?? SUDAN_COTTON_DEFAULTS[name] ?? "";
			const value = name === "supplier_quote_usd_per_ton"
				? supplierPriceToDisplay(resolved, product)
				: resolved;
			const fieldLabel = name === "supplier_quote_usd_per_ton"
				? supplierPriceLabel(product)
				: label;
			const input = visiblePricingFields.has(name)
				? addInput(pricingFields, fieldLabel, value, type ? null : "number", type ? ORDER_SELECT_OPTIONS[type] : null)
				: { value: value ?? "", disabled: false, required: false };
			input.required = visiblePricingFields.has(name);
			pricingInputs.set(name, input);
		}
		App.setNotice("");
		status.textContent = "";
		form.hidden = false;
		content.hidden = true;
		actions.hidden = true;
	}
	edit.addEventListener("click", editOrder);
	documents.addEventListener("click", () => {
		window.location.href = `order_docs.html?id=${id}`;
	});
	document.getElementById("order-new-sale").addEventListener("click", () => {
		window.location.href = `new_sale.html?id=${id}`;
	});
	cancel.addEventListener("click", () => {
		form.hidden = true;
		content.hidden = false;
		actions.hidden = false;
		App.setNotice("");
	});
	remove.addEventListener("click", async () => {
		if (!await App.confirm(App.t("order.confirm_delete", { id }))) return;
		remove.disabled = true;
		try {
			await App.api(`/api/orders/${id}`, { method: "DELETE" });
			window.location.href = "order.html";
		} catch (error) {
			handleUnauthorized(error, next);
			remove.disabled = false;
		}
	});
	form.addEventListener("submit", async (event) => {
		event.preventDefault();
		const product = order.product_type || order.source_quotation_product || "cotton";
		const payload = {
			product,
			benchmark_source: benchmark.value,
			delivery_date: delivery.value,
			package_unit: packageUnit.value,
			supplier_id: supplierSelect.value,
			intermediary_id: intermediarySelect.value,
		};
		for (const [name, input] of quotationInputs) payload[`quotation_${name}`] = input.value;
		for (const [name, input] of pricingInputs) {
			payload[`pricing_${name}`] = name === "supplier_quote_usd_per_ton"
				? supplierPriceToUsdPerTon(
					input.value,
					product,
				)
				: input.value;
		}
		App.setNotice("");
		if (!payload.supplier_id) {
			App.setNotice(App.t("supplier.required"));
			supplierSelect.focus();
			return;
		}
		if (
			payload.intermediary_id
			&& payload.intermediary_id === payload.supplier_id
		) {
			App.setNotice(App.t("supplier.same_party"));
			intermediarySelect.focus();
			return;
		}
		update.disabled = true;
		cancel.disabled = true;
		for (const input of [...quotationInputs.values(), ...pricingInputs.values(), benchmark, delivery, packageUnit]) input.disabled = true;
		try {
			const response = await App.api(`/api/orders/${id}`, {
				method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload),
			});
			await load();
			form.hidden = true;
			content.hidden = false;
			status.textContent = response.purchase_contract_deleted
				? App.t("order.updated_contract_deleted")
				: App.t("order.updated");
		} catch (error) {
			handleUnauthorized(error, next);
		} finally {
			update.disabled = false;
			cancel.disabled = false;
			for (const input of [...quotationInputs.values(), ...pricingInputs.values(), benchmark, delivery, packageUnit]) input.disabled = false;
		}
	});
	bindPaymentUpload();
	try {
		await Promise.all([load(), loadSuppliers()]);
		await renderPayments();
	} catch (error) {
		handleUnauthorized(error, next);
	}
}
