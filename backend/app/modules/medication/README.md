# Medication

The public catalog reads the configured VitaP database.

- `GET /api/v1/drugs` searches brand, generic and ingredient names. An optional
  `ingredient_id` limits results to products linked to that ingredient.
- `GET /api/v1/ingredients` searches ingredient names.
- Both lists require `q` and return `items` and `pagination`. Page size defaults to 20
  and is capped at 100. Detail endpoints use the corresponding UUID.
- Ranking favors exact, prefix and substring matches in that order. PostgreSQL
  also includes results from trigram similarity. Search ignores case and accents.
- Drug responses include ingredients, provenance and warnings for missing source,
  source version or ingredient records. A search match is a catalog suggestion.
