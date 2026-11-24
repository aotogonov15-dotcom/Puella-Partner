"""Actual normal CLI/manual GUI through guarded fresh processes."""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest


def run_probe(tmp_path,scenario,*,qt_platform="offscreen"):
    root=Path(__file__).resolve().parents[1]
    target=tmp_path/"normal-data"
    environment={
        "SYSTEMROOT":"C:/Windows","WINDIR":"C:/Windows","PATH":"C:/Windows/System32",
        "TEMP":str(tmp_path),"TMP":str(tmp_path),"PYTHONPATH":str(root),
        "PYTHONIOENCODING":"utf-8","QT_QPA_PLATFORM":qt_platform,
        "OPENAI_API_KEY":"synthetic-environment-secret",
        "OPENAI_CUSTOM_HEADERS":"Authorization: synthetic-environment-secret",
        "HTTP_PROXY":"http://synthetic.invalid:9999","HTTPS_PROXY":"http://synthetic.invalid:9999",
        "SSLKEYLOGFILE":str(tmp_path/"forbidden.keylog"),"SSL_CERT_FILE":"synthetic-forbidden-ca",
        "PUELLA_ENABLE_LIVE":"1","PUELLA_NORMAL_LIVE":"1","PUELLA_S5_LIVE":"1",
    }
    process=subprocess.run([sys.executable,"-B",str(root/"tests/normal_exec_probe.py"),scenario,str(target)],
        cwd=root,env=environment,capture_output=True,text=True,encoding="utf-8",timeout=25)
    assert process.returncode==0,process.stdout+process.stderr
    proof=json.loads(process.stdout.strip())
    assert proof["pass"] is True
    for field in ("environment_lookups","network_attempts","credential_file_reads",
                  "registry_attempts","forbidden_imports"):
        assert proof[field]==0
    assert not (tmp_path/"forbidden.keylog").exists()
    assert "synthetic-private" not in process.stdout+process.stderr
    return proof


@pytest.mark.parametrize("scenario",["invalid-key","invalid-mode","invalid-limit"])
def test_closed_and_invalid_cli_never_reads_key_or_creates_store(tmp_path,scenario):
    proof=run_probe(tmp_path,scenario)
    assert proof["exit_code"]==2
    assert not (tmp_path/"normal-data").exists()


@pytest.mark.parametrize("mode",["fake","http"])
def test_manual_character_multi_turn_gui_persists_and_restarts(tmp_path,mode):
    first=run_probe(tmp_path,"normal-"+mode)
    assert first["normal_exit"] and first["turn_count"]==4
    assert first["request_history_counts"]==[0,1,2,0] and first["persona_matches"]
    assert run_probe(tmp_path,"existing-create")["preserved_existing_data"]
    resumed=run_probe(tmp_path,"restart-"+mode)
    assert resumed["normal_exit"] and resumed["turn_count"]==5
    assert resumed["request_history_counts"]==[3]


@pytest.mark.skipif(os.name != "nt", reason="Windows registered WAV custody")
def test_daily_registered_voice_in_normal_gui_across_process_restart(tmp_path):
    first = run_probe(tmp_path, "registered-voice")
    assert first["normal_exit"] and first["audio_released"]
    assert first["synthetic_posts"] == 4 and first["playbacks"] == 3
    resumed = run_probe(tmp_path, "restart-registered-voice")
    assert resumed["normal_exit"] and resumed["audio_released"]
    assert resumed["synthetic_posts"] == 1 and resumed["playbacks"] == 1


@pytest.mark.skipif(os.name != "nt", reason="Windows registered WAV custody")
@pytest.mark.parametrize("scenario", ["daily-voice", "daily-runtime"])
def test_normal_daily_voice_resumes_usage_and_recovers_output_across_process_restart(tmp_path, scenario):
    first = run_probe(tmp_path, scenario)
    assert first["normal_exit"] and (first["synthetic_posts"], first["playbacks"]) == (2, 1)
    resumed = run_probe(tmp_path, f"restart-{scenario}")
    assert resumed["normal_exit"] and resumed["startup_resume"] and resumed["registered_voice_available"]
    assert (resumed["synthetic_posts"], resumed["playbacks"]) == (3, 2)
    assert resumed["main_id"] == first["main_id"] and resumed["reference_sha256"] == first["reference_sha256"]
    assert first["pid"] != resumed["pid"]
    assert (first["installed_workers"], resumed["installed_workers"]) == ((1, 2) if scenario == "daily-runtime" else (0, 0))
    assert resumed["installed_profile_sha256"] == first["installed_profile_sha256"]
    assert (first["installed_profile_sha256"] is not None) == (scenario == "daily-runtime")
    assert len(first["usage_hashes"]) == 2 and len(resumed["usage_hashes"]) == 5
    assert first["usage_hashes"].items() <= resumed["usage_hashes"].items()
    refused = ("absent", "unbound", "other-id", "other-root", "case-alias") if scenario == "daily-voice" else ("runtime-overlap",)
    for case in refused:
        unopened = run_probe(tmp_path, f"restart-daily-voice-{case}")
        assert unopened["normal_exit"] and unopened["startup_resume"] and not unopened["registered_voice_available"]
        assert unopened["synthetic_posts"] == unopened["playbacks"] == 0
        assert unopened["main_id"] == resumed["main_id"]
        assert unopened["usage_hashes"] == resumed["usage_hashes"]
        assert unopened["reference_sha256"] == resumed["reference_sha256"]


@pytest.mark.parametrize("scenario",["stop","switch-stop","resume"])
def test_stop_switch_and_synthetic_resume_do_not_save_partial_or_replay(tmp_path,scenario):
    proof=run_probe(tmp_path,scenario)
    assert proof["synthetic_cancel"] and proof["normal_exit"]
    assert proof["statuses"][:2]==["SUCCEEDED","CANCELLED"]


def test_unknown_directory_is_not_adopted_or_overwritten(tmp_path):
    target=tmp_path/"normal-data"
    target.mkdir()
    (target/"keep.txt").write_text("synthetic-unrelated-data")
    assert run_probe(tmp_path,"unknown-store")["preserved_existing_data"]
    assert (target/"keep.txt").read_text()=="synthetic-unrelated-data"
