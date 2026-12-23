# Configuration Reference
<!-- agent-hint
covers: each key of the plugin block
source: hivemind_wyoming_binary_protocol/protocol.py
generated: no
verify: for k in $(grep -o '^| `[a-z_]*' docs/configuration.md | tr -d '|` '); do grep -qE "\"$k\"|[{]kind[}]_${k#*_}" hivemind_wyoming_binary_protocol/protocol.py || exit 1; done
see: operations.md
-->

The plugin is configured under the `binary_protocol` key in
`~/.config/hivemind-core/server.json`.

```json
{
  "binary_protocol": {
    "module": "hivemind-wyoming-binary-protocol-plugin",
    "hivemind-wyoming-binary-protocol-plugin": {
      "asr_uri": "tcp://127.0.0.1:10300",
      "tts_uri": "tcp://127.0.0.1:10200",
      "tts_voice": "en_US-lessac-medium"
    }
  }
}
```

## Keys

| Key | Default | Description |
|---|---|---|
| `asr_uri` | none | Wyoming ASR server URI, e.g. `tcp://host:10300`. |
| `asr_host` | none | ASR host, used when `asr_uri` is absent. |
| `asr_port` | `10300` | ASR port, paired with `asr_host`. |
| `tts_uri` | none | Wyoming TTS server URI, e.g. `tcp://host:10200`. |
| `tts_host` | none | TTS host, used when `tts_uri` is absent. |
| `tts_port` | `10200` | TTS port, paired with `tts_host`. |
| `tts_voice` | none | Voice name passed to the TTS server. |
| `lang` | none | Language of audio that states none, for all satellites. |
| `timeout` | `60` | Seconds that one request to a Wyoming server can take. |

Give each server either a full `*_uri` or a `*_host` (the port then defaults to
the standard Wyoming port). A URI takes precedence over host and port. With no
ASR server configured, speech-to-text is disabled and logged. With no TTS server,
text-to-speech is disabled and logged.

## Language of the audio

Speech-to-text uses the first of these languages:

1. the `lang` of the request
2. the `lang` key of the plugin
3. the language that the satellite declares in its session

A satellite declares `en-US` when nobody chose a language. When your satellites
speak one other language, set the key:

```json
{"lang": "pt-PT"}
```

When your satellites speak more than one language, do not set the key. Set `lang`
in `mycroft.conf` on each satellite.

A microphone stream has no field for a language, so it uses the key or the
session. The answer and the utterance carry the language that was used.
Text-to-speech does not use the key.

## Choosing a voice

`tts_voice` is passed straight to the Wyoming TTS server as the voice name. For
`wyoming-piper` this is a Piper voice such as `en_US-lessac-medium` or
`en_GB-alba-medium`. Omit it to let the server choose the voice:
the request then carries the language of the reply.

## Format

The stream format is mono signed 16-bit PCM at 16 kHz. A WAV file is converted to it.
A binary payload of bare samples states its sample rate and width, and another format is
rejected. See [Audio format](audio_flow.md#audio-format).

---
[← Audio flow](audio_flow.md) · [Home](index.md) · [Operations →](operations.md)
