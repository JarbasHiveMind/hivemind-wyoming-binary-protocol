"""A satellite gets one answer when an OVOS service shares the agent bus (HiveMind-core#513).

A real hivemind-core runs in process. ``mesh`` also puts a service on the agent
bus that answers the same requests, as ovos-dinkum-listener and ovos-audio do.
"""
import base64
import threading
import time
from unittest import mock

import pytest
from hivescope.node import MasterNode, SatelliteNode
from ovos_bus_client.message import Message

import hivemind_wyoming_binary_protocol.protocol as protocol_module
from hivemind_wyoming_binary_protocol.client import WyomingAudio
from hivemind_wyoming_binary_protocol.protocol import WyomingBinaryProtocol

AUDIO = {"audio": base64.b64encode(b"\x40\x1f" * 1600).decode(), "lang": "en-US"}
SPEAK = {"utterance": "hi", "lang": "en-US"}
UNKNOWN = "recognizer_loop:speech.recognition.unknown"
UTTERANCE = "recognizer_loop:utterance"
STT_ANSWER = "recognizer_loop:b64_transcribe.response"
TTS_ANSWER = "speak:b64_audio.response"
SPEC_ANSWERS = ["ovos.audio.speech", "ovos.mic.listen"]
SERVERS = {"asr_uri": "tcp://asr:10300", "tts_uri": "tcp://tts:10200"}


class Mesh:
    def __init__(self, servers):
        self.master = MasterNode.create("M0")
        self.bus = self.master.agent_protocol.bus
        self.plugin = WyomingBinaryProtocol(
            config=servers,
            hm_protocol=self.master.hm_protocol,
            agent_protocol=self.master.agent_protocol)
        self.master.hm_protocol.binary_data_protocol = self.plugin
        self.bus.on("recognizer_loop:b64_transcribe", lambda m: self.bus.emit(
            m.reply(STT_ANSWER, {"transcriptions": [("from ovos", 1.0)]})))
        self.bus.on("recognizer_loop:b64_audio", lambda m: self.bus.emit(
            m.forward(UTTERANCE, {"utterances": ["from ovos"]})))
        self.bus.on("speak:b64_audio", lambda m: self.bus.emit(
            m.reply(TTS_ANSWER, {"audio": "from ovos"})))
        self.satellite = SatelliteNode.create("kitchen")
        self.satellite.connect(self.master, allowed_types=[
            "recognizer_loop:b64_transcribe", "recognizer_loop:b64_audio",
            "speak:b64_audio", "ovos.utterance.speak.b64", "speak:synth"])

    def listen(self, *types):
        heard = []
        for msg_type in types:
            self.satellite.internal_bus.on(msg_type, heard.append)
        return heard

    def received(self, *types):
        """The messages on the wire: the bus of a satellite gives them the other name too."""
        return [r.payload for r in self.satellite.recorder.snapshot()
                if r.direction == "in" and r.msg_type == "bus" and r.payload["type"] in types]

    def utterances(self):
        return [m.data["utterances"] for m in self.master.agent_protocol.injected
                if m.msg_type == UTTERANCE]

    def finish(self):
        """Wait until the plugin ran every request, so a second answer is not missed."""
        done = []
        for size in (0, 1):  # the STT thread and the speech thread
            self.plugin._submit(self.satellite.peer, lambda: None, done.append, speech_bytes=size)
        wait_for(lambda: len(done) == 2)


def wait_for(condition, timeout=20):
    deadline = time.monotonic() + timeout
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert condition()


@pytest.fixture
def mesh(request, monkeypatch):
    monkeypatch.setattr(protocol_module, "wyoming_transcribe", lambda *a, **k: "from wyoming")
    monkeypatch.setattr(protocol_module, "wyoming_synthesize",
                        lambda *a, **k: WyomingAudio(b"\x00\x00", 16000, 2, 1))
    mesh = Mesh(getattr(request, "param", SERVERS))
    yield mesh
    mesh.satellite.disconnect()
    mesh.satellite.cleanup()
    mesh.master.cleanup()


def test_a_transcription_request_has_one_answer(mesh):
    heard = mesh.listen(STT_ANSWER)

    mesh.satellite.send(Message("recognizer_loop:b64_transcribe", AUDIO))
    mesh.finish()

    assert [m.data["transcriptions"] for m in heard] == [[["from wyoming", 1.0]]]


def test_a_speech_request_has_one_utterance(mesh):
    mesh.satellite.send(Message("recognizer_loop:b64_audio", AUDIO))
    mesh.finish()

    assert mesh.utterances() == [["from wyoming"]]


def test_a_synthesis_request_has_one_answer(mesh):
    heard = mesh.listen(TTS_ANSWER)

    mesh.satellite.send(Message("speak:b64_audio", SPEAK))
    mesh.finish()

    answer, = heard
    assert base64.b64decode(answer.data["audio"]).startswith(b"RIFF")


def test_a_long_answer_loses_no_sentence(mesh, monkeypatch):
    """Each sentence is one request, and a satellite drops the ones that fail."""
    go_on = threading.Event()

    def synthesize(*args, **kwargs):
        assert go_on.wait(20)
        return WyomingAudio(b"\x00\x00", 16000, 2, 1)

    monkeypatch.setattr(protocol_module, "wyoming_synthesize", synthesize)
    heard = mesh.listen(TTS_ANSWER)
    sentences = [f"sentence {i}" for i in range(40)]

    for sentence in sentences:
        mesh.satellite.send(Message("speak:b64_audio", {"utterance": sentence}))
    go_on.set()
    mesh.finish()

    assert [m.data["utterance"] for m in heard] == sentences
    assert all(m.data["audio"] for m in heard)


def test_a_satellite_whose_speech_needs_too_much_memory_is_told(mesh, monkeypatch):
    started, go_on = threading.Event(), threading.Event()

    def synthesize(*args, **kwargs):
        started.set()
        assert go_on.wait(20)
        return WyomingAudio(b"\x00\x00", 16000, 2, 1)

    monkeypatch.setattr(protocol_module, "wyoming_synthesize", synthesize)
    monkeypatch.setattr(protocol_module, "MAX_WAITING_SPEECH_BYTES", 10)
    heard = mesh.listen(TTS_ANSWER)

    mesh.satellite.send(Message("speak:b64_audio", {"utterance": "one"}))
    assert started.wait(20)
    # nothing waits yet, so a request over the limit is taken
    mesh.satellite.send(Message("speak:b64_audio", {"utterance": "two"}))
    assert heard == []
    mesh.satellite.send(Message("speak:b64_audio", {"utterance": "three"}))

    assert [m.data for m in heard] == [{"utterance": "three", "audio": None}]
    go_on.set()
    wait_for(lambda: len(heard) == 3)


def test_what_the_user_says_does_not_wait_for_a_long_answer(mesh, monkeypatch):
    go_on = threading.Event()

    def synthesize(*args, **kwargs):
        assert go_on.wait(20)
        return WyomingAudio(b"\x00\x00", 16000, 2, 1)

    monkeypatch.setattr(protocol_module, "wyoming_synthesize", synthesize)
    for _ in range(3):
        mesh.satellite.send(Message("speak:b64_audio", SPEAK))
    mesh.satellite.send(Message("recognizer_loop:b64_audio", AUDIO))
    try:
        wait_for(mesh.utterances)
    finally:
        go_on.set()


def test_a_synth_request_does_not_reach_the_bus(mesh):
    mesh.satellite.send(Message("speak:synth", SPEAK))
    mesh.finish()

    assert [m for m in mesh.master.agent_protocol.injected
            if m.msg_type == "speak:synth"] == []
    assert [r for r in mesh.satellite.recorder.snapshot()
            if r.direction == "in" and r.msg_type == "bin"]


@pytest.mark.parametrize("missing, taken", [
    ("asr_uri", ["speak:b64_audio", "speak:synth"]),
    ("tts_uri", ["recognizer_loop:b64_audio", "recognizer_loop:b64_transcribe"]),
])
def test_a_request_without_a_server_is_left_to_the_bus(mesh, missing, taken):
    setattr(mesh.plugin, missing, None)
    client = mesh.master.hm_protocol.clients[mesh.satellite.peer]
    requests = {"recognizer_loop:b64_audio": AUDIO, "recognizer_loop:b64_transcribe": AUDIO,
                "speak:b64_audio": SPEAK, "speak:synth": SPEAK, UTTERANCE: {}}

    assert [t for t, data in requests.items() if mesh.plugin.handle_agent_message(
        Message(t, data, {"source": client.peer}), client)] == sorted(taken)


@pytest.mark.parametrize("mesh", [{}], indirect=True, ids=["no server"])
def test_only_ovos_answers_without_a_server(mesh):
    mesh.satellite.send(Message("speak:b64_audio", SPEAK))
    mesh.satellite.send(Message("recognizer_loop:b64_transcribe", AUDIO))
    mesh.satellite.send(Message("recognizer_loop:b64_audio", AUDIO))
    mesh.finish()

    assert [m["data"] for m in mesh.received(TTS_ANSWER, STT_ANSWER, UNKNOWN)] == [
        {"audio": "from ovos"}, {"transcriptions": [["from ovos", 1.0]]}]
    assert mesh.utterances() == [["from ovos"]]


@pytest.mark.parametrize("mesh", [{}], indirect=True, ids=["no server"])
def test_a_synth_request_without_a_server_fails(mesh):
    """No OVOS service answers this type."""
    mesh.satellite.send(Message("speak:synth", SPEAK))
    mesh.finish()

    assert len(mesh.received("speak:synth.error")) == 1


@pytest.mark.parametrize("listen, answers", [(True, SPEC_ANSWERS), (False, SPEC_ANSWERS[:1])])
def test_a_request_with_the_specification_name_gets_that_name_back(mesh, listen, answers):
    mesh.satellite.send(Message("ovos.utterance.speak.b64", {"utterance": "hi", "listen": listen}))
    mesh.finish()

    received = mesh.received(*SPEC_ANSWERS, TTS_ANSWER)
    assert [m["type"] for m in received] == answers
    data = received[0]["data"]
    assert base64.b64decode(data.pop("audio")).startswith(b"RIFF")
    assert data == {"utterance": "hi", "listen": listen}


def test_a_failed_request_with_the_specification_name_gets_that_name_back(mesh, monkeypatch):
    monkeypatch.setattr(protocol_module, "wyoming_synthesize", lambda *a, **k: None)
    mesh.satellite.send(Message("ovos.utterance.speak.b64", {"utterance": "hi", "listen": True}))
    mesh.finish()

    assert [(m["type"], m["data"]["audio"]) for m in mesh.received(
        *SPEC_ANSWERS, TTS_ANSWER)] == [("ovos.audio.speech", None)]


def test_the_utterance_goes_to_the_bus_of_the_satellite(mesh):
    """An agent can have one bus for each client."""
    bus = mock.Mock()

    with mock.patch.object(mesh.master.agent_protocol, "get_bus", return_value=bus):
        mesh.satellite.send(Message("recognizer_loop:b64_audio", AUDIO))
        mesh.finish()

    (utterance,), _ = bus.emit.call_args
    assert utterance.data["utterances"] == ["from wyoming"]
    assert mesh.utterances() == []


def test_speech_while_the_agent_bus_is_down_is_answered(mesh):
    heard = mesh.listen(UNKNOWN)

    with mock.patch.object(mesh.master.agent_protocol, "get_bus",
                           side_effect=ConnectionError("no OVOS messagebus")):
        mesh.satellite.send(Message("recognizer_loop:b64_audio", AUDIO))
        mesh.finish()

    assert [m.data for m in heard] == [{"error": "backend_unavailable"}]


def test_the_plugin_still_answers_on_the_agent_bus(mesh):
    """A hivemind-core that does not offer messages emits them there."""
    heard = mesh.listen(STT_ANSWER)

    with mock.patch.object(mesh.plugin, "handle_agent_message", return_value=False):
        mesh.satellite.send(Message("recognizer_loop:b64_transcribe", AUDIO))
    mesh.finish()

    assert [["from wyoming", 1.0]] in [m.data["transcriptions"] for m in heard]
