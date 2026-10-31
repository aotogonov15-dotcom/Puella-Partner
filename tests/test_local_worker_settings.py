"""Strict synthetic Worker field checks; no upstream imports or real assets."""
import copy
import json
from pathlib import Path
import runpy

import pytest

from app.services.irodori_worker_settings import normalize_payload, normalize_settings
from app.services.tts_native_transport import NativeTtsProcess
from app.services.tts_service import VoiceReferenceSnapshot
from test_tts_service import service_factory, wait_until, make_real_character_manager
from test_personal_local_tts import local_launch, activate, generate
from app.models.character_session import CharacterSessionState

PEER = runpy.run_path(str(Path(__file__).parent/'fixtures/irodori_settings_contract.py'))


def strict_fixture(root, maximum, *, evict=False, voice=None):
    (root/'.irodori-settings-contract-v1.json').write_text(
        json.dumps(dict(evict_after_generate=evict)), encoding='utf-8')
    if voice is not None:
        value = json.loads(voice.read_text(encoding='utf-8'))
        value['neutral']['preprocessing'] = dict(max_ref_seconds=maximum)
        voice.write_text(json.dumps(value), encoding='utf-8')


def recording_wire(monkeypatch):
    frames = []
    original = NativeTtsProcess.write
    def write(process, data):
        frames.append(json.loads(data))
        return original(process, data)
    monkeypatch.setattr(NativeTtsProcess, 'write', write)
    return frames


@pytest.mark.parametrize('maximum', [None, 0.0, 4.5, -1.0])
def test_wire_only_normalization_and_worker_cache_semantics(maximum):
    settings = dict(max_ref_seconds=maximum, seed=-1)
    reference = dict(files=['synthetic.wav'], preprocessing=dict(max_ref_seconds=maximum))
    raw_prepare = dict(type='prepare_voice', id='p', reference=reference)
    raw_generate = dict(type='generate', id='g', settings=settings, reference=reference)
    before = copy.deepcopy((raw_prepare, raw_generate))
    prepare = normalize_payload(raw_prepare)
    generation = normalize_payload(raw_generate)
    assert (raw_prepare, raw_generate) == before
    assert 'settings' not in prepare
    assert prepare['reference'] == generation['reference']
    assert generation['settings']['max_ref_seconds'] == (0.0 if maximum is None else maximum)
    PEER['validate'](prepare); PEER['validate'](generation)
    assert PEER['revision'](b'synthetic', prepare['reference']) == PEER['revision'](b'synthetic', reference)


def test_synthetic_worker_rejects_original_generate_null():
    reference = dict(files=['synthetic.wav'], preprocessing=dict(max_ref_seconds=None))
    PEER['validate'](dict(id='p', type='prepare_voice', reference=reference))
    with pytest.raises(PEER['Refused']) as error:
        PEER['validate'](dict(id='g', type='generate', reference=reference, settings=dict(max_ref_seconds=None)))
    assert error.value.code == 'invalid_settings'


@pytest.mark.parametrize('bad', [dict(unknown=1), dict(seed=True), dict(num_steps=1.0),
    dict(max_ref_seconds=True), dict(max_ref_seconds='0'), dict(max_ref_seconds=float('nan')),
    dict(cfg_scale_text=float('inf')), dict(ref_ensure_max=1), dict(ref_normalize_db=[]),
    dict(duration_scale=0), dict(num_candidates=0), dict(decode_mode='unknown'),
    dict(cfg_guidance_mode='unknown'), []])
def test_invalid_settings_never_reach_worker(qapp, service_factory, tmp_path, monkeypatch, bad):
    launch = local_launch(tmp_path)
    service = service_factory(**launch.tts_options())
    frames = recording_wire(monkeypatch)
    reference = tmp_path/'synthetic.wav';reference.write_bytes(b'synthetic')
    failures = []
    service.prepare_failed.connect(failures.append);service.generation_failed.connect(failures.append)
    service.prepare_voice(reference, bad)
    service.generate('synthetic', reference, bad)
    assert len(failures) == 2 and all(f.code == 'invalid_settings' for f in failures)
    assert not frames and service._worker_generation == 0 and not service.has_owned_wav_registry


@pytest.mark.parametrize('settings', [dict(seed=-1, num_steps=1, num_candidates=2),
    dict(ref_normalize_db=None, ref_ensure_max=True, max_ref_seconds=-3),
    dict(cfg_scale_text=-2, cfg_scale_speaker=0, duration_scale=.5),
    dict(cfg_guidance_mode=' ALTERNATING ', decode_mode=' BATCH ', t_schedule_mode='sway')])
def test_legal_field_values_are_preserved(settings):
    assert normalize_settings(settings) == settings


@pytest.mark.parametrize('maximum', [None, 0.0, 4.5])
def test_strict_worker_ready_chunks_session_switch_and_reprepare(qapp, service_factory, tmp_path, monkeypatch, maximum):
    import test_personal_local_tts as baseline
    original = baseline.make_real_character_manager
    def make_manager(service, root):
        result = original(service, root)
        for character in ('a', 'b'):
            strict_fixture(root, maximum,
                           voice=root/f'manager-voices/voice-{character}.json')
        return result
    monkeypatch.setattr(baseline, 'make_real_character_manager', make_manager)
    frames = recording_wire(monkeypatch)
    baseline.test_multiple_generation_and_new_session_reject_stale_worker(qapp, service_factory, tmp_path)
    prepares = [f for f in frames if f['type'] == 'prepare_voice']
    generations = [f for f in frames if f['type'] == 'generate']
    assert len(prepares) == 2 and len(generations) == 5
    for frame in prepares+generations:
        PEER['validate'](frame)
    for preparation in prepares:
        group = [f for f in generations if f['character_session_id'] == preparation['character_session_id']]
        assert group and all(f['reference'] == preparation['reference'] for f in group)
        assert all(f['settings']['max_ref_seconds'] == (0.0 if maximum is None else maximum) for f in group)
        assert len({f['reference_revision'] for f in group}) == 1
    handles = [f['prepared_voice_id'] for f in generations[:4]]
    assert len(set(handles)) == 1


def test_strict_worker_gui_two_chunks_two_turns_and_close(qapp, tmp_path, monkeypatch):
    from app.smoke.paths import SmokePaths
    from test_personal_local_tts import test_persistent_application_two_chunks_two_turns_and_close
    original = SmokePaths.prepare
    def prepare(paths, *args, **kwargs):
        result = original(paths, *args, **kwargs)
        strict_fixture(result.root, None)
        return result
    monkeypatch.setattr(SmokePaths, 'prepare', prepare)
    frames = recording_wire(monkeypatch)
    # Actual fixed guarded Fake child + GUI/Session/Speech/Store/WAV/AppClose.
    test_persistent_application_two_chunks_two_turns_and_close(qapp, tmp_path)
    prepares = [f for f in frames if f['type'] == 'prepare_voice']
    generations = [f for f in frames if f['type'] == 'generate']
    assert len(prepares) == 1 and len(generations) >= 4
    for frame in prepares+generations:PEER['validate'](frame)
    assert all(f['reference'] == prepares[0]['reference'] for f in generations)
    revisions = {f['reference_revision'] for f in generations}
    assert len(revisions) == 1
    handles = [f['prepared_voice_id'] for f in generations]
    assert len(set(handles)) == 1


def active(qapp, service, tmp_path, *, evict=False):
    manager, profiles = make_real_character_manager(service, tmp_path)
    strict_fixture(tmp_path, None, evict=evict, voice=tmp_path/'manager-voices/voice-a.json')
    data = activate(service, tmp_path, manager=manager, profiles=profiles)
    wait_until(qapp, lambda: data[-1].state != CharacterSessionState.INITIALIZING, timeout=15)
    assert data[-1].state == CharacterSessionState.ACTIVE, data[-1].failure
    assert data[2].commit(data[3]).outcome.value == 'committed'
    return data


def test_real_child_field_refusal_if_wire_normalization_is_bypassed(qapp, service_factory, tmp_path, monkeypatch):
    service = service_factory(**local_launch(tmp_path).tts_options())
    data = active(qapp, service, tmp_path)
    failures = [];service.generation_failed.connect(failures.append)
    original = NativeTtsProcess.write
    def corrupt(process, raw):
        frame = json.loads(raw)
        if frame['type'] == 'generate':frame['settings']['max_ref_seconds'] = None
        return original(process, (json.dumps(frame)+'\n').encode())
    monkeypatch.setattr(NativeTtsProcess, 'write', corrupt)
    generate(service, data[-1], data[3], 'synthetic', 'original-null')
    wait_until(qapp, lambda: bool(failures), timeout=15)
    assert failures[-1].code == 'invalid_settings'


@pytest.mark.parametrize('mutation', [dict(unexpected_late_key=1), dict(max_ref_seconds=2.0)])
def test_late_mutation_is_rejected_and_raw_snapshot_kept(qapp, service_factory, tmp_path, monkeypatch, mutation):
    service = service_factory(**local_launch(tmp_path).tts_options())
    data = active(qapp, service, tmp_path)
    session = data[-1]
    assert session.neutral_binding.reference == VoiceReferenceSnapshot.create(
        session.spec.neutral.reference_audio, session.spec.neutral.effective_settings())
    frames = recording_wire(monkeypatch)
    failures = [];service.generation_failed.connect(failures.append)
    dispatch = service._dispatch_next
    monkeypatch.setattr(service, '_dispatch_next', lambda: None)
    generate(service, session, data[3], 'synthetic', 'late-invalid')
    service._queue[0].settings.update(mutation)
    monkeypatch.setattr(service, '_dispatch_next', dispatch)
    dispatch()
    wait_until(qapp, lambda: bool(failures), timeout=15)
    assert failures[-1].code == 'invalid_settings'
    assert not [f for f in frames if f['type'] == 'generate']
    assert service.close_owned_wav_registry()  # Failed accepted reservation was settled.


def test_cache_replacement_closes_old_source_and_fresh_session_reprepares(qapp, service_factory, tmp_path):
    service = service_factory(**local_launch(tmp_path).tts_options())
    manager, profiles, coordinator, activation, session = active(qapp, service, tmp_path, evict=True)
    old_binding = session.neutral_binding
    resources = service._current_worker.process.resources
    results, rejected = [], []
    service.generation_succeeded.connect(results.append)
    service.generation_failed.connect(rejected.append)
    service.generation_cancelled.connect(rejected.append)
    for n in range(4):
        generate(service, session, activation, f'synthetic {n}', f'cache-{n}')
    wait_until(qapp, lambda: len(results)+len(rejected) == 4, timeout=15)
    assert len(results) == 2 and len(rejected) == 2
    assert results[0].reference_revision == results[1].reference_revision == old_binding.reference_revision
    assert results[0].prepared_voice_id != results[1].prepared_voice_id
    assert not service.is_prepared_voice_binding_current(old_binding)
    for result in results:
        assert service.discard_generated_output(result.request_id, reservation_key=result.reservation_key)
    manager.close_current('character_switch')
    wait_until(qapp, lambda: session.state == CharacterSessionState.CLOSED, timeout=15)
    assert resources.observe()[0].complete
    data = activate(service, tmp_path, manager=manager, profiles=profiles)
    fresh = data[-1]
    wait_until(qapp, lambda: fresh.state != CharacterSessionState.INITIALIZING, timeout=15)
    assert fresh.state == CharacterSessionState.ACTIVE, fresh.failure
    assert data[2].commit(data[3]).outcome.value == 'committed'
    # Legacy Fake deliberately repeats runtime_generation; worker generation
    # must still distinguish the fresh namespace from the retired one.
    assert fresh.worker_generation > old_binding.worker_generation
    assert fresh.neutral_binding.worker_generation == fresh.worker_generation
    assert fresh.neutral_binding.reference_revision == old_binding.reference_revision
    assert fresh.neutral_binding.reference == old_binding.reference
    generate(service, fresh, data[3], 'synthetic fresh', 'fresh-cache')
    wait_until(qapp, lambda: len(results) == 3, timeout=15)
    assert service.discard_generated_output(results[-1].request_id, reservation_key=results[-1].reservation_key)
