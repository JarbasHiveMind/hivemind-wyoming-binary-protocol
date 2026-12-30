"""Wyoming-backed binary audio protocol for HiveMind.

A drop-in alternative to ``hivemind-audio-binary-protocol``: the same
``BinaryDataHandlerProtocol`` contract and the same messages for the satellite,
with a `Wyoming <https://github.com/rhasspy/wyoming>`_ ASR server and TTS server
in place of the OVOS plugins.
"""
import hashlib
import io
import threading
import wave
from collections.abc import Callable
from dataclasses import dataclass, field
from queue import Queue
from typing import TYPE_CHECKING, Any, TypeVar

import pybase64
from hivemind_bus_client.message import (
    HiveMessage,
    HiveMessageType,
    HiveMindBinaryPayloadType,
)
from hivemind_plugin_manager.protocols import BinaryDataHandlerProtocol, ClientCallbacks
from ovos_bus_client.message import Message
from ovos_bus_client.util import get_message_lang
from ovos_spec_tools.messages import SpecMessage
from ovos_utils.log import LOG
from wyoming.audio import AudioChunk, AudioChunkConverter

from hivemind_wyoming_binary_protocol.client import (
    DEFAULT_TIMEOUT,
    wyoming_synthesize,
    wyoming_transcribe,
)

if TYPE_CHECKING:  # hivemind-core is the AGPL host; imported only for typing
    from hivemind_core.protocol import HiveMindClientConnection


# HIVEMIND-AUDIO-1 §2 default stream format: mono signed 16-bit PCM at 16 kHz.
# A WAV file is converted to it. Bare samples that state another format in a
# binary payload are rejected.
SAMPLE_RATE = 16000
SAMPLE_WIDTH = 2
SAMPLE_CHANNELS = 1

WAV = "RIFF/WAVE"
# The rates that a WAV header can state. A file that states 1 Hz would become
# thousands of times larger at 16 kHz.
WAV_RATES = range(8000, 384001)
# ``wave`` raises RuntimeError for a chunk that ends after the end of the file
WAV_ERRORS = (EOFError, RuntimeError, ValueError, wave.Error)

# A RAW_AUDIO stream has no turn boundaries, and this node runs no VAD: silence
# after speech ends the utterance.
SILENCE_RMS_THRESHOLD = 500  # mean abs amplitude below this counts as silence
SILENCE_FLUSH_MS = 800  # trailing silence that ends an utterance
BYTES_PER_SECOND = SAMPLE_RATE * SAMPLE_WIDTH
MAX_UTTERANCE_BYTES = 30 * BYTES_PER_SECOND  # longer speech is sent in parts
PRE_SPEECH_BYTES = BYTES_PER_SECOND  # silence kept before the speech

MAX_WAITING_STT = 8  # requests of one satellite; the next one fails at once
# Size of the speech requests of one satellite that may wait; the next one fails
# at once. A long answer is one request for each sentence, and a satellite drops
# a sentence that fails, so their number has no limit.
MAX_WAITING_SPEECH_BYTES = 16 * 1024 * 1024

T = TypeVar("T")


def _is_supported_audio_format(sample_rate: int, sample_width: int) -> bool:
    return sample_rate == SAMPLE_RATE and sample_width == SAMPLE_WIDTH


def _detect_container(audio: bytes) -> str | None:
    """Name the container the bytes start with, or None for bare samples.

    Each test is as long as the format allows, because a false positive loses
    real speech. An MP3 without an ID3 tag starts with two bytes that are also
    an ordinary sample, so it is not detected.
    """
    if len(audio) >= 12 and audio[:4] in (b"RIFF", b"RF64"):
        # the form id (WAVE, AVI) is four printable ASCII bytes
        form = audio[8:12]
        if all(0x20 <= b < 0x7F for b in form):
            return f"{audio[:4].decode('ascii')}/{form.decode('ascii')}"
    if audio[:4] == b"OggS":
        return "Ogg"
    if audio[:4] == b"fLaC":
        return "FLAC"
    if audio[:3] == b"ID3":
        return "MP3 (ID3 tag)"
    return None


def _mean_abs_amplitude(pcm: bytes) -> float:
    """Mean absolute amplitude of signed 16-bit little-endian PCM."""
    if len(pcm) < 2:
        return 0.0
    import array
    samples = array.array("h")
    samples.frombytes(pcm[:len(pcm) - (len(pcm) % 2)])
    if not samples:
        return 0.0
    return sum(abs(s) for s in samples) / len(samples)


def pcm_to_wav(pcm: bytes, rate: int, width: int, channels: int) -> bytes:
    """Wrap raw PCM in a WAV (RIFF) container for satellite playback."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(channels)
        wav.setsampwidth(width)
        wav.setframerate(rate)
        wav.writeframes(pcm)
    return buf.getvalue()


def wav_to_pcm(audio: bytes) -> bytes:
    """The samples of a WAV file as mono signed 16-bit PCM at 16 kHz.

    Raises one of ``WAV_ERRORS`` for a file that it can not read.
    """
    with wave.open(io.BytesIO(audio), "rb") as wav:
        rate, width, channels = wav.getframerate(), wav.getsampwidth(), wav.getnchannels()
        # Python 3.15 opens a file of float samples, the versions before it raise
        is_float = hasattr(wav, "getformat") and wav.getformat() == wave.WAVE_FORMAT_IEEE_FLOAT
        if is_float or rate not in WAV_RATES or width > 4:
            kind = "float" if is_float else "integer"
            raise ValueError(f"unsupported samples: {rate} Hz, {8 * width}-bit {kind}")
        frames = wav.readframes(wav.getnframes())
    frames = frames[:len(frames) - len(frames) % (width * channels)]  # of a file that is cut off
    converter = AudioChunkConverter(rate=SAMPLE_RATE, width=SAMPLE_WIDTH, channels=SAMPLE_CHANNELS)
    return converter.convert(AudioChunk(rate, width, channels, frames)).audio


@dataclass
class _StreamBuffer:
    """Per-peer accumulator for a RAW_AUDIO utterance."""
    frames: bytearray = field(default_factory=bytearray)
    sample_rate: int = SAMPLE_RATE
    sample_width: int = SAMPLE_WIDTH
    speech_seen: bool = False
    silence_ms: float = 0.0


class _Worker:
    """Runs the STT or the speech requests of one satellite in order, on a daemon thread."""

    def __init__(self, limit: int) -> None:
        self.limit = limit  # of the sizes of the jobs that wait
        self.jobs: Queue[tuple[Callable[[], None] | None, int]] = Queue()
        self.waiting = 0
        self.lock = threading.Lock()
        self.stopped = False
        threading.Thread(target=self._run, name="wyoming-request", daemon=True).start()

    def submit(self, job: Callable[[], None], size: int) -> bool:
        """Queue ``job``, or return False when too much waits."""
        with self.lock:
            if self.waiting and self.waiting + size > self.limit:
                return False
            self.waiting += size
            self.jobs.put((job, size))
        return True

    def stop(self) -> None:
        """End the thread, without the jobs that wait."""
        self.stopped = True
        self.jobs.put((None, 0))

    def _run(self) -> None:
        while True:
            job, size = self.jobs.get()
            if self.stopped:
                return
            with self.lock:
                self.waiting -= size
            try:
                job()
            except Exception:  # noqa: BLE001 - one bad request must not end the thread
                LOG.exception("Wyoming request failed")


@dataclass
class WyomingBinaryProtocol(BinaryDataHandlerProtocol):
    """Binary data handler whose STT/TTS backend is a Wyoming server pair.

    hivemind-core calls the handlers on the event loop that serves every
    satellite, so a request to a Wyoming server runs on a thread of the
    satellite that needs it. Only an utterance for the agent makes them wait.
    """
    config: dict[str, Any] = field(default_factory=dict)
    hm_protocol: Any | None = None
    agent_protocol: Any | None = None
    callbacks: ClientCallbacks | None = None
    asr_uri: str | None = None
    tts_uri: str | None = None
    tts_voice: str | None = None
    timeout: float = DEFAULT_TIMEOUT
    lang: str | None = None  # of audio that states no language
    # peers streaming RAW_AUDIO in a format this node can not process; told once,
    # not once per chunk (a raw stream is continuous — a per-chunk refusal floods)
    refused_streams: set = field(default_factory=set)
    buffers: dict[str, _StreamBuffer] = field(default_factory=dict)
    # one worker per peer; None is for requests that name no connected peer
    workers: dict[str | None, _Worker] = field(default_factory=dict)
    workers_lock: threading.Lock = field(default_factory=threading.Lock)

    def __post_init__(self):
        super().__post_init__()

        def _uri(kind: str) -> str | None:
            uri = self.config.get(f"{kind}_uri")
            if uri:
                return uri
            host = self.config.get(f"{kind}_host")
            if host:
                port = self.config.get(f"{kind}_port",
                                       10300 if kind == "asr" else 10200)
                return f"tcp://{host}:{port}"
            return None

        self.asr_uri = self.asr_uri or _uri("asr")
        self.tts_uri = self.tts_uri or _uri("tts")
        self.tts_voice = self.tts_voice or self.config.get("tts_voice")
        self.timeout = self.config.get("timeout", self.timeout)
        self.lang = self.lang or self.config.get("lang")

        if not self.asr_uri:
            LOG.warning("No Wyoming ASR server configured (asr_uri / asr_host); "
                        "speech-to-text is disabled")
        if not self.tts_uri:
            LOG.warning("No Wyoming TTS server configured (tts_uri / tts_host); "
                        "text-to-speech is disabled")

        # clear per-peer state on disconnect, mirroring the OVOS plugin
        if not self.callbacks:
            self.callbacks = ClientCallbacks(on_disconnect=self._on_disconnect)
        else:
            original = self.callbacks.on_disconnect

            def wrapper(c):
                try:
                    original(c)
                finally:
                    self._on_disconnect(c)

            self.callbacks.on_disconnect = wrapper

        # bus-driven audio flows, same event names as the OVOS plugin. The agent
        # can send them, and a hivemind-core that does not call
        # handle_agent_message sends the ones of the satellites here. Without a
        # server, only OVOS answers a type that OVOS has too
        bus = self.agent_protocol.bus
        if self.asr_uri:
            bus.on("recognizer_loop:b64_audio", self.handle_audio_b64)
            bus.on("recognizer_loop:b64_transcribe", self.handle_transcribe_b64)
        if self.tts_uri:
            bus.on("speak:b64_audio", self.handle_speak_b64)
        bus.on("speak:synth", self.handle_speak_synth)
        # a satellite doing client-side VAD ends the utterance explicitly
        bus.on("recognizer_loop:record_end", self.handle_record_end)

    def _on_disconnect(self, client: "HiveMindClientConnection") -> None:
        self.refused_streams.discard(client.peer)
        self.buffers.pop(client.peer, None)
        with self.workers_lock:
            workers = [self.workers.pop((client.peer, speech), None) for speech in (True, False)]
        for worker in workers:
            if worker is not None:
                worker.stop()

    def _submit(self, peer: str | None, request: Callable[[], T],
                reply: Callable[[T | None], None], wait: bool = False,
                speech_bytes: int = 0) -> None:
        """Run ``request`` on a thread of ``peer`` and give its result to ``reply``.

        ``reply`` gets None when the request raises, and at once when too many
        requests of the peer wait.
        With ``wait``, the call returns after ``reply``.
        ``speech_bytes`` is the size of a speech request. Speech has its own
        thread, so that what the user says does not wait for a long answer.
        """
        with self.workers_lock:
            key = (peer, bool(speech_bytes))
            worker = self.workers.get(key)
            if worker is None:
                worker = self.workers[key] = _Worker(
                    MAX_WAITING_SPEECH_BYTES if speech_bytes else MAX_WAITING_STT)

        done = threading.Event()

        def job() -> None:
            try:
                try:
                    result = request()
                except Exception:  # noqa: BLE001 - the satellite waits for an answer
                    LOG.exception(f"Wyoming request of {peer} failed")
                    result = None
                if not worker.stopped:  # else the peer left during the request
                    reply(result)
            finally:
                done.set()

        if not worker.submit(job, speech_bytes or 1):
            LOG.error(f"Too many Wyoming requests wait for {peer}, dropping one")
            reply(None)
            return
        # a stopped worker does not run the jobs that wait
        while wait and not worker.stopped and not done.wait(0.5):
            pass

    def _source_client(self, message: Message) -> "HiveMindClientConnection | None":
        """The satellite that sent ``message``, or None when it is not connected."""
        source = message.context.get("source")
        client = self.hm_protocol.clients.get(source)
        if client is None:
            LOG.warning(f"Ignoring {message.msg_type}: {source} is not connected")
        return client

    # ── Wyoming backends ──────────────────────────────────────────────────
    def transcribe(self, audio: bytes, sample_rate: int, sample_width: int,
                   lang: str | None) -> str | None:
        """Transcribe raw PCM or a WAV file via the Wyoming ASR server.

        None on failure, an empty string for audio without words.

        The header of a WAV file states its format, in place of ``sample_rate``
        and ``sample_width``. Every audio path uses this method, so it is the
        one place that reads a WAV file and refuses the other containers.
        """
        if not self.asr_uri:
            LOG.error("Wyoming ASR request with no asr_uri configured")
            return None
        container = _detect_container(audio)
        if container == WAV:
            try:
                audio = wav_to_pcm(audio)
            except WAV_ERRORS as e:
                LOG.error(f"Rejecting audio: the WAV file is not readable: {e!r}")
                return None
            sample_rate, sample_width = SAMPLE_RATE, SAMPLE_WIDTH
        elif container is not None:
            LOG.error(f"Rejecting audio: the payload is a {container} container. "
                      f"Send a WAV file, or the sample frames only, with the rate and "
                      f"the width in the tag metadata or the message.")
            return None
        text = wyoming_transcribe(self.asr_uri, audio, sample_rate, sample_width,
                                  SAMPLE_CHANNELS, lang, timeout=self.timeout)
        return None if text is None else text.strip(" '\"\n")

    def synthesize(self, utterance: str, lang: str | None = None) -> bytes | None:
        """Synthesize ``utterance`` via the Wyoming TTS server as WAV bytes."""
        if not self.tts_uri:
            LOG.error("Wyoming TTS request with no tts_uri configured")
            return None
        audio = wyoming_synthesize(self.tts_uri, utterance, self.tts_voice,
                                   lang, timeout=self.timeout)
        if audio is None:
            return None
        return pcm_to_wav(audio.audio, audio.rate, audio.width, audio.channels)

    # ── RAW_AUDIO microphone stream ───────────────────────────────────────
    def handle_microphone_input(self, bin_data: bytes, sample_rate: int,
                                sample_width: int,
                                client: "HiveMindClientConnection") -> None:
        """Buffer a RAW_AUDIO chunk; flush to Wyoming ASR at end-of-utterance.

        Segmentation is amplitude-based (see ``SILENCE_*``): the buffer is
        flushed after a run of trailing silence, when the speech reaches the 30 s
        cap, or on an explicit ``recognizer_loop:record_end``.
        """
        supported = _is_supported_audio_format(sample_rate, sample_width)
        if _detect_container(bin_data) == WAV:
            try:
                bin_data = wav_to_pcm(bin_data)
                sample_rate, sample_width = SAMPLE_RATE, SAMPLE_WIDTH
                supported = True
            except WAV_ERRORS as e:
                LOG.debug(f"The WAV file from {client.peer} is not readable: {e!r}")
                supported = False
        if not supported:
            if client.peer not in self.refused_streams:
                self.refused_streams.add(client.peer)
                self._reject_audio_format(sample_rate, sample_width, client)
            return
        self.refused_streams.discard(client.peer)

        buf = self.buffers.get(client.peer)
        if buf is None:
            buf = self.buffers[client.peer] = _StreamBuffer(
                sample_rate=sample_rate, sample_width=sample_width)

        frame_ms = 1000.0 * (len(bin_data) / sample_width) / sample_rate
        if _mean_abs_amplitude(bin_data) >= SILENCE_RMS_THRESHOLD:
            if not buf.speech_seen:
                del buf.frames[:-PRE_SPEECH_BYTES]
            buf.speech_seen = True
            buf.silence_ms = 0.0
        elif buf.speech_seen:
            buf.silence_ms += frame_ms
        buf.frames.extend(bin_data)

        if not buf.speech_seen:
            # kept for record_end: the satellite can hear speech that is below the threshold
            del buf.frames[:-MAX_UTTERANCE_BYTES]
        elif (buf.silence_ms >= SILENCE_FLUSH_MS
              or len(buf.frames) >= MAX_UTTERANCE_BYTES):
            self._flush_stream(client)

    def handle_record_end(self, message: Message) -> None:
        """Flush the streaming buffer when a satellite signals end-of-speech."""
        client = self._source_client(message)
        if client is not None:
            self._flush_stream(client)

    def _flush_stream(self, client: "HiveMindClientConnection") -> None:
        buf = self.buffers.pop(client.peer, None)
        if not buf or not buf.frames:
            return
        self._transcribe_and_inject(bytes(buf.frames), buf.sample_rate,
                                    buf.sample_width,
                                    self._audio_lang(None, client.sess.lang), client)

    def _audio_lang(self, requested: Any, session_lang: str) -> str:
        """The language of the request, else of the configuration, else of the session.

        The session comes last: a satellite declares "en-US" there when nobody
        chose a language.
        """
        if requested and isinstance(requested, str):
            return requested
        return self.lang or session_lang

    def _transcribe_and_inject(self, pcm: bytes, sample_rate: int, sample_width: int,
                               lang: str, client: "HiveMindClientConnection",
                               wait: bool = False) -> None:
        """Inject the transcript as an utterance, or tell the satellite that there is none."""
        def reply(text: str | None) -> None:
            if text:
                m = Message("recognizer_loop:utterance",
                            {"utterances": [text], "lang": lang})
                if not wait:  # the sender of a stream does not know what was heard
                    client.send(HiveMessage(HiveMessageType.BUS, payload=m))
                self.hm_protocol.handle_inject_agent_msg(m, client)
            else:
                LOG.info(f"No transcript for client: {client.peer}")
                client.send(HiveMessage(
                    HiveMessageType.BUS,
                    payload=Message("recognizer_loop:speech.recognition.unknown",
                                    {"error": "stt_failed"} if text is None else {})))

        self._submit(client.peer,
                     lambda: self.transcribe(pcm, sample_rate, sample_width, lang), reply, wait)

    def _reject_audio_format(self, sample_rate: int, sample_width: int,
                             client: "HiveMindClientConnection") -> None:
        """Refuse a payload whose stated format this node can not process (HIVEMIND-AUDIO-1 §2)."""
        LOG.error(f"Rejecting audio from {client.peer}: unsupported format "
                  f"({sample_rate}, {sample_width}), "
                  f"expected: ({SAMPLE_RATE}, {SAMPLE_WIDTH})")
        client.send(HiveMessage(
            HiveMessageType.BUS,
            payload=Message("recognizer_loop:speech.recognition.unknown",
                            {"error": "unsupported_audio_format",
                             "sample_rate": SAMPLE_RATE,
                             "sample_width": SAMPLE_WIDTH})))

    # ── one-shot STT ──────────────────────────────────────────────────────
    def handle_stt_transcribe_request(self, bin_data: bytes, sample_rate: int,
                                      sample_width: int, lang: str,
                                      client: "HiveMindClientConnection") -> None:
        """Transcribe one payload and return ``transcribe.response``."""
        LOG.debug(f"Received binary STT input: {len(bin_data)} bytes")
        if (_detect_container(bin_data) != WAV
                and not _is_supported_audio_format(sample_rate, sample_width)):
            self._reject_audio_format(sample_rate, sample_width, client)
            return
        lang = self._audio_lang(lang, client.sess.lang)

        def reply(text: str | None) -> None:
            transcriptions = [(text, 1.0)] if text else []
            m = Message("recognizer_loop:transcribe.response",
                        {"transcriptions": transcriptions, "lang": lang})
            if text is None:
                m.data["error"] = "stt_failed"
            client.send(HiveMessage(HiveMessageType.BUS, payload=m))

        self._submit(client.peer,
                     lambda: self.transcribe(bin_data, sample_rate, sample_width, lang), reply)

    def handle_stt_handle_request(self, bin_data: bytes, sample_rate: int,
                                  sample_width: int, lang: str,
                                  client: "HiveMindClientConnection") -> None:
        """Transcribe one payload and inject the utterance into the agent.

        The transport waits here, so that no later message of the peer reaches
        the agent before the utterance (HIVEMIND-BRIDGE-1 §6).
        """
        LOG.debug(f"Received binary STT input: {len(bin_data)} bytes")
        if (_detect_container(bin_data) != WAV
                and not _is_supported_audio_format(sample_rate, sample_width)):
            self._reject_audio_format(sample_rate, sample_width, client)
            return
        self._transcribe_and_inject(bin_data, sample_rate, sample_width,
                                    self._audio_lang(lang, client.sess.lang), client, wait=True)

    # ── base64 STT/TTS over the OVOS bus ──────────────────────────────────
    def handle_agent_message(self, message: Message,
                             client: "HiveMindClientConnection") -> bool:
        """Take the audio requests of a satellite off the agent bus.

        An OVOS service on the same bus then does not answer them too. A request
        that needs a server that is not configured is left to the bus.
        """
        if self.asr_uri and message.msg_type == "recognizer_loop:b64_audio":
            self.handle_audio_b64(message)
        elif self.asr_uri and message.msg_type == "recognizer_loop:b64_transcribe":
            self.handle_transcribe_b64(message)
        elif self.tts_uri and message.msg_type in ("speak:b64_audio", SpecMessage.SPEAK_B64):
            self.handle_speak_b64(message)
        elif self.tts_uri and message.msg_type == "speak:synth":
            self.handle_speak_synth(message)
        else:
            return False
        return True

    def transcribe_b64_audio(self, message: Message) -> list[tuple[str, float]] | None:
        """Transcribe the base64 audio field of an STT bus message. None on failure.

        The field carries a WAV file or headerless PCM, by default mono signed
        16-bit at 16 kHz. The ``sample_rate`` and ``sample_width`` fields of the
        message state another format of the PCM.
        """
        b64audio = message.data["audio"]
        lang = self._audio_lang(message.data.get("lang"), get_message_lang(message))
        sample_rate = message.data.get("sample_rate", SAMPLE_RATE)
        sample_width = message.data.get("sample_width", SAMPLE_WIDTH)
        pcm = pybase64.b64decode(b64audio)
        text = self.transcribe(pcm, sample_rate, sample_width, lang)
        if text is None:
            return None
        return [(text, 1.0)] if text else []

    def get_b64_tts(self, message: Message) -> str | None:
        wav = self.synthesize(message.data["utterance"], get_message_lang(message))
        if wav is None:
            return None
        return pybase64.b64encode(wav).decode("utf-8")

    def handle_audio_b64(self, message: Message):
        lang = self._audio_lang(message.data.get("lang"), get_message_lang(message))

        def reply(transcriptions: list[tuple[str, float]] | None) -> None:
            if transcriptions:
                msg = message.forward("recognizer_loop:utterance",
                                      {"utterances": [u[0] for u in transcriptions],
                                       "lang": lang})
                if client is None:
                    self.hm_protocol.agent_protocol.bus.emit(msg)
                    return
                try:
                    bus = self.hm_protocol.get_bus(client)
                except ConnectionError as e:
                    LOG.error(f"Can not give the utterance of {client.peer} to the agent: {e}")
                    error = {"error": "backend_unavailable"}
                else:
                    bus.emit(msg)
                    return
            else:
                error = {"error": "stt_failed"} if transcriptions is None else {}
            msg = message.reply("recognizer_loop:speech.recognition.unknown", error)
            if client is None:  # the audio came from the agent itself
                self.hm_protocol.agent_protocol.bus.emit(msg)
            else:
                client.send(HiveMessage(HiveMessageType.BUS, msg))

        client = self.hm_protocol.clients.get(message.context.get("source"))
        self._submit(client.peer if client else None,
                     lambda: self.transcribe_b64_audio(message), reply)

    def handle_transcribe_b64(self, message: Message):
        client = self._source_client(message)
        if client is None:
            return

        def reply(transcriptions: list[tuple[str, float]] | None) -> None:
            msg = message.reply("recognizer_loop:b64_transcribe.response",
                                {"lang": self._audio_lang(
                                    message.data.get("lang"), get_message_lang(message)),
                                 "transcriptions": transcriptions or []})
            if transcriptions is None:
                msg.data["error"] = "stt_failed"
            if msg.context.get("destination") is None:
                msg.context["destination"] = "skills"
            client.send(HiveMessage(HiveMessageType.BUS, msg))

        self._submit(client.peer, lambda: self.transcribe_b64_audio(message), reply)

    def handle_speak_b64(self, message: Message):
        client = self._source_client(message)
        if client is None:
            return

        # the answer has the namespace of the request
        spec = message.msg_type == SpecMessage.SPEAK_B64
        answer = SpecMessage.AUDIO_SPEECH.value if spec else "speak:b64_audio.response"

        def reply(audio: str | None) -> None:
            msg = message.reply(answer, {**message.data, "audio": audio})
            if msg.context.get("destination") is None:
                msg.context["destination"] = "audio"
            client.send(HiveMessage(HiveMessageType.BUS, msg))
            if spec and audio and message.data.get("listen"):  # OVOS-AUDIO-1 §3.4
                client.send(HiveMessage(HiveMessageType.BUS,
                                        msg.forward(SpecMessage.MIC_LISTEN.value)))

        self._submit(client.peer, lambda: self.get_b64_tts(message), reply,
                     speech_bytes=len(message.serialize()))

    def handle_speak_synth(self, message: Message):
        client = self._source_client(message)
        if client is None:
            return
        lang = get_message_lang(message)
        utterance = message.data["utterance"]

        def reply(wav: bytes | None) -> None:
            if wav is None:
                client.send(HiveMessage(
                    HiveMessageType.BUS,
                    payload=Message("speak:synth.error", {"utterance": utterance})))
                return
            client.send(HiveMessage(HiveMessageType.BINARY,
                                    payload=wav,
                                    metadata={"lang": lang,
                                              # the satellite saves the audio
                                              # under this name and plays it later
                                              "file_name": f"{hashlib.md5(wav).hexdigest()}.wav",
                                              "utterance": utterance},
                                    bin_type=HiveMindBinaryPayloadType.TTS_AUDIO))

        self._submit(client.peer, lambda: self.synthesize(utterance, lang), reply,
                     speech_bytes=len(message.serialize()))
