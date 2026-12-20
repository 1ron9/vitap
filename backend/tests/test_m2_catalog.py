from uuid import uuid4

from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import OperationalError

from app.modules.medication import catalog_search as catalog_search_module
from app.modules.medication.models import DrugIngredients, Drugs, DrugSources, Ingredients


def test_catalog_searches_ingredient_and_brand_with_stable_paging(client, db_session):
    source = DrugSources(source_name="Synthetic test data", version="test-1")
    ingredient = Ingredients(name="Hoạt chất thử", normalized_name="hoat-chat-thu")
    first = Drugs(brand_name="Đơn vị thử A", normalized_brand_name="don vi thu a")
    second = Drugs(brand_name="Đơn vị thử B", generic_name=None)
    db_session.add_all([source, ingredient, first, second])
    db_session.flush()
    second.source_id = source.id
    db_session.add_all([
        DrugIngredients(drug_id=first.id, ingredient_id=ingredient.id, amount=5, unit="mg"),
        DrugIngredients(drug_id=second.id, ingredient_id=ingredient.id, amount=10, unit="mg"),
    ])
    db_session.commit()

    first_page = client.get("/api/v1/drugs", params={"q": "HOAT CHAT THU", "page_size": 1})
    assert first_page.status_code == 200
    assert first_page.json()["pagination"] == {"page": 1, "page_size": 1, "total": 2}
    assert first_page.json()["items"][0]["id"] == str(first.id)
    assert first_page.json()["items"][0]["data_warnings"] == ["SOURCE_NOT_AVAILABLE"]

    second_page = client.get("/api/v1/drugs", params={
        "q": "don vi thu", "ingredient_id": str(ingredient.id), "page_size": 1, "page": 2,
    })
    assert second_page.status_code == 200
    assert second_page.json()["items"][0]["id"] == str(second.id)
    assert second_page.json()["items"][0]["source"]["version"] == "test-1"

    out_of_range = client.get("/api/v1/drugs", params={"q": "HOAT CHAT THU", "page_size": 1, "page": 5})
    assert out_of_range.status_code == 200
    assert out_of_range.json()["items"] == []
    assert out_of_range.json()["pagination"] == {"page": 5, "page_size": 1, "total": 2}

    detail = client.get(f"/api/v1/drugs/{second.id}").json()
    assert detail["indications"] is None
    assert detail["ingredients"][0]["ingredient_id"] == str(ingredient.id)
    assert detail["ingredients"][0]["amount"] == 10
    assert client.get("/api/v1/ingredients", params={"q": "hoat chat"}).json()["pagination"]["total"] == 1
    assert client.get(f"/api/v1/ingredients/{ingredient.id}").json()["name"] == ingredient.name


def test_catalog_missing_validation_and_literal_wildcards(client, db_session):
    db_session.add(Drugs(brand_name="A synthetic record"))
    db_session.commit()

    assert client.get("/api/v1/drugs", params={"q": "%"}).json()["items"] == []
    assert client.get("/api/v1/drugs", params={"q": "_"}).json()["items"] == []
    assert client.get("/api/v1/drugs", params={"q": "  "}).status_code == 422
    assert client.get("/api/v1/ingredients", params={"q": "x", "page_size": 101}).status_code == 422
    assert client.get(f"/api/v1/drugs/{uuid4()}").json()["error"]["code"] == "RESOURCE_NOT_FOUND"
    assert client.get(f"/api/v1/ingredients/{uuid4()}").status_code == 404


def test_catalog_inn_alias_resolves_paracetamol_without_lasa_piracetam(client, db_session):
    acetaminophen = Ingredients(name="Acetaminophen", normalized_name="acetaminophen")
    piracetam = Ingredients(name="Piracetam", normalized_name="piracetam")
    panadol = Drugs(brand_name="Panadol Extra", generic_name="Acetaminophen")
    nootropil = Drugs(brand_name="Piracetam 800mg", generic_name="Piracetam")
    db_session.add_all([acetaminophen, piracetam, panadol, nootropil])
    db_session.flush()
    db_session.add_all([
        DrugIngredients(drug_id=panadol.id, ingredient_id=acetaminophen.id, amount=500, unit="mg"),
        DrugIngredients(drug_id=nootropil.id, ingredient_id=piracetam.id, amount=800, unit="mg"),
    ])
    db_session.commit()

    ing_res = client.get("/api/v1/ingredients", params={"q": "paracetamol"})
    assert ing_res.status_code == 200
    ing_names = [item["name"] for item in ing_res.json()["items"]]
    assert ing_names == ["Acetaminophen"]
    assert "Piracetam" not in ing_names

    drug_res = client.get("/api/v1/drugs", params={"q": "paracetamol"})
    assert drug_res.status_code == 200
    drug_names = [item["brand_name"] for item in drug_res.json()["items"]]
    assert drug_names == ["Panadol Extra"]
    assert "Piracetam 800mg" not in drug_names


def test_catalog_returns_503_on_database_error(client, monkeypatch):
    def _boom(*args, **kwargs):
        raise OperationalError("SELECT 1", {}, Exception("statement timeout"))

    monkeypatch.setattr(catalog_search_module.CatalogSearch, "drugs", _boom)
    monkeypatch.setattr(catalog_search_module.CatalogSearch, "ingredients", _boom)

    drugs_res = client.get("/api/v1/drugs", params={"q": "paracetamol"})
    assert drugs_res.status_code == 503

    ing_res = client.get("/api/v1/ingredients", params={"q": "paracetamol"})
    assert ing_res.status_code == 503


def test_catalog_postgres_indexed_query_uses_gin_columns_and_window_count(db_session):
    search = catalog_search_module.CatalogSearch(db_session)
    search.postgres = True
    captured_sql: list[str] = []

    def _capture_page(statement, page, page_size):
        windowed = statement.add_columns(catalog_search_module.func.count().over().label("_total"))
        compiled = str(windowed.compile(dialect=postgresql.dialect()))
        captured_sql.append(compiled)
        return [], catalog_search_module.CatalogPagination(page=page, page_size=page_size, total=1)

    search._page = _capture_page  # type: ignore[method-assign]
    search._drugs_postgres_indexed(("paracetamol", "acetaminophen"), None, 1, 20)
    search._ingredients_postgres_indexed(("paracetamol", "acetaminophen"), 1, 20)

    drugs_sql, ing_sql = captured_sql
    assert "WITH matched_ingredients AS" in drugs_sql
    assert "candidate_ids AS" in drugs_sql
    assert "drugs.brand_name ILIKE" in drugs_sql
    assert "drugs.generic_name ILIKE" in drugs_sql
    assert "ingredients.normalized_name ILIKE" in drugs_sql
    assert "count(*) OVER ()" in drugs_sql
    assert "ingredients.normalized_name ILIKE" in ing_sql
    assert "count(*) OVER ()" in ing_sql
