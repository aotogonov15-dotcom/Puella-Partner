"""50k exact GUI profile→store→normal AppClose→distinct PID→Fake provider."""
from test_character_editing_exec import probe


def test_long_profile_main_sub_and_normal_paths_across_distinct_pids(tmp_path):
    facts = []
    for kind in ("persistent", "legacy"):
        root = tmp_path / kind
        created = probe("long_"+kind+"_create", root)
        resumed = probe("long_"+kind+"_resume", root)
        assert created["long_instructions_exact"] and resumed["long_instructions_exact"]
        if kind == "persistent":
            assert (created["main"],created["sub"]) == (resumed["main"],resumed["sub"])
            assert resumed["history_separated"]
        else:
            assert created["legacy_no_db"] and resumed["legacy_no_db"]
        facts.extend((created,resumed))
    assert len({f["pid"] for f in facts})==4
