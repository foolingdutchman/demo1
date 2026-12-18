const ORDER_DOCUMENT_TYPES = [
	["purchase_contract", "order.document.purchase_contract", true],
	["related_documents", "order.document.related_documents", false],
	["sales_contract", "order.document.sales_contract", false],
];
const WAYBILL_FIELDS = [
	["BL_NUMBER", "waybill.bl_number"],
	["BL_NET_WEIGHT", "waybill.bl_net_weight"],
	["GROSS_WEIGHT", "waybill.gross_weight"],
	["WEIGHT_UNIT", "waybill.weight_unit"],
	["DEPARTURE_DATE", "waybill.departure_date"],
	["ARRIVAL_DATE", "waybill.arrival_date"],
	["PACK_NUMBER", "waybill.pack_number"],
	["PACK_UNIT", "waybill.pack_unit"],
	["VOYAGE_NUMBER", "waybill.voyage_number"],
	["COO_INOVICE_NUMBER", "waybill.coo_inovice_number"],
	["COO_INVOICE_DATE", "waybill.coo_invoice_date"],
	["COO_NUMBER", "waybill.coo_number"],
	["PHYTOSANITARY_NUMBER", "waybill.phytosanitary_number"],
	["VESSEL", "waybill.vessel"],
	["PORT_OF_LOADING", "waybill.port_of_loading"],
	["PORT_OF_DISCHARGE", "waybill.port_of_discharge"],
	["COUNTRY_OF_ORIGIN", "waybill.country_of_origin"],
	["ISSUE_DATE", "waybill.issue_date"],
	["CONSIGNEE", "waybill.consignee"],
];
const WAYBILL_METADATA_FIELDS = [
	["product", "market.cotton_column.product"],
	["origin", "market.cotton_column.origin"],
];

function appendWarehouseReceipt(container, receipt, waybill, orderId, onSaved, next) {
	if (!receipt || !Array.isArray(receipt.containers) || !receipt.containers.length) return;
	const section = document.createElement("section");
	section.className = "warehouse-receipt";
	const heading = document.createElement("h3");
	heading.textContent = App.t("warehouse_receipt.title");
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
		const value = receipt[field] ?? "—";
		const unit = ["package_count", "package_variance"].some((name) => field.includes(name))
			? "" : ` ${receipt.weight_unit || ""}`.trimEnd();
		item.textContent = `${App.t(label)}: ${value}${unit}`;
		summary.append(item);
	}
	section.append(summary);
	const table = document.createElement("table");
	table.className = "waybill-table warehouse-container-table";
	const headers = [
		["container_number", "warehouse_receipt.container_number"],
		["gross_weight", "warehouse_receipt.gross_weight"],
		["tare_weight", "warehouse_receipt.tare_weight"],
		["net_weight", "warehouse_receipt.net_weight"],
		["package_count", "warehouse_receipt.package_count"],
		["package_variance", "warehouse_receipt.package_variance"],
		["net_weight_variance", "warehouse_receipt.net_weight_variance"],
	];
	const thead = document.createElement("thead");
	const headerRow = document.createElement("tr");
	for (const [, label] of headers) {
		const th = document.createElement("th");
		th.textContent = App.t(label);
		headerRow.append(th);
	}
	thead.append(headerRow);
	const tbody = document.createElement("tbody");
	for (const entry of receipt.containers) {
		const tr = document.createElement("tr");
		for (const [field] of headers) {
			const td = document.createElement("td");
			td.textContent = entry[field] ?? "—";
			tr.append(td);
		}
		tbody.append(tr);
	}
	table.append(thead, tbody);
	section.append(table);
	setupTransferSelection(transferActions, table, waybill, orderId, onSaved, next);
	setupTransferSelection(transferActions, table, waybill, orderId, onSaved, next, "sale_invoice");
	container.append(section);
}

async function initOrderDocumentsPage() {
	const idText = new URLSearchParams(location.search).get("id") || "";
	const id = Number(idText);
	if (!/^[1-9]\d*$/.test(idText) || !Number.isSafeInteger(id)) {
		App.setNotice(App.t("order.not_found"));
		return;
	}
	const next = `order_docs.html?id=${id}`;
	document.title = `${App.t("order.documents_title")} - ${App.t("site.title")}`;
	const list = document.getElementById("order-docs-list");
	const relatedList = document.getElementById("order-related-docs");
	const status = document.getElementById("order-docs-status");
	let currentHasIntermediary = false;
	let currentDocuments = [];
	let currentRelatedDocuments = [];
	let currentWaybills = [];
	let currentSales = [];
	let waybillEditors = new Map();
	let pollingTimer = null;
	let pollingInFlight = false;
	let analysisGeneration = 0;
	let reviewQueue = [];
	let reviewOpen = false;
	document.getElementById("order-docs-heading").textContent = App.t("order.number", { id });
	document.getElementById("order-docs-back").href = `order_detail.html?id=${id}`;

	function render(
		documents,
		hasIntermediary = false,
		relatedDocuments = [],
		waybills = [],
		sales = [],
	) {
		const scrollPositions = new Map(
			[...waybillEditors].map(([number, editor]) => [number, editor.scrollLeft]),
		);
		waybillEditors = new Map();
		currentHasIntermediary = hasIntermediary;
		currentDocuments = documents;
		currentRelatedDocuments = relatedDocuments;
		currentWaybills = waybills;
		currentSales = sales;
		list.replaceChildren();
		const saved = new Map(documents.map((document) => [document.document_type, document]));
		const types = hasIntermediary
			? [
				["supplier_intermediary_contract", "order.document.supplier_intermediary_contract", true],
				["intermediary_user_contract", "order.document.intermediary_user_contract", true],
				...ORDER_DOCUMENT_TYPES.slice(1),
			]
			: ORDER_DOCUMENT_TYPES;
		function appendWaybillBinding(item, file) {
			const recognized = file.analysis?.waybill?.BL_NUMBER || file.analysis?.fields?.BL_NUMBER || "";
			const label = document.createElement("div");
			label.className = "notice";
			label.textContent = App.t("waybill.pending_binding", { number: recognized || "—" });
			const controls = document.createElement("div");
			controls.className = "actions waybill-binding";
			const select = document.createElement("select");
			select.setAttribute("aria-label", App.t("waybill.choose"));
			function option(value, text) {
				const entry = document.createElement("option");
				entry.value = value;
				entry.textContent = text;
				select.append(entry);
			}
			if (waybills.length) option("", App.t("waybill.choose"));
			for (const bill of waybills) option(`existing:${bill.BL_NUMBER}`, bill.BL_NUMBER);
			option("create", App.t("waybill.create"));
			select.value = waybills.length ? "" : "create";
			const input = document.createElement("input");
			input.placeholder = App.t("waybill.bl_number");
			input.setAttribute("aria-label", input.placeholder);
			input.value = recognized;
			const bind = document.createElement("button");
			bind.type = "button";
			function update() {
				input.hidden = select.value !== "create";
				bind.textContent = App.t(input.hidden ? "waybill.bind" : "waybill.create_bind");
				bind.disabled = !select.value || (!input.hidden && !input.value.trim());
			}
			select.addEventListener("change", update);
			input.addEventListener("input", update);
			update();
			bind.addEventListener("click", async () => {
				const create = select.value === "create";
				const number = create ? input.value.trim() : select.value.slice("existing:".length);
				if (!number || !await App.confirm(App.t(create ? "waybill.confirm_create" : "waybill.confirm_bind", {
					filename: file.filename, number,
				}))) return;
				bind.disabled = true;
				App.setNotice("");
				try {
					await App.api(`/api/orders/${id}/related-documents/${file.id}/waybill`, {
						method: "PATCH",
						headers: { "Content-Type": "application/json" },
						body: JSON.stringify({ mode: create ? "create" : "existing", BL_NUMBER: number }),
					});
					analysisGeneration += 1;
					await load();
					status.textContent = App.t("waybill.bound", { number });
				} catch (error) {
					handleUnauthorized(error, next);
					update();
				}
			});
			controls.append(select, input, bind);
			item.append(label, controls);
		}

		function appendRelatedFileActions(item, file) {
			const fileActions = document.createElement("div");
			fileActions.className = "actions related-file-actions";
			if (file.analysis?.document_ai || file.analysis?.coo_parser || file.analysis?.phyto_parser || file.analysis?.obl_parser || (
				file.analysis?.suggested_fields?.BL_NUMBER
				&& !file.analysis?.fields?.BL_NUMBER && !file.analysis?.waybill?.BL_NUMBER
			)) {
				const review = document.createElement("button");
				review.type = "button";
				review.className = "secondary";
				review.textContent = App.t(
					file.analysis?.obl_parser ? "order.document.obl_review"
						: file.analysis?.phyto_parser ? "order.document.phyto_review"
						: file.analysis?.coo_parser ? "order.document.coo_review"
						: "mail.view_analysis",
				);
				review.addEventListener("click", () => {
					if (!reviewOpen) showReviewDialog(file);
				});
				fileActions.append(review);
			}
			if (file.analysis_status === "failed") {
				const retry = document.createElement("button");
				retry.type = "button";
				retry.className = "secondary";
				retry.textContent = App.t("order.document.retry_analysis");
				retry.addEventListener("click", async () => {
					retry.disabled = true;
					showAnalysisNotice(App.t("order.document.retrying_analysis"));
					try {
						await App.api(`/api/orders/${id}/related-documents/${file.id}/analysis`, {
							method: "POST",
						});
						analysisGeneration += 1;
						render(
							currentDocuments,
							currentHasIntermediary,
							currentRelatedDocuments.map((item) => item.id === file.id
								? { ...item, analysis_status: "pending" } : item),
							currentWaybills,
							currentSales,
						);
						if (await pollAnalysis()) startPolling();
					} catch (error) {
						document.getElementById("document-analysis-loading")?.remove();
						handleUnauthorized(error, next);
						retry.disabled = false;
					}
				});
				fileActions.append(retry);
			}
			const download = document.createElement("button");
			download.type = "button";
			download.className = "secondary";
			download.textContent = App.t("order.document.download");
			download.addEventListener("click", async () => {
				download.disabled = true;
				try {
					await App.download(`/api/orders/${id}/related-documents/${file.id}/content`);
				} catch (error) {
					handleUnauthorized(error, next);
				} finally {
					download.disabled = false;
				}
			});
			const remove = document.createElement("button");
			remove.type = "button";
			remove.className = "delete";
			remove.textContent = App.t("order.document.delete");
			remove.addEventListener("click", async () => {
				const confirmKey = file.category === "goods_transfer_notice"
					? "transfer.confirm_delete" : file.category === "certificate_of_origin"
						? "waybill.confirm_delete_coo" : "order.document.confirm_delete";
				if (!await App.confirm(App.t(confirmKey, {
					filename: file.filename,
				}))) return;
				remove.disabled = true;
				try {
					await App.api(`/api/orders/${id}/related-documents/${file.id}`, {
						method: "DELETE",
					});
					analysisGeneration += 1;
					await load();
					if (file.category === "goods_transfer_notice") {
						await loadSalesList(document.getElementById("order-sales-list"), `/api/orders/${id}/sales`, next);
					}
				} catch (error) {
					handleUnauthorized(error, next);
					remove.disabled = false;
				}
			});
			fileActions.append(download, remove);
			item.append(fileActions);
		}
		for (const [type, labelKey, canGenerate] of types) {
			const savedDocument = saved.get(type);
			const row = document.createElement("div");
			row.className = "document-row";
			const title = document.createElement("div");
			title.className = "document-title";
			title.textContent = App.t(labelKey);
			const detail = document.createElement("div");
			const files = type === "related_documents"
				? relatedDocuments
				: type === "sales_contract"
					? sales
					: (savedDocument ? [savedDocument] : []);
			if (!files.length) {
				const filename = document.createElement("div");
				filename.className = "empty";
				filename.textContent = App.t("order.document.empty");
				detail.append(filename);
			}
			for (const file of files) {
				const item = document.createElement("div");
				item.className = "related-file";
				if (type === "sales_contract") {
					const filename = document.createElement("div");
					filename.className = "filename";
					filename.textContent = `${App.t("sale.number")} #${file.id} · ${file.product || "—"}`;
					const meta = document.createElement("div");
					meta.className = "meta";
					meta.textContent = [
						`${file.buyer_name || "—"}`,
						`${file.unit_price} ${(file.price_currency || file.currency)}/${file.price_unit}`,
						`${file.quantity} ${file.quantity_unit}`,
						`${file.total_amount} ${file.currency}`,
						file.delivery_date,
					].join(" · ");
					const download = document.createElement("button");
					download.type = "button";
					download.className = "secondary";
					download.textContent = App.t("order.document.download");
					download.addEventListener("click", async () => {
						download.disabled = true;
						App.setNotice("");
						try {
							await App.download(`/api/orders/${id}/sales/${file.id}/contract`);
							status.textContent = App.t("order.document.downloaded", {
								filename: `sales-contract-${file.id}.pdf`,
							});
						} catch (error) {
							handleUnauthorized(error, next);
						} finally {
							download.disabled = false;
						}
					});
					item.append(filename, meta, download);
				} else if (type === "related_documents") {
					const filename = document.createElement("div");
					filename.className = "filename";
					filename.textContent = file.filename || "—";
					const summary = document.createElement("div");
					summary.className = "meta related-file-summary";
					const categoryKey = file.analysis_status === "pending"
						? "order.document.analysis_pending"
						: `order.document.category.${file.analysis?.category || "unrecognized"}`;
					const summaryText = `${App.t("order.document.summary")}: ${file.summary || "—"}`;
					summary.textContent = file.analysis?.document_ai
						|| /\.(?:xls|xlsx)$/i.test(file.filename || "")
						? `${App.t(categoryKey)} · ${summaryText}` : summaryText;
					const uploadedAt = document.createElement("div");
					uploadedAt.className = "meta";
					uploadedAt.textContent = `${App.t("site.uploaded_at")}: ${file.created_at || "—"}`;
					item.append(filename, summary, uploadedAt);
					if (file.analysis_status === "complete"
						&& file.category === "phytosanitary_certificate") {
						const uploaded = document.createElement("div");
						uploaded.className = "status";
						uploaded.textContent = App.t("order.document.phytosanitary_uploaded");
						item.append(uploaded);
					}
					if (["missing", "ambiguous"].includes(file.analysis?.red_certificate_status)) {
						const warning = document.createElement("div");
						warning.className = "notice";
						warning.textContent = App.t(
							`order.document.red_certificate_${file.analysis.red_certificate_status}`,
						);
						item.append(warning);
					}
					if (file.analysis?.coo_parser) {
						const warning = document.createElement("div");
						warning.className = "notice";
						warning.textContent = App.t("order.document.coo_review_warning");
						item.append(warning);
					}
					const obl = file.analysis?.obl_parser;
					if (obl && (obl.review_reason || obl.conflicting_fields?.length || obl.withheld_fields?.length)) {
						const warning = document.createElement("div");
						warning.className = "notice";
						warning.textContent = App.t(obl.conflicting_fields?.length
							? "order.document.obl_conflict"
							: obl.package_candidates ? "order.document.obl_packages_conflict"
							: obl.withheld_fields?.length ? "order.document.obl_continued"
							: "order.document.obl_fallback");
						item.append(warning);
					}
					const phyto = file.analysis?.phyto_parser;
					if (phyto && (!phyto.template || phyto.conflicting_fields?.length)) {
						const warning = document.createElement("div");
						warning.className = "notice";
						warning.textContent = App.t(phyto.template
							? "order.document.phyto_conflict" : "order.document.phyto_fallback");
						item.append(warning);
					}
					if (file.analysis?.suggested_fields?.BL_NUMBER
						&& !file.analysis?.fields?.BL_NUMBER && !file.analysis?.waybill?.BL_NUMBER) {
						const warning = document.createElement("div");
						warning.className = "notice";
						warning.textContent = App.t("order.document.bl_suggestion");
						item.append(warning);
					}
					if (file.analysis_status === "failed") {
						const warning = document.createElement("div");
						warning.className = "notice";
						warning.textContent = App.t("order.document.analysis_failed");
						item.append(warning);
					}
					if (file.analysis?.validation?.status === "needs_review") {
						const warning = document.createElement("div");
						warning.className = "notice";
						warning.textContent = App.t("order.document.validation_review");
						item.append(warning);
						const issues = file.analysis.validation.issues || [];
						if (issues.length) {
							const details = document.createElement("div");
							details.className = "meta";
							details.textContent = issues.map(issue =>
								[issue.type, issue.field, issue.source, issue.detail].filter(Boolean).join(": ")
							).join("; ");
							item.append(details);
						}
					}
					if (file.binding_status === "pending") {
						appendWaybillBinding(item, file);
					} else if (file.bound_waybill) {
						const bound = document.createElement("div");
						bound.className = "status";
						bound.textContent = App.t("waybill.bound", { number: file.bound_waybill });
						item.append(bound);
					}
					if (file.analysis?.waybill_error) {
						const warning = document.createElement("div");
						warning.className = "meta";
						warning.textContent = App.t(`waybill.${file.analysis.waybill_error}`);
						item.append(warning);
					}
					appendRelatedFileActions(item, file);
				} else {
					const filename = document.createElement("div");
					filename.className = "filename";
					filename.textContent = file.filename;
					const meta = document.createElement("div");
					meta.className = "meta";
					const category = file.analysis_status === "pending"
						? App.t("order.document.analysis_pending")
						: file.analysis?.category
						? App.t(`order.document.category.${file.analysis.category}`)
						: App.t("order.document.category.unrecognized");
					const fields = Object.entries(file.analysis?.fields || {})
						.map(([key, value]) => `${App.t(`order.document.field.${key}`)}: ${value}`)
						.join(" · ");
					meta.textContent = [category, file.created_at, fields]
						.filter(Boolean)
						.join(" · ");
					item.append(filename, meta);
				}
				detail.append(item);
			}
			const actions = document.createElement("div");
			actions.className = "actions";
			if (type === "sales_contract") {
				const newSale = document.createElement("button");
				newSale.type = "button";
				newSale.textContent = App.t("sale.create_contract");
				newSale.addEventListener("click", () => {
					window.location.href = `new_sale.html?id=${id}`;
				});
				actions.append(newSale);
			}
			if (savedDocument) {
				const download = document.createElement("button");
				download.type = "button";
				download.className = "secondary";
				download.textContent = App.t("order.document.download");
				download.addEventListener("click", async () => {
					download.disabled = true;
					App.setNotice("");
					try {
						await App.download(`/api/orders/${id}/documents/${type}/content`);
						status.textContent = App.t("order.document.downloaded", {
							filename: savedDocument.filename,
						});
					} catch (error) {
						status.textContent = "";
						handleUnauthorized(error, next);
					} finally {
						download.disabled = false;
					}
				});
				actions.append(download);
			} else if (canGenerate) {
				const generate = document.createElement("button");
				generate.type = "button";
				generate.textContent = App.t("order.contract");
				generate.addEventListener("click", async () => {
					generate.disabled = true;
					App.setNotice("");
					status.textContent = App.t("order.contract_generating");
					try {
						const result = await App.api(`/api/orders/${id}/documents/purchase_contract`, {
							method: "POST",
						});
						render(
							result.documents || [],
							hasIntermediary,
							currentRelatedDocuments,
							currentWaybills,
							currentSales,
						);
						status.textContent = App.t("order.contract_generated");
					} catch (error) {
						status.textContent = "";
						handleUnauthorized(error, next);
					} finally {
						generate.disabled = false;
					}
				});
				actions.append(generate);
			} else if (type === "related_documents") {
				actions.className = "actions related-actions";
				const input = document.createElement("input");
				input.type = "file";
				input.accept = ".pdf,.xls,.xlsx,image/*";
				input.multiple = true;
				input.hidden = true;
				const upload = document.createElement("button");
				upload.type = "button";
				upload.className = "upload-row";
				upload.textContent = App.t("order.document.upload");
				upload.addEventListener("click", () => input.click());
				input.addEventListener("change", async () => {
					const files = [...(input.files || [])];
					if (!files.length) return;
					upload.disabled = true;
					App.setNotice("");
					showAnalysisNotice(App.t("order.document.analyzing"));
					const body = new FormData();
					for (const file of files) body.append("file", file);
					try {
						const result = await App.api(`/api/orders/${id}/documents/related_documents`, {
							method: "POST",
							body,
						});
						render(
							currentDocuments,
							currentHasIntermediary,
							[...(result.documents || []), ...currentRelatedDocuments],
							currentWaybills,
							currentSales,
						);
						if (await pollAnalysis()) startPolling();
						status.textContent = App.t("order.document.uploaded", {
							filename: files.map((file) => file.name).join(", "),
						});
					} catch (error) {
						status.textContent = "";
						document.getElementById("document-analysis-loading")?.remove();
						handleUnauthorized(error, next);
					} finally {
						upload.disabled = false;
						input.value = "";
					}
				});
				const uploadRow = document.createElement("div");
				uploadRow.className = "related-upload-row";
				uploadRow.append(input, upload);
				actions.append(uploadRow);
			}

			row.append(title, detail, actions);
			if (type === "related_documents") relatedList.replaceChildren(row);
			else list.append(row);
		}
		if (waybills.length) {
			const section = document.createElement("section");
			section.className = "waybill-section";
			const heading = document.createElement("h2");
			heading.textContent = App.t("waybill.title");
			section.append(heading);
			for (const waybill of waybills) {
				const wrapper = document.createElement("div");
				wrapper.className = "waybill-editor";
				waybillEditors.set(waybill.BL_NUMBER, wrapper);
				const sourceIds = waybill.related_document_ids || [waybill.related_document_id];
				const sources = relatedDocuments.filter((document) => sourceIds.includes(document.id));
				const caption = document.createElement("div");
				caption.className = "waybill-caption";
				caption.textContent = sources.map((source) => source.filename).join(", ");
				const table = document.createElement("table");
				table.className = "waybill-table";
				const thead = document.createElement("thead");
				const headerRow = document.createElement("tr");
				for (const [_field, labelKey] of [
					...WAYBILL_METADATA_FIELDS,
					...WAYBILL_FIELDS,
				]) {
					const th = document.createElement("th");
					th.textContent = App.t(labelKey);
					headerRow.append(th);
				}
				const actionHeader = document.createElement("th");
				actionHeader.textContent = App.t("waybill.action");
				headerRow.append(actionHeader);
				thead.append(headerRow);
				const tbody = document.createElement("tbody");
				const displayRow = document.createElement("tr");
				const inputs = new Map();
				const actionCell = document.createElement("td");

				function renderRow() {
					const scrollLeft = wrapper.scrollLeft;
					displayRow.replaceChildren();
					for (const [field] of [
						...WAYBILL_METADATA_FIELDS,
						...WAYBILL_FIELDS,
					]) {
						const cell = document.createElement("td");
						cell.textContent = waybill[field] || "—";
						displayRow.append(cell);
					}
					const edit = document.createElement("button");
					edit.type = "button";
					edit.className = "secondary";
					edit.textContent = App.t("waybill.edit");
					edit.addEventListener("click", renderEditRow);
					function documentButton(type, label, generating, generated) {
						const button = document.createElement("button");
						button.type = "button";
						button.textContent = App.t(label);
						button.addEventListener("click", async () => {
							button.disabled = true;
							App.setNotice("");
							status.textContent = App.t(generating);
							try {
								await App.api(
									`/api/orders/${id}/waybills/${encodeURIComponent(waybill.BL_NUMBER)}/${type}`,
									{ method: "POST" },
								);
								analysisGeneration += 1;
								await load();
								status.textContent = App.t(generated);
							} catch (error) {
								status.textContent = "";
								handleUnauthorized(error, next);
							} finally {
								button.disabled = false;
							}
						});
						return button;
					}
					actionCell.replaceChildren(
						edit,
						documentButton("invoices", "waybill.create_invoice", "waybill.invoice_generating", "waybill.invoice_generated"),
						documentButton("packing-lists", "waybill.create_packing", "waybill.packing_generating", "waybill.packing_generated"),
					);
					const remove = document.createElement("button");
					remove.type = "button";
					remove.className = "delete";
					remove.textContent = App.t("waybill.delete");
					remove.addEventListener("click", async () => {
						const number = waybill.BL_NUMBER;
						if (!await App.confirm(App.t("waybill.confirm_delete", {
							number, count: sourceIds.filter(Boolean).length,
						}))) return;
						remove.disabled = true;
						App.setNotice("");
						try {
							await App.api(`/api/orders/${id}/waybills/${encodeURIComponent(number)}`, {
								method: "DELETE",
							});
							analysisGeneration += 1;
							await refreshTransferData();
						} catch (error) {
							handleUnauthorized(error, next);
							remove.disabled = false;
						}
					});
					actionCell.append(remove);
					displayRow.append(actionCell);
					wrapper.scrollLeft = scrollLeft;
				}

				function renderEditRow() {
					const scrollLeft = wrapper.scrollLeft;
					displayRow.replaceChildren();
					inputs.clear();
					for (const [field] of WAYBILL_METADATA_FIELDS) {
						const td = document.createElement("td");
						td.textContent = waybill[field] || "—";
						displayRow.append(td);
					}
					for (const [field, labelKey] of WAYBILL_FIELDS) {
						const td = document.createElement("td");
						const input = document.createElement("input");
						input.value = waybill[field] || "";
						input.setAttribute("aria-label", App.t(labelKey));
						inputs.set(field, input);
						td.append(input);
						displayRow.append(td);
					}
					const actions = document.createElement("div");
					actions.className = "waybill-row-actions";
					const cancel = document.createElement("button");
					cancel.type = "button";
					cancel.className = "secondary";
					cancel.textContent = App.t("waybill.cancel");
					cancel.addEventListener("click", renderRow);
					const confirm = document.createElement("button");
					confirm.type = "button";
					confirm.textContent = App.t("waybill.confirm");
					confirm.addEventListener("click", async () => {
						confirm.disabled = true;
						cancel.disabled = true;
						App.setNotice("");
						try {
							const previousNumber = waybill.BL_NUMBER;
							const result = await App.api(
								`/api/orders/${id}/waybills/${encodeURIComponent(waybill.BL_NUMBER)}`,
								{
									method: "PATCH",
									headers: { "Content-Type": "application/json" },
									body: JSON.stringify(Object.fromEntries(
										[...inputs].map(([name, input]) => [name, input.value]),
									)),
								},
							);
							Object.assign(waybill, result.waybill || {});
							if (waybillEditors.get(previousNumber) === wrapper) {
								waybillEditors.delete(previousNumber);
								waybillEditors.set(waybill.BL_NUMBER, wrapper);
							}
							status.textContent = App.t("waybill.saved");
							renderRow();
						} catch (error) {
							handleUnauthorized(error, next);
							confirm.disabled = false;
							cancel.disabled = false;
						}
					});
					actions.append(confirm, cancel);
					actionCell.replaceChildren(actions);
					displayRow.append(actionCell);
					wrapper.scrollLeft = scrollLeft;
				}

				tbody.append(displayRow);
				table.append(thead, tbody);
				renderRow();
				wrapper.append(caption, table);
				appendWarehouseReceipt(wrapper, waybill.warehouse_receipt, waybill, id, refreshTransferData, next);
				section.append(wrapper);
			}
			list.append(section);
			for (const [number, editor] of waybillEditors) {
				if (scrollPositions.has(number)) editor.scrollLeft = scrollPositions.get(number);
			}
		}
	}

	function showAnalysisNotice(message) {
		App.setNotice("");
		document.getElementById("document-analysis-loading")?.remove();
		const overlay = document.createElement("div");
		overlay.id = "document-analysis-loading";
		overlay.className = "app-dialog-overlay";
		const dialog = document.createElement("div");
		dialog.className = "app-dialog";
		const title = document.createElement("h2");
		title.textContent = App.t("order.document.analysis_loading_title");
		const content = document.createElement("p");
		content.textContent = message;
		dialog.append(title, content);
		overlay.append(dialog);
		document.body.append(overlay);
	}

	function showReviewDialog(file) {
		reviewOpen = true;
		const overlay = document.createElement("div");
		overlay.className = "app-dialog-overlay";
		const dialog = document.createElement("div");
		dialog.className = "app-dialog document-review-dialog";
		const title = document.createElement("h2");
		title.textContent = App.t("order.document.review_title");
		const summaryLabel = document.createElement("label");
		summaryLabel.className = "review-field";
		summaryLabel.textContent = App.t("order.document.summary");
		const summary = document.createElement("textarea");
		summary.rows = 2;
		summary.value = file.summary || "";
		summaryLabel.append(summary);
		const textLabel = document.createElement("label");
		textLabel.className = "review-field";
		textLabel.textContent = App.t("order.document.recognized_text");
		const recognized = document.createElement("textarea");
		recognized.rows = 2;
		recognized.readOnly = true;
		recognized.value = file.recognized_text || file.analysis?.text || "";
		textLabel.append(recognized);
		const fieldsLabel = document.createElement("label");
		fieldsLabel.className = "review-field";
		fieldsLabel.textContent = App.t("order.document.review_fields");
		const fields = document.createElement("textarea");
		fields.readOnly = true;
		fields.rows = 8;
		fields.value = JSON.stringify(file.analysis?.fields || {}, null, 2);
		fieldsLabel.append(fields);
		const reviewHint = document.createElement("p");
		reviewHint.textContent = App.t("order.document.review_valid_only");
		let suggestionLabel;
		const suggestedNumber = file.analysis?.suggested_fields?.BL_NUMBER;
		if (suggestedNumber && !file.analysis?.fields?.BL_NUMBER && !file.analysis?.waybill?.BL_NUMBER) {
			suggestionLabel = document.createElement("label");
			suggestionLabel.className = "review-field";
			suggestionLabel.textContent = App.t("order.document.bl_suggestion");
			const suggestion = document.createElement("input");
			suggestion.readOnly = true;
			suggestion.value = suggestedNumber;
			suggestionLabel.append(suggestion);
		}
		let cooDetails;
		if (file.analysis?.coo_parser || file.analysis?.phyto_parser || file.analysis?.obl_parser) {
			const obl = file.analysis.obl_parser;
			const phyto = file.analysis.phyto_parser;
			cooDetails = document.createElement("label");
			cooDetails.className = "review-field";
			cooDetails.textContent = App.t(obl ? "order.document.obl_fields"
				: phyto ? "order.document.phyto_fields" : "order.document.coo_fields");
			const details = document.createElement("textarea");
			details.readOnly = true;
			details.rows = 12;
			details.value = JSON.stringify(obl || phyto || file.analysis.coo_parser, (key, value) =>
				!obl && !phyto && ["raw_ocr_by_region", "ocr_items_by_region"].includes(key) ? undefined : value, 2);
			cooDetails.append(details);
		}
		let documentAiDetails;
		if (file.analysis?.document_ai) {
			documentAiDetails = document.createElement("label");
			documentAiDetails.className = "review-field";
			documentAiDetails.textContent = App.t("order.document.document_ai");
			const details = document.createElement("textarea");
			details.readOnly = true;
			details.rows = 12;
			const ai = file.analysis.document_ai;
			details.value = JSON.stringify({
				classification: ai.classification,
				layout: {
					pages: (ai.layout?.pages || []).map((page) => ({
						page: page.page, blocks: page.blocks?.length || 0,
						tables: page.tables?.length || 0,
						visual_regions: page.visual_regions?.length || 0,
						layout_provider: page.layout_provider,
						layout_error: page.layout_error,
					})),
				},
				ocr_average_confidence: ai.ocr?.average_confidence,
				semantic: ai.semantic,
			}, null, 2);
			documentAiDetails.append(details);
		}
		const actions = document.createElement("div");
		actions.className = "app-dialog-actions";
		const cancel = document.createElement("button");
		cancel.className = "app-dialog-cancel";
		cancel.textContent = App.t("site.cancel");
		const close = () => {
			overlay.remove();
			reviewOpen = false;
			showNextReview();
		};
		cancel.addEventListener("click", close);
		const save = document.createElement("button");
		save.className = "app-dialog-confirm";
		save.textContent = App.t("profile.save");
		save.addEventListener("click", async () => {
			save.disabled = true;
			try {
				await App.api(`/api/orders/${id}/related-documents/${file.id}`, {
					method: "PATCH",
					headers: { "Content-Type": "application/json" },
					body: JSON.stringify({
						summary: summary.value,
					}),
				});
				close();
				await load();
			} catch (error) {
				handleUnauthorized(error, next);
				save.disabled = false;
			}
		});
		actions.append(cancel, save);
		dialog.append(title, summaryLabel, textLabel, fieldsLabel, reviewHint);
		if (suggestionLabel) dialog.append(suggestionLabel);
		if (documentAiDetails) dialog.append(documentAiDetails);
		if (cooDetails) dialog.append(cooDetails);
		dialog.append(actions);
		overlay.append(dialog);
		document.body.append(overlay);
	}

	function showNextReview() {
		if (reviewOpen || !reviewQueue.length) return;
		showReviewDialog(reviewQueue.shift());
	}

	async function pollAnalysis() {
		if (pollingInFlight) return true;
		pollingInFlight = true;
		const generation = analysisGeneration;
		try {
			const data = await App.api(`/api/orders/${id}/documents`);
			if (generation !== analysisGeneration) return true;
			const files = data.related_documents || [];
			const pending = files.some((file) => file.analysis_status === "pending");
			const newlyCompleted = files.filter(
				(file) => file.analysis_status === "complete"
					&& !["commercial_invoice", "packing_list"].includes(file.analysis?.category)
					&& !currentRelatedDocuments.some(
						(current) => current.id === file.id && current.analysis_status === "complete",
					),
			);
			const newlyFailed = files.filter(
				(file) => file.analysis_status === "failed"
					&& !currentRelatedDocuments.some(
						(current) => current.id === file.id && current.analysis_status === "failed",
					),
			);
			const waybills = data.waybills || [];
			const sales = data.sales || [];
			if (JSON.stringify([data.documents, Boolean(data.has_intermediary), files, waybills, sales])
				!== JSON.stringify([currentDocuments, currentHasIntermediary, currentRelatedDocuments, currentWaybills, currentSales])) {
				render(data.documents, data.has_intermediary, files, waybills, sales);
			}
			reviewQueue.push(...newlyCompleted);
			if (newlyFailed.length) {
				document.getElementById("document-analysis-loading")?.remove();
				App.setNotice(App.t("order.document.analysis_failed_files", {
					filename: newlyFailed.map((file) => file.filename).join(", "),
				}));
			}
			if (!pending) {
				clearInterval(pollingTimer);
				pollingTimer = null;
				document.getElementById("document-analysis-loading")?.remove();
				showNextReview();
			}
			return pending;
		} catch (error) {
			clearInterval(pollingTimer);
			pollingTimer = null;
			document.getElementById("document-analysis-loading")?.remove();
			handleUnauthorized(error, next);
			return false;
		} finally {
			pollingInFlight = false;
		}
	}

	function startPolling() {
		if (pollingTimer) clearInterval(pollingTimer);
		pollingTimer = setInterval(pollAnalysis, 1500);
	}

	async function load() {
		const data = await App.api(`/api/orders/${id}/documents`);
		if (!Array.isArray(data.documents)) throw new Error(App.t("order.document.invalid"));
		render(
			data.documents,
			data.has_intermediary,
			data.related_documents || [],
			data.waybills || [],
			data.sales || [],
		);
		renderTransferRecords(document.getElementById("order-transfer-list"), data.goods_transfers || [], id, next, refreshTransferData);
		renderSaleInvoiceRecords(document.getElementById("order-invoice-list"), data.sale_invoices || [], id, next, refreshTransferData);
		if ((data.related_documents || []).some(
			(file) => file.analysis_status === "pending",
		)) {
			startPolling();
		}
	}

	async function refreshTransferData() {
		await load();
		await loadSalesList(document.getElementById("order-sales-list"), `/api/orders/${id}/sales`, next, true);
	}

	render([]);
	if (!await initAuthenticatedPage(next)) return;
	try {
		await load();
		await loadSalesList(document.getElementById("order-sales-list"), `/api/orders/${id}/sales`, next);
	} catch (error) {
		handleUnauthorized(error, next);
	}
}
