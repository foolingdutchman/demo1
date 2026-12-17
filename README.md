# File analysis app

The project is split into a static frontend and a Python JSON API:

- `frontend/` contains the browser pages and JavaScript.
- `api_server.py` handles API routes; `auth_manager.py` contains registration, login, and session handling.
- `docs_analysis/` contains format-specific analysis, the local OCR worker, `coo_parser/`, and the local Qwen integration in `llm/`.
- `business_managers/` contains business operations, including `contract_maker/` for document generation and `outcall_api.py` for market and carrier data.
- `db_manager.py` owns SQLite schema setup and database operations. Uploaded files, accounts, and quotations are stored in the root `uploads.db`.
- Imported cotton quotations display the file's stored upload date (UTC, `YYYY-MM-DD`) as `quotation_date`. Existing undated rows with a surviving upload are backfilled at startup; template rows and rows whose upload is unavailable remain undated.
- `frontend/index.html` is the public landing page. Sign in or register to open `frontend/assets.html`, the authenticated upload workspace.

Python integrations must use the package paths, for example `business_managers.order_manager`, `docs_analysis.coo_parser`, and `docs_analysis.llm.ollama_client`. The former root-level import paths are not retained.

## Run locally

Open two PowerShell terminals from the project directory. Keep both running while using the app.

For a new checkout, create the main environment and install its dependencies:

```powershell
py -3.15 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

Start the API:

```powershell
.\.venv\Scripts\python.exe web-python.py
```

Start the frontend:

```powershell
.\frontend\start.ps1
```

Open `http://127.0.0.1:5500`. The frontend script serves only the static files; the API must also be running. Its address is configured in `frontend/api-config.js`. If PowerShell blocks the script, run it with `powershell -ExecutionPolicy Bypass -File .\frontend\start.ps1`. If the frontend is hosted on another origin, set the backend `CORS_ORIGINS` environment variable to a comma-separated list of allowed origins before starting the API.

## Ocean bill tracking

CMA CGM uses the official [Track & Trace API](https://api-portal.cma-cgm.com/product/operation.trackandtrace.v1). Subscribe to public access and set `CMA_CGM_API_KEY` in the process environment before starting the application. The key is sent in the `KeyId` header. `get_waybill_tracking("CMA_CGM", "PSN0116984")` queries `GET /events` by `transportDocumentReference`, follows `Next-Page` cursors, and reports the latest actual equipment event per container, not planned or estimated events. `tracking_url` remains the human-readable tracking page. There is no browser fallback.

For Maersk and PIL, install the Python requirements. The tracking function uses Microsoft Edge on Windows; on other platforms run `python -m playwright install chromium`. It opens a temporary browser for each query so the user can complete carrier verification when required. For unattended use, pass `headless=True`; sites requiring manual verification may not return data.

```python
from outcall_api import get_waybill_tracking

result = get_waybill_tracking("PIL", "PZU600012800")
print(result["status"], result["containers"])
```

Pass `MAERSK`, `CMA_CGM`, or `PIL` and the bill number as a string. Only the selected carrier is queried. `status` is the original event text or `mixed` if containers differ. Container entries include `container_number`, `status`, `location` and `event_time` (carrier-local text, empty when unavailable). `queried_at` is UTC. The lookup does not update the database.

Invalid input raises `ValueError`. `WaybillNotFound` denotes an explicit no-results response; other `TrackingUnavailable` errors include verification timeouts, browser failures and unsupported page formats. Do not interpret these errors as shipment events.

## Mail polling

Set `MAIL_ADDRESS` and `MAIL_PASSWORD` in the root `.env`; for 126 Mail, use its authorization code as the password and enable IMAP and SMTP in the mailbox settings. Process environment variables take precedence over `.env`. The API starts the mail worker automatically when both settings are present; otherwise it logs a warning and continues without polling. Restart the API after changing the settings.

The worker connects to `imap.126.com` over TLS and checks the inbox immediately and then every 30 minutes. It saves unread messages in `uploads.db` only when their single From address matches a verified user address. Attachments are saved only if the message body also contains that user's current mail reading key. Without a valid key, only message content is saved; attachments are not decoded, saved or processed. Unbound senders and application-generated verification messages are marked read without storing their contents. A saved message is marked read only after its database transaction succeeds; retries do not duplicate already saved messages. Polling errors are logged and retried on the next cycle. Polling stops when the API stops. The standalone command `.\.venv\Scripts\python.exe -m mail_server.mail_server` remains available, but do not run it alongside the API. Email contents, attachments and reading keys are stored unencrypted in the database, so protect and back up that file appropriately.

The account tab sends an eight-digit code through `smtp.126.com` to verify a user's email address before binding it. Codes expire in 10 minutes, have at most five attempts, and requests are limited to one per minute per user and per address. Existing profile addresses must also be verified. A previously verified address stays bound until a new address is verified or the user explicitly unbinds it; one verified address can belong to only one user.

Each verified user has a random 256-bit `users.mail_read_key`, generated on binding or migration. It is not returned by the profile or session APIs. In Username and Password, the key is masked by default: View sends a separate eight-digit access code to the current verified address, and successful code verification reveals the key. Access codes are hashed, expire in 10 minutes, lock after five failures and are single-use; binding codes and key access codes cannot be exchanged. Both purposes share the per-user/address send cooldown. Hiding the key, leaving the account tab or backgrounding the page clears its visible value; viewing it again requires another code. Changing the bound address rotates the reading key, and unbinding revokes it and pending key access codes.

Include the reading key in the plain-text or visible HTML message body, not the subject or an attachment. Matching keys are redacted before authorized messages are stored and displayed. Authorization is recorded per message without storing another copy of the key, and processing rechecks it against the current bound key before recognition and transactional writes. Old messages without recorded key verification cannot be retried, manually associated or used to create an order. Previously imported documents and quotations are not removed. Rotating a key also blocks processing of outstanding messages authorized with the old key; resend those messages using the new key.

The signed-in home page's My Emails section lists saved messages whose single parsed From address matches the user's verified address, including historical messages. Domain names are case-insensitive; local parts must match exactly. The list shows each attachment name as a download button, its processing status, and a link to its associated order. View opens a separate message detail page with the text body and attachment actions. Attachment ownership is fixed when saved (or migrated); rebinding an address to a different user does not transfer its attachments or order information.

After each polling attempt, the worker processes pending attachments, including saved work after a restart. Images and PDFs use the existing local document/OCR pipeline for bills of lading, phytosanitary certificates and certificates of origin. Excel files use the existing warehouse-manifest parser or quotation templates (COTTON, SESAME, PEANUT, PEANUT MEAL). Non-cotton quotation worksheets must use those template sheet names and headers. Unrecognized formats remain visible for manual attention; failures are logged and can be retried from My Emails.

For recognized, unlinked shipping documents, View recognized content lets the owner correct fields before linking or creating an order. The original recognized text is read-only. Warehouse manifest container details can be edited, added or removed; saving recalculates totals and variances from the container rows. Each container requires a net weight; other totals are blank when their row values are incomplete. Saved corrections stay unlinked until the user chooses an order; analyzing again replaces the corrections.

Recognized shipping documents automatically update an owned order when their waybill number matches. Recognized values follow the existing overwrite rules; manifests locked by goods transfers or sales invoices cannot be replaced. An unmatched bill of lading can be linked to an owned order, even one without a waybill; its recognized number creates the waybill unless it already belongs to another order. Other unmatched documents offer a waybill-selection dialog, where the selected waybill number takes precedence. The dialog also offers creating a new order with the attachment linked in the same transaction. A recognized waybill number is required to link a bill of lading or create an order. Repeated processing or submission does not duplicate documents, quotations, or attachment-created orders. Unmatched documents are checked again on subsequent polling cycles without repeating OCR. Quotation imports use the attachment owner's upload and are atomic across recognized template worksheets.

Sender addresses can be forged; address matching alone does not authenticate the sender. Keep the reading key secret and use it only in messages to the configured mailbox. Anyone with both a forged sender address and its reading key can submit attachments. Refresh the section to see newly fetched messages and completed analysis. Configure the local OCR environment below before processing scanned documents.

## Local document OCR

Shipping-document uploads also send extracted OCR text, table cells, layout blocks and visual-region coordinates to the local Ollama model `qwen3:4b` (default Ollama endpoint `http://localhost:11434`). Install the root requirements and keep Ollama running with that model available. The analysis result includes a `qwen` object validated with Pydantic (`document_type`, `confidence`, `fields`, `field_evidence`, `evidence_status` and `line_items`). It is returned separately and does not overwrite the existing OCR-derived business fields.

Sale receipts and order payments use native PDF text when available. Images and scanned PDFs use a single positioned PaddleOCR pass without PP-Structure. Recognition uses the party columns and numeric amount cell, preserves masked names as printed, and returns `receipt_date` plus optional `receipt_time` at the precision shown on the receipt. The clock is stored in the upload analysis; confirmation forms still use the date only.

For searchable `Payment Transaction Details` PDFs, the payment form uses the debit account holder, beneficiary name, debit date and debit amount. The second page can supply the beneficiary name and bank release timestamp. Review metadata keeps `value_date`, `payment_status` and `released_to_bank_raw` separate: a release timestamp is not proof of settlement.

Only the current upload opens a review dialog. Cancellation, leaving the page before saving, or recognition failure discards the temporary upload and file. At API startup, failed uploads and abandoned pending or unconfirmed uploads older than 24 hours are removed as a fallback. Saved receipts and payments retain their downloadable files.

Bills of lading use first-page OCR coordinates to locate headings and neighboring columns, without requiring an outer frame. This supports both combined and separate vessel/voyage fields. The review dialog shows normalized boxes, regional text and extracted fields under `obl_parser`. Missing layout evidence falls back to whole-page recognition. Conflicting bill numbers block automatic waybill creation. Container rows are not summed to infer shipment totals.

When both gross and net totals are explicitly given in kilograms, the parser uses the pair together instead of mixing kilograms and metric tons. Conflicting package totals and unconfirmed totals on continuation forms are withheld from automatic entry and flagged for review.

Order-related document images are recognized locally with PaddleOCR, not through the AI analysis API. Because PaddlePaddle does not publish Windows wheels for the project's Python 3.15 runtime, install its CPU environment with Python 3.12:

```powershell
py -3.12 -m venv .venv-ocr
.\.venv-ocr\Scripts\python.exe -m pip install -r .\docs_analysis\requirements-ocr.txt
```

The standard OCR worker uses PP-StructureV3 for layout detection, reading order, text blocks, table cells, and image regions. It analyzes the first PDF page or the uploaded image only. Seal-shaped regions remain available from layout/color detection, but the extra seal-text model is disabled to reduce cold-start cost. The subprocess timeout is 900 seconds by default and can be changed with `DOCUMENT_OCR_TIMEOUT_SECONDS`; the specialized COO pass uses 1200 seconds by default via `COO_OCR_TIMEOUT_SECONDS`. If PP-StructureV3 cannot initialize or process the file, the saved Document AI result explicitly records the error and uses PaddleOCR text recognition as a fallback rather than silently reporting PP-Structure success.

The main API keeps using `.venv` and invokes `.venv-ocr\Scripts\python.exe` for image OCR. OCR models are downloaded and cached on first use. No API key is required for related-document image recognition.

Order-document recognition runs in background tasks, with at most two analyses running at once. Failed recognition is recorded on the documents page, where it can be retried using the stored file. Pending tasks are resumed when the order documents are opened after a server restart.

Shipping-document recognition uses a four-layer local Document AI result: classification, layout, OCR, and semantic extraction. It supports certificates of origin, phytosanitary certificates, commercial invoices, packing lists, bills of lading, warehouse manifests and warrants, warehouse receipts, and bank payment/receipt documents. PDF analysis uses only the first page; the reported page count and preview/download still cover the complete file. First-page OCR and layout analysis preserve page number, reading order, bounding boxes, confidence, table cells, and visual-region candidates, while searchable PDF text uses positioned fragments. New analysis and manual retries use this pipeline; existing stored results are preserved.

Semantic extraction reconciles fields across raw text and PP-Structure table cells. Split label/value pairs may be joined across immediately adjacent lines or neighboring cells, while ambiguous values, conflicting weight units, and unconfirmed bill numbers remain candidates or blank. OCR `O` characters inside a weight value are normalized to `0` only when the surrounding label identifies a weight.

For low-confidence fields that are genuinely absent from both searchable text and PP-Structure table OCR, local rules must not infer values from nearby numbers. The preferred escalation is a vision-model review of only the cropped, uncertain region: send the original image crop plus the already-recognized layout labels, request strict JSON with value/evidence/confidence, and require confidence plus a local format validator before applying it. A human-review result should supersede model output. This keeps the normal recognition path local and avoids sending complete documents for every upload.

Set `AI_VISION_REVIEW_ENABLED=true` to enable crop-scoped MiniMax vision review. It sends at most `AI_VISION_REVIEW_MAX_CROPS` table/region crops (default 2) and accepts suggestions only at or above `AI_VISION_REVIEW_MIN_CONFIDENCE` (default 0.85). Accepted results are always stored as review suggestions and never overwrite business fields automatically; the attachment editor must confirm them. The full document is not sent: only selected first-page crops are transmitted. Failed, malformed, low-confidence, or conflicting responses never replace local values.

Only uploaded bills of lading can automatically create a waybill. Other order uploads automatically link only to a matching number on the same order. After analysis, documents without a match show **Awaiting binding**. Select an existing waybill on the order or choose **New waybill**, verify or enter the number, and confirm. Binding uses stored recognition results without repeating OCR. Missing fields do not erase earlier recognized values. Bill numbers are globally unique. On startup, legacy waybills are migrated with their document links; migration stops without discarding data if a legacy number is blank, belongs to multiple orders, or has conflicting field values.

Deleting a certificate of origin also removes its waybill if the system recorded that a certificate of origin created it and no other files, warehouse receipt, sales, transfers or sales invoices depend on it. Other document deletions preserve the waybill.

Manually deleting a waybill on the order documents page deletes all its linked order files and recalculates affected sales quantities and totals from remaining allocations. A sale losing its last allocation retains its quantity and total as an unallocated sale. Existing goods transfers or sales invoices block deletion.

When OCR separates a waybill-number heading from a nearby possible number, recognition may show one candidate for manual comparison with the source. Candidates are not automatically used or linked; in email attachment review the user can explicitly copy a candidate into the editable field before saving. Conflicting candidates are not suggested. These rules apply to new recognition and manual retries; existing stored results are not changed automatically.

Warehouse manifests store their own weights, units and package counts in the warehouse receipt and never fill or overwrite the waybill's corresponding fields. If the manifest arrives before the bill of lading, those waybill fields remain blank until another document or a manual edit supplies them. Previously overwritten waybill data is not automatically restored; check it against the original bill of lading.

Phytosanitary certificates contribute their certificate number only; their other recognized fields do not overwrite existing waybill data.

For Sudan phytosanitary certificates (images or the first PDF page), the local OCR worker corrects perspective and aligns 16 regions to the form's rules. **Review phytosanitary certificate** shows the extracted fields and regional text. The manifest supplies the bill number when full-page OCR misses it; disagreement requires manual binding. A separate red-only pass in the certificate number area excludes the logo and stamp. A black suffix such as `/PQ` is retained only when the same digits and suffix appear together in the header or page text. Missing or ambiguous red numbers require review. When the form cannot be located, the worker retains full-page OCR and red-number recognition with a review warning. Existing documents are not automatically reprocessed.

Certificates of origin can supply the combined vessel/voyage text and invoice number and date, including interleaved OCR table text. Existing recognized certificates are backfilled once, replacing those three fields where a value is reliably extracted; later manual edits are preserved on subsequent restarts.

All documents classified as certificates of origin are also parsed with `docs_analysis.coo_parser` in the local OCR worker. The first page's outer border is detected and perspective-corrected before applying the Sudan V2 regions; if the border cannot be detected, recognition fails and can be retried. The template targets a single-page Sudan certificate and may be incorrect for other layouts; verify results and waybill fields against the source. Structured results and OCR regions are stored with the document, and conflicting extracted fields are not applied. The OCR requirements include OpenCV and `pypdfium2`; install updated requirements before restarting the API. On API startup, existing completed or failed origin certificates are queued once for background reanalysis; pending work resumes on later restarts. A failure retains the original file and previous analysis and can be retried from the documents page. Successfully reprocessed fields may replace existing waybill values.

For origin certificates, package quantities and units are extracted from the goods description (not container counts) and applied to the linked waybill only when unambiguous. Existing stored results are not automatically reprocessed by this change.

New purchase contracts use the `PACK_UNIT` of the order's most recently updated waybill; if it is missing, the contract shows `—`. Existing generated contracts are retained and are not automatically regenerated when a waybill changes.

The document PDF templates support inline `**bold**` text, including in table cells. HTML/CSS styling is not supported. Existing PDF snapshots must be regenerated to pick up template or rendering changes.

The waybill's Create invoice button generates PDFs from `templates/import_invoice_template.md` and saves them as related documents linked to that waybill. Each click creates a new snapshot; existing PDFs are not overwritten or automatically updated. Net weight and its supported unit (KG/KGS/KILO/KILOS or MT/MTS/TON/TONS) are required. The quantity is converted to metric tonnes and multiplied by the order's supplier price in USD/tonne; the displayed unit price follows the order (USC/lb for cotton, USD/MT for other products), while the total is in USD. Invoice date, invoice number, vessel/voyage and package unit come from the selected waybill; missing optional values show `—`. For orders with an intermediary, two invoices use the same parties, contract numbers and order price as the corresponding purchase contracts.

The Create packing list button uses `templates/import_packinglist_template.md` and saves a new PDF snapshot linked to the selected waybill. It uses that waybill's package count, package unit, ports, vessel/voyage, invoice details, and net and gross weights. Weights are converted to kilograms using the waybill's weight unit; missing fields show `—`, while an invalid or unknown unit for a supplied weight prevents generation. Intermediary orders produce two packing lists with the corresponding contract parties.

Warehouse receipt details on the order and order-documents pages have a transfer notice button that reveals container checkboxes. Selecting every container generates one whole-receipt notice using the bill number and receipt totals; selecting a subset generates one notice listing each selected container, with additional pages as necessary. Previously outbound containers cannot be selected, so selecting all remaining containers after a partial transfer creates a partial notice. Select a sale allocated to the waybill, confirm the custodian and date, and generate the notice. The custodian defaults to the recognized weighing location; enter it manually for older receipts or when recognition fails. Both pages show transfer records with downloads. The application renders the `goods_transfer_notice` sheet in `templates/docs_template.xlsx` to an A4 PDF with 15 mm print margins, saved with the order's related documents; this workbook must be present in deployments. Existing saved PDFs are not automatically regenerated. The PDF uses the receipt weights converted to kilograms, the sale parties and the order product, and assumes storage fees through seven days after the notice date.

Generating a notice marks the affected containers outbound and records delivered net weight against the selected sale and waybill; delivered weight may exceed the sale quantity or waybill allocation. A container cannot be transferred twice, and a whole-receipt transfer is blocked if any of its containers is already outbound. Existing transfers prevent replacing the waybill's receipt with different data, changing its sale parties, or removing that waybill from the sale. Either page's transfer record table can delete a notice after confirmation, reversing its outbound and delivery records; deleting a sale also deletes its notices and reverses their records. These outbound marks do not change the existing saleable inventory calculation.

The warehouse receipt also offers **Create invoice and packing list**. Select containers and a sale allocated to the waybill; outbound status does not affect eligibility, but a container can be invoiced only once across all sales for that waybill. Selecting every container uses the waybill net weight and the receipt totals. For a subset, the invoice and packing list use waybill net weight multiplied by the number selected and divided by the total number of receipt containers, rounded half-up to 0.001 kg; the packing list shows this as a total rather than inventing individual container weights. Payable weight is the selected containers' receipt net weight, and payable amount is calculated from that weight. The packing list's vessel/voyage comes from the waybill's combined voyage field. Sale price units are converted from kilograms and USC prices are settled in USD. Invoice numbers use `INV-{product abbreviation}-{buyer abbreviation}-{issue date}-{sequence}`. PDFs and the sale and container snapshots are saved atomically, listed on both order pages, and remain available if the sale is later deleted. Invoiced receipts cannot be replaced with different data while invoice records exist. Either page can delete an invoice record after confirmation, removing both PDFs and allowing those containers to be invoiced again; invoice numbers are not reused. Order deletion removes the records and PDFs. Previously saved PDFs remain unchanged. The templates `templates/domestic_sale_cotton_invoice.md` and `templates/domestic_sale_packinglist_template.md` must be included in deployments; non-cotton products replace the cotton description and omit cotton-specific specifications. Verify other fixed template terms before use.

## API

All application data endpoints return JSON. Errors use the shape `{"error":{"code":"...","message":"..."}}`. The API uses an HTTP-only session cookie, so browser requests include credentials.

- `GET /api/health`, `GET /api/translations?locale=zh-CN`, `GET /api/session`
- `POST /api/sudan-cotton-pricing` to calculate a Sudan cotton CIF Qingdao purchase model from string-valued JSON inputs
- `POST /api/auth` with JSON fields `mode`, `username`, `password`, and (for registration) `confirm_password`
- `POST /api/logout`
- `GET /api/uploads`, `POST /api/uploads` with multipart field `file`
- `GET /api/cotton-quotations`, `PATCH /api/cotton-quotations/{row_number}` to list quotations and update editable fields with string values
- `GET /api/orders` to list the signed-in user's orders, newest first; `POST /api/orders` to create an order from quotation fields and Sudan cotton pricing inputs
- `GET`, `PATCH`, `DELETE /api/orders/{id}` to view, edit, or delete an order owned by the signed-in user. `PATCH` requires the complete quotation snapshot, pricing inputs, benchmark source, and delivery date; it recalculates the saved result.
- Order details show the main quotation and saved estimate by default; additional quotation fields and purchase-estimate parameters can be expanded. Recalculating saves the parameters and result to the order after confirmation and removes existing purchase contracts, which must be regenerated.
- Order details also list the order's waybills and sales in horizontally scrollable tables.
- Order details show live shipment, document, warehouse, sales and outbound progress; the My Orders page displays all five as colored progress bars, and the home page shows the original four values as text. Shipment uses waybill net weights; warehouse progress sums the net weights of all analyzed warehouse manifests, including multiple manifests for the same waybill; sales use each sale's quantity unit (legacy sales use the price unit). These weights are compared in kilograms against the order quantity in tonnes and may exceed 100%. Outbound progress divides all goods transfer net weights by the total net weight of each waybill's current warehouse receipt, counting each waybill's receipt once; it is 0% without a valid receipt and can exceed 100%. Invalid receipt or transfer weights are excluded with warnings. Goods transfer creation and deletion refresh the detail progress. Document progress counts distinct bills of lading, certificates of origin and phytosanitary certificates per waybill, divided by three times the number of waybills; unrecognized or unlinked required documents are excluded with a warning. Fumigation certificates do not count toward progress. The detail API returns these values in `progress`; each order in the list API includes its own `progress`.
- Orders have a `package_unit` of `BALES`, `BAGS`, `PACKAGES`, `PALLETS`, `CASES`, or `CARTONS`. New and migrated orders default to `BAGS`; omitting the field on `PATCH` preserves its current value. This order field is separate from the waybill package unit used in generated documents.
- `GET /api/sales` lists all sales owned by the signed-in user. `GET` and `POST /api/orders/{id}/sales` list and create an order's sales; `PATCH` and `DELETE /api/orders/{id}/sales/{sale_id}` edit or delete one. A sale selects an owned buyer and seller profile and records a price, quantity and independent `quantity_unit` (MT/KG/LB), and delivery date. `currency` is CNY or USD; optional `price_currency` defaults to `currency`, or may be USC for a USD/LB price quoted in US cents. USC prices are divided by 100 when computing USD `total_amount`; legacy USD/LB prices retain their original meaning. Sales require a nonempty `waybills` array of `{ "bl_number": "...", "quantity": "...", "quantity_unit": "MT|KG|LB" }` allocations for distinct waybills belonging to the order. Their positive quantities, converted to kilograms, must exactly equal the sale quantity. The server uses 1 LB = 0.45359237 KG and rounds totals to two decimal places half up. Earlier sales remain visible with an empty allocation list and require allocations when edited; legacy sales without a stored seller profile require the seller to be selected again. Unchanged buyer and seller snapshots are preserved. When `quantity_unit` is omitted, `price_unit` is used. Deleting a sale or order removes its allocations.
- New sales can be created from the order detail page. The form requires a price term (`CIF`, `EXW_BONDED`, or `EXW_CLEARED`) and separate English and Chinese delivery places, initially `QINGDAO` and `青岛`. The API accepts `price_term`, `delivery_place`, and `delivery_place_zh` together and returns `price_term_en` and `price_term_zh`; older clients may omit all three, and updates that omit them preserve saved values. Legacy sales have no assumed term and must be reviewed when edited. Generated sales contracts use the saved bilingual terms; a legacy sale without them shows `—`. Non-cotton templates retain their existing Qingdao, collection and payment clauses, so check the entire contract for consistency with the chosen term before signing.
- Order list and detail responses include `sales_profit`, calculated live from current sales and effective pricing inputs; it is null without sales, or contains an `error` when required data is missing. The detail page shows allocated sold profit, remaining quantity and forecast, and their total in CNY alongside the original estimate. CIF and bonded sales use the purchase price plus ocean freight for FOB purchases; bonded sales also subtract other nonrecoverable costs. Cleared sales use the existing pricing model and its buyer-price VAT setting, including insurance and other CIF costs for FOB purchases. USD and USC prices use the effective USD/CNY rate. Total quantity is the sum of waybill net weights, using the saved warehouse receipt net weight for each waybill that has one. Each waybill's actual weight is allocated to sales in proportion to their waybill allocations against the waybill net weight (or receipt weight when the waybill weight is invalid); if allocations exceed that basis, all actual weight is distributed in proportion to allocations. Unallocated weight uses the most recently created sale (highest ID) for forecasting. Missing or invalid actual weights or sale allocations prevent calculation. Without waybills, the estimate falls back to order and sale quantities; oversold quantities have no negative unsold forecast. The response identifies the quantity source in `quantity_source`; changing sales, waybills, receipts or pricing is reflected on the next read.
- The sales-profit section shows its purchase and sales parameters and lets users independently adjust exchange rate, freight, tax and related cost assumptions. `PATCH /api/orders/{id}/sales-profit-inputs` replaces the independent string-valued overrides; omitted or blank fields inherit the corresponding order pricing input. The saved overrides are returned as `sales_profit_inputs` and affect only sales-profit estimates, not the order's prices, quantities, original estimate, sales or purchase contracts.
- `GET` and `POST /api/company-profiles`, and `PATCH /api/company-profiles/{id}`, list, create and update additional seller company profiles. The existing user profile remains the default company profile and is edited via `/api/user-profile`.
- Default and additional company profiles support optional `company_name_zh` and `company_address_zh` fields. Omitting these fields when updating a profile preserves their existing values.
- User profiles include `mail_address`, `mail_address_verified`, and `pending_mail_address`. Request a verification code with `POST /api/mail-verification` (`mail_address`), then bind it using `POST /api/mail-verification/confirm` (`code`). `PATCH /api/user-profile` accepts an empty `mail_address` to unbind; omitting it from a company update preserves it. The user field does not change the separate `.env` mailbox used by the mail worker.
- `GET /api/mail`, `GET /api/mail/{id}`, and `GET /api/mail/{id}/attachments/{attachment_id}` return only messages matching the signed-in user's verified sender address.
- `POST /api/mail-reading-key` accepts `{}` and sends a key access code to the current verified email (no client-supplied recipient). `POST /api/mail-reading-key/reveal` accepts `code` and returns `mail_read_key` only after successful verification, with `Cache-Control: no-store`. Mail responses include `attachments_authorized`; blocked historical attachments have `processing_allowed: false`.
- `POST /api/mail/{id}/attachments/{attachment_id}/retry` accepts `{}` and queues immediate analysis. For a bill of lading, `POST /api/mail/{id}/attachments/{attachment_id}/associate` accepts the owned `order_id` as a string and uses the recognized waybill number. Other documents also require a string `bl_number` for an owned waybill. `POST /api/orders` accepts an optional string `mail_attachment_id` to create and link an order atomically.
- `GET /api/mail/{id}/attachments/{attachment_id}/analysis` returns editable recognized fields and a revision for an authorized, unlinked shipping document. `POST` to the same endpoint saves `revision`, `fields`, and `warehouse_receipt` (an empty object for non-manifests); stale revisions and already-linked attachments are rejected.
- The home page lists all the user's sales; order documents lists that order's sales, with edit and confirmed delete actions. **Create sales contract** opens the sale entry page. Buyers can be selected or added to the shared suppliers table; additional seller profiles can be managed in user information and refreshed on the sale page.
- `GET /api/waybills` lists the signed-in user's waybills. `PATCH /api/orders/{id}/waybills/{bill_number}` updates a waybill, including its bill number and certificate numbers; URL-encode the bill number.
- `PATCH /api/orders/{id}/related-documents/{document_id}/waybill` accepts `{"mode":"existing","BL_NUMBER":"BL-123"}` or mode `create` for a completed, unbound non-bill upload. The server verifies ownership, availability and warehouse locks before merging in one transaction.
- `POST /api/orders/{id}/waybills/{bill_number}/invoices` creates and saves invoice PDF snapshots linked to the selected waybill.
- `POST /api/orders/{id}/waybills/{bill_number}/packing-lists` creates and saves packing list PDF snapshots linked to the selected waybill.
- `POST /api/orders/{id}/waybills/{bill_number}/sale-invoices` takes a `sale_id` string and `containers` array of `{ "container_number": "..." }`, and creates the sales invoice and packing list. `GET /api/orders/{id}/documents` includes `sale_invoices`, and `GET /api/orders/{id}/sale-invoices/{invoice_id}/invoice` or `/packing-list` downloads the saved PDF. `DELETE /api/orders/{id}/sale-invoices/{invoice_id}` deletes the record, both PDFs and its container markers.
- `POST /api/orders/{id}/related-documents/{document_id}/analysis` retries recognition of a failed related document asynchronously.
- `GET /api/uploads/{id}` and `GET /api/uploads/{id}?analyze=1`
- `POST /api/uploads/{id}/ai-analysis` to analyze an uploaded file with the configured model API
- `DELETE /api/uploads/{id}`
- `GET /api/uploads/{id}/content` for previewable file content; add `?download=1` to download

The content endpoint returns the file bytes rather than JSON so browsers can display or download the original file.

The cotton detail page shows the latest five quotations ordered by quotation date, then insertion order; undated rows appear last. The management page shows all quotations and whether each has been ordered. Every signed-in user can view the shared list, but only the original file uploader or manual quotation creator can edit it; template rows and rows whose uploaded file was deleted are read-only. Source file metadata cannot be edited.

The Sudan cotton model can open `frontend/book_order.html` with its current inputs. Supplier prices are entered in USC/lb and converted to USD/tonne for the API, stored snapshots, and calculations (1 USC/lb = 22.0462 USD/tonne); freight and insurance remain USD/tonne. Quotation date and delivery date (`YYYY-MM-DD`) are required. If a selected quotation has no date, the user supplies a date for the order without changing the source quotation. Existing quotations are otherwise read-only in the order form and cannot be ordered twice. The purchase quantity is fixed to a positive quotation net weight, or otherwise its positive standard weight; if neither is available it can be entered manually. A manually entered quotation is saved on order creation, with net weight set to the purchase quantity, and can be edited by its creator. Order creation and quotation linking are atomic; the server uses the saved quotation rather than client-supplied values. The server validates and recalculates the model and saves its inputs and results alongside the signed-in user and quotation snapshot; creating an order does not submit a trade externally. `frontend/order.html` lists the signed-in user's orders, and `frontend/order_detail.html` displays and edits each order's snapshot without changing the original quotation. Deleting an order keeps the quotation and releases its ordered status. Existing orders without a delivery date retain a blank value until edited.

## Sudan cotton purchase model

The cotton market board and cotton detail pages (ICE, Zhengzhou and CC Index) show the latest CC Index 3128B, 2227B, and 2129B quotations from the public China Cotton Information Network homepage, including the source quote date. Its historical detail page requires login, so no CC Index history is fabricated or displayed. CC Index and Zhengzhou cotton prices are shown in CNY/tonne.

The Zhengzhou cotton detail page includes a parameterized CIF Qingdao model for Sudan cotton. The domestic selling benchmark can use CC Index 3128B, 2227B (the default), 2129B, Zhengzhou cotton futures, or a manually entered price; the user can also enter an actual mill bid and a CIF or FOB supplier offer (with freight, insurance, and other CIF costs for FOB conversion). The model separately reports economic profit, maximum CIF for a target profit, break-even CIF, recoverable import VAT and estimated import-stage cash funding, with domestic-price, FX, quota-cost, and supplier-quote sensitivities. Sudan cotton USD/tonne prices are also converted to US cents per pound (USC/lb).

The defaults (including a CNY 500/tonne quality discount, CNY 4,200/tonne quota cost, 0% duty, and 100% recoverable import VAT) are editable case assumptions, not verified market or tariff facts. Confirm the shipment's actual HS code and quota treatment, tax documentation, HVI quality, buyer bids, and settlement FX before relying on a result. Any domestic index or futures price is only a provisional benchmark, not an actual Sudan cotton sale price.

## AI file analysis

The file details page keeps its local analysis button and provides a separate AI analysis action. The AI action sends extracted text, PDF text, Excel worksheet data, or supported image data to the configured OpenAI-compatible chat-completions API. Image prompts are tuned to recognize cotton quality reports and red-marked prices, following the workflow in [cotton-quotation-ocr](https://github.com/foolingdutchman/cotton-quotation-ocr); other image types are analyzed normally. This uses the configured vision model rather than installing the repository's Tesseract workflow. AI analysis results are saved with the uploaded file and automatically displayed when its detail page is reopened. Running AI analysis again replaces the previous result. Scanned PDFs are not OCR-processed. Images must use JPEG, PNG, GIF, or WebP; the configured model must support vision input.

Save the AI settings in a local `.env` file next to `api_server.py`. Copy the example file, edit it once to add your API key, then start the server as usual:

```powershell
Copy-Item .env.example .env
notepad .env
.\.venv\Scripts\python.exe web-python.py
```

The `.env` file is ignored by Git. It contains the API key in plain text, so keep it on a trusted local machine and never commit or share it. Existing process environment variables take precedence over values in `.env`. The defaults are `https://api.minimax.cn/v1` for `AI_API_BASE_URL`, `MiniMax-M3.1-Flash` for `AI_MODEL`, and 60,000 characters for `AI_MAX_INPUT_CHARS`. Larger documents are rejected rather than silently truncated. `AI_API_TIMEOUT_SECONDS` defaults to 60. Remote endpoints must use HTTPS.

Run the API integration tests with:

```powershell
python -m unittest discover -s tests
```
