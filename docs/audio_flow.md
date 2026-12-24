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
| `recognizer_loop:b64_audio` | `handle_audio_b64()` | Transcribe base64 PCM. Emit an utterance on the agent bus. Without a transcript, answer the satellite. |
| `recognizer_loop:b64_transcribe` | `handle_transcribe_b64()` | Transcribe base64 PCM. Reply with the transcript. |

The OVOS services `ovos-dinkum-listener` and `ovos-audio` listen for some of these
messages on the agent bus. `hivemind-core` offers each message of a satellite to
`handle_agent_message()` first. The plugin takes the four requests, and they do not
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

The default format is mono signed 16-bit PCM at 16 kHz (HIVEMIND-AUDIO-1 §2).
There is no resampling: a frame whose stated sample rate or width this node
cannot process is rejected with a `recognizer_loop:speech.recognition.unknown`
message carrying `{"error": "unsupported_audio_format", ...}`, not misread into a
wrong transcript. For a continuous stream the refusal is sent once per peer, not
once per chunk. Configure the satellite to match.

### The base64 audio field

The `audio` field of `recognizer_loop:b64_audio` and
`recognizer_loop:b64_transcribe` carries base64 of **headerless PCM**, not of a
WAV file. The format is the HIVEMIND-AUDIO-1 §2 default, mono signed 16-bit at
16 kHz, and the `sample_rate` and `sample_width` fields of the same message
override it. A container states its own format, so those two fields are the
proof that this field is PCM.

A payload that starts with a container header is refused: the transcription
result is empty and the reason is logged at error level. It is not read,
because a 44-byte WAV header would count as audio and put a click in front of
the utterance.

The refusal is not particular to this field. It is in `transcribe()`, the one
method every audio surface of this node reaches the ASR server through, so the
`RAW_AUDIO` stream and both binary STT tags refuse a container as well. §2
names them in one sentence, and they all carry headerless PCM.

The detected containers are RIFF and RF64 (any form id, so AVI as well as
WAVE), Ogg, FLAC, and MP3 with an ID3 tag. An MP3 with no ID3 tag is NOT
detected, on purpose: its frame sync is two bytes, `ff fb`, and read as a
little-endian 16-bit sample that is the ordinary value -1025, so matching it
would refuse real speech. A refused utterance costs more than an undetected
container that no sender in the fleet produces.

Nothing reads a format OUT of a header. HIVEMIND-AUDIO-1 §7 forbids it: "treat
the payload bytes as self-describing — the tag and metadata are the only
description". The rate and the width always come from the tag metadata or the
message.

The other direction is not the same. `speak:b64_audio.response` and the
`TTS_AUDIO` binary frame both carry a complete WAV file, because the satellite
plays that audio and needs its format in it.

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
When the agent bus is down, `recognizer_loop:b64_audio` gets
`recognizer_loop:speech.recognition.unknown` with `"error": "backend_unavailable"`.

A failed synthesis gives `speak:synth.error` for `speak:synth`, and a null `audio`
field in `speak:b64_audio.response` for `speak:b64_audio`.

The `file_name` of a `TTS_AUDIO` frame comes from the audio content, so two
different replies have different names.

---
[Home](index.md) · [Configuration →](configuration.md)
