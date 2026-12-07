# File analysis app

The project is split into a static frontend and a Python JSON API:

- `frontend/` contains the browser pages and JavaScript.
- `api_server.py` handles API routes; `auth_manager.py` contains registration, login, and session handling.
- `docs_analysis/` contains format-specific analysis and the local OCR worker.
- `contract_maker/` generates purchase contracts, invoices and packing lists using `templates/`.
- `outcall_api.py` retrieves and parses public financial market data; source URLs are configurable module constants.
- `db_manager.py` owns SQLite schema setup and database operations. Uploaded files, accounts, and quotations are stored in the root `uploads.db`.
- Imported cotton quotations display the file's stored upload date (UTC, `YYYY-MM-DD`) as `quotation_date`. Existing undated rows with a surviving upload are backfilled at startup; template rows and rows whose upload is unavailable remain undated.
- `frontend/index.html` is the public landing page. Sign in or register to open `frontend/assets.html`, the authenticated upload workspace.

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

## Mail polling

Set `MAIL_ADDRESS` and `MAIL_PASSWORD` in the root `.env`; for 126 Mail, use its authorization code as the password and enable IMAP and SMTP in the mailbox settings. Process environment variables take precedence over `.env`. The API starts the mail worker automatically when both settings are present; otherwise it logs a warning and continues without polling. Restart the API after changing the settings.

The worker connects to `imap.126.com` over TLS and checks the inbox immediately and then every 30 minutes. It saves unread messages and attachments in `uploads.db` only when their single From address matches a verified user address. Other messages are marked read without storing their contents. A saved message is marked read only after its database transaction succeeds; retries do not duplicate already saved messages. Polling errors are logged and retried on the next cycle. Polling stops when the API stops. The standalone command `.\.venv\Scripts\python.exe -m mail_server.mail_server` remains available, but do not run it alongside the API. Email contents and attachments are stored unencrypted in the database, so protect and back up that file appropriately.

The account tab sends an eight-digit code through `smtp.126.com` to verify a user's email address before binding it. Codes expire in 10 minutes, have at most five attempts, and requests are limited to one per minute per user and per address. Existing profile addresses must also be verified. A previously verified address stays bound until a new address is verified or the user explicitly unbinds it; one verified address can belong to only one user.

The signed-in home page's My Emails section lists saved messages whose single parsed From address matches the user's verified address, including historical messages. Domain names are case-insensitive; local parts must match exactly. The list shows each attachment name as a download button, and message details show text only. Attachments are not yet automatically classified, associated with orders, or imported as quotations. Sender addresses can be forged; matching does not authenticate the sender. Refresh the section to see newly fetched messages.

## Local document OCR

Order-related document images are recognized locally with PaddleOCR, not through the AI analysis API. Because PaddlePaddle does not publish Windows wheels for the project's Python 3.15 runtime, install its CPU environment with Python 3.12:

```powershell
py -3.12 -m venv .venv-ocr
.\.venv-ocr\Scripts\python.exe -m pip install -r .\docs_analysis\requirements-ocr.txt
```

The main API keeps using `.venv` and invokes `.venv-ocr\Scripts\python.exe` for image OCR. OCR models are downloaded and cached on first use. No API key is required for related-document image recognition.

Order-document recognition runs in background tasks, with at most two analyses running at once. Failed recognition is recorded on the documents page, where it can be retried using the stored file. Pending tasks are resumed when the order documents are opened after a server restart.

PDF recognition and analysis, including local OCR, origin-certificate parsing, and AI text extraction, use only the first page. PDF previews, downloads, and the reported total page count still cover the complete file; information on later pages is not analyzed.

Related bills of lading, certificates of origin, and phytosanitary certificates are linked to an order's waybill by their recognized bill of lading number. Multiple documents may contribute fields to one waybill; missing fields do not erase earlier recognized values. Documents without a recognized bill number, or with a number already belonging to another order, remain unlinked and show a warning. Deleting a document does not delete the waybill. Bill numbers are globally unique, and may be corrected in the waybill editor. On startup, legacy waybills are migrated with their document links; migration stops without discarding data if a legacy number is blank, belongs to multiple orders, or has conflicting field values.

Warehouse manifests store their own weights, units and package counts in the warehouse receipt and never fill or overwrite the waybill's corresponding fields. If the manifest arrives before the bill of lading, those waybill fields remain blank until another document or a manual edit supplies them. Previously overwritten waybill data is not automatically restored; check it against the original bill of lading.

Phytosanitary certificates contribute their certificate number only; their other recognized fields do not overwrite existing waybill data. If a valid bill number has no waybill yet, recognition creates one for the order so a later bill of lading can be merged into it.

For newly recognized phytosanitary certificates, a local color-filtered OCR pass looks for a unique red certificate number in images and the first PDF page. An adjacent non-red suffix may be included when the same number is present in the page text. If none or multiple candidates are found, no certificate number is automatically applied and the documents page asks for manual review. Color, scan quality, stamps, and OCR errors can affect results; verify the number against the original. Existing documents are not automatically reprocessed.

Certificates of origin can supply the combined vessel/voyage text and invoice number and date, including interleaved OCR table text. Existing recognized certificates are backfilled once, replacing those three fields where a value is reliably extracted; later manual edits are preserved on subsequent restarts.

All documents classified as certificates of origin are also parsed with `coo_parser` in the local OCR worker. The first page's outer border is detected and perspective-corrected before applying the Sudan V2 regions; if the border cannot be detected, recognition fails and can be retried. The template targets a single-page Sudan certificate and may be incorrect for other layouts; verify results and waybill fields against the source. Structured results and OCR regions are stored with the document, and conflicting extracted fields are not applied. The OCR requirements include OpenCV and `pypdfium2`; install updated requirements before restarting the API. On API startup, existing completed or failed origin certificates are queued once for background reanalysis; pending work resumes on later restarts. A failure retains the original file and previous analysis and can be retried from the documents page. Successfully reprocessed fields may replace existing waybill values.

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
- The home page lists all the user's sales; order documents lists that order's sales, with edit and confirmed delete actions. **Create sales contract** opens the sale entry page. Buyers can be selected or added to the shared suppliers table; additional seller profiles can be managed in user information and refreshed on the sale page.
- `GET /api/waybills` lists the signed-in user's waybills. `PATCH /api/orders/{id}/waybills/{bill_number}` updates a waybill, including its bill number and certificate numbers; URL-encode the bill number.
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
