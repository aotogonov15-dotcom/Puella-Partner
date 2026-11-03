"""Explicit-root character catalogue; synthetic data only."""
from dataclasses import replace
import json
from pathlib import Path

import pytest

from app.normal.catalog import Catalog, CatalogError
from app.models.character_profile import CharacterProfile, PROFILE_TEXT_FIELDS


def profile(cid="new-character"):
    return CharacterProfile(cid, "合成の名前", "わたし", ["穏やか"], ["自然に話す"],
                            "対話相手", ["丁寧に答える"], detailed_prompt="原文\r\n  空白\n日本語🌸")


def test_defaults_require_no_directory_creation_and_have_stable_ids(tmp_path):
    root=tmp_path/"characters"
    catalog=Catalog(root)
    assert not root.exists()
    assert {p.character_id for p in catalog.profiles}=={"s1-akari","s1-hikari"}
    assert catalog.errors==()
    assert all(len(c)==3 and c[1] and c[2] for c in catalog.characters)


def test_profile_save_and_restart_preserve_text_and_build_instructions(tmp_path):
    root=tmp_path/"characters"
    catalog=Catalog(root)
    original=profile()
    saved=catalog.save(original)
    restarted=Catalog(root)
    assert saved==original and restarted.get(original.character_id)==original
    assert original.detailed_prompt in restarted.get(original.character_id).build_instructions()
    assert catalog.errors==() and restarted.errors==()


def test_returned_lists_are_detached_snapshots(tmp_path):
    catalog=Catalog(tmp_path/"characters")
    first=catalog.profiles[0]
    cid=first.character_id
    first.personality.append("外部から変更")
    assert "外部から変更" not in catalog.get(cid).personality
    second=catalog.get(cid)
    second.response_rules.clear()
    assert catalog.get(cid).response_rules


def test_input_profile_mutations_after_save_do_not_change_catalog(tmp_path):
    catalog=Catalog(tmp_path/"characters")
    original=profile()
    catalog.save(original)
    original.personality.append("変更")
    assert "変更" not in catalog.get(original.character_id).personality


def test_bad_known_profile_disables_only_that_character_and_never_falls_back(tmp_path):
    root=tmp_path/"characters"
    root.mkdir()
    bad=root/"s1-akari.json"
    bad.write_text("{invalid",encoding="utf-8")
    catalog=Catalog(root)
    assert [p.character_id for p in catalog.profiles]==["s1-hikari"]
    assert "s1-akari" in catalog.unavailable_ids
    with pytest.raises(CatalogError,match="profile_unavailable"):
        catalog.get("s1-akari")
    with pytest.raises(CatalogError,match="profile_unavailable"):
        catalog.save(profile("s1-akari"))
    assert bad.read_text()=="{invalid"


def test_mismatched_filename_disables_both_claim_and_path_without_fallback(tmp_path):
    root=tmp_path/"characters"
    root.mkdir()
    (root/"other.json").write_text(json.dumps(profile("s1-akari").to_persistent_dict()),encoding="utf-8")
    catalog=Catalog(root)
    assert "s1-akari" in catalog.unavailable_ids and "other" in catalog.unavailable_ids
    assert [p.character_id for p in catalog.profiles]==["s1-hikari"]


def test_external_change_is_conflict_and_never_overwritten(tmp_path):
    catalog=Catalog(tmp_path/"characters")
    value=profile()
    catalog.save(value)
    path=catalog.root/(value.character_id+".json")
    changed=value.to_persistent_dict();changed["display_name"]="別の編集"
    external=json.dumps(changed,ensure_ascii=False).encode()
    path.write_bytes(external)
    with pytest.raises(CatalogError,match="save_conflict"):
        catalog.save(replace(value,display_name="こちらの編集"))
    assert path.read_bytes()==external
    with pytest.raises(CatalogError):
        catalog.get(value.character_id)
    catalog.reload()
    assert catalog.get(value.character_id).display_name=="別の編集"


@pytest.mark.parametrize("cid",["../escape","a/b","a\\b",".","..","C:secret","CON","com1","x.","","a"*129,"bad\x00id"])
def test_unsafe_internal_id_is_rejected_without_any_file(tmp_path,cid):
    root=tmp_path/"characters"
    catalog=Catalog(root)
    with pytest.raises(CatalogError,match="profile_invalid"):
        catalog.save(profile(cid))
    assert not root.exists()


def test_unknown_json_keys_are_preserved_and_optional_fields_can_be_cleared(tmp_path):
    root=tmp_path/"characters";root.mkdir()
    value=profile()
    data=value.to_persistent_dict();data["future_property"]={"retained":True}
    (root/(value.character_id+".json")).write_text(json.dumps(data),encoding="utf-8")
    catalog=Catalog(root)
    catalog.save(replace(catalog.get(value.character_id),detailed_prompt=""))
    saved=json.loads((root/(value.character_id+".json")).read_text(encoding="utf-8"))
    assert saved["future_property"]=={"retained":True}
    assert "detailed_prompt" not in saved


def test_namespace_file_failure_does_not_create_fallback_catalog(tmp_path):
    root=tmp_path/"characters";root.write_text("file")
    catalog=Catalog(root)
    assert catalog.profiles==() and catalog.errors==("character_namespace_unavailable",)
    with pytest.raises(CatalogError,match="namespace_unavailable"):
        catalog.save(profile())
    assert root.read_text()=="file"


def test_post_publication_failure_remains_unknown_until_explicit_reload(tmp_path,monkeypatch):
    import app.normal.catalog as module
    catalog=Catalog(tmp_path/"characters")
    value=profile();catalog.save(value)
    real=module.os.replace
    def replace_then_fail(source,target):
        real(source,target)
        raise OSError("synthetic-private-error")
    monkeypatch.setattr(module.os,"replace",replace_then_fail)
    with pytest.raises(CatalogError,match="save_unknown") as error:
        catalog.save(replace(value,display_name="保存済みか不明"))
    assert "synthetic-private" not in str(error.value)
    with pytest.raises(CatalogError):
        catalog.get(value.character_id)
    catalog.reload()
    assert catalog.get(value.character_id).display_name=="保存済みか不明"


def test_pre_publication_failure_keeps_original_usable(tmp_path,monkeypatch):
    import app.normal.catalog as module
    catalog=Catalog(tmp_path/"characters")
    value=profile();catalog.save(value)
    original=(catalog.root/(value.character_id+".json")).read_bytes()
    def fail(*args,**kwargs):
        raise OSError("synthetic-private-error")
    monkeypatch.setattr(module.os,"fsync",fail)
    with pytest.raises(CatalogError,match="save_failed"):
        catalog.save(replace(value,display_name="変更"))
    assert catalog.get(value.character_id)==value
    assert (catalog.root/(value.character_id+".json")).read_bytes()==original


def test_duplicate_json_key_is_invalid_for_that_id_only(tmp_path):
    root=tmp_path/"characters";root.mkdir()
    (root/"s1-akari.json").write_text('{"character_id":"s1-akari","character_id":"s1-akari"}')
    catalog=Catalog(root)
    assert [p.character_id for p in catalog.profiles]==["s1-hikari"]


def test_case_collision_cannot_shadow_known_profile(tmp_path):
    catalog=Catalog(tmp_path/"characters")
    with pytest.raises(CatalogError,match="profile_invalid"):
        catalog.save(profile("S1-AKARI"))


def test_all_long_text_fields_are_supported_without_newline_normalization(tmp_path):
    data={key:("項目 "+key+"\r\n\n  \u00a0🌸"*1000) for key in PROFILE_TEXT_FIELDS}
    value=replace(profile(),**data)
    catalog=Catalog(tmp_path/"characters");catalog.save(value)
    restored=Catalog(catalog.root).get(value.character_id)
    assert all(getattr(restored,key)==text for key,text in data.items())



def test_other_catalog_lock_prevents_write(tmp_path):
    from PySide6.QtCore import QLockFile
    root=tmp_path/"characters";root.mkdir()
    catalog=Catalog(root)
    lock=QLockFile(str(root/".catalog.lock"));lock.setStaleLockTime(0)
    assert lock.tryLock(0)
    try:
        with pytest.raises(CatalogError,match="save_conflict"):
            catalog.save(profile())
        assert not (root/"new-character.json").exists()
    finally:
        lock.unlock()


def test_newly_unreadable_target_disables_known_id_without_overwrite(tmp_path,monkeypatch):
    import app.normal.catalog as module
    root=tmp_path/"characters";root.mkdir()
    catalog=Catalog(root)
    original=catalog.get("s1-akari")
    path=root/"s1-akari.json"
    path.write_text("synthetic-private-invalid",encoding="utf-8")
    real=module._read
    def denied(candidate):
        if candidate==path:
            raise PermissionError("synthetic-private-error")
        return real(candidate)
    monkeypatch.setattr(module,"_read",denied)
    with pytest.raises(CatalogError,match="profile_unavailable"):
        catalog.save(original)
    with pytest.raises(CatalogError,match="profile_unavailable"):
        catalog.get(original.character_id)
    assert path.read_text()=="synthetic-private-invalid"
