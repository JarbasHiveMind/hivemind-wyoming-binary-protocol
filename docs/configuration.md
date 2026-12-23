# Configuration Reference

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
| `asr_uri` | — | Wyoming ASR server URI, e.g. `tcp://host:10300`. |
| `asr_host` | — | ASR host, used when `asr_uri` is absent. |
| `asr_port` | `10300` | ASR port, paired with `asr_host`. |
| `tts_uri` | — | Wyoming TTS server URI, e.g. `tcp://host:10200`. |
| `tts_host` | — | TTS host, used when `tts_uri` is absent. |
| `tts_port` | `10200` | TTS port, paired with `tts_host`. |
| `tts_voice` | — | Voice name passed to the TTS server. |
| `lang` | the `lang` of `mycroft.conf` | Language of audio that states none. |
| `timeout` | `60` | Seconds that one request to a Wyoming server can take. |

Give each server either a full `*_uri` or a `*_host` (the port then defaults to
the standard Wyoming port). A URI takes precedence over host and port. With no
ASR server configured, speech-to-text is disabled and logged; with no TTS server,
text-to-speech is disabled and logged.

## Language of the audio

The ASR server gets the `lang` of the request. A microphone stream and a request
without `lang` use the `lang` key of the plugin. The answer and the utterance
carry the same language. For Portuguese, set:

```json
{"lang": "pt-PT"}
```

A satellite declares `en-US` in its session when nobody chose a language. For
this reason, speech-to-text does not use the language of the session.
Text-to-speech uses it when the message has no `lang`.

## Choosing a voice

`tts_voice` is passed straight to the Wyoming TTS server as the voice name. For
`wyoming-piper` this is a Piper voice such as `en_US-lessac-medium` or
`en_GB-alba-medium`. Omit it to let the server choose the voice:
the request then carries the language of the reply.

## Format

The stream format is mono signed 16-bit PCM at 16 kHz. A binary payload states
its own sample rate and width; another format is rejected rather than misread.

---
[← Audio flow](audio_flow.md) · [Home](../README.md) · [Operations →](operations.md)
