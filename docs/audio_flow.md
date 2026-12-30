# Audio Flow
<!-- agent-hint
covers: the audio modes, the segmentation and the Wyoming exchange
source: hivemind_wyoming_binary_protocol/protocol.py, client.py
generated: no
verify: grep -q 'SILENCE_FLUSH_MS = 800' hivemind_wyoming_binary_protocol/protocol.py && grep -v '^verify:' docs/audio_flow.md | grep -q '800 ms'
see: configuration.md
-->

The plugin implements `BinaryDataHandlerProtocol` from `hivemind-plugin-manager`.
When a satellite sends a binary frame, `hivemind-core` dispatches it here based on
the `HiveMindBinaryPayloadType` tag. The speech backend is a pair of
[Wyoming](https://github.com/rhasspy/wyoming) servers reached over TCP.

## Inbound binary types

| Type | Handler | Description |
|---|---|---|
| Microphone audio chunks | `handle_microphone_input()` | Continuous raw PCM. Buffered and segmented, then transcribed. |
| STT transcription request | `handle_stt_transcribe_request()` | One-shot. Returns `recognizer_loop:transcribe.response`. |
| STT handle request | `handle_stt_handle_request()` | One-shot. Injects `recognizer_loop:utterance` into the agent. |

## Audio requests in bus messages

| Bus event | Handler | Description |
|---|---|---|
| `speak:synth` | `handle_speak_synth()` | Synthesize TTS. Send a binary WAV frame to the satellite. |
| `speak:b64_audio` | `handle_speak_b64()` | Synthesize TTS. Send base64 WAV as a bus message. |
| `ovos.utterance.speak.b64` | `handle_speak_b64()` | The specification name of `speak:b64_audio`. The answer is `ovos.audio.speech`, then `ovos.mic.listen` when the request has `"listen": true`. |
| `recognizer_loop:b64_audio` | `handle_audio_b64()` | Transcribe base64 audio. Emit an utterance on the agent bus. Without a transcript, answer the satellite. |
| `recognizer_loop:b64_transcribe` | `handle_transcribe_b64()` | Transcribe base64 audio. Reply with the transcript. |

The OVOS services `ovos-dinkum-listener` and `ovos-audio` listen for some of these
messages on the agent bus. `hivemind-core` offers each message of a satellite to
`handle_agent_message()` first. The plugin takes these requests, and they do not
reach the agent bus. So the satellite gets one answer, also when a full OVOS runs on
the same bus. A request that needs a Wyoming server that is not configured is left to
the bus. Without that server, the plugin does not listen there for a type that OVOS
answers, so OVOS gives the only answer. `speak:synth` then gets `speak:synth.error`,
because no OVOS service answers it.

The STT requests of one satellite run in order, on a thread of that satellite. The speech
requests run in order on a second thread, so what the user says does not wait for the
synthesis of a long answer. The transport does not wait. A message for the agent that the satellite sends after
`recognizer_loop:b64_audio` can reach the agent before the utterance.

A `hivemind-core` that does not offer messages emits the requests on the agent bus. The
plugin also listens there, and it then answers a request that an OVOS service answers
too.

## Microphone stream

```
satellite mic → RAW_AUDIO frames → hivemind-core
                                     │
                                     └─ per-peer buffer + silence segmentation
                                           │
                                           └─ Wyoming ASR server (Transcript)
                                                 │
                                                 └─ recognizer_loop:utterance
                                                       └─ injected into the agent
```

### Segmentation

A raw microphone stream carries no turn boundaries, and this plugin runs no OVOS
listener and no VAD model. Frames are accumulated per peer and segmented by
amplitude: the mean absolute amplitude of each frame is compared with a silence
threshold. Once speech is seen, a run of trailing silence (`SILENCE_FLUSH_MS`,
about 800 ms) ends the utterance and the buffer is sent to the ASR server. Speech
longer than 30 seconds is sent in parts. Silence before the speech is not sent,
except its last second. A satellite that runs its own voice
detection can send `recognizer_loop:record_end` to flush immediately, which gives
a precise cut without waiting for the silence timer.

This is a deliberately simple heuristic. It is correct for a push-to-talk or
VAD-gated satellite and adequate for an always-open mic in a quiet room. For
tighter control, do voice detection on the satellite and end each turn with
`record_end`.

### Audio format

Send bare samples of mono signed 16-bit PCM at 16 kHz, the default format of HiveMind
(HIVEMIND-AUDIO-1 §2). Bare samples are audio data without a file header. The plugin also reads a
WAV file in their place, at any rate of the table below.

**A WAV file** states its own format. The plugin reads the rate, the width and the
channels from the header, and converts the audio to mono 16-bit at 16 kHz for the ASR server.
It does not use a rate or a width in the metadata or in the message then. HiveMind-voice-relay
before 1.4.2 sends a WAV file with its default `stt_transport`, and works without a change.

| Property of the WAV file | Accepted |
|---|---|
| Sample rate | 8000 Hz to 384000 Hz |
| Samples | integer PCM of 8, 16, 24 or 32 bits |
| Channels | one or more. The plugin mixes them to one. |

Other samples, for example float or mu-law, are refused. With Python 3.11, a file with the
extensible header (`WAVE_FORMAT_EXTENSIBLE`) is refused too. ffmpeg writes that header for 24-bit
and 32-bit samples, for more than two channels, and for high rates such as 96000 Hz.

**Bare samples** do not state their format. The metadata of a binary frame states the `sample_rate` in Hz
and the `sample_width` in bytes, by default 16000 and 2. The plugin does not convert bare samples, and
refuses a binary frame that states another format. No field states the channels, so mix stereo to mono before you send it.

### WAV files in a microphone stream

Each frame has bare samples or is a complete WAV file. When one WAV file is split over several
frames, only the first frame has the header. That file must be mono 16-bit at 16 kHz.

### The base64 audio field

The `audio` field of `recognizer_loop:b64_audio` and
`recognizer_loop:b64_transcribe` carries base64 of a WAV file or of bare mono samples.
For bare samples in another format than the default, the message has the fields
`sample_rate` and `sample_width`. The ASR server gets these samples without a conversion.

### Other containers

Ogg, FLAC, RF64, AVI, and MP3 with an ID3 tag are refused. In a microphone stream the plugin finds
them only at the start of an utterance. Each other format, for example WebM, AAC
or MP3 without an ID3 tag, is not detected: its bytes go to the ASR server as samples.

### Answers to refused audio

| Audio | Answer to the satellite |
|---|---|
| Bare samples in a binary frame, with metadata that is not 16000 Hz and 2 bytes. In a microphone stream, also a WAV file that the plugin can not read. | `recognizer_loop:speech.recognition.unknown` with `error: unsupported_audio_format`. Its `sample_rate` and `sample_width` fields are the format that the plugin accepts. A request for a transcript gets this message and no `transcribe.response`. |
| In a request, a WAV file that the plugin can not read. Another container. | the answer of a [failed recognition](#what-the-satellite-receives), with `error: stt_failed` |

A microphone stream in a refused format gets the first answer once, not once for each frame.
To correct `unsupported_audio_format`, record at 16000 Hz with 16-bit samples, or send a WAV file.

### Audio to the satellite

`speak:b64_audio.response` and the `TTS_AUDIO` binary frame both carry a complete WAV file.

## The Wyoming exchange

### ASR

```
open AsyncClient.from_uri(asr_uri)
  → Transcribe(language=lang)
  → AudioStart(rate, width, channels)
  → AudioChunk(audio=...)   × N
  → AudioStop()
  ← read events until Transcript  → .text
```

### TTS

```
open AsyncClient.from_uri(tts_uri)
  → Synthesize(text, voice name or language)
  ← AudioStart(rate, width, channels)
  ← AudioChunk(audio=...)   × N   (concatenated)
  ← AudioStop()
```

The concatenated PCM is wrapped in a WAV (RIFF) container before it is returned
to the satellite, so the satellite receives the same audio shape the OVOS-backed
sibling sends. Both exchanges run in short-lived connections, on two threads
for each satellite (STT and speech), so a slow server does not hold the other satellites.

There is one exception. When a satellite sends an utterance for the agent as one
binary payload (`STT_AUDIO_HANDLE`), the transport waits until the utterance is on
the agent bus. Messages from one satellite must reach the bus in the order received
(HIVEMIND-BRIDGE-1 §6), so a stop cannot overtake the speech before it. The other
satellites wait during this time. The wait includes the earlier STT requests of that
satellite, at most eight, and each one can take `timeout` seconds. Set a short
`timeout` when one server has many satellites. Speech in a microphone stream does not have this guarantee.

An `Error` event, a connection failure, a request longer than `timeout` or a missing
Transcript gives a logged error. At most eight STT requests of one satellite wait. The
next one fails at once. Speech requests have no limit on their number, because a long
answer is one request for each sentence and a satellite drops a sentence that fails. The
speech requests of one satellite that wait can use 16 MiB, and the next one fails at once.

## What the satellite receives

A microphone stream that has words gives the satellite a
`recognizer_loop:utterance` message with the transcript, and gives the same
utterance to the agent. A binary `STT_AUDIO_HANDLE` payload gives the utterance to
the agent only.

A failed recognition has `"error": "stt_failed"` in its answer:
`recognizer_loop:speech.recognition.unknown`,
`recognizer_loop:transcribe.response` or
`recognizer_loop:b64_transcribe.response`. Audio without words has no `error` field.
The cause is the audio or the ASR server: not available, too slow or, for a binary frame, not
configured. The log of hivemind-core shows which one.
When the agent bus is down, `recognizer_loop:b64_audio` gets
`recognizer_loop:speech.recognition.unknown` with `"error": "backend_unavailable"`.

A failed synthesis gives `speak:synth.error` for `speak:synth`, and a null `audio`
field in `speak:b64_audio.response` for `speak:b64_audio`.

The `file_name` of a `TTS_AUDIO` frame comes from the audio content, so two
different replies have different names.

---
[Home](index.md) · [Configuration →](configuration.md)
