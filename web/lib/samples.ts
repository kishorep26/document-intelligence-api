/**
 * Synthetic sample documents (copied from evals/dataset; fictional data, ID cards are
 * stamped SPECIMEN). Results for samples are cached server-side, so they cost nothing
 * after the first run.
 */
export interface Sample {
  id: string;
  file: string;
  label: string;
}

export const SAMPLES: Sample[] = [
  { id: "invoice_01", file: "invoice_01.pdf", label: "Invoice (PDF)" },
  { id: "invoice_03", file: "invoice_03.png", label: "Invoice (image)" },
  { id: "invoice_05", file: "invoice_05.pdf", label: "Invoice with a wrong total" },
  { id: "receipt_02", file: "receipt_02.png", label: "Receipt (image)" },
  { id: "bank_statement_01", file: "bank_statement_01.pdf", label: "Bank statement" },
  { id: "id_card_01", file: "id_card_01.png", label: "Specimen ID card" },
  { id: "generic_form_01", file: "generic_form_01.pdf", label: "Request form" },
];

export const SAMPLE_IDS = new Set(SAMPLES.map((s) => s.id));
