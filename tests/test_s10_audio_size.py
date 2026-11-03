"""Model-free WAV capacity checks for real-TTS-length normal audio segments."""
import wave

import pytest

from app.normal.audio import MAX_WAV_BYTES, _inspect
from test_s8_audio import audio, no_real_io, start, wait


def write_pcm(path, frames):
    with wave.open(str(path),'wb') as output:
        output.setparams((1,2,44100,0,'NONE','not compressed'))
        while frames:
            count=min(frames,4096)
            output.writeframesraw(b'\0\0'*count)
            frames-=count


def test_five_second_pcm_is_valid_within_finite_clip_capacity(tmp_path):
    path=tmp_path/'synthetic-five-seconds.wav'
    write_pcm(path,44100*5)
    assert 262144 < path.stat().st_size <= MAX_WAV_BYTES
    assert _inspect(path)==_inspect(path)


def test_five_second_segment_reaches_player_and_releases_its_owned_file(audio):
    pipeline,synth,player=start(audio,max_clips=1)
    def generate(text,path):
        write_pcm(path,44100*5)
    synth.generate=generate
    text='「数秒の合成WAVを確認するためのセリフです。」'
    pipeline.accepted('s10-long-clip','a')
    pipeline.delta('s10-long-clip',text)
    pipeline.complete('s10-long-clip',text)
    wait(pipeline,lambda:player.active is not None)
    path=player.paths[0]
    assert 262144 < path.stat().st_size <= MAX_WAV_BYTES
    player.finish()
    wait(pipeline,lambda:not pipeline.can_stop)
    assert not path.exists()


def test_valid_wave_over_capacity_is_rejected_before_playback(tmp_path):
    path=tmp_path/'synthetic-over-limit.wav'
    write_pcm(path,MAX_WAV_BYTES//2)
    assert path.stat().st_size > MAX_WAV_BYTES
    with pytest.raises(ValueError,match='audio_artifact_invalid'):
        _inspect(path)
