Wake-word feature models from openWakeWord v0.5.1
(https://github.com/dscripka/openWakeWord), Apache-2.0.
melspectrogram.onnx + embedding_model.onnx turn 16 kHz audio into speech
embeddings; oziel/wake.py matches those against the owner's own takes.

speaker.onnx is WeSpeaker's ResNet34-LM speaker model trained on VoxCeleb
(https://github.com/wenet-e2e/wespeaker), Apache-2.0. oziel/voiceprint.py
turns speech into a 256-number voiceprint so the wake word only answers
the owner's voice.
