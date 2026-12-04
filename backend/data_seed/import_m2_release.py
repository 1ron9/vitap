"""Verify and import a published VitaP catalog and positive-only DDI release."""

import argparse
import csv
import hashlib
import json
import unicodedata
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.core.database import engine
from app.modules.medication.models import DrugIngredients, DrugInteractions, Drugs, DrugSources, Ingredients


PUBLISHED_MANIFEST_SHA256 = "1210edec70fdc1df4c73a04beb5e7a096ef0e96de59e0d9b095641b0414ed563"
ACTIVE = "APPROVED_FOR_ACTIVE"
RELEASE_FILES = ("sources.json", "coverage.json", "ingredients.csv", "drugs.csv", "drug_ingredients.csv", "ddi_rules.csv")


def record_id(external_id):
    return uuid5(NAMESPACE_URL, f"https://vitap.vn/m2-data/{external_id}")


def _sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _verify(directory, expected_sha256):
    manifest_path = directory / "manifest.json"
    if _sha256(manifest_path) != expected_sha256.lower():
        raise ValueError("SHA-256 của manifest không khớp bản bàn giao")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not set(RELEASE_FILES).issubset(manifest["files"]):
        raise ValueError("Manifest thiếu các file dữ liệu cần nhập")
    for name, properties in manifest["files"].items():
        if Path(name).name != name or "/" in name or "\\" in name:
            raise ValueError(f"Tên file manifest không hợp lệ: {name}")
        path = directory / name
        if path.resolve().parent != directory.resolve():
            raise ValueError(f"File nằm ngoài thư mục release: {name}")
        if path.stat().st_size != properties["bytes"] or _sha256(path) != properties["sha256"]:
            raise ValueError(f"File không khớp manifest: {name}")
    return manifest


def _read_csv(directory, manifest, name):
    with (directory / name).open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream))
    if len(rows) != manifest["files"][name]["record_count"]:
        raise ValueError(f"Số bản ghi không khớp manifest: {name}")
    if any(None in row or None in row.values() for row in rows):
        raise ValueError(f"Hàng CSV thiếu hoặc thừa cột: {name}")
    return rows


def _unique(rows, field):
    result = {}
    for row in rows:
        value = row[field]
        if not value or value in result:
            raise ValueError(f"Định danh trống hoặc lặp tại {field}: {value}")
        result[value] = row
    return result


def _normalize(name):
    return " ".join(unicodedata.normalize("NFC", name).strip().casefold().split())


def _validate_rows(sources, ingredients, drugs, mappings, rules):
    for dataset in (ingredients, drugs, rules):
        if any(row["review_status"] != ACTIVE for row in dataset.values()):
            raise ValueError("Bản ghi chưa được duyệt trong tập active")
    for row in ingredients.values():
        if not row["inn_name"].strip() or not set(row["source_ids"].split(";")).issubset(sources):
            raise ValueError(f"Tên hoạt chất hoặc nguồn sai: {row['external_id']}")
    for row in drugs.values():
        if not row["brand_name"].strip() or row["source_id"] not in sources or row["is_herbal"] not in {"True", "False"}:
            raise ValueError(f"Bản ghi thuốc không hợp lệ: {row['external_id']}")
    mapping_keys = set()
    for row in mappings:
        key = (row["drug_external_id"], row["ingredient_external_id"])
        if key in mapping_keys or key[0] not in drugs or key[1] not in ingredients or row["source_id"] not in sources:
            raise ValueError(f"Liên kết thuốc–hoạt chất lặp hoặc thiếu bản ghi nguồn: {key}")
        mapping_keys.add(key)
        parsed = row["parse_status"] == "PARSED"
        if row["parse_status"] not in {"PARSED", "EMPTY", "UNPARSEABLE_COMPLEX"}:
            raise ValueError(f"Trạng thái hàm lượng không hợp lệ: {key}")
        if parsed != bool(row["amount"] and row["unit"]) or (not parsed and (row["amount"] or row["unit"])):
            raise ValueError(f"Hàm lượng cấu trúc không khớp parse_status: {key}")
        if parsed and not Decimal(row["amount"]).is_finite():
            raise ValueError(f"Hàm lượng không hữu hạn: {key}")

    pairs = set()
    for row in rules.values():
        a, b = row["ingredient_a_external_id"], row["ingredient_b_external_id"]
        pair = frozenset((a, b))
        if a not in ingredients or b not in ingredients or a == b or pair in pairs or row["source_id"] not in sources:
            raise ValueError(f"Cặp DDI lặp hoặc thiếu bản ghi nguồn: {row['external_id']}")
        pairs.add(pair)
        if (
            row["severity_raw"] not in {"Major", "Moderate", "Minor"}
            or row["severity_raw"].upper() != row["severity"]
            or not row["description"].strip()
            or not row["evidence_locator"].strip()
            or not row["ddinter_id_a"] or ingredients[a]["ddinter_id"] != row["ddinter_id_a"]
            or not row["ddinter_id_b"] or ingredients[b]["ddinter_id"] != row["ddinter_id_b"]
        ):
            raise ValueError(f"Bằng chứng hoặc mức độ DDI không hợp lệ: {row['external_id']}")


def load_release(directory: Path, expected_sha256=PUBLISHED_MANIFEST_SHA256):
    manifest = _verify(directory, expected_sha256)
    version = manifest["dataset_version"]
    coverage = json.loads((directory / "coverage.json").read_text(encoding="utf-8"))
    if (
        coverage["dataset_version"] != version or coverage["coverage_version"] is not None
        or coverage["negative_coverage_available"] is not False or coverage["reviewed_pairs"]
    ):
        raise ValueError("Importer này yêu cầu release có DDI đã ghi nhận và không có coverage âm tính")
    sources = _unique(json.loads((directory / "sources.json").read_text(encoding="utf-8"))["sources"], "source_id")
    ingredients = _unique(_read_csv(directory, manifest, "ingredients.csv"), "external_id")
    drugs = _unique(_read_csv(directory, manifest, "drugs.csv"), "external_id")
    mappings = _read_csv(directory, manifest, "drug_ingredients.csv")
    rules = _unique(_read_csv(directory, manifest, "ddi_rules.csv"), "external_id")
    _validate_rows(sources, ingredients, drugs, mappings, rules)
    return version, sources, ingredients, drugs, mappings, rules


def _upsert(db, model, rows, key):
    table = model.__table__
    insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    for start in range(0, len(rows), 500):
        statement = insert(table).values(rows[start:start + 500])
        updates = {name: statement.excluded[name] for name in rows[0] if name not in {*key, "id"}}
        db.execute(statement.on_conflict_do_update(index_elements=key, set_=updates))


def _ingredients(db, rows):
    by_name = {row.normalized_name: row for row in db.scalars(select(Ingredients))}
    result = []
    for external_id, row in rows.items():
        name = row["inn_name"]
        normalized = _normalize(name)
        current = by_name.get(normalized)
        if current is not None and (
            current.external_id not in (None, external_id) or _normalize(current.name) != normalized
        ):
            raise ValueError(f"Định danh hoạt chất đã tồn tại với tên khác: {external_id}")
        result.append(dict(
            id=current.id if current is not None else record_id(external_id), external_id=external_id,
            name=name, normalized_name=normalized, display_name_vn=row["display_name_vn"],
            ddinter_id=row["ddinter_id"] or None, source_refs=row["source_ids"].split(";"),
        ))
    return result


def import_release(db: Session, release):
    version, sources, ingredients, drugs, mappings, rules = release
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock(hashtext('vitap_m2_data_import'))"))
    existing_versions = set(db.scalars(select(DrugSources.dataset_version).where(DrugSources.dataset_version.is_not(None))))
    if existing_versions - {version}:
        raise ValueError("Đã có release khác trong database. Cần chọn cách nâng cấp release để giữ liên kết hiện tại.")

    source_ids = {key: record_id(key) for key in sources}
    _upsert(db, DrugSources, [
        dict(id=source_ids[key], external_id=key, dataset_version=version, source_name=row["source_name"],
             version=row["source_version"], source_url=row["source_url"], license_info=row["license_info"],
             published_at=date.fromisoformat(row["published_at"]) if row["published_at"] else None,
             updated_at=datetime.fromisoformat(row["accessed_at"]))
        for key, row in sources.items()
    ], ["id"])

    ingredient_rows = _ingredients(db, ingredients)
    ingredient_ids = {row["external_id"]: row["id"] for row in ingredient_rows}
    _upsert(db, Ingredients, ingredient_rows, ["id"])

    _upsert(db, Drugs, [
        dict(id=record_id(key), external_id=key, brand_name=row["brand_name"],
             normalized_brand_name=_normalize(row["brand_name"]), dosage_form=row["dosage_form"] or None,
             manufacturer=row["manufacturer"] or None, registration_number=row["registration_number"] or None,
             country=row["origin_country"] or None, packaging=row["packaging"] or None,
             is_herbal=row["is_herbal"] == "True", source_id=source_ids[row["source_id"]])
        for key, row in drugs.items()
    ], ["id"])

    _upsert(db, DrugIngredients, [
        dict(drug_id=record_id(row["drug_external_id"]), ingredient_id=ingredient_ids[row["ingredient_external_id"]],
             strength_raw=row["strength_raw"] or None, amount=Decimal(row["amount"]) if row["amount"] else None,
             unit=row["unit"] or None, parse_status=row["parse_status"], source_id=source_ids[row["source_id"]])
        for row in mappings
    ], ["drug_id", "ingredient_id"])

    existing_rules = {
        (a, b): (external, source)
        for a, b, external, source in db.execute(
            select(DrugInteractions.ingredient_a_id, DrugInteractions.ingredient_b_id,
                   DrugInteractions.external_id, DrugSources.source_name)
            .outerjoin(DrugSources, DrugSources.id == DrugInteractions.source_id)
        )
    }
    rule_rows = []
    for key, row in rules.items():
        a, b = sorted([ingredient_ids[row["ingredient_a_external_id"]], ingredient_ids[row["ingredient_b_external_id"]]])
        current = existing_rules.get((a, b))
        if current is not None and current[0] != key and current[1] not in {"SYNTHETIC_TEST_FIXTURES", "SYNTHETIC_DEV_FIXTURE"}:
            raise ValueError(f"Cặp DDI đã tồn tại từ nguồn khác: {key}")
        rule_rows.append(dict(
            id=record_id(key), external_id=key, ingredient_a_id=a, ingredient_b_id=b,
            severity=row["severity"], severity_raw=row["severity_raw"], description=row["description"],
            mechanism=row["mechanism"] or None, recommendation=row["recommendation"] or None,
            evidence_locator=row["evidence_locator"], source_id=source_ids[row["source_id"]],
        ))
    _upsert(db, DrugInteractions, rule_rows, ["ingredient_a_id", "ingredient_b_id"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--manifest-sha256", default=PUBLISHED_MANIFEST_SHA256)
    parser.add_argument("--apply", action="store_true", help="Ghi vào database đã chạy migration")
    args = parser.parse_args()
    release = load_release(args.directory, args.manifest_sha256)
    version, sources, ingredients, drugs, mappings, rules = release
    print(f"{version}: {len(sources)} sources, {len(drugs)} drugs, {len(ingredients)} ingredients, "
          f"{len(mappings)} mappings, {len(rules)} active DDI pairs.")
    if args.apply:
        with Session(engine, autoflush=False) as db, db.begin():
            import_release(db, release)
        print("Import complete.")
    else:
        print("Release verified.")


if __name__ == "__main__":
    main()
