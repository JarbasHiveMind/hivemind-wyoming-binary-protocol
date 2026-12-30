"""The plugin against real Wyoming servers on a local socket."""
import asyncio
import socket
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pybase64
import pytest
from hivemind_bus_client.message import HiveMessageType
from ovos_bus_client.message import Message
from ovos_utils.fakebus import FakeBus
from wyoming.asr import Transcribe, Transcript
from wyoming.audio import AudioChunk, AudioStart, AudioStop
from wyoming.error import Error
from wyoming.server import AsyncEventHandler, AsyncTcpServer
from wyoming.tts import Synthesize

from hivemind_wyoming_binary_protocol.client import wyoming_synthesize, wyoming_transcribe
from hivemind_wyoming_binary_protocol.protocol import WyomingBinaryProtocol

SPEECH = b"\x40\x1f" * 1600  # 100 ms
SILENCE = b"\x00\x00" * 1600


class Handler(AsyncEventHandler):
    """Answers with the size of the audio, or the language, that it received."""

    behaviour = "answer"
    requests = []

    async def handle_event(self, event):
        if Transcribe.is_type(event.type):
            self.language = Transcribe.from_event(event).language
            self.size = 0
        elif AudioStart.is_type(event.type):
            self.start = AudioStart.from_event(event)
        elif AudioChunk.is_type(event.type):
            self.size += len(AudioChunk.from_event(event).audio)
        elif AudioStop.is_type(event.type):
            self.requests.append((self.language, self.size, self.start.channels))
            await self.answer(Transcript(text=f"audio {self.size}"))
        elif Synthesize.is_type(event.type):
            voice = Synthesize.from_event(event).voice
            self.requests.append((voice.name, voice.language) if voice else None)
            audio = SPEECH * len(Synthesize.from_event(event).text)
            await self.answer(AudioStart(rate=16000, width=2, channels=1),
                              AudioChunk(rate=16000, width=2, channels=1, audio=audio),
                              AudioStop())
        return True

    async def answer(self, *events):
        if self.behaviour == "hang":
            return
        if self.behaviour == "error":
            events = [Error(text="the model failed")]
        for event in events:
            await self.write_event(event.event())


@pytest.fixture
def server(monkeypatch):
    """The URI of a running server."""
    monkeypatch.setattr(Handler, "requests", [])
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    loop = asyncio.new_event_loop()

    async def serve():
        try:
            await AsyncTcpServer("127.0.0.1", port).run(Handler)
        except asyncio.CancelledError:
            loop.stop()

    task = loop.create_task(serve())
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    wait_for(lambda: socket.create_connection(("127.0.0.1", port)).close() or True)
    yield f"tcp://127.0.0.1:{port}"
    loop.call_soon_threadsafe(task.cancel)
    thread.join(5)


def wait_for(condition, timeout=20):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if condition():
                return
        except OSError:
            pass
        time.sleep(0.02)
    raise AssertionError("timeout")


def make_client(peer="sat::1", lang="en-US"):
    sent = []
    return SimpleNamespace(peer=peer, sess=SimpleNamespace(lang=lang), sent=sent, send=sent.append)


@pytest.fixture
def node(server):
    """The plugin with one satellite, ``node.client``."""
    bus = FakeBus()
    protocol = WyomingBinaryProtocol(
        config={"asr_uri": server, "tts_uri": server, "timeout": 2, "lang": "pt-pt"},
        agent_protocol=SimpleNamespace(bus=bus))
    protocol.client = make_client()
    protocol.hm_protocol = MagicMock()
    protocol.hm_protocol.agent_protocol.bus = bus
    protocol.hm_protocol.get_bus.return_value = bus
    protocol.hm_protocol.clients = {protocol.client.peer: protocol.client}
    protocol.bus_messages = []
    bus.on("message", lambda m: protocol.bus_messages.append(Message.deserialize(m)))
    return protocol


def bus_types(client):
    return [m.payload.msg_type for m in client.sent if m.msg_type == HiveMessageType.BUS]


def request(msg_type, **data):
    return Message(msg_type, data, {"source": "sat::1"})


def b64(pcm):
    return pybase64.b64encode(pcm).decode()


# ── the transport thread ──────────────────────────────────────────────────

def test_requests_work_from_the_event_loop_of_the_transport(node):
    """The websocket transport calls the handlers inside its running event loop."""
    async def transport():
        node.handle_stt_transcribe_request(SPEECH, 16000, 2, "pt-pt", node.client)

    asyncio.run(transport())
    wait_for(lambda: node.client.sent)
    assert node.client.sent[0].payload.data["transcriptions"] == [("audio 3200", 1.0)]


def test_a_silent_server_does_not_hold_the_transport(node, monkeypatch):
    monkeypatch.setattr(Handler, "behaviour", "hang")
    start = time.monotonic()
    node.handle_stt_transcribe_request(SPEECH, 16000, 2, "pt-pt", node.client)
    assert time.monotonic() - start < 0.5
    wait_for(lambda: node.client.sent)
    assert node.client.sent[0].payload.data["transcriptions"] == []


def test_an_utterance_reaches_the_agent_before_the_next_message(node, monkeypatch):
    """HIVEMIND-BRIDGE-1 §6: the transport reads the next message after this call."""
    transcribe = node.transcribe
    monkeypatch.setattr(node, "transcribe", lambda *args: time.sleep(0.3) or transcribe(*args))

    async def transport():
        node.handle_stt_handle_request(SPEECH, 16000, 2, "pt-pt", node.client)

    asyncio.run(transport())
    ((message, client),) = [c.args for c in node.hm_protocol.handle_inject_agent_msg.call_args_list]
    assert message.data["utterances"] == ["audio 3200"]
    assert client is node.client


def test_the_transport_waits_no_longer_than_the_timeout(node, monkeypatch):
    monkeypatch.setattr(Handler, "behaviour", "hang")
    start = time.monotonic()
    node.handle_stt_handle_request(SPEECH, 16000, 2, "pt-pt", node.client)
    assert time.monotonic() - start < 5
    assert bus_types(node.client) == ["recognizer_loop:speech.recognition.unknown"]


def test_the_transport_does_not_wait_for_a_satellite_that_left(node, monkeypatch):
    monkeypatch.setattr(Handler, "behaviour", "hang")
    monkeypatch.setattr(node, "timeout", 30)
    node.handle_stt_transcribe_request(SPEECH, 16000, 2, "pt-pt", node.client)
    threading.Timer(0.5, node.callbacks.on_disconnect, [node.client]).start()
    start = time.monotonic()
    node.handle_stt_handle_request(SPEECH, 16000, 2, "pt-pt", node.client)
    assert time.monotonic() - start < 5


def test_a_slow_satellite_does_not_delay_another(node, monkeypatch):
    monkeypatch.setattr(Handler, "behaviour", "hang")
    node.handle_stt_transcribe_request(SPEECH, 16000, 2, "pt-pt", node.client)
    wait_for(lambda: Handler.requests)
    monkeypatch.setattr(Handler, "behaviour", "answer")
    other = make_client("sat::2")
    node.handle_stt_transcribe_request(SPEECH, 16000, 2, "pt-pt", other)
    wait_for(lambda: other.sent)
    assert not node.client.sent


def test_requests_of_one_satellite_keep_their_order(node):
    for size in range(1, 6):
        node.handle_stt_transcribe_request(SPEECH * size, 16000, 2, "pt-pt", node.client)
    wait_for(lambda: len(node.client.sent) == 5)
    assert [m.payload.data["transcriptions"][0][0] for m in node.client.sent] == [
        "audio 3200", "audio 6400", "audio 9600", "audio 12800", "audio 16000"]


def test_a_full_queue_refuses_the_request(node, monkeypatch):
    monkeypatch.setattr(Handler, "behaviour", "hang")
    for _ in range(12):
        node.handle_stt_transcribe_request(SPEECH, 16000, 2, "pt-pt", node.client)
    # one runs and eight wait
    assert len(node.client.sent) in (3, 4)


def test_a_disconnect_drops_the_waiting_requests(node, monkeypatch):
    monkeypatch.setattr(Handler, "behaviour", "hang")
    for _ in range(3):
        node.handle_stt_transcribe_request(SPEECH, 16000, 2, "pt-pt", node.client)
    wait_for(lambda: Handler.requests)
    node.callbacks.on_disconnect(node.client)
    time.sleep(3)
    assert len(Handler.requests) == 1
    assert node.client.sent == []


# ── the Wyoming client ────────────────────────────────────────────────────

def test_a_server_that_does_not_answer_times_out(server, monkeypatch):
    monkeypatch.setattr(Handler, "behaviour", "hang")
    start = time.monotonic()
    assert wyoming_transcribe(server, SPEECH, 16000, 2, timeout=1) is None
    assert wyoming_synthesize(server, "hello", timeout=1) is None
    assert time.monotonic() - start < 5


def test_a_server_that_does_not_read_times_out():
    """The unsent audio does not hold the close of the connection."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        start = time.monotonic()
        uri = f"tcp://127.0.0.1:{sock.getsockname()[1]}"
        assert wyoming_transcribe(uri, SPEECH * 5000, 16000, 2, timeout=1) is None
        assert time.monotonic() - start < 5


def test_an_error_event_ends_the_request(server, monkeypatch):
    """The server keeps the connection open after its Error."""
    monkeypatch.setattr(Handler, "behaviour", "error")
    start = time.monotonic()
    assert wyoming_transcribe(server, SPEECH, 16000, 2, timeout=10) is None
    assert wyoming_synthesize(server, "hello", timeout=10) is None
    assert time.monotonic() - start < 5


# ── the microphone stream ─────────────────────────────────────────────────

def stream(node, *chunks):
    for chunk in chunks:
        node.handle_microphone_input(chunk, 16000, 2, node.client)


def test_silence_alone_is_not_transcribed(node):
    stream(node, *[SILENCE] * 700)
    time.sleep(0.5)
    assert Handler.requests == []
    assert len(node.buffers["sat::1"].frames) <= 16000 * 2 * 30


def test_long_silence_before_speech_is_cut(node):
    stream(node, *[SILENCE] * 200, *[SPEECH] * 5, *[SILENCE] * 8)
    wait_for(lambda: Handler.requests)
    # one second before the speech, the speech, and the silence that ends it
    assert Handler.requests == [("pt-pt", (10 + 5 + 8) * 3200, 1)]


def test_record_end_keeps_speech_below_the_threshold(node):
    quiet = b"\x64\x00" * 1600
    stream(node, *[quiet] * 30)
    node.handle_record_end(request("recognizer_loop:record_end"))
    wait_for(lambda: Handler.requests)
    assert Handler.requests == [("pt-pt", 30 * 3200, 1)]


# ── language ──────────────────────────────────────────────────────────────

# A satellite declares a language in its session also when nobody chose one.

STT_REQUESTS = {
    "transcribe": lambda node, lang: node.handle_stt_transcribe_request(
        SPEECH, 16000, 2, lang, node.client),
    "handle": lambda node, lang: node.handle_stt_handle_request(
        SPEECH, 16000, 2, lang, node.client),
    "b64_transcribe": lambda node, lang: node.handle_transcribe_b64(b64_request(
        "recognizer_loop:b64_transcribe", lang)),
    "b64_audio": lambda node, lang: node.handle_audio_b64(b64_request(
        "recognizer_loop:b64_audio", lang)),
}


def b64_request(msg_type, lang):
    message = request(msg_type, audio=b64(SPEECH), lang=lang)
    message.context["session"] = {"session_id": "s", "lang": "en-US"}
    return message


def answer_languages(node):
    injected = [call.args[0] for call in node.hm_protocol.handle_inject_agent_msg.call_args_list]
    return [m.data["lang"] for m in
            [m.payload for m in node.client.sent] + node.bus_messages + injected]


@pytest.mark.parametrize("path", STT_REQUESTS)
@pytest.mark.parametrize("asked, configured, used", [
    ("de-DE", "pt-pt", "de-DE"),
    (None, "pt-pt", "pt-pt"),
    (None, None, "en-US"),
    (5, "pt-pt", "pt-pt"),
])
def test_the_language_of_audio(node, path, asked, configured, used):
    node.lang = configured
    STT_REQUESTS[path](node, asked)
    wait_for(lambda: answer_languages(node))
    assert Handler.requests[0][0] == used
    assert answer_languages(node) == [used]


@pytest.mark.parametrize("configured, used", [("pt-pt", "pt-pt"), (None, "en-US")])
def test_the_language_of_a_microphone_stream(node, configured, used):
    node.lang = configured
    node.handle_microphone_input(SPEECH, 16000, 2, node.client)
    node.handle_record_end(request("recognizer_loop:record_end"))
    wait_for(lambda: len(answer_languages(node)) == 2)
    assert Handler.requests[0][0] == used
    assert answer_languages(node) == [used, used]


def test_the_tts_server_gets_the_language(node):
    node.handle_speak_synth(request("speak:synth", utterance="olá", lang="pt-PT"))
    wait_for(lambda: node.client.sent)
    assert Handler.requests == [(None, "pt-PT")]


def test_a_configured_voice_wins_over_the_language(node):
    node.tts_voice = "my_voice"
    node.handle_speak_b64(request("speak:b64_audio", utterance="olá", lang="pt-PT"))
    wait_for(lambda: node.client.sent)
    assert Handler.requests == [("my_voice", None)]


# ── failures ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("text", [" ", '""', "\n", "'\" "])
def test_a_blank_transcript_is_not_an_utterance(node, monkeypatch, text):
    monkeypatch.setattr("hivemind_wyoming_binary_protocol.protocol.wyoming_transcribe",
                        lambda *args, **kwargs: text)
    node.handle_stt_handle_request(SPEECH, 16000, 2, "pt-pt", node.client)
    node.handle_stt_transcribe_request(SPEECH, 16000, 2, "pt-pt", node.client)
    wait_for(lambda: len(node.client.sent) == 2)
    node.hm_protocol.handle_inject_agent_msg.assert_not_called()
    assert bus_types(node.client)[0] == "recognizer_loop:speech.recognition.unknown"
    assert node.client.sent[0].payload.data == {}
    assert node.client.sent[1].payload.data == {"transcriptions": [], "lang": "pt-pt"}


def test_malformed_b64_audio_gets_an_answer(node):
    node.handle_transcribe_b64(request("recognizer_loop:b64_transcribe", audio="a", lang="pt-PT"))
    wait_for(lambda: node.client.sent)
    assert node.client.sent[0].payload.data == {
        "transcriptions": [], "lang": "pt-PT", "error": "stt_failed"}


def test_the_satellite_hears_about_failed_b64_audio(node, monkeypatch):
    monkeypatch.setattr(Handler, "behaviour", "error")
    node.handle_audio_b64(request("recognizer_loop:b64_audio", audio=b64(SPEECH)))
    wait_for(lambda: node.client.sent)
    assert bus_types(node.client) == ["recognizer_loop:speech.recognition.unknown"]
    assert node.client.sent[0].payload.data == {"error": "stt_failed"}
    assert node.bus_messages == []


def test_b64_audio_of_the_agent_itself_fails_on_the_agent_bus(node, monkeypatch):
    monkeypatch.setattr(Handler, "behaviour", "error")
    node.handle_audio_b64(Message("recognizer_loop:b64_audio", {"audio": b64(SPEECH)}))
    wait_for(lambda: node.bus_messages)
    assert [(m.msg_type, m.data) for m in node.bus_messages] == [
        ("recognizer_loop:speech.recognition.unknown", {"error": "stt_failed"})]


def test_b64_audio_without_words_is_not_a_failure(node, monkeypatch):
    monkeypatch.setattr("hivemind_wyoming_binary_protocol.protocol.wyoming_transcribe",
                        lambda *args, **kwargs: "")
    node.handle_audio_b64(request("recognizer_loop:b64_audio", audio=b64(SPEECH)))
    node.handle_transcribe_b64(
        request("recognizer_loop:b64_transcribe", audio=b64(SPEECH), lang="pt-PT"))
    wait_for(lambda: len(node.client.sent) == 2)
    assert {m.payload.msg_type: m.payload.data for m in node.client.sent} == {
        "recognizer_loop:speech.recognition.unknown": {},
        "recognizer_loop:b64_transcribe.response": {"transcriptions": [], "lang": "pt-PT"}}


@pytest.mark.parametrize("handler,data", [
    ("handle_transcribe_b64", {"audio": b64(SPEECH)}),
    ("handle_speak_b64", {"utterance": "hi"}),
    ("handle_speak_synth", {"utterance": "hi"}),
])
def test_a_satellite_that_left_gets_no_answer(node, handler, data):
    node.hm_protocol.clients = {}
    getattr(node, handler)(request("any", **data))
    time.sleep(0.3)
    assert Handler.requests == []


def test_a_failed_recognition_says_so(node, monkeypatch):
    """A satellite tells a broken server from audio without words."""
    monkeypatch.setattr(Handler, "behaviour", "error")
    node.handle_stt_transcribe_request(SPEECH, 16000, 2, "pt-pt", node.client)
    node.handle_stt_handle_request(SPEECH, 16000, 2, "pt-pt", node.client)
    stream(node, *[SPEECH] * 5, *[SILENCE] * 8)
    wait_for(lambda: len(node.client.sent) == 3)
    assert [m.payload.data for m in node.client.sent] == [
        {"transcriptions": [], "lang": "pt-pt", "error": "stt_failed"},
        {"error": "stt_failed"},
        {"error": "stt_failed"}]


def test_a_refused_request_says_so(node, monkeypatch):
    monkeypatch.setattr(Handler, "behaviour", "hang")
    for _ in range(12):
        node.handle_stt_transcribe_request(SPEECH, 16000, 2, "pt-pt", node.client)
    # the refusals come at once, before the timeout of the request that runs
    assert node.client.sent
    assert {m.payload.data["error"] for m in node.client.sent} == {"stt_failed"}


def test_each_reply_has_its_own_file_name(node, tmp_path):
    """A satellite saves the audio under ``file_name`` and plays it later."""
    for utterance in ("one", "three"):
        node.handle_speak_synth(request("speak:synth", utterance=utterance))
    wait_for(lambda: len(node.client.sent) == 2)
    for message in node.client.sent:
        (tmp_path / message.metadata["file_name"]).write_bytes(message.payload)
    # a WAV header of 44 bytes, then 3200 bytes for each letter of the sentence
    assert sorted(f.stat().st_size for f in tmp_path.glob("*.wav")) == [9644, 16044]


def test_the_satellite_gets_the_utterance_of_its_stream(node):
    stream(node, *[SPEECH] * 5, *[SILENCE] * 8)
    wait_for(lambda: node.client.sent)
    assert bus_types(node.client) == ["recognizer_loop:utterance"]
    assert node.client.sent[0].payload.data == {"utterances": ["audio 41600"], "lang": "pt-pt"}


def test_one_payload_for_the_agent_is_not_sent_back(node):
    node.handle_stt_handle_request(SPEECH, 16000, 2, "pt-pt", node.client)
    node.hm_protocol.handle_inject_agent_msg.assert_called_once()
    assert node.client.sent == []
