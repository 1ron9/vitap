from uuid import uuid4

from app.modules.medication.interaction_schemas import InteractionCheck
from app.modules.medication.interactions import ReviewedCoverage, check_interactions
from app.modules.medication.models import DrugIngredients, DrugInteractions, Drugs, DrugSources, Ingredients
from app.shared.principal import Principal


def _catalog(db):
    source = DrugSources(source_name="Synthetic test evidence", version="fixture-1")
    drugs = [Drugs(brand_name=f"Fixture {number}") for number in range(4)]
    ingredients = [
        Ingredients(name=f"Ingredient {number}", normalized_name=f"ingredient {number}")
        for number in range(4)
    ]
    db.add_all([source, *drugs, *ingredients])
    db.flush()
    for i in range(4):
        db.add(DrugIngredients(drug_id=drugs[i].id, ingredient_id=ingredients[i].id, amount=1, unit="mg"))
    db.add(DrugIngredients(drug_id=drugs[0].id, ingredient_id=ingredients[3].id, amount=2, unit="mg"))
    a, b = sorted([ingredients[0].id, ingredients[1].id])
    db.add(DrugInteractions(
        ingredient_a_id=a, ingredient_b_id=b, severity="MAJOR", description="Synthetic finding",
        evidence_locator="fixture:pair-1", source_id=source.id,
    ))
    db.commit()
    return drugs, ingredients


def _selection(key, drug):
    return {"selection_id": key, "drug_id": str(drug.id)}


def test_interactions_return_traceable_finding_and_partial_coverage(client, db_session):
    drugs, _ = _catalog(db_session)
    result = client.post("/api/v1/interactions/check", json={
        "items": [_selection("b", drugs[1]), _selection("a", drugs[0]), {"selection_id": "c", "unresolved_name": "test"}]
    })
    assert result.status_code == 200, result.text
    payload = result.json()
    assert payload["summary"]["overall_status"] == "INTERACTION_FOUND"
    assert not payload["summary"]["is_complete"]
    found, *unresolved = payload["pairs"]
    assert found["status"] == "INTERACTION_FOUND"
    assert found["missing_data"] == ["COVERAGE_UNAVAILABLE"]
    assert found["findings"][0]["evidence_locator"] == "fixture:pair-1"
    assert found["findings"][0]["mechanism"] is None
    assert all(pair["status"] == "UNRESOLVED_DRUG" for pair in unresolved)


def test_negative_requires_coverage_from_the_same_release(client, db_session):
    drugs, ingredients = _catalog(db_session)
    body = {"items": [_selection("a", drugs[1]), _selection("b", drugs[2])]}
    result = client.post("/api/v1/interactions/check", json=body).json()
    assert result["pairs"][0]["status"] == "INSUFFICIENT_DATA"
    assert result["dataset"]["coverage_version"] is None

    pair = tuple(sorted([ingredients[1].id, ingredients[2].id]))
    coverage = ReviewedCoverage("fixture-1", "coverage-fixture", frozenset([pair]))
    request = InteractionCheck.model_validate(body)
    covered = check_interactions(db_session, request, Principal("PUBLIC"), dataset_version="fixture-1", coverage=coverage)
    assert covered.pairs[0].status == "NO_KNOWN_INTERACTION_IN_DATABASE"
    assert covered.summary.is_complete
    mismatched = check_interactions(db_session, request, Principal("PUBLIC"), dataset_version="fixture-2", coverage=coverage)
    assert mismatched.pairs[0].status == "INSUFFICIENT_DATA"


def test_interactions_reject_invalid_ids_and_private_items_without_principal(client, db_session):
    drugs, _ = _catalog(db_session)
    assert client.post("/api/v1/interactions/check", json={
        "items": [_selection("a", drugs[0]), {"selection_id": "b", "drug_id": str(uuid4())}]
    }).status_code == 422
    assert client.post("/api/v1/interactions/check", json={
        "items": [_selection("a", drugs[0]), {"selection_id": "b", "prescription_item_id": str(uuid4())}]
    }).status_code == 401
