const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const app = fs.readFileSync(path.join(__dirname, "..", "frontend", "app.js"), "utf8");
const detail = fs.readFileSync(path.join(__dirname, "..", "frontend", "sale_detail.js"), "utf8");

function element() {
	return {
		children: [], events: {}, style: {}, textContent: "", href: "", className: "", disabled: false,
		append(...items) { this.children.push(...items); },
		remove() { this.removed = true; },
		setAttribute() {},
		replaceChildren(...items) { this.children = items; },
		addEventListener(name, callback) { this.events[name] = callback; },
	};
}

test("sale detail shows linked order prices and waybill allocations", async () => {
	const elements = new Map();
	const deleted = [];
	let hasTransfer = true;
	const listeners = new Map();
	const document = {
		title: "", body: element(),
		createElement: element,
		addEventListener() {},
		getElementById(id) {
			if (id.startsWith("receipt-review-") || id === "receipt-analysis-loading") return null;
			if (!elements.has(id)) elements.set(id, element());
			return elements.get(id);
		},
	};
	const context = vm.createContext({
		document, window: {
			addEventListener(name, fn) { listeners.set(name, fn); },
			removeEventListener(name) { listeners.delete(name); },
		}, location: { search: "?id=7" }, URLSearchParams,
		FormData: class {
			constructor() { this.values = []; }
			append(name, value) { this.values.push([name, value]); }
		},
		App: {
			t(key) { return key; }, setNotice() {},
			async confirm() { return true; },
			async download(url) { this.downloads = [...(this.downloads || []), url]; },
			async api(url, options = {}) {
				if (options.method === "DELETE") {
					deleted.push(url);
					if (url === "/api/orders/5/related-documents/41") hasTransfer = false;
					return { ok: true };
				}
				if (url === "/api/sales/7/receipts" && options.method === "POST") {
					return { upload: { id: 31 } };
				}
				if (url === "/api/sales") return { sales: [{
					id: 7, order_id: 5, order_ids: [5, 6], product: "cotton",
					seller_name: "Seller", buyer_name: "Buyer", currency: "USD",
					price_currency: "USD", price_unit: "MT", unit_price: "1500",
					quantity: "20", quantity_unit: "MT", total_amount: "30000.00",
					delivery_date: "2027-01-10", delivered_weight_kg: "0",
					waybills: [
						{ bl_number: "BL-1", quantity: "10", quantity_unit: "MT" },
						{ bl_number: "BL-2", quantity: "10000", quantity_unit: "KG" },
					],
				}] };
				if (url === "/api/orders") return { orders: [
					{ id: 5, product: "Cotton", quantity_tons: 10, supplier_price_usd_per_ton: 1100,
						pricing_inputs: { fx_cny_per_usd: "7" } },
					{ id: 6, product: "Cotton", quantity_tons: 15, supplier_price_usd_per_ton: 1150,
						pricing_inputs: { fx_cny_per_usd: "7" } },
				] };
				if (url === "/api/waybills") return { waybills: [
					{ BL_NUMBER: "BL-1", order_id: 5, BL_NET_WEIGHT: "10", WEIGHT_UNIT: "MT" },
					{ BL_NUMBER: "BL-2", order_id: 6, BL_NET_WEIGHT: "10000", WEIGHT_UNIT: "KG" },
				] };
				if (url === "/api/sales/7/receipts") return { receipts: [{
					id: 21, receipt_date: "2026-12-12", amount: "1200.00",
					currency: "CNY", payer: "Buyer", payee: "Seller",
					source_filename: "receipt.pdf", source_upload_id: 51,
				}], uploads: [{ id: 29, analysis_status: "complete" }, { id: 30, analysis_status: "failed" }, {
					id: 31, source_upload_id: 52, source_filename: "review.pdf",
					analysis_status: "complete", recognized_text: "receipt text",
					analysis: {
						receipt_date: "2026-12-12", amount: "2000",
						currency: "CNY", payer: "Buyer", payee: "Seller",
					},
				}] };
				if (url === "/api/orders/5/documents") return {
					waybills: [{
						BL_NUMBER: "BL-1", order_id: 5,
						warehouse_receipt: {
							total_net_weight: "10", containers: [{
								container_number: "C1", net_weight: "10",
								sales_amounts: { 7: { amount: "105000.00", currency: "CNY" } },
							}, { container_number: "C2", net_weight: "10" }],
						},
						outbound_containers: hasTransfer ? ["C1"] : [], invoiced_containers: [],
					}],
					goods_transfers: hasTransfer ? [{
						id: 31, sale_id: 7, document_id: 41, filename: "transfer.pdf",
						created_at: "2027-01-01", BL_NUMBER: "BL-1", containers: ["C1"],
						buyer_name: "Buyer", net_weight_kg: "10000", approved: 0,
					}] : [],
					sale_invoices: [{
						id: 11, sale_id: 7, invoice_no: "INV-11", BL_NUMBER: "BL-1",
						containers: ["C1"], buyer_name: "Buyer", payable_weight_kg: "10",
						payable_amount: "1000.00", currency: "USD",
						created_at: "2027-01-01",
					}],
				};
				if (url === "/api/orders/6/documents") return {
					waybills: [], goods_transfers: [], sale_invoices: [{
						id: 12, sale_id: 99, invoice_no: "OTHER",
					}],
				};
				throw new Error(url);
			},
		},
	});
	vm.runInContext(app, context);
	vm.runInContext(detail, context);
	vm.runInContext("initAuthenticatedPage = async () => true", context);
	await vm.runInContext("initSaleDetailPage()", context);
	assert.equal(elements.get("sale-detail-edit").href, "new_sale.html?id=5&sale=7");
	const progress = elements.get("sale-detail-progress").children;
	assert.equal(progress.length, 3);
	assert.match(progress[0].children[2].textContent, /20,000 KG \/ 20,000 KG/);
	assert.match(progress[1].children[2].textContent, /1,200 \/ 210,000 CNY/);
	assert.match(progress[2].children[2].textContent, /已货转|transferred/);
	const orders = elements.get("sale-detail-orders").children;
	assert.equal(orders.length, 2);
	assert.match(orders[0].children[2].textContent, /1100 USD\/MT/);
	assert.match(orders[0].children[3].textContent, /10 MT/);
	assert.match(orders[0].children[4].textContent, /10,000 KG/);
	const table = orders[1].children[5].children[0].children[0];
	assert.equal(table.children[1].children[0].children[0].textContent, "BL-2");
	const waybillSections = elements.get("sale-detail-waybills").children;
	assert.equal(waybillSections.length, 1);
	assert.equal(waybillSections[0].className, "warehouse-receipt");
	assert.equal(waybillSections[0].children[1].children[0].textContent, "transfer.create");
	assert.equal(waybillSections[0].children[1].children[3].textContent, "sale_invoice.create");
	const receiptTable = waybillSections[0].children[3].children[0].children[0];
	assert.equal(receiptTable.children[0].children[0].children[7].textContent, "warehouse_receipt.receivable_reference");
	assert.equal(receiptTable.children[1].children[0].children[7].textContent, "105000.00 CNY");
	assert.equal(receiptTable.children[0].children[0].children[8].textContent, "warehouse_receipt.outbound_status");
	assert.equal(receiptTable.children[1].children[0].children[8].textContent, "transfer.outbound");
	assert.equal(receiptTable.children[1].children[1].children[8].textContent, "transfer.not_outbound");
	assert.equal(vm.runInContext('containerOutboundStatus({}, {container_number: "C1"})', context), "transfer.outbound_unknown");
	assert.equal(vm.runInContext('containerOutboundStatus({outbound_containers: []}, {container_number: ""})', context), "transfer.outbound_unknown");
	assert.equal(elements.get("sale-detail-transfers").children.length, 1);
	assert.equal(elements.get("sale-detail-invoices").children.length, 1);
	const transferTable = elements.get("sale-detail-transfers").children[0].children[0];
	assert.equal(transferTable.className, "order-table");
	assert.equal(transferTable.children[1].children[0].children[6].children[1].className, "delete");
	const invoiceTable = elements.get("sale-detail-invoices").children[0].children[0];
	assert.equal(invoiceTable.className, "order-table");
	assert.equal(invoiceTable.children[1].children[0].children[8].children[2].className, "delete");
	assert.equal(elements.get("sale-detail-receipts").children.length, 1);
	assert.equal(
		elements.get("sale-detail-receipts").children[0].children[0]
			.children[1].children[0].children[5].textContent,
		"receipt.pdf",
	);
	assert.equal(document.body.children.length, 0);
	const receiptInput = elements.get("sale-detail-receipt-file");
	receiptInput.files = [{ name: "new-receipt.pdf" }];
	await receiptInput.onchange();
	assert.equal(receiptInput.value, "");
	const review = document.body.children.at(-1);
	const form = review.children[0].children[1];
	assert.equal(form.children[1].children[1].value, "2000");
	await form.children.at(-1).children[0].onclick();
	assert.equal(review.removed, true);
	assert.equal(listeners.has("pagehide"), false);
	assert.deepEqual(deleted, ["/api/sales/7/receipts/31"]);
	await receiptInput.onchange();
	listeners.get("pagehide")();
	assert.equal(deleted.length, 2);
	const documents = elements.get("sale-detail-documents").children[0].children[1].children;
	assert.equal(documents.length, 5);
	assert.equal(documents[0].children[1].textContent, "order.document.sales_contract");
	assert.equal(documents[2].children[1].textContent, "transfer.title");
	assert.equal(documents[3].children[1].textContent, "sale_invoice.download_invoice");
	assert.equal(documents[4].children[1].textContent, "sale_invoice.download_packing");
	await documents[4].children[3].children[0].events.click();
	assert.equal(context.App.downloads.at(-1), "/api/orders/5/sale-invoices/11/packing-list");
	await transferTable.children[1].children[0].children[6].children[1].events.click();
	const refreshedTable = elements.get("sale-detail-waybills").children[0].children[3].children[0].children[0];
	assert.equal(refreshedTable.children[1].children[0].children[8].textContent, "transfer.not_outbound");
	assert.equal(deleted.at(-1), "/api/orders/5/related-documents/41");
});
