import unicodedata
from collections import defaultdict

from sqlalchemy import and_, case, func, literal, or_, select, union
from sqlalchemy.orm import Session

from app.modules.medication.catalog_schemas import (
    CatalogPage,
    CatalogPagination,
    DrugDetail,
    DrugIngredient,
    DrugSource,
    DrugSummary,
    Ingredient,
)
from app.modules.medication.models import DrugIngredients, Drugs, DrugSources, Ingredients

# Common WHO/Vietnamese INN ↔ USAN synonyms so searching e.g. "paracetamol"
# resolves to "Acetaminophen" instead of falling through to LASA fuzzy hits
# such as "Piracetam".
_INN_SEARCH_ALIASES: dict[str, tuple[str, ...]] = {
    "paracetamol": ("paracetamol", "acetaminophen"),
    "acetaminophen": ("acetaminophen", "paracetamol"),
    "salbutamol": ("salbutamol", "albuterol"),
    "albuterol": ("albuterol", "salbutamol"),
    "adrenaline": ("adrenaline", "epinephrine"),
    "epinephrine": ("epinephrine", "adrenaline"),
    "furosemid": ("furosemid", "furosemide"),
    "amoxicilin": ("amoxicilin", "amoxicillin"),
}

# Tighter trigram fuzzy thresholds prevent LASA false positives such as
# similarity("piracetam", "paracetamol") ≈ 0.375.
_DRUG_FUZZY_THRESHOLD = 0.45
_INGREDIENT_FUZZY_THRESHOLD = 0.50


def _fold(text: str) -> str:
    normalized = unicodedata.normalize("NFKD", text.lower().replace("đ", "d"))
    return "".join(char for char in normalized if not unicodedata.combining(char))


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _expand_terms(folded_query: str) -> tuple[str, ...]:
    return _INN_SEARCH_ALIASES.get(folded_query, (folded_query,))


class CatalogSearch:
    def __init__(self, db: Session):
        self.db = db
        self.postgres = db.get_bind().dialect.name == "postgresql"
        if not self.postgres:
            connection = db.connection().connection.driver_connection
            connection.create_function("vitap_fold", 1, _fold, deterministic=True)

    def _fold_column(self, column):
        value = func.coalesce(column, "")
        if self.postgres:
            return func.unaccent(func.replace(func.lower(value), "đ", "d"))
        return func.vitap_fold(value)

    def _best_rank(self, *scores):
        if len(scores) == 1:
            return scores[0]
        greatest = func.greatest if self.postgres else func.max
        return greatest(*scores)

    def _exact_rank(self, column, terms: tuple[str, ...]):
        folded = self._fold_column(column)
        scores = []
        for term in terms:
            # Prefix and contains searches must treat percent and underscore as text.
            escaped = _escape_like(term)
            scores.append(
                case(
                    (folded == term, 3.0),
                    (folded.like(f"{escaped}%", escape="\\"), 2.0),
                    (folded.like(f"%{escaped}%", escape="\\"), 1.0),
                    else_=0.0,
                )
            )
        return self._best_rank(*scores)

    def _fuzzy_rank(self, column, terms: tuple[str, ...]):
        folded = self._fold_column(column)
        scores = []
        for term in terms:
            escaped = _escape_like(term)
            similarity = func.similarity(folded, term) if (self.postgres and len(term) >= 3) else literal(0.0)
            scores.append(
                case(
                    (folded == term, 3.0),
                    (folded.like(f"{escaped}%", escape="\\"), 2.0),
                    (folded.like(f"%{escaped}%", escape="\\"), 1.0),
                    else_=similarity,
                )
            )
        return self._best_rank(*scores)

    def _page(self, statement, page, page_size):
        windowed = statement.add_columns(func.count().over().label("_total"))
        result = self.db.execute(
            windowed.offset((page - 1) * page_size).limit(page_size)
        ).all()
        if result:
            rows = [row[0] for row in result]
            total = int(result[0][1])
        elif page == 1:
            rows = []
            total = 0
        else:
            rows = []
            total = int(
                self.db.scalar(
                    select(func.count()).select_from(statement.order_by(None).subquery())
                )
                or 0
            )
        return rows, CatalogPagination(page=page, page_size=page_size, total=total)

    def _ingredients_postgres_indexed(self, terms: tuple[str, ...], page: int, page_size: int):
        escaped = [_escape_like(t) for t in terms]
        rank = self._exact_rank(Ingredients.name, terms)
        statement = (
            select(Ingredients)
            .where(or_(*[Ingredients.normalized_name.ilike(f"%{esc}%", escape="\\") for esc in escaped]))
            .order_by(rank.desc(), Ingredients.name, Ingredients.id)
        )
        return self._page(statement, page, page_size)

    def _ingredients_fallback(self, terms: tuple[str, ...], page: int, page_size: int):
        folded = self._fold_column(Ingredients.name)
        escaped = [_escape_like(t) for t in terms]
        predicates = [folded.like(f"%{esc}%", escape="\\") for esc in escaped]
        if self.postgres:
            fuzzy_terms = [t for t in terms if len(t) >= 3]
            for term in fuzzy_terms:
                predicates.append(
                    and_(
                        Ingredients.normalized_name.op("%")(term),
                        func.similarity(folded, term) >= _INGREDIENT_FUZZY_THRESHOLD,
                    )
                )
            rank = self._fuzzy_rank(Ingredients.name, terms)
        else:
            rank = self._exact_rank(Ingredients.name, terms)

        statement = (
            select(Ingredients)
            .where(or_(*predicates))
            .order_by(rank.desc(), Ingredients.name, Ingredients.id)
        )
        return self._page(statement, page, page_size)

    def ingredients(self, query, page, page_size):
        terms = _expand_terms(_fold(query))
        if self.postgres:
            rows, pagination = self._ingredients_postgres_indexed(terms, page, page_size)
            if pagination.total == 0:
                rows, pagination = self._ingredients_fallback(terms, page, page_size)
        else:
            rows, pagination = self._ingredients_fallback(terms, page, page_size)
        return CatalogPage[Ingredient](
            items=[Ingredient.model_validate(row) for row in rows], pagination=pagination
        )

    def _apply_ingredient_filter(self, statement, ingredient_id):
        if ingredient_id is None:
            return statement
        return statement.where(
            select(DrugIngredients.drug_id)
            .where(DrugIngredients.drug_id == Drugs.id, DrugIngredients.ingredient_id == ingredient_id)
            .exists()
        )

    def _drugs_postgres_indexed(self, terms: tuple[str, ...], ingredient_id, page: int, page_size: int):
        escaped = [_escape_like(t) for t in terms]
        ing_rank = self._exact_rank(Ingredients.name, terms)
        matched_ings = (
            select(Ingredients.id.label("id"), ing_rank.label("rank"))
            .where(or_(*[Ingredients.normalized_name.ilike(f"%{esc}%", escape="\\") for esc in escaped]))
            .cte("matched_ingredients")
        )
        ingredient_drugs = (
            select(
                DrugIngredients.drug_id.label("drug_id"),
                func.max(matched_ings.c.rank).label("rank"),
            )
            .join(matched_ings, matched_ings.c.id == DrugIngredients.ingredient_id)
            .group_by(DrugIngredients.drug_id)
            .cte("ingredient_drugs")
        )
        brand_ids = select(Drugs.id.label("id")).where(
            or_(*[Drugs.brand_name.ilike(f"%{esc}%", escape="\\") for esc in escaped])
        )
        generic_ids = select(Drugs.id.label("id")).where(
            or_(*[Drugs.generic_name.ilike(f"%{esc}%", escape="\\") for esc in escaped])
        )
        ing_drug_ids = select(ingredient_drugs.c.drug_id.label("id"))
        candidate_ids = union(brand_ids, generic_ids, ing_drug_ids).cte("candidate_ids")

        score = self._best_rank(
            self._exact_rank(Drugs.brand_name, terms),
            self._exact_rank(Drugs.normalized_brand_name, terms),
            self._exact_rank(Drugs.generic_name, terms),
            func.coalesce(ingredient_drugs.c.rank, 0.0),
        )
        statement = (
            select(Drugs)
            .join(candidate_ids, candidate_ids.c.id == Drugs.id)
            .outerjoin(ingredient_drugs, ingredient_drugs.c.drug_id == Drugs.id)
            .order_by(score.desc(), Drugs.brand_name, Drugs.id)
        )
        statement = self._apply_ingredient_filter(statement, ingredient_id)
        return self._page(statement, page, page_size)

    def _drugs_fallback(self, terms: tuple[str, ...], ingredient_id, page: int, page_size: int):
        escaped = [_escape_like(t) for t in terms]
        folded_ing = self._fold_column(Ingredients.name)
        ing_predicates = [folded_ing.like(f"%{esc}%", escape="\\") for esc in escaped]
        if self.postgres:
            fuzzy_terms = [t for t in terms if len(t) >= 3]
            for term in fuzzy_terms:
                ing_predicates.append(
                    and_(
                        Ingredients.normalized_name.op("%")(term),
                        func.similarity(folded_ing, term) >= _INGREDIENT_FUZZY_THRESHOLD,
                    )
                )
            ingredient_score = self._fuzzy_rank(Ingredients.name, terms)
            brand_rank = self._fuzzy_rank(Drugs.brand_name, terms)
            norm_brand_rank = self._exact_rank(Drugs.normalized_brand_name, terms)
            generic_rank = self._fuzzy_rank(Drugs.generic_name, terms)
        else:
            fuzzy_terms = []
            ingredient_score = self._exact_rank(Ingredients.name, terms)
            brand_rank = self._exact_rank(Drugs.brand_name, terms)
            norm_brand_rank = self._exact_rank(Drugs.normalized_brand_name, terms)
            generic_rank = self._exact_rank(Drugs.generic_name, terms)

        ingredient_matches = (
            select(DrugIngredients.drug_id, func.max(ingredient_score).label("rank"))
            .join(Ingredients, Ingredients.id == DrugIngredients.ingredient_id)
            .where(or_(*ing_predicates))
            .group_by(DrugIngredients.drug_id)
            .subquery()
        )
        score = self._best_rank(
            brand_rank,
            norm_brand_rank,
            generic_rank,
            func.coalesce(ingredient_matches.c.rank, 0.0),
        )
        folded_brand = self._fold_column(Drugs.brand_name)
        folded_norm_brand = self._fold_column(Drugs.normalized_brand_name)
        folded_generic = self._fold_column(Drugs.generic_name)
        drug_predicates = [
            ingredient_matches.c.drug_id.is_not(None),
            *[folded_brand.like(f"%{esc}%", escape="\\") for esc in escaped],
            *[folded_norm_brand.like(f"%{esc}%", escape="\\") for esc in escaped],
            *[folded_generic.like(f"%{esc}%", escape="\\") for esc in escaped],
        ]
        if self.postgres:
            for term in fuzzy_terms:
                drug_predicates.append(
                    and_(
                        Drugs.brand_name.op("%")(term),
                        func.similarity(folded_brand, term) >= _DRUG_FUZZY_THRESHOLD,
                    )
                )
                drug_predicates.append(
                    and_(
                        Drugs.generic_name.op("%")(term),
                        func.similarity(folded_generic, term) >= _DRUG_FUZZY_THRESHOLD,
                    )
                )

        statement = (
            select(Drugs)
            .outerjoin(ingredient_matches, ingredient_matches.c.drug_id == Drugs.id)
            .where(or_(*drug_predicates))
            .order_by(score.desc(), Drugs.brand_name, Drugs.id)
        )
        statement = self._apply_ingredient_filter(statement, ingredient_id)
        return self._page(statement, page, page_size)

    def drugs(self, query, ingredient_id, page, page_size):
        terms = _expand_terms(_fold(query))
        if self.postgres:
            rows, pagination = self._drugs_postgres_indexed(terms, ingredient_id, page, page_size)
            if pagination.total == 0:
                rows, pagination = self._drugs_fallback(terms, ingredient_id, page, page_size)
        else:
            rows, pagination = self._drugs_fallback(terms, ingredient_id, page, page_size)
        return CatalogPage[DrugSummary](
            items=self._render(rows, DrugSummary), pagination=pagination
        )

    def drug(self, drug_id):
        row = self.db.get(Drugs, drug_id)
        return self._render([row], DrugDetail)[0] if row is not None else None

    def _render(self, drugs, schema):
        if not drugs:
            return []
        ids = [drug.id for drug in drugs]
        source_ids = {drug.source_id for drug in drugs if drug.source_id is not None}
        sources = {
            source.id: DrugSource.model_validate(source)
            for source in self.db.scalars(select(DrugSources).where(DrugSources.id.in_(source_ids)))
        } if source_ids else {}
        ingredients = defaultdict(list)
        rows = self.db.execute(
            select(DrugIngredients.drug_id, DrugIngredients.ingredient_id, Ingredients.name,
                   DrugIngredients.amount, DrugIngredients.unit)
            .select_from(DrugIngredients)
            .join(Ingredients, Ingredients.id == DrugIngredients.ingredient_id)
            .where(DrugIngredients.drug_id.in_(ids))
            .order_by(Ingredients.name, Ingredients.id, DrugIngredients.amount, DrugIngredients.unit)
        )
        for drug_id, ingredient_id, name, amount, unit in rows:
            ingredients[drug_id].append(
                DrugIngredient(ingredient_id=ingredient_id, name=name, amount=amount, unit=unit)
            )
        result = []
        for drug in drugs:
            source = sources.get(drug.source_id)
            drug_ingredients = ingredients[drug.id]
            warnings = []
            if source is None:
                warnings.append("SOURCE_NOT_AVAILABLE")
            elif not source.version:
                warnings.append("SOURCE_VERSION_NOT_AVAILABLE")
            if not drug_ingredients:
                warnings.append("INGREDIENTS_NOT_AVAILABLE")
            fields = {
                key: getattr(drug, key)
                for key in schema.model_fields.keys() - {"source", "ingredients", "data_warnings"}
            }
            result.append(schema(**fields, source=source, ingredients=drug_ingredients, data_warnings=warnings))
        return result
