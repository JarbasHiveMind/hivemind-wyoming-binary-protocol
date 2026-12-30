"""Unit tests for WyomingBinaryProtocol with a mocked Wyoming backend.

No live Wyoming server is contacted: ``wyoming_transcribe`` / ``wyoming_synthesize``
are patched at the protocol module boundary, so these tests exercise the
plugin's buffering, dispatch, format-rejection, and error handling — not the
neural backends.
"""
import struct
from unittest.mock import MagicMock

import pytest
from hivemind_bus_client.message import HiveMessageType

import hivemind_wyoming_binary_protocol.protocol as protocol_module
from hivemind_wyoming_binary_protocol.protocol import (
    SAMPLE_RATE,
    SAMPLE_WIDTH,
    WyomingBinaryProtocol,
    pcm_to_wav,
    wav_to_pcm,
)


def _make_protocol(asr_uri="tcp://asr:10300", tts_uri="tcp://tts:10200"):
    proto = object.__new__(WyomingBinaryProtocol)
    proto.asr_uri = asr_uri
    proto.tts_uri = tts_uri
    proto.tts_voice = None
    proto.timeout = 60
    proto.lang = None
    proto._submit = lambda peer, request, reply, wait=False, speech_bytes=0: reply(request())
    proto.refused_streams = set()
    proto.buffers = {}
    proto.hm_protocol = MagicMock()
    proto.hm_protocol.clients = {}
    return proto


def _make_client(peer="sat::1", lang="en-us"):
    client = MagicMock()
    client.peer = peer
    client.sess.lang = lang
    client.sent = []
    client.send = client.sent.append
    return client


def _bus(client):
    return [m for m in client.sent if m.msg_type == HiveMessageType.BUS]


def _rejections(client):
    return [m for m in _bus(client)
            if m.payload.msg_type == "recognizer_loop:speech.recognition.unknown"]


def _loud(n_samples):
    """Signed 16-bit PCM well above the silence threshold."""
    return struct.pack(f"<{n_samples}h", *([8000] * n_samples))


def _quiet(n_samples):
    return struct.pack(f"<{n_samples}h", *([0] * n_samples))


# ── one-shot STT: transcribe request ──────────────────────────────────────

def test_transcribe_request_sends_response(monkeypatch):
    monkeypatch.setattr(protocol_module, "wyoming_transcribe",
                        lambda *a, **k: "hello world")
    proto = _make_protocol()
    client = _make_client()

    proto.handle_stt_transcribe_request(_loud(160), SAMPLE_RATE, SAMPLE_WIDTH,
                                        "en-us", client)

    replies = [m for m in _bus(client)
               if m.payload.msg_type == "recognizer_loop:transcribe.response"]
    assert len(replies) == 1
    assert replies[0].payload.data["transcriptions"][0][0] == "hello world"


def test_transcribe_request_unsupported_format_rejected(monkeypatch):
    called = []
    monkeypatch.setattr(protocol_module, "wyoming_transcribe",
                        lambda *a, **k: called.append(1) or "x")
    proto = _make_protocol()
    client = _make_client()

    proto.handle_stt_transcribe_request(_loud(160), 44100, 2, "en-us", client)

    assert not called, "unsupported audio was sent to the ASR server"
    assert _rejections(client)


# ── one-shot STT: handle request (inject utterance) ────────────────────────

def test_handle_request_injects_utterance(monkeypatch):
    monkeypatch.setattr(protocol_module, "wyoming_transcribe",
                        lambda *a, **k: "  turn on the lights  ")
    proto = _make_protocol()
    client = _make_client()

    proto.handle_stt_handle_request(_loud(160), SAMPLE_RATE, SAMPLE_WIDTH,
                                    "en-us", client)

    proto.hm_protocol.handle_inject_agent_msg.assert_called_once()
    msg = proto.hm_protocol.handle_inject_agent_msg.call_args[0][0]
    assert msg.msg_type == "recognizer_loop:utterance"
    assert msg.data["utterances"] == ["turn on the lights"]


def test_handle_request_no_transcript_surfaces_unknown(monkeypatch):
    monkeypatch.setattr(protocol_module, "wyoming_transcribe", lambda *a, **k: None)
    proto = _make_protocol()
    client = _make_client()

    proto.handle_stt_handle_request(_loud(160), SAMPLE_RATE, SAMPLE_WIDTH,
                                    "en-us", client)

    assert not proto.hm_protocol.handle_inject_agent_msg.called
    assert _rejections(client)


# ── RAW_AUDIO streaming + silence segmentation ─────────────────────────────

def test_raw_audio_buffers_until_silence_then_injects(monkeypatch):
    seen = {}
    def fake(uri, pcm, rate, width, channels, lang=None, **k):
        seen["pcm"] = pcm
        return "what time is it"
    monkeypatch.setattr(protocol_module, "wyoming_transcribe", fake)
    proto = _make_protocol()
    client = _make_client()

    # 500 ms of speech (8000 samples), not yet flushed
    proto.handle_microphone_input(_loud(8000), SAMPLE_RATE, SAMPLE_WIDTH, client)
    assert not proto.hm_protocol.handle_inject_agent_msg.called
    assert client.peer in proto.buffers

    # 900 ms of silence (> SILENCE_FLUSH_MS) triggers the flush
    proto.handle_microphone_input(_quiet(14400), SAMPLE_RATE, SAMPLE_WIDTH, client)

    proto.hm_protocol.handle_inject_agent_msg.assert_called_once()
    msg = proto.hm_protocol.handle_inject_agent_msg.call_args[0][0]
    assert msg.data["utterances"] == ["what time is it"]
    assert client.peer not in proto.buffers  # buffer cleared after flush
    # both loud and quiet frames were sent to ASR
    assert len(seen["pcm"]) == (8000 + 14400) * 2


def test_record_end_flushes_buffer(monkeypatch):
    monkeypatch.setattr(protocol_module, "wyoming_transcribe",
                        lambda *a, **k: "hello")
    proto = _make_protocol()
    client = _make_client(peer="sat::9")
    proto.hm_protocol.clients = {"sat::9": client}

    proto.handle_microphone_input(_loud(4000), SAMPLE_RATE, SAMPLE_WIDTH, client)
    assert not proto.hm_protocol.handle_inject_agent_msg.called

    from ovos_bus_client.message import Message
    proto.handle_record_end(Message("recognizer_loop:record_end",
                                    context={"source": "sat::9"}))

    proto.hm_protocol.handle_inject_agent_msg.assert_called_once()


def test_raw_audio_unsupported_format_refused_once(monkeypatch):
    monkeypatch.setattr(protocol_module, "wyoming_transcribe", lambda *a, **k: "x")
    proto = _make_protocol()
    client = _make_client()

    for _ in range(5):
        proto.handle_microphone_input(_loud(160), 8000, 2, client)

    assert len(_rejections(client)) == 1, "peer refused more than once per stream"
    assert client.peer not in proto.buffers


def test_raw_audio_oversized_stream_is_flushed(monkeypatch):
    monkeypatch.setattr(protocol_module, "wyoming_transcribe", lambda *a, **k: "big")
    proto = _make_protocol()
    client = _make_client()

    # 31 s of continuous speech exceeds the 30 s cap and is force-flushed
    proto.handle_microphone_input(_loud(SAMPLE_RATE * 31), SAMPLE_RATE,
                                  SAMPLE_WIDTH, client)

    proto.hm_protocol.handle_inject_agent_msg.assert_called_once()


# ── TTS ────────────────────────────────────────────────────────────────────

def test_speak_synth_returns_wav_binary(monkeypatch):
    from hivemind_wyoming_binary_protocol.client import WyomingAudio
    monkeypatch.setattr(protocol_module, "wyoming_synthesize",
                        lambda *a, **k: WyomingAudio(b"\x01\x02" * 100, 22050, 2, 1))
    proto = _make_protocol()
    client = _make_client()
    proto.hm_protocol.clients = {"sat::1": client}

    from ovos_bus_client.message import Message
    proto.handle_speak_synth(Message("speak:synth", {"utterance": "hi", "lang": "en-us"},
                                     context={"source": "sat::1"}))

    binaries = [m for m in client.sent if m.msg_type == HiveMessageType.BINARY]
    assert len(binaries) == 1
    assert binaries[0].payload[:4] == b"RIFF"


def test_speak_b64_returns_base64_wav(monkeypatch):
    import base64

    from hivemind_wyoming_binary_protocol.client import WyomingAudio
    monkeypatch.setattr(protocol_module, "wyoming_synthesize",
                        lambda *a, **k: WyomingAudio(b"\x03\x04" * 100, 22050, 2, 1))
    proto = _make_protocol()
    client = _make_client()
    proto.hm_protocol.clients = {"sat::1": client}

    from ovos_bus_client.message import Message
    proto.handle_speak_b64(Message("speak:b64_audio", {"utterance": "hi"},
                                   context={"source": "sat::1"}))

    replies = [m for m in _bus(client)
               if m.payload.msg_type == "speak:b64_audio.response"]
    assert len(replies) == 1
    decoded = base64.b64decode(replies[0].payload.data["audio"])
    assert decoded[:4] == b"RIFF"


def test_speak_synth_tts_failure_surfaces_error(monkeypatch):
    monkeypatch.setattr(protocol_module, "wyoming_synthesize", lambda *a, **k: None)
    proto = _make_protocol()
    client = _make_client()
    proto.hm_protocol.clients = {"sat::1": client}

    from ovos_bus_client.message import Message
    proto.handle_speak_synth(Message("speak:synth", {"utterance": "hi", "lang": "en-us"},
                                     context={"source": "sat::1"}))

    assert not [m for m in client.sent if m.msg_type == HiveMessageType.BINARY]
    errs = [m for m in _bus(client) if m.payload.msg_type == "speak:synth.error"]
    assert errs


# ── base64 STT over the bus ────────────────────────────────────────────────

def test_b64_transcribe_replies_to_satellite(monkeypatch):
    import base64
    monkeypatch.setattr(protocol_module, "wyoming_transcribe",
                        lambda *a, **k: "hello world")
    proto = _make_protocol()
    client = _make_client()
    proto.hm_protocol.clients = {"sat::1": client}

    from ovos_bus_client.message import Message
    b64 = base64.b64encode(_loud(2000)).decode()
    proto.handle_transcribe_b64(Message("recognizer_loop:b64_transcribe",
                                        {"audio": b64, "lang": "en-us"},
                                        context={"source": "sat::1"}))

    replies = [m for m in _bus(client)
               if m.payload.msg_type == "recognizer_loop:b64_transcribe.response"]
    assert len(replies) == 1
    assert replies[0].payload.data["transcriptions"][0][0] == "hello world"


# ── client.py error handling (no live server) ─────────────────────────────

def test_transcribe_helper_connection_error_returns_none():
    from hivemind_wyoming_binary_protocol.client import wyoming_transcribe
    # nothing is listening on this port; must degrade to None, not raise
    assert wyoming_transcribe("tcp://127.0.0.1:1", b"\x00\x01" * 100,
                              SAMPLE_RATE, SAMPLE_WIDTH) is None


def test_transcribe_helper_empty_audio_returns_none():
    from hivemind_wyoming_binary_protocol.client import wyoming_transcribe
    assert wyoming_transcribe("tcp://127.0.0.1:1", b"", SAMPLE_RATE, SAMPLE_WIDTH) is None


def test_synthesize_helper_connection_error_returns_none():
    from hivemind_wyoming_binary_protocol.client import wyoming_synthesize
    assert wyoming_synthesize("tcp://127.0.0.1:1", "hello") is None


# ── speech as headerless PCM and as a WAV file ────────────────────────────
def test_b64_transcribe_accepts_headerless_pcm(monkeypatch):
    import base64

    seen = []
    monkeypatch.setattr(protocol_module, "wyoming_transcribe",
                        lambda uri, pcm, *a, **k: seen.append(pcm) or "hello")
    proto = _make_protocol()

    from ovos_bus_client.message import Message
    pcm = _loud(1600)
    msg = Message("recognizer_loop:b64_transcribe",
                  {"audio": base64.b64encode(pcm).decode("utf-8"),
                   "lang": "en-us"})

    assert proto.transcribe_b64_audio(msg) == [("hello", 1.0)]
    assert seen == [pcm]


def _recorder(monkeypatch, text="hello"):
    """Substitute the ASR client and record exactly what reaches it."""
    seen = []

    def _fake(uri, pcm, *a, **k):
        seen.append(pcm)
        return text

    monkeypatch.setattr(protocol_module, "wyoming_transcribe", _fake)
    return seen


def _wav():
    """3244 bytes: a 44-byte RIFF/WAVE header in front of 3200 of samples."""
    wav = pcm_to_wav(_loud(1600), SAMPLE_RATE, SAMPLE_WIDTH, 1)
    assert wav[:4] == b"RIFF" and len(wav) == 3244
    return wav


def _level(rate, width, channels):
    """100 ms of a constant level, a quarter of full scale, as a WAV file."""
    value = 160 if width == 1 else 1 << (8 * width - 3)  # 8-bit samples are unsigned
    sample = value.to_bytes(width, "little")
    return pcm_to_wav(sample * channels * (rate // 10), rate, width, channels)


@pytest.mark.parametrize("rate", [8000, 16000, 22050, 44100, 48000, 384000])
@pytest.mark.parametrize("width", [1, 2, 3, 4])
@pytest.mark.parametrize("channels", [1, 2, 4])
def test_a_wav_file_is_converted(rate, width, channels):
    """The level of the samples stays, so a wrong width or a wrong sign shows."""
    pcm = wav_to_pcm(_level(rate, width, channels))
    samples = struct.unpack(f"<{len(pcm) // 2}h", pcm)
    assert abs(len(samples) - 1600) <= 2
    # the converter starts from silence, so the first samples rise to the level
    assert all(abs(sample - 8192) <= 2 for sample in samples[10:])


def test_the_header_of_a_wav_file_wins_over_the_stated_format(monkeypatch):
    calls = []
    monkeypatch.setattr(protocol_module, "wyoming_transcribe",
                        lambda uri, *a, **k: calls.append(a) or "hello")
    assert _make_protocol().transcribe(_wav(), 44100, 4, "en-us") == "hello"
    assert calls == [(_loud(1600), SAMPLE_RATE, SAMPLE_WIDTH, 1, "en-us")]


def _chunks(data, size):
    return [data[start:start + size] for start in range(0, len(data), size)]


@pytest.mark.parametrize("frames, stated_rate, size", [
    pytest.param([_wav()] * 3, SAMPLE_RATE, 9600, id="each frame is a file"),
    pytest.param([_level(48000, 2, 2)] * 3, 48000, 9600, id="each frame is a 48 kHz stereo file"),
    pytest.param([_wav(), _loud(1600)], SAMPLE_RATE, 6400, id="a file, then samples"),
    pytest.param(_chunks(_wav(), 1000), SAMPLE_RATE, 3200, id="one file in parts"),
])
def test_wav_files_in_the_microphone_stream(monkeypatch, frames, stated_rate, size):
    """No speech is lost, and no header is in the audio."""
    from ovos_bus_client.message import Message

    seen = _recorder(monkeypatch)
    proto = _make_protocol()
    client = _make_client(peer="sat::9")
    proto.hm_protocol.clients = {"sat::9": client}

    for frame in frames:
        proto.handle_microphone_input(frame, stated_rate, SAMPLE_WIDTH, client)
    proto.handle_record_end(Message("recognizer_loop:record_end",
                                    context={"source": "sat::9"}))

    assert [len(pcm) for pcm in seen] == [size]
    assert b"RIFF" not in seen[0]
    proto.hm_protocol.handle_inject_agent_msg.assert_called_once()


def test_a_wav_file_that_is_cut_off_keeps_its_whole_frames(monkeypatch):
    seen = _recorder(monkeypatch)
    assert _make_protocol().transcribe(_wav()[:-101], SAMPLE_RATE, SAMPLE_WIDTH, "en-us") == "hello"
    assert seen == [_loud(1549)]


def test_a_wav_file_of_unknown_length_is_read(monkeypatch):
    """A program that writes to a pipe states the largest size in both fields."""
    seen = _recorder(monkeypatch)
    wav = bytearray(_wav())
    struct.pack_into("<I", wav, 4, 0xFFFFFFFF)
    struct.pack_into("<I", wav, 40, 0xFFFFFFFF)
    assert _make_protocol().transcribe(bytes(wav), SAMPLE_RATE, SAMPLE_WIDTH, "en-us") == "hello"
    assert seen == [_loud(1600)]


def _with_header_field(offset, fmt, value):
    wav = bytearray(_wav())
    struct.pack_into(fmt, wav, offset, value)
    return bytes(wav)


@pytest.mark.parametrize("wav", [
    pytest.param(_with_header_field(24, "<I", 7999), id="7999 Hz"),
    pytest.param(_with_header_field(24, "<I", 0xFFFFFFFF), id="4 GHz"),
    pytest.param(_with_header_field(22, "<H", 0), id="no channel"),
    pytest.param(_with_header_field(34, "<H", 64), id="64 bits"),
    pytest.param(_with_header_field(20, "<H", 3), id="float"),
    pytest.param(_with_header_field(20, "<H", 7), id="mu-law"),
    pytest.param(_wav()[:20], id="header only in part"),
    pytest.param(_wav()[:36] + b"LIST" + b"\xff\xff\x00\x00" + _wav()[36:], id="wrong chunk size"),
])
def test_a_wav_file_that_is_not_readable_is_refused(monkeypatch, wav):
    seen = _recorder(monkeypatch)
    proto = _make_protocol()
    client = _make_client()
    proto.handle_stt_transcribe_request(wav, SAMPLE_RATE, SAMPLE_WIDTH, "en-us", client)
    assert seen == []
    assert [m.payload.data for m in _bus(client)] == [
        {"transcriptions": [], "lang": "en-us", "error": "stt_failed"}]


def test_headerless_samples_reach_the_asr_unchanged(monkeypatch):
    from ovos_bus_client.message import Message

    pcm = _loud(1600)
    assert len(pcm) == 3200

    seen = _recorder(monkeypatch)
    proto = _make_protocol()
    client = _make_client()
    proto.handle_stt_transcribe_request(pcm, SAMPLE_RATE, SAMPLE_WIDTH,
                                        "en-us", client)

    seen2 = _recorder(monkeypatch)
    proto2 = _make_protocol()
    client2 = _make_client()
    proto2.handle_stt_handle_request(pcm, SAMPLE_RATE, SAMPLE_WIDTH,
                                     "en-us", client2)

    seen3 = _recorder(monkeypatch)
    proto3 = _make_protocol()
    client3 = _make_client(peer="sat::9")
    proto3.hm_protocol.clients = {"sat::9": client3}
    proto3.handle_microphone_input(pcm, SAMPLE_RATE, SAMPLE_WIDTH, client3)
    proto3.handle_record_end(Message("recognizer_loop:record_end",
                                     context={"source": "sat::9"}))

    assert seen == [pcm]
    assert seen2 == [pcm]
    assert seen3 == [pcm]
    proto2.hm_protocol.handle_inject_agent_msg.assert_called_once()
    proto3.hm_protocol.handle_inject_agent_msg.assert_called_once()


def test_the_other_containers_are_refused(monkeypatch):
    """The plugin has no decoder for these, and their bytes are not samples."""
    samples = _loud(1000)
    containers = {
        "RIFF/AVI": b"RIFF" + b"\x00" * 4 + b"AVI " + samples,
        "RF64": b"RF64" + b"\xff" * 4 + b"WAVE" + samples,
        "Ogg": b"OggS" + b"\x00" * 8 + samples,
        "FLAC": b"fLaC" + b"\x00" * 8 + samples,
        "MP3 with an ID3 tag": b"ID3" + b"\x04\x00\x00" + samples,
    }
    for label, payload in containers.items():
        seen = _recorder(monkeypatch)
        proto = _make_protocol()
        client = _make_client()
        proto.handle_stt_transcribe_request(payload, SAMPLE_RATE,
                                            SAMPLE_WIDTH, "en-us", client)
        assert seen == [], f"{label} reached the ASR server"


@pytest.mark.parametrize("stated_rate", [SAMPLE_RATE, 48000])
def test_a_wav_file_that_is_not_readable_is_not_in_the_microphone_stream(monkeypatch, stated_rate):
    seen = _recorder(monkeypatch)
    proto = _make_protocol()
    client = _make_client()
    proto.handle_microphone_input(_loud(1600), SAMPLE_RATE, SAMPLE_WIDTH, client)
    for _ in range(3):
        proto.handle_microphone_input(_with_header_field(20, "<H", 3), stated_rate, SAMPLE_WIDTH, client)
    assert [m.payload.data["error"] for m in _rejections(client)] == ["unsupported_audio_format"]
    proto._flush_stream(client)
    assert seen == [_loud(1600)]


def test_only_a_wav_file_goes_past_the_check_of_the_stated_rate(monkeypatch):
    seen = _recorder(monkeypatch)
    proto = _make_protocol()
    client = _make_client()
    proto.handle_stt_transcribe_request(b"OggS" + _loud(1000), 48000, SAMPLE_WIDTH, "en-us", client)
    assert seen == []
    assert _rejections(client)[0].payload.data["error"] == "unsupported_audio_format"


def test_a_short_payload_is_not_a_container(monkeypatch):
    """Eleven bytes can not hold a RIFF header."""
    seen = _recorder(monkeypatch)
    proto = _make_protocol()
    client = _make_client()
    for n in (4, 8, 11):
        proto.handle_stt_transcribe_request(_wav()[:n], SAMPLE_RATE,
                                            SAMPLE_WIDTH, "en-us", client)
    assert [len(p) for p in seen] == [4, 8, 11]
