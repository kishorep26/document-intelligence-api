# curl examples

```bash
export API=http://localhost:8000
export KEY=dai_localdev_demo-key-change-me   # the dev bootstrap key; create real ones with `docai create-key`

# Submit a document (202 + job). Idempotency-Key makes retries safe.
curl -s -X POST $API/v1/documents \
  -H "Authorization: Bearer $KEY" \
  -H "Idempotency-Key: 7f9c2c1e-invoice-0001" \
  -F file=@evals/dataset/invoice_01.pdf

# Optional form fields: doc_type=invoice|receipt|id_card|bank_statement|generic_form
#                       webhook_url=https://your.app/hooks/docai

# Poll the job
curl -s $API/v1/jobs/$JOB_ID -H "Authorization: Bearer $KEY"

# List jobs (cursor pagination) and the review queue
curl -s "$API/v1/jobs?status=completed&limit=10" -H "Authorization: Bearer $KEY"
curl -s $API/v1/review -H "Authorization: Bearer $KEY"

# Resolve a review item: approve | correct (with corrected_data) | reject
curl -s -X POST $API/v1/review/$JOB_ID -H "Authorization: Bearer $KEY" \
  -H "Content-Type: application/json" \
  -d '{"decision": "approve", "reviewer": "ops@example.com"}'

# Download the original file
curl -s $API/v1/jobs/$JOB_ID/document -H "Authorization: Bearer $KEY" -o original.pdf

# Stateless image tools (ported from the original project)
curl -s -X POST $API/v1/preprocess/resize   -H "Authorization: Bearer $KEY" -F file=@photo.jpg -F width=600 -F mode=fit -o resized.jpg
curl -s -X POST $API/v1/preprocess/compress -H "Authorization: Bearer $KEY" -F file=@photo.jpg -F target_kb=100 -D - -o small.jpg
curl -s -X POST $API/v1/preprocess/normalize -H "Authorization: Bearer $KEY" -F file=@scan.jpg -F max_side=1600 -o normalized.png

# JSON Schema of result.data for each document type
curl -s $API/v1/schemas/invoice
```

Webhook requests carry `DocAI-Event`, `DocAI-Delivery-Id` and
`DocAI-Signature: t=<unix>,v1=<hex HMAC-SHA256 of "<t>.<raw body>">`, signed with the
API key's webhook secret (printed by `docai create-key`). See `verify_webhook` in
`examples/client.py`.
