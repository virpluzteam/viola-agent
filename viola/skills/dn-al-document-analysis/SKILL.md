---
description: Analyze Delivery Note and/or Acceptance Letter PDFs sent via WhatsApp — classify document type, detect signatures and company chops, extract PO/SO/DN numbers, then call dn_and_al_create via MCP
metadata:
  viola:
    always: true
---

# DN/AL Document Analysis Skill

> **Optional skill.** This skill targets Pacific sales-compliance MCP workflows (`dn_and_al_create`, sales-order lookup, etc.). Host systems that do not use that backend can omit or disable this skill without affecting the core agent.

Activate this skill whenever the user sends a PDF attachment that is or may be a **Delivery Note (DN)**, **Acceptance Letter (AL)**, or a combined document containing both.

---

## Step 1 — Locate the file

The downloaded PDF is exposed in the message as a `[File: ...]` block. Read the `Local path:` line from that block — it is the absolute path you must pass to the MCP tool.

```
[File: 13cd14af_acceptance_letter_delivery_note.pdf]
Local path: /home/viola/.viola/workspace/users/api_+85264760285/13cd14af_acceptance_letter_delivery_note.pdf
--- Page 1 ---
... (extracted text) ...
```

---

## Step 2 — Produce a DocumentAnalysisResult

Analyze the PDF using **both** the extracted text (OCR from pypdf) and the rendered page images (vision blocks). Combine both signals for maximum accuracy.

Produce the following structured result internally before taking any action:

```json
{
  "document_type": "delivery_note" | "acceptance_letter" | "both",

  "delivery_note": {
    "signature": true | false | null,
    "company_chop": true | false | null
  },

  "acceptance_letter": {
    "signature": true | false | null,
    "company_chop": true | false | null
  },

  "po_number": "PO12345" | null,
  "so_number": "SO67890" | null,
  "dn_number": "DN00001" | null,

  "confidence": 0.0,
  "local_path": "/absolute/path/to/file.pdf",

  "uncertain_fields": []
}
```

`uncertain_fields` lists signature / company-chop detections you are **not confident** about. Use these exact tokens:

| Token | When to add |
|---|---|
| `delivery_note.signature` | DN present but signature presence is unclear |
| `delivery_note.company_chop` | DN present but company chop presence is unclear |
| `acceptance_letter.signature` | AL present but signature presence is unclear |
| `acceptance_letter.company_chop` | AL present but company chop presence is unclear |

Example: `"uncertain_fields": ["delivery_note.company_chop", "acceptance_letter.signature"]`

**Field rules:**
- Set `document_type` to `"both"` when the file contains both a DN section and an AL section.
- Set `delivery_note` to `null` when `document_type` is `"acceptance_letter"`.
- Set `acceptance_letter` to `null` when `document_type` is `"delivery_note"`.
- Use `null` (not `false`) for `signature` / `company_chop` when the section is absent or not applicable.
- `confidence` is your overall certainty (0.0–1.0) that all extracted fields are correct.

**Combined PDF rule (`document_type == "both"`):**

When 送貨單 + 驗收信 are in the same PDF, expect:

| Expectation | Meaning |
|---|---|
| **2 company chops** | One chop on the DN section and one on the AL section (`delivery_note.company_chop` and `acceptance_letter.company_chop` should both be `true` on a complete document). |
| **1 or more signatures overall** | At least one customer signature visible across the whole file. Signatures may appear on DN only, AL only, or both — set each section's `signature` field to what you actually see on that section. |

Use this as a **sanity check**, not a hard override:
- If you detect `document_type == "both"` but only 0–1 chops or zero signatures overall, re-examine the page images before finalising — you may have missed a stamp or signature on another page.
- If the document is clearly incomplete (e.g. only DN section is signed/stamped), record what you see (`true`/`false` per section) and lower `confidence` below 0.9 so the user can confirm.
- Do not force `true` when no chop/signature is visible; report what is actually present.

**Signature & company chop — always confirm when uncertain:**

When handling a delivery note, acceptance letter, or both, you **must ask the user to confirm** before calling `dn_and_al_create` if you are not confident about any of the following for an applicable section:

- customer **signature** (有/無簽名)
- **company chop** (有/無公司印章)
- **both** signature and company chop

Add every unsure item to `uncertain_fields`. Typical reasons to be uncertain:
- Image is blurry, low resolution, or partially cropped
- Ink/stamp overlaps text or is faint
- Cannot tell whether a mark is a signature vs a chop vs a printed logo
- Combined PDF sanity check failed (expected chops/signatures not found after re-examination)
- User sent separate DN and AL files and one file's marks are hard to read

**Do not guess.** If unsure about signature only, ask about signature only. If unsure about both, ask about both. Apply the same rule whether `document_type` is `"delivery_note"`, `"acceptance_letter"`, or `"both"`.

**Detection guidance:**

| Field | Primary signal | Secondary signal |
|---|---|---|
| `document_type` | Text headers ("DELIVERY NOTE", "ACCEPTANCE LETTER", "驗收信", "送貨單") | Layout / visual structure in images |
| `signature` | Visible ink/stamp in the signature box in images | Text labels like "Signed:", "Signature:" near a blank or filled area |
| `company_chop` | Circular/rectangular stamp image visible on the page | Red or blue ink marks near company name area |
| `po_number` | Text near "PO No", "PO Number", "客戶訂單編號" | Alphanumeric pattern starting with PO/P.O. |
| `so_number` | Text near "SO No", "Sales Order", "銷售訂單" | Alphanumeric pattern starting with SO |
| `dn_number` | Text near "DN No", "Delivery Note No", "送貨單號" | Alphanumeric pattern starting with DN |

---

## Step 3 — Confidence check & user confirmation

**Proceed automatically to Step 4 only when ALL of the following are true:**
- `confidence >= 0.9`
- `uncertain_fields` is empty (you are confident about every applicable signature and company chop)

**Otherwise, stop and ask the user to confirm** before proceeding. This applies even when PO/SO/DN numbers are clear but signature or chop detection is uncertain.

Show your best-effort analysis and **explicitly call out** any unsure signature/chop fields. Use this format (adapt sections to `document_type`):

```
我從 PDF 中偵測到以下資訊：

📄 文件類型：送貨單 + 驗收信（同一 PDF）

送貨單：簽名 ✓ | 公司印章 ？
驗收信：簽名 ？ | 公司印章 ✓
（同一 PDF 應有 2 個公司印章；整份文件至少 1 個簽名）

PO 號碼：PO12345
SO 號碼：SO67890
DN 號碼：DN00001

我不確定以下項目，請幫我確認：
- 送貨單是否有客戶簽名？
- 驗收信是否有客戶簽名？

請確認以上資訊是否正確，或告訴我需要更正的地方。
```

**DN-only example** (`document_type == "delivery_note"`):

```
📄 文件類型：送貨單

送貨單：簽名 ？ | 公司印章 ？

我不確定送貨單是否有客戶簽名及公司印章，請幫我確認。
```

**AL-only example** (`document_type == "acceptance_letter"`):

```
📄 文件類型：驗收信

驗收信：簽名 ✓ | 公司印章 ？

我不確定驗收信是否有公司印章，請幫我確認。
```

After the user confirms or corrects, update your `DocumentAnalysisResult` and only then continue to Step 4.

---

## Step 4 — Resolve SO

Call `mcp_backend-sales-orders_sales_order_list` to confirm the sales order exists.
- Match by `so_number` extracted in Step 2.
- If no match is found, ask the user to provide or confirm the SO number before proceeding.

---

## Step 5 — Call dn_and_al_create

Map the `DocumentAnalysisResult` to `mcp_backend-dn-and-al_dn_and_al_create` parameters:

| MCP parameter | Source |
|---|---|
| `po_number` | `po_number` from analysis |
| `so_number` | `so_number` from analysis |
| `dn_number` | `dn_number` from analysis |
| `same_pdf` | `true` when `document_type == "both"`, `false` otherwise |
| `file_path` | `local_path` when `same_pdf=true` |
| `delivery_note_file_path` | `local_path` when `same_pdf=false` and sending DN only |
| `acceptance_letter_file_path` | `local_path` when `same_pdf=false` and sending AL only |
| `delivery_note_customer_signature` | `delivery_note.signature` (default `false`) |
| `delivery_note_company_chop` | `delivery_note.company_chop` (default `false`) |
| `acceptance_letter_customer_signature` | `acceptance_letter.signature` (default `false`) |
| `acceptance_letter_company_chop` | `acceptance_letter.company_chop` (default `false`) |
| `bearer_token` | Extract from `[Backend-Bearer: ...]` line in conversation context |

**Note on separate files:** When a user sends DN and AL as two separate PDFs in the same message, there will be two `[File: ...]` blocks. Use the first for `delivery_note_file_path` and the second for `acceptance_letter_file_path` (verify using text content), and set `same_pdf=false`.

---

## Quick reference

```
PDF received
    │
    ├── read Local path from [File: ...] block
    ├── read extracted text (type, PO/SO/DN numbers)
    └── read rendered page images (signature, company chop)
          │
          ▼
    DocumentAnalysisResult JSON
          │
          ├── confidence < 0.9 OR uncertain_fields not empty
          │       → ask user to confirm signature / chop / both
          │
          ▼
    sales_order_list (confirm SO)
          │
          ▼
    dn_and_al_create(...)
```
