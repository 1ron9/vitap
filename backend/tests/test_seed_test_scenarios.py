import json
from uuid import UUID
from sqlalchemy.orm import Session
from app.modules.auth.models import User
from app.modules.medication.models import Prescriptions
from app.modules.health.models import HealthObservations, HealthEntries, UserHealthSettings, MedicationCourses, Allergies
from app.core.security import verify_password
from data_seed.seed_test_scenarios import seed_test_scenarios, generate_fixtures_dict

def test_seed_test_scenarios_creates_three_personas(db_session: Session):
    user_ids = seed_test_scenarios(db_session)
    assert "patient.chronic@vitap.vn" in user_ids
    assert "patient.ddi@vitap.vn" in user_ids
    assert "patient.empty@vitap.vn" in user_ids

    # Verify password hash
    chronic_user = db_session.query(User).filter_by(email="patient.chronic@vitap.vn").first()
    assert chronic_user is not None
    assert verify_password("Vitap@Dev2026", chronic_user.password_hash)

    # Verify prescription status complies with chk_prescription_status
    chronic_rx = db_session.query(Prescriptions).filter_by(user_id=chronic_user.id).first()
    assert chronic_rx is not None
    assert chronic_rx.status == "CONFIRMED"

def test_m1_seed_is_repeatable_and_covers_phase_a_states(db_session: Session):
    ids = seed_test_scenarios(db_session)
    models = (HealthEntries, HealthObservations, UserHealthSettings, MedicationCourses, Allergies)
    before = {model: db_session.query(model).count() for model in models}
    chronic_id = UUID(ids['patient.chronic@vitap.vn'])
    readings = db_session.query(HealthObservations).filter_by(user_id=chronic_id).all()
    assert {r.observation_type for r in readings} == {'BLOOD_PRESSURE', 'GLUCOSE', 'WEIGHT', 'HEART_RATE'}
    assert {r.entered_unit for r in readings if r.observation_type == 'GLUCOSE'} == {'mmol/L', 'mg/dL'}
    assert any(sum(x.entry_id == r.entry_id and x.observation_type == r.observation_type for x in readings) > 1 for r in readings)
    assert {c.status for c in db_session.query(MedicationCourses).filter_by(user_id=chronic_id)} == {'ACTIVE', 'COMPLETED', 'STOPPED'}
    ddi = db_session.get(UserHealthSettings, UUID(ids['patient.ddi@vitap.vn']))
    empty = db_session.get(UserHealthSettings, UUID(ids['patient.empty@vitap.vn']))
    assert not ddi.allow_ai_health_context and ddi.no_known_allergies_confirmed_at is not None
    assert empty.allow_ai_health_context and empty.no_known_allergies_confirmed_at is None
    # Existing user edits survive a repeat seed.
    empty.enable_allergy_alerts = False
    db_session.commit()
    seed_test_scenarios(db_session)
    assert before == {model: db_session.query(model).count() for model in models}
    assert db_session.get(UserHealthSettings, empty.user_id).enable_allergy_alerts is False

def test_generate_fixtures_dict_structure():
    fixtures = generate_fixtures_dict()
    assert "patient.chronic@vitap.vn" in fixtures
    assert len(fixtures["patient.chronic@vitap.vn"]["entries"]) >= 20
    assert len(fixtures["patient.ddi@vitap.vn"]["prescriptions"]) >= 1
    assert fixtures["patient.empty@vitap.vn"]["entries"] == []


def test_seed_test_scenarios_coexists_with_seed_dev_and_imported_catalog(db_session: Session):
    from uuid import uuid4
    from app.modules.medication.models import DrugIngredients, DrugInteractions, Drugs, Ingredients
    from data_seed.seed_test_scenarios import deterministic_uuid

    # Simulate seed_dev occupying 10000000-0000-4000-8000-000000000001/002
    db_session.add_all([
        Ingredients(
            id=UUID("10000000-0000-4000-8000-000000000001"),
            name="Demo ingredient 1",
            normalized_name="demo ingredient 1",
        ),
        Ingredients(
            id=UUID("10000000-0000-4000-8000-000000000002"),
            name="Demo ingredient 2",
            normalized_name="demo ingredient 2",
        ),
    ])
    # Simulate import_m2_v1 already having Clopidogrel + Omeprazole with distinct UUIDs and a DDI rule
    ext_clop_id = uuid4()
    ext_omep_id = uuid4()
    a_id, b_id = (ext_clop_id, ext_omep_id) if ext_clop_id < ext_omep_id else (ext_omep_id, ext_clop_id)
    db_session.add_all([
        Ingredients(id=ext_clop_id, name="Clopidogrel", normalized_name="clopidogrel"),
        Ingredients(id=ext_omep_id, name="Omeprazole", normalized_name="omeprazole"),
    ])
    db_session.flush()
    db_session.add(
        DrugInteractions(
            id=uuid4(),
            ingredient_a_id=a_id,
            ingredient_b_id=b_id,
            severity="MAJOR",
            description="Existing DDInter rule",
        )
    )
    db_session.commit()

    # Must succeed idempotently without colliding with seed_dev UUIDs or UNIQUE(normalized_name)
    ids = seed_test_scenarios(db_session)
    seed_test_scenarios(db_session)
    assert len(ids) == 3

    # Plavix & Losec must link to the real clopidogrel/omeprazole IDs, not Demo ingredient 1/2
    plavix_id = deterministic_uuid("drug.plavix")
    losec_id = deterministic_uuid("drug.losec")
    assert db_session.get(Drugs, plavix_id) is not None
    assert db_session.get(Drugs, losec_id) is not None
    assert db_session.get(DrugIngredients, (plavix_id, ext_clop_id)) is not None
    assert db_session.get(DrugIngredients, (losec_id, ext_omep_id)) is not None
    assert db_session.query(DrugInteractions).filter_by(ingredient_a_id=a_id, ingredient_b_id=b_id).count() == 1


