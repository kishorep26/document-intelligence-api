# Legacy Flask app (archived)

This folder holds the original 2020-2021 final-year project: a Flask app that resized and
compressed Aadhaar/PAN card images with Pillow and optionally checked them with Google Cloud
Vision. It is kept for history only and is not maintained or deployed by the current code.

What was ported into the new `docai` service (see the top-level README):

| Legacy | New |
|---|---|
| `BackEnd/*Resize.py` (aspect-ratio and exact resize) | `POST /v1/preprocess/resize` (`mode=fit` / `mode=exact`) |
| `BackEnd/reduceSize.py` (JPEG quality stepping) | `POST /v1/preprocess/compress` (binary search to a target size in KB) |
| Aadhaar Verhoeff check / PAN regex | `docai.pipeline.validators` (ID-card business rules) |
| Google Cloud Vision OCR | Replaced by the LLM extraction pipeline |
