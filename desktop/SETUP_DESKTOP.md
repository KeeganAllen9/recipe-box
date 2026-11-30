# GPU gate on the desktop

`gpu_gate.py` takes over port 11434 and passes everything through to Ollama, which moves to
127.0.0.1:11433. When the recipe script sends dish photos, the gate holds new Ollama requests,
lets running ones finish, unloads the 9b, renders every photo with SDXL-Turbo in a separate
process, ends that process so its VRAM is fully freed, loads the 9b back (still kept loaded
forever, 16k context), then lets the held requests through. Nothing on the laptop changes, it
all still points at `ihatewindows:11434`.

The embedding instance on 11436 and the guard on 11435 aren't touched.

## 1. Files and Python

    mkdir -p ~/gpu-gate && cd ~/gpu-gate
    # copy desktop/gpu_gate.py from the recipe-box repo into ~/gpu-gate
    python3 -m venv venv
    venv/bin/pip install torch --index-url https://download.pytorch.org/whl/cu124
    venv/bin/pip install diffusers transformers accelerate safetensors aiohttp pillow huggingface_hub

## 2. The image model (about 7 GB, into ~/.cache/huggingface)

    venv/bin/python gpu_gate.py --download

SDXL-Turbo's license allows personal, non-commercial use, which this is.

## 3. Move Ollama to 11433

    sudo systemctl edit ollama

Add this (if there's already an OLLAMA_HOST line, like 0.0.0.0, replace it)

    [Service]
    Environment="OLLAMA_HOST=127.0.0.1:11433"

then

    sudo systemctl restart ollama

Your 11434 is briefly unavailable from here until step 4 is running.

## 4. Run the gate as a service

`sudo nano /etc/systemd/system/gpu-gate.service`, with your username and home path

    [Unit]
    Description=GPU gate in front of Ollama
    After=ollama.service
    Requires=ollama.service

    [Service]
    User=YOUR_USER
    WorkingDirectory=/home/YOUR_USER/gpu-gate
    ExecStart=/home/YOUR_USER/gpu-gate/venv/bin/python gpu_gate.py
    Restart=on-failure

    [Install]
    WantedBy=multi-user.target

then

    sudo systemctl daemon-reload
    sudo systemctl enable --now gpu-gate
    journalctl -u gpu-gate -f        # to watch it

## 5. Check

From the laptop, `http://ihatewindows:11434/gate/status` should say "passing through", and
Witsy and local-reader should work like before. Then on the laptop, in Recipe_Box,

    python tools\ingest.py --touch-up

runs the existing pork photo through it. It shows the original and the AI version side by side
and asks which to keep.

## Tuning

Environment lines in the service file, `Environment="GATE_STRENGTH=0.4"`:

- `GATE_STRENGTH` is how much the model may change the photo. 0.3 is a light cleanup, 0.5 starts
  re-imagining it. Default 0.4.
- `GATE_MAX_SIDE` is the output's longest side, default 768 (SDXL-Turbo works best around here).
- `GATE_STEPS` defaults to 5.

Loading the image model from disk takes roughly 10-30 s per batch, and each photo a few seconds.
The 9b is gone for that whole stretch, and requests to it wait instead of failing.

If the gate ever misbehaves, `sudo systemctl stop gpu-gate` and set Ollama back to its old
OLLAMA_HOST to go back to how things were.
