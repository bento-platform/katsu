from django.db import migrations

# Stored payloads are serialized in their own language, so a role may be in English or in French.
RENAMED_ROLES = {
    "Stakeholder": "Interest Holder",
    "Partie prenante": "Détenteur d'intérêts",
}


def _rename_roles(value):
    """Recursively replaces the old role terms in any "roles" list (primary contact, authors, funders, etc.)"""
    if isinstance(value, list):
        return [_rename_roles(v) for v in value]
    if isinstance(value, dict):
        return {
            k: [RENAMED_ROLES.get(r, r) for r in v] if k == "roles" and isinstance(v, list) else _rename_roles(v)
            for k, v in value.items()
        }
    return value


def _migrate_payload(data: dict) -> dict:
    new_data = _rename_roles(data)
    if "stakeholders" in new_data:
        new_data["interest_holders"] = new_data.pop("stakeholders")
    return new_data


def rename_stakeholders(apps, _schema_editor):
    for model_name in ("Dataset", "DatasetTranslation"):
        for obj in apps.get_model("chord", model_name).objects.all().iterator():
            new_data = _migrate_payload(obj.data)
            if new_data != obj.data:
                obj.data = new_data
                obj.save(update_fields=["data"])


class Migration(migrations.Migration):
    """Renames dataset stakeholders to interest holders, following bento_lib's provenance dataset model."""

    dependencies = [
        ("chord", "0015_rename_datasetv2"),
    ]

    operations = [
        migrations.RunPython(rename_stakeholders, migrations.RunPython.noop),
    ]
