# hivemind-wyoming-binary-protocol
<!-- agent-hint
covers: what the plugin does, which binary plugin to choose and how to start it
source: hivemind_wyoming_binary_protocol/protocol.py, pyproject.toml
generated: no
verify: grep -q '\"hivemind-wyoming-binary-protocol-plugin\"' pyproject.toml && grep -v '^verify:' README.md | grep -q 'hivemind-wyoming-binary-protocol-plugin' && grep -v '^verify:' README.md | grep -q 'hivemind-mic-sat$'
see: docs/index.md
-->

A binary audio plugin for [hivemind-core](https://github.com/JarbasHiveMind/HiveMind-core).
Speech-to-text and text-to-speech run on [Wyoming](https://github.com/rhasspy/wyoming) servers,
the protocol of Home Assistant voice. A satellite streams microphone audio to the HiveMind
server, and the satellite runs no speech models.

## Which binary plugin

hivemind-core loads one binary protocol plugin. Both plugins send the
transcripts, the errors and the speech to a satellite in the same messages. Only
hivemind-audio-binary-protocol also sends the wake word, the start and end of a recording, and the
listening sound.

| You need | Choose |
| :--- | :--- |
| the Wyoming servers that you have, for example those of Home Assistant | this plugin |
| speech models in a process or on a computer of their own | this plugin |
| a wake word on the server | [hivemind-audio-binary-protocol](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol) |
| a voice activity detection model on the server | hivemind-audio-binary-protocol |
| OVOS STT and TTS plugins in the server process, or audio transformers | hivemind-audio-binary-protocol |

This plugin has no wake word. In a microphone stream, each sound above a fixed level that ends
in silence is an utterance for the agent.

## Quickstart

You need:

- a Wyoming speech-to-text server and a Wyoming text-to-speech server. Use the ones that Home
  Assistant uses, or [wyoming-ovos-stt](https://github.com/OpenVoiceOS/wyoming-ovos-stt) and
  [wyoming-ovos-tts](https://github.com/OpenVoiceOS/wyoming-ovos-tts), or the `docker-compose.yml`
  of this repository.
- an agent. The default agent of hivemind-core is OVOS: it needs a running `ovos-core` and its
  messagebus on the same computer.

1. Install the plugin in the environment of hivemind-core:

   ```bash
   pip install --pre hivemind-core hivemind-wyoming-binary-protocol
   ```

2. Add the `binary_protocol` block to `~/.config/hivemind-core/server.json`, with the addresses
   of your servers:

   ```json
   {
     "binary_protocol": {
       "module": "hivemind-wyoming-binary-protocol-plugin",
       "hivemind-wyoming-binary-protocol-plugin": {
         "asr_uri": "tcp://127.0.0.1:10300",
         "tts_uri": "tcp://127.0.0.1:10200"
       }
     }
   }
   ```

3. Make the credentials of a satellite. The command shows an access key and a password:

   ```bash
   hivemind-core add-client --name my-satellite --allow recognizer_loop:utterance --allow speak:synth
   ```

4. Start the server. The log has the line `BinaryData protocol: WyomingBinaryProtocol`:

   ```bash
   hivemind-core listen
   ```

5. On the satellite computer, with Python 3.11 or later, install
   [hivemind-mic-satellite](https://github.com/JarbasHiveMind/hivemind-mic-satellite) with a
   microphone plugin and a voice activity plugin, save the identity, and start it. The ALSA plugin
   needs a C compiler and some headers, see [Operations](docs/operations.md):

   ```bash
   pip install --pre hivemind-mic-satellite ovos-microphone-plugin-alsa ovos-vad-plugin-silero
   hivemind-client --app mic-satellite set-identity --key <access-key> --password <password> \
       --host ws://<server-address> --port 5678
   hivemind-client --app mic-satellite test-identity
   hivemind-mic-sat
   ```

## Documentation

| Page | What you get there |
| :--- | :--- |
| [Documentation index](docs/index.md) | the pages in reading order |
| [Audio flow](docs/audio_flow.md) | the audio modes, the segmentation and the Wyoming events |
| [Configuration](docs/configuration.md) | each key, the language and the voice |
| [Operations](docs/operations.md) | the Wyoming servers, the satellite, tests and new plugins |

## Related projects

- [hivemind-core](https://github.com/JarbasHiveMind/HiveMind-core): the server that loads the plugin.
- [hivemind-plugin-manager](https://github.com/JarbasHiveMind/hivemind-plugin-manager): finds the plugin by its entry point.
- [rhasspy/wyoming](https://github.com/rhasspy/wyoming): the Wyoming protocol.

## License

Apache License 2.0. See [LICENSE](LICENSE).
