"""Two satellites send speech as WAV files to a hivemind-core with this plugin.

The Wyoming server is a fake one on a local socket. Its transcript is the number of
bytes of audio that it received.
"""
import io
import wave

import pybase64
import pytest
from hivemind_bus_client.message import (
    HiveMessage,
    HiveMessageType,
    HiveMindBinaryPayloadType,
)
from hivescope import Link, TopologyBuilder
from ovos_bus_client.message import Message
from ovos_bus_client.session import Session

from hivemind_wyoming_binary_protocol.protocol import WyomingBinaryProtocol
from tests.test_wyoming_server import server, wait_for  # noqa: F401

ALLOWED = ["recognizer_loop:b64_transcribe", "recognizer_loop:b64_audio", "recognizer_loop:utterance"]
TRANSCRIPT = "audio 3200"  # 100 ms of 16-bit mono at 16 kHz
TRANSCRIPTIONS = [[TRANSCRIPT, 1.0]]


def wav(rate=16000, channels=1):
    """100 ms of speech as a WAV file."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as file:
        file.setparams((channels, 2, rate, 0, "NONE", ""))
        file.writeframes(b"\x40\x1f" * channels * (rate // 10))
    return buffer.getvalue()


def b64_message(msg_type, audio):
    """The message of HiveMind-voice-relay before 1.4.2: a WAV file, and no field for its format."""
    return Message(msg_type, {"audio": pybase64.b64encode(audio).decode(), "lang": "pt-PT"},
                   {"session": Session("abc", lang="pt-PT").serialize()})


def binary_message(bin_type, audio, rate):
    return HiveMessage(HiveMessageType.BINARY, payload=audio, bin_type=bin_type,
                       metadata={"sample_rate": rate, "sample_width": 2, "lang": "pt-PT"})


@pytest.fixture
def mesh(server):  # noqa: F811
    """A server and two satellites, each on a link."""
    topology = TopologyBuilder()
    master = topology.add_master("M0")
    first = topology.add_satellite("S0", master, link=Link(), allowed_types=ALLOWED)
    second = topology.add_satellite("S1", master, link=Link(), allowed_types=ALLOWED)
    plugin = WyomingBinaryProtocol(config={"asr_uri": server, "timeout": 5},
                                   agent_protocol=master.agent_protocol)
    plugin.hm_protocol = master.hm_protocol
    master.hm_protocol.binary_data_protocol = plugin
    topology.start_all()
    yield master, first, second
    topology.stop_all()


def answers(satellite):
    """The type and the transcriptions of each bus message that reached the satellite."""
    return [(m.payload["type"], m.payload["data"].get("transcriptions"))
            for m in satellite.recorder.received(HiveMessageType.BUS.value, direction="in")]


@pytest.mark.parametrize("rate, channels", [(16000, 1), (48000, 2)])
def test_a_wav_file_in_a_b64_request_is_transcribed(mesh, rate, channels):
    master, first, second = mesh
    first.send(b64_message("recognizer_loop:b64_transcribe", wav(rate, channels)))
    wait_for(lambda: answers(first))
    assert answers(first) == [("recognizer_loop:b64_transcribe.response", TRANSCRIPTIONS)]
    assert answers(second) == []
    # the plugin took the request, so no service on the agent bus answers it too
    assert master.agent_protocol.last_injected("recognizer_loop:b64_transcribe") is None


@pytest.mark.parametrize("rate, channels", [(16000, 1), (48000, 2)])
def test_a_wav_file_in_a_b64_message_for_the_agent_is_one_utterance(mesh, rate, channels):
    master, first, second = mesh
    first.send(b64_message("recognizer_loop:b64_audio", wav(rate, channels)))
    wait_for(lambda: master.agent_protocol.last_injected("recognizer_loop:utterance"))
    master.agent_protocol.assert_injected("recognizer_loop:utterance", count=1)
    utterance = master.agent_protocol.last_injected("recognizer_loop:utterance")
    assert utterance.data["utterances"] == [TRANSCRIPT]
    assert utterance.context["source"] == first.peer
    assert master.agent_protocol.last_injected("recognizer_loop:b64_audio") is None
    assert answers(first) == answers(second) == []


@pytest.mark.parametrize("rate, channels", [(16000, 1), (48000, 2)])
def test_a_wav_file_in_a_binary_request_is_transcribed(mesh, rate, channels):
    _, first, second = mesh
    first.send(binary_message(HiveMindBinaryPayloadType.STT_AUDIO_TRANSCRIBE, wav(rate, channels), rate))
    wait_for(lambda: answers(first))
    assert answers(first) == [("recognizer_loop:transcribe.response", TRANSCRIPTIONS)]
    assert answers(second) == []


@pytest.mark.parametrize("rate, channels", [(16000, 1), (48000, 2)])
def test_a_wav_file_for_the_agent_is_an_utterance_of_its_satellite(mesh, rate, channels):
    master, first, second = mesh
    first.send(binary_message(HiveMindBinaryPayloadType.STT_AUDIO_HANDLE, wav(rate, channels), rate))
    utterance = master.agent_protocol.last_injected("recognizer_loop:utterance")
    assert utterance is not None
    assert utterance.data["utterances"] == [TRANSCRIPT]
    assert utterance.context["source"] == first.peer
    assert answers(first) == answers(second) == []
