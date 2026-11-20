"""Settings publication and accidental credential privacy."""
from dataclasses import replace
import json
import pytest
from app.normal.settings import AppSettings, Preferences, reference_price

@pytest.mark.parametrize("model",["sk-proj-synthetic-private","SK-proj-synthetic-private"])
def test_accidental_key_in_model_is_not_written(tmp_path,model):
    settings=Preferences(tmp_path)
    settings.save(settings.value)
    before=settings.path.read_bytes()
    with pytest.raises(ValueError):
        settings.save(replace(settings.value,llm=replace(settings.value.llm,model=model)))
    assert settings.path.read_bytes()==before
    assert b"synthetic-private" not in before

def test_foreign_settings_edit_is_not_overwritten(tmp_path):
    settings=Preferences(tmp_path)
    settings.save(settings.value)
    settings.path.write_text(json.dumps(replace(settings.value,max_session_requests=3).record()))
    before=settings.path.read_bytes()
    with pytest.raises(ValueError):
        settings.save(replace(settings.value,max_session_requests=8))
    assert settings.path.read_bytes()==before

def test_unknown_model_does_not_invent_unit_prices():
    value=replace(AppSettings(),llm=replace(AppSettings().llm,model="user-selected-model"))
    value.validate()
    assert reference_price(value.llm.model) is None


def test_structured_preference_defaults_off_for_old_records_and_roundtrips(tmp_path):
    path = tmp_path / "settings.json"
    record = AppSettings().record()
    assert "structured_reply" not in record
    path.write_text(json.dumps(record), encoding="utf-8")
    preferences = Preferences(tmp_path)
    assert not preferences.warning and preferences.value.structured_reply is False
    preferences.save(replace(preferences.value, structured_reply=True))
    assert Preferences(tmp_path).value.structured_reply is True
    path.write_text(json.dumps({**record, "structured_reply": 1}), encoding="utf-8")
    invalid = Preferences(tmp_path)
    assert invalid.warning == "settings_invalid_preserved" and invalid.value.structured_reply is False
