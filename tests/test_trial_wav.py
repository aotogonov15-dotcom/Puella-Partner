import struct
import pytest

from app.services.owned_wav_registry import OwnedWavRegistry, OwnershipBoundaryError, OwnedWavFact
from app.services.trial_wav import inspect_wave


def wav_bytes(data=b'\x01\x00'*32):
    return b'RIFF'+struct.pack('<I',36+len(data))+b'WAVEfmt '+struct.pack('<IHHIIHH',16,1,1,24000,48000,2,16)+b'data'+struct.pack('<I',len(data))+data


@pytest.mark.parametrize('fault', ['valid','header','truncated','empty','align','rate'])
def test_bounded_wav_headers_do_not_read_samples(fault):
    data = wav_bytes()
    if fault == 'header':data = b'bad!'+data[4:]
    if fault == 'truncated':data = data[:-1]
    if fault == 'empty':data = wav_bytes(b'')
    if fault == 'align':data = wav_bytes(b'abc')
    if fault == 'rate':data = data[:28]+b'\x00'*4+data[32:]
    reads = []
    def read(offset,size):
        reads.append((offset,size))
        assert offset+size <= 44  # The audio payload is not inspected.
        return data[offset:offset+size]
    if fault != 'valid':
        with pytest.raises(ValueError):inspect_wave(read,len(data))
    else:
        facts = inspect_wave(read,len(data))
        assert facts['frames'] == 32 and facts['sample_rate'] == 24000


def test_registry_inspects_exact_finished_output_then_deletes(tmp_path):
    registry = OwnedWavRegistry(tmp_path/'wav')
    path = registry.reserve('one')
    record = registry.get('one')
    path.write_bytes(wav_bytes())
    with pytest.raises(OwnershipBoundaryError):registry.acknowledge_ready(record.reservation_key,path,inspect=inspect_wave)
    registry.mark_writing('one')
    with pytest.raises(ValueError):registry.acknowledge_ready(record.reservation_key,tmp_path/'wrong.wav',inspect=inspect_wave)
    borrowed, facts = [], []
    def inspect(read_at,size):borrowed.append(read_at);facts.append(inspect_wave(read_at,size))
    ack = registry.acknowledge_ready(record.reservation_key,path,inspect=inspect)
    assert ack.persisted(OwnedWavFact.WRITER_FINISHED) and facts[0]['frames'] == 32
    with pytest.raises(OwnershipBoundaryError):borrowed[0](0,12)
    assert registry.request_cleanup('one') and not path.exists() and registry.close()


def test_open_writer_and_invalid_output_keep_registry_responsibility(tmp_path):
    registry = OwnedWavRegistry(tmp_path/'wav')
    path = registry.reserve('one');registry.mark_writing('one')
    with path.open('wb') as writer:
        writer.write(wav_bytes());writer.flush()
        import os
        if os.name == 'nt':
            with pytest.raises(OwnershipBoundaryError):registry.acknowledge_ready(registry.get('one').reservation_key,path,inspect=inspect_wave)
    path.write_bytes(b'bad output')
    with pytest.raises(ValueError):registry.acknowledge_ready(registry.get('one').reservation_key,path,inspect=inspect_wave)
    assert registry.get('one').writer_finished
    assert registry.request_cleanup('one') and not path.exists() and registry.close()


def test_inspection_release_unknown_cannot_become_cleanup_success(tmp_path,monkeypatch):
    registry = OwnedWavRegistry(tmp_path/'wav')
    path = registry.reserve('one');registry.mark_writing('one');path.write_bytes(wav_bytes())
    close = registry._close_owned_wav_identity_handle
    def unknown(handle):
        close(handle)  # Test knows it closed; the product sees a lost receipt.
        raise OSError('synthetic close receipt UNKNOWN')
    monkeypatch.setattr(registry,'_close_owned_wav_identity_handle',unknown)
    key = registry.get('one').reservation_key
    with pytest.raises(OwnershipBoundaryError,match='UNKNOWN'):registry.acknowledge_ready(key,path,inspect=inspect_wave)
    assert not registry.request_cleanup('one') and path.exists()
    assert key in registry.pending_responsibility_keys and not registry.close()
    monkeypatch.setattr(registry,'_close_owned_wav_identity_handle',close)
    # Fixture-only recovery of the known injected lost receipt. Never re-close
    # its HANDLE or provide a product API that resolves an UNKNOWN this way.
    registry._inspection_unknown.clear()
    registry.retry_cleanup()
    assert registry.close()
