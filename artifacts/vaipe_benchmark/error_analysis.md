# Báo cáo Benchmark OCR VAIPE (Module M2)

- **Tổng số đơn thuốc đánh giá:** 100
- **Exact Match cả 5 trường (Strict / Normalized):** 63.68% / 93.87%
- **CER (Micro / Macro):** 21.52% / 21.85%
- **WER (Micro / Macro):** 57.69% / 57.95%
- **Tỷ lệ Fallback:** 0.00% (0/100)
- **Độ trễ (Mean / P50 / P95):** 1151.83 ms / 1012.75 ms / 1501.49 ms

## Exact Match theo từng trường (5 trường)

| Trường | Exact Match (Strict) | Exact Match (Normalized) |
| :--- | ---: | ---: |
| `drug_name` | 93.40% | 93.87% |
| `strength` | 99.53% | 100.00% |
| `quantity` | 100.00% | 100.00% |
| `unit` | 100.00% | 100.00% |
| `instructions` | 70.75% | 100.00% |

## Top mẫu có CER cao nhất

| Sample ID | GT Meds | Pred Meds | All-5 Norm | CER | WER | Mode | Fallback |
| :--- | ---: | ---: | ---: | ---: | ---: | :--- | :--- |
| `VAIPE_P_TRAIN_68` | 1 | 1 | 1/1 | 29.44% | 62.50% | printed | - |
| `VAIPE_P_TRAIN_66` | 1 | 1 | 1/1 | 29.01% | 63.64% | printed | - |
| `VAIPE_P_TRAIN_21` | 2 | 2 | 2/2 | 27.44% | 69.91% | printed | - |
| `VAIPE_P_TRAIN_53` | 2 | 2 | 2/2 | 26.31% | 60.38% | printed | - |
| `VAIPE_P_TRAIN_22` | 2 | 2 | 2/2 | 25.92% | 67.83% | printed | - |
| `VAIPE_P_TRAIN_51` | 2 | 2 | 2/2 | 25.72% | 62.62% | printed | - |
| `VAIPE_P_TRAIN_4` | 1 | 1 | 1/1 | 25.59% | 64.89% | printed | - |
| `VAIPE_P_TRAIN_39` | 2 | 2 | 2/2 | 25.38% | 59.26% | printed | - |
| `VAIPE_P_TRAIN_76` | 1 | 1 | 1/1 | 24.90% | 62.86% | printed | - |
| `VAIPE_P_TRAIN_24` | 2 | 2 | 2/2 | 24.69% | 66.41% | printed | - |
