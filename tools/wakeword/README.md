# FRIDAY wake words and offline speech models

## Set up a wake word

Say **Hey Friday** with a model trained for that phrase. Until a model is installed, **Ctrl+Alt+Space** starts a microphone turn. **Ctrl+Alt+H** toggles hands-free listening, and **Ctrl+Alt+M** toggles spoken output. Adjust **Sensitivity** and **Cooldown** in desktop Settings under **Voice options**. Lower detection thresholds accept more audio. Start with the default values and test intended wakes and near-misses in the room where FRIDAY runs.

In PowerShell at the repository root, download the two shared openWakeWord ONNX models once. They are public model weights. Runtime recognition reads local files.

```powershell
$FridayWake = Join-Path (Get-Location) 'memory/wakeword'
New-Item -ItemType Directory -Path $FridayWake -Force
$FridayOwwRelease = 'https://github.com/dscripka/openWakeWord/releases/download/v0.5.1'
foreach ($FridayAsset in 'melspectrogram.onnx','embedding_model.onnx') {
    curl.exe --fail --location "$FridayOwwRelease/$FridayAsset" --output (Join-Path $FridayWake $FridayAsset)
    if ($LASTEXITCODE) { throw "Could not download $FridayAsset" }
}
```

Copy a trusted, openWakeWord-compatible **single-keyword ONNX** file for your chosen phrase into that directory as `friday.onnx`. If you chose another phrase, use that phrase when talking and add it to the existing `WAKE_PHRASES` setting so that FRIDAY can remove the invocation words from a one-breath command. Restart the backend after changing the model or phrase.

The upstream package ships several alternative models, including **Hey Mycroft**. The upstream collection does not include a Friday model. The community **Hey Friday** model requires sign-in and publishes 44.2% clean recall on its synthetic test set. Local training and validation are preferable when you intend to rely on hands-free use. [openWakeWord release and training documentation](https://github.com/dscripka/openWakeWord) · [Community model and benchmark](https://openwakeword.com/library/3814)

## Train a Hey Friday model locally

1. On Linux x86-64 or in WSL2 with Python 3.10, create a dedicated training directory and virtual environment. The commands below install the CPU training stack. A CUDA build of the same PyTorch and torchaudio versions can speed up longer runs. [PyTorch installation commands](https://pytorch.org/get-started/previous-versions/)

   ```bash
   mkdir -p ~/friday-wake-training
   cd ~/friday-wake-training
   python3.10 -m venv .venv
   source .venv/bin/activate
   python -m pip install torch==2.5.1 torchaudio==2.5.1 --index-url https://download.pytorch.org/whl/cpu
   python -m pip install notebook numpy==1.26.4 pyarrow==20.0.0 huggingface-hub==0.25.2 onnx==1.17.0
   curl --fail --location --output automatic_model_training.ipynb \
     https://raw.githubusercontent.com/dscripka/openWakeWord/v0.6.0/notebooks/automatic_model_training.ipynb
   python -m notebook automatic_model_training.ipynb
   ```

2. Run the notebook’s **Environment Setup** and **Download Data** sections with the local kernel. Change the clone commands to `git clone --branch v0.6.0 https://github.com/dscripka/openWakeWord openwakeword` and `git clone --branch v2.0.0 https://github.com/rhasspy/piper-sample-generator`. Use the Piper checkpoint URL in the notebook. Skip the `tensorflow-cpu`, `tensorflow_probability`, and `onnx_tf` installs, which serve the optional TFLite conversion. The notebook uses public room impulses, background audio, precomputed negative features, and synthetic Piper voices. Download those assets before disconnecting. [Pinned training notebook](https://github.com/dscripka/openWakeWord/blob/v0.6.0/notebooks/automatic_model_training.ipynb) · [Pinned Piper generator](https://github.com/rhasspy/piper-sample-generator/tree/v2.0.0)
3. In **Define Training Configuration**, set `config["target_phrase"] = ["hey friday"]` and `config["model_name"] = "friday"`. Start with `config["n_samples"] = 20000` and `config["n_samples_val"] = 2000` if time and disk permit. Add `config["custom_negative_phrases"] = ["Friday", "this Friday", "next Friday", "hey Freddie", "good Friday", "fire away"]`. Run the cell that writes `my_model.yaml`.
4. Run the notebook’s **Generate**, **Augment**, and **Train** cells or run this command from the training directory. It writes `my_custom_model/friday.onnx` before attempting TFLite conversion. A conversion error after the ONNX file appears is expected with the environment above. [Upstream ONNX export](https://github.com/dscripka/openWakeWord/blob/v0.6.0/openwakeword/train.py#L885-L891)

   ```bash
   python openwakeword/openwakeword/train.py --training_config my_model.yaml \
     --generate_clips --augment_clips --train_model
   ```

5. Copy only the trained ONNX model to FRIDAY’s `memory/wakeword/friday.onnx`. With FRIDAY listening, try natural requests at working distance, sentences containing the day Friday, and FRIDAY’s own spoken replies. Raise the threshold if near-misses activate the model. If the model does not work in your room, use push-to-talk while you adjust training data.

## Prepare speech recognition

The recognition engines read local model caches. The default is Parakeet, with bounded decoding threads and microphone input processed during the utterance. Install the model you plan to use once while connected. For Parakeet and the faster-whisper alternative, run these cache commands from the FRIDAY root.

```powershell
venv/Scripts/python.exe -c "from onnx_asr.loader import Manager; Manager(providers=['CPUExecutionProvider']).create_asr('nemo-parakeet-tdt-0.6b-v2', quantization='int8', offline=False)"
venv/Scripts/python.exe -c "from huggingface_hub import snapshot_download; snapshot_download('Systran/faster-whisper-small')"
```

For a smaller streaming model, download the 40 MB **vosk-model-small-en-us-0.15** ZIP, extract its directory to `memory/voice-models`, and set `VOICE_STT_ENGINE=vosk` in `.env`. `VOSK_MODEL_PATH` can point to an existing extracted directory. To use Whisper with confirmed course, faculty, app, and project hints from the life graph, select `VOICE_STT_ENGINE=faster-whisper`. Whisper accepts the hints without restricting general speech to a fixed command list. [Vosk model list](https://alphacephei.com/vosk/models) · [faster-whisper transcription options](https://github.com/SYSTRAN/faster-whisper/blob/v1.2.1/faster_whisper/transcribe.py)

## Run the recorded wake fixtures

The fixture test uses the upstream **Hey Mycroft** detector, one recorded hit, and a recorded Alexa miss. From the FRIDAY root, direct pytest to a directory that contains the two shared ONNX files, `hey_mycroft_v0.1.onnx` from the same release, and these two upstream WAV files. [Recorded Mycroft clip](https://github.com/dscripka/openWakeWord/blob/v0.6.0/tests/data/hey_mycroft_test.wav) · [Recorded Alexa clip](https://github.com/dscripka/openWakeWord/blob/v0.6.0/tests/data/alexa_test.wav)

```powershell
$env:FRIDAY_WAKE_FIXTURES = 'C:\path\to\openwakeword-fixtures'
venv/Scripts/python.exe -m pytest tests/test_voice_models.py -q
```
