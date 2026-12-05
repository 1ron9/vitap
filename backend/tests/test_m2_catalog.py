from uuid import uuid4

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
