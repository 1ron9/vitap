import unicodedata
from collections import defaultdict

from sqlalchemy import case, func, select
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


def _fold(text: str) -> str:
    normalized = unicodedata.normalize("NFKD", text.lower().replace("đ", "d"))
    return "".join(char for char in normalized if not unicodedata.combining(char))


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

    def _rank(self, column, query):
        folded = self._fold_column(column)
        # Prefix and contains searches must treat percent and underscore as text.
        escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        similarity = func.similarity(folded, query) if self.postgres else 0.0
        return case(
            (folded == query, 3.0),
            (folded.like(f"{escaped}%", escape="\\"), 2.0),
            (folded.like(f"%{escaped}%", escape="\\"), 1.0),
            else_=similarity,
        )

    def _best_rank(self, *scores):
        greatest = func.greatest if self.postgres else func.max
        return greatest(*scores)

    def _page(self, statement, page, page_size):
        total = self.db.scalar(select(func.count()).select_from(statement.order_by(None).subquery()))
        rows = self.db.scalars(statement.offset((page - 1) * page_size).limit(page_size)).all()
        return rows, CatalogPagination(page=page, page_size=page_size, total=total)

    def ingredients(self, query, page, page_size):
        rank = self._rank(Ingredients.name, _fold(query))
        statement = (
            select(Ingredients)
            .where(rank >= 0.3)
            .order_by(rank.desc(), Ingredients.name, Ingredients.id)
        )
        rows, pagination = self._page(statement, page, page_size)
        return CatalogPage[Ingredient](
            items=[Ingredient.model_validate(row) for row in rows], pagination=pagination
        )

    def drugs(self, query, ingredient_id, page, page_size):
        query = _fold(query)
        ingredient_score = self._rank(Ingredients.name, query)
        ingredient_matches = (
            select(DrugIngredients.drug_id, func.max(ingredient_score).label("rank"))
            .join(Ingredients, Ingredients.id == DrugIngredients.ingredient_id)
            .where(ingredient_score >= 0.3)
            .group_by(DrugIngredients.drug_id)
            .subquery()
        )
        score = self._best_rank(
            self._rank(Drugs.brand_name, query),
            self._rank(Drugs.normalized_brand_name, query),
            self._rank(Drugs.generic_name, query),
            func.coalesce(ingredient_matches.c.rank, 0),
        )
        statement = (
            select(Drugs)
            .outerjoin(ingredient_matches, ingredient_matches.c.drug_id == Drugs.id)
            .where(score >= 0.3)
            .order_by(score.desc(), Drugs.brand_name, Drugs.id)
        )
        if ingredient_id is not None:
            statement = statement.where(
                select(DrugIngredients.drug_id)
                .where(DrugIngredients.drug_id == Drugs.id, DrugIngredients.ingredient_id == ingredient_id)
                .exists()
            )
        rows, pagination = self._page(statement, page, page_size)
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
