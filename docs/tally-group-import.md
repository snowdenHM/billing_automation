# Tally → Bill Munshi — Group (Parent Ledger) Import

> Version: **1.0** · Last updated: **2026-12-30**
> Audience: **Tally TDL/TCP developer**

Two changes, both on the Tally → Bill Munshi (BM) direction:

1. a **new endpoint** that imports Tally's groups, carrying the group
   name and the nature of the group;
2. the ledger master import now reads **`LedgerName`** and
   **`LedgerParent`**.

**Non-goal:** the bill sync XML you already consume is **unchanged**.
Nothing in this document touches a voucher payload.

---

## 1. Why the group import exists

Today BM only learns about a group when some ledger names it as its
parent. That gives BM the groups that happen to be in use, with no
nature attached, and nothing at all for a group that holds no ledgers
yet.

BM needs the **Nature of Group** — Assets, Liabilities, Income,
Expenses — because that is what separates a balance-sheet group from an
expense one. BM's setup screen asks the user which groups hold their
GST ledgers, their purchase and expense ledgers, their balance-sheet
items and so on, and without the nature it cannot narrow those lists
sensibly.

Only two fields are read. Anything else you send is ignored, so you can
send your whole group collection object if that is simpler.

---

## 2. The endpoint

```
POST /api/v1/tally/org/{org_id}/parent-ledgers/import/
Authorization: Api-Key <org-api-key>
Content-Type: application/json
```

Same `Api-Key` header your TDL already uses for the other master
endpoints. `{org_id}` is the same organisation UUID.

### Request body

```json
{
  "GROUP": [
    { "GroupName": "Sundry Creditors",  "NatureOfGroup": "Liabilities" },
    { "GroupName": "Sundry Debtors",    "NatureOfGroup": "Assets"      },
    { "GroupName": "Duties & Taxes",    "NatureOfGroup": "Liabilities" },
    { "GroupName": "Purchase Accounts", "NatureOfGroup": "Expenses"    },
    { "GroupName": "Sales Accounts",    "NatureOfGroup": "Income"      },
    { "GroupName": "Indirect Expenses", "NatureOfGroup": "Expenses"    }
  ]
}
```

| Field           | Required | Notes                                                       |
|-----------------|----------|-------------------------------------------------------------|
| `GroupName`     | yes      | The group's name as Tally holds it. Max 255 characters.      |
| `NatureOfGroup` | no       | `Assets`, `Liabilities`, `Income` or `Expenses`.             |

Accepted spellings, in case they are easier on your side:

* the list key may be `GROUP`, `GROUPS` or `PARENTLEDGER`, or the body
  may be a **bare JSON array** with no wrapper object at all;
* `GroupName` may also be sent as `Group_Name`, `Name` or `Parent`;
* `NatureOfGroup` may also be sent as `Nature_Of_Group`, `Nature` or
  `PrimaryGroup`;
* the nature is matched case-insensitively, and the singular forms
  (`Asset`, `Liability`, `Expense`) and `Revenue` are understood.

### Response

```json
{
  "success": true,
  "created_count": 4,
  "updated_count": 2,
  "failed_count": 0,
  "created": [ { "id": "<uuid>", "name": "Sundry Creditors", "nature": "Liabilities" } ],
  "updated": [ ... ],
  "failed":  [ ]
}
```

| Status | Meaning                                                        |
|--------|----------------------------------------------------------------|
| `201`  | Everything was imported.                                       |
| `207`  | Some rows imported, some failed. Read `failed` (first 10 only). |
| `400`  | No group data in the body, or the organisation could not be resolved. |

### Behaviour worth knowing

* **Re-sending is safe.** Groups are matched on name within the
  organisation, case-insensitively. Sending the whole group master
  every time updates rather than duplicates, so a nightly full push is
  a fine way to run this.
* **A missing nature never blanks one BM already holds.** If you send a
  group without `NatureOfGroup`, an existing nature is kept.
* **One bad row does not take the batch down.** A row with no
  `GroupName` fails on its own and is reported in `failed`; every other
  row still imports.

### When to call it

Before the ledger import, on the same schedule. The ledger import
creates any group it has not seen, so calling this first means those
groups arrive with their nature rather than without it.

---

## 3. Ledger master — renamed tags

The existing bulk ledger import is unchanged in URL, method and auth:

```
POST /api/v1/tally/org/{org_id}/ledgers/
Authorization: Api-Key <org-api-key>
```

The two name tags have been renamed:

| Old tag  | New tag        |
|----------|----------------|
| `Name`   | `LedgerName`   |
| `Parent` | `LedgerParent` |

```json
{
  "LEDGER": [
    {
      "LedgerName": "Acme Supplies Pvt Ltd",
      "LedgerParent": "Sundry Creditors",
      "Master_Id": "501",
      "Alter_id": "12",
      "ALIAS": "ACME",
      "GSTIN": "27AAACA1111A1ZX",
      "OpeningBalance": "0",
      "Company": "Acme Pvt Ltd"
    }
  ]
}
```

**Both spellings are accepted.** BM reads `LedgerName` first and falls
back to `Name`, and `LedgerParent` first and falls back to `Parent`, so
the TCP currently deployed keeps working without a change. Move to the
new tags at your convenience; there is no cut-off date, and sending a
mix across rows is fine.

Every other field on the ledger import is unchanged.

---

## 4. Quick test

```bash
curl -X POST \
  "https://<host>/api/v1/tally/org/<org_id>/parent-ledgers/import/" \
  -H "Authorization: Api-Key <org-api-key>" \
  -H "Content-Type: application/json" \
  -d '{"GROUP":[{"GroupName":"Sundry Creditors","NatureOfGroup":"Liabilities"}]}'
```

Expect `201` with `created_count: 1`. Run it a second time and expect
`201` with `created_count: 0` and `updated_count: 1` — that is the
idempotency working, not a failure.

---

## 5. Endpoint summary

| Endpoint                                                  | Method | Direction | Change        |
|-----------------------------------------------------------|--------|-----------|---------------|
| `/api/v1/tally/org/{org_id}/parent-ledgers/import/`        | POST   | Tally → BM | **New**       |
| `/api/v1/tally/org/{org_id}/ledgers/`                      | POST   | Tally → BM | New name tags, old ones still read |
| `/api/v1/tally/org/{org_id}/parent-ledgers/`               | GET    | BM → Tally | Unchanged; now also returns `nature` |
| `/api/v1/tally/org/{org_id}/masters/`                      | POST   | Tally → BM | Unchanged     |
| Bill sync XML (all voucher types)                          | —      | —         | **Unchanged** |
