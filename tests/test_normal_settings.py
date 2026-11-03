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
