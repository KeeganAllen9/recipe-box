#!/usr/bin/env python3
"""GPU gate for the desktop.

Sits on port 11434 in front of Ollama (moved to 127.0.0.1:11433) and passes every request
through untouched, so nothing that talks to Ollama has to change. It also takes image jobs
at POST /image/render. When image jobs come in it

  1. holds new Ollama requests (they wait, they don't fail) and lets running ones finish
  2. unloads whatever Ollama has on the GPU, remembering how each model was loaded
  3. starts the image model in a child process and works through the whole image queue
  4. ends that process, so all of its VRAM is given back
  5. loads the same Ollama models again, same context size and keep-alive
  6. lets the held requests through

    python gpu_gate.py              run the gate
    python gpu_gate.py --download   fetch the image model ahead of time (about 7 GB)

Settings (environment variables)
    GATE_HOST / GATE_PORT    where the gate listens (0.0.0.0 / 11434)
    GATE_OLLAMA              where Ollama really is (http://127.0.0.1:11433)
    GATE_IMAGE_MODEL         Hugging Face model id (stabilityai/sdxl-turbo)
    GATE_STRENGTH            how much the image model may change a photo, 0-1 (0.4)
    GATE_STEPS               denoising steps (5)
    GATE_MAX_SIDE            longest side of the output in pixels (768)
"""
import asyncio
import base64
import io
import json
import logging
import math
import os
import sys
import time

LISTEN_HOST = os.environ.get("GATE_HOST", "0.0.0.0")
LISTEN_PORT = int(os.environ.get("GATE_PORT", "11434"))
OLLAMA = os.environ.get("GATE_OLLAMA", "http://127.0.0.1:11433").rstrip("/")
IMAGE_MODEL = os.environ.get("GATE_IMAGE_MODEL", "stabilityai/sdxl-turbo")
STRENGTH = float(os.environ.get("GATE_STRENGTH", "0.4"))
STEPS = int(os.environ.get("GATE_STEPS", "5"))
MAX_SIDE = int(os.environ.get("GATE_MAX_SIDE", "768"))
BATCH_GRACE_S = 3  # after the queue empties, wait this long for more jobs before giving the GPU back

log = logging.getLogger("gpu-gate")


# ---------------------------------------------------------------- image side (child process)

def load_pipe():
    if os.environ.get("GATE_FAKE_RENDER"):  # for testing the gate without a GPU
        time.sleep(1)
        return None
    import torch
    from diffusers import AutoPipelineForImage2Image
    pipe = AutoPipelineForImage2Image.from_pretrained(IMAGE_MODEL, torch_dtype=torch.float16, variant="fp16")
    pipe.enable_model_cpu_offload()  # keeps peak VRAM around 5 GB on an 8 GB card
    pipe.set_progress_bar_config(disable=True)
    return pipe


def render_one(pipe, job):
    from PIL import Image
    im = Image.open(io.BytesIO(base64.b64decode(job["image"]))).convert("RGB")
    w, h = im.size
    scale = MAX_SIDE / max(w, h)
    size = (max(64, int(w * scale) // 8 * 8), max(64, int(h * scale) // 8 * 8))
    im = im.resize(size, Image.LANCZOS)
    if pipe is None:
        time.sleep(0.5)
        buf = io.BytesIO()
        im.save(buf, "JPEG")
        return base64.b64encode(buf.getvalue()).decode()
    strength = min(1.0, max(0.05, float(job.get("strength") or STRENGTH)))
    steps = max(STEPS, math.ceil(1 / strength))  # img2img runs int(steps * strength) steps, needs at least 1
    out = pipe(prompt=job.get("prompt") or "a professional food photograph", image=im, strength=strength,
               num_inference_steps=steps, guidance_scale=0.0).images[0]
    buf = io.BytesIO()
    out.save(buf, "JPEG", quality=90)
    return base64.b64encode(buf.getvalue()).decode()


def child_main():
    """One job per stdin line, one result per stdout line. Exits when stdin closes."""
    out = sys.stdout
    sys.stdout = sys.stderr  # keep library chatter off the result stream
    try:
        pipe = load_pipe()
    except Exception as e:
        out.write(json.dumps({"fatal": f"couldn't load {IMAGE_MODEL}: {e}"}) + "\n")
        out.flush()
        return
    out.write(json.dumps({"ready": True}) + "\n")
    out.flush()
    for line in sys.stdin:
        try:
            res = {"image": render_one(pipe, json.loads(line))}
        except Exception as e:
            res = {"error": str(e)}
        out.write(json.dumps(res) + "\n")
        out.flush()


# ---------------------------------------------------------------- gate (main process)

HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers",
       "transfer-encoding", "upgrade", "host", "content-length"}


class Gate:
    def __init__(self):
        self.open = asyncio.Event()
        self.open.set()
        self.idle = asyncio.Event()
        self.idle.set()
        self.inflight = 0
        self.queue = asyncio.Queue()
        self.state = "passing through"
        self.held = 0
        self.session = None


def make_app():
    from aiohttp import web, ClientSession, ClientTimeout
    gate = Gate()

    async def proxy(request):
        if not gate.open.is_set():
            gate.held += 1
            try:
                await gate.open.wait()
            finally:
                gate.held -= 1
        gate.inflight += 1
        gate.idle.clear()
        try:
            body = await request.read()
            headers = {k: v for k, v in request.headers.items() if k.lower() not in HOP}
            async with gate.session.request(request.method, OLLAMA + request.path_qs,
                                            data=body or None, headers=headers) as up:
                resp = web.StreamResponse(status=up.status,
                                          headers={k: v for k, v in up.headers.items() if k.lower() not in HOP})
                await resp.prepare(request)
                async for chunk in up.content.iter_any():
                    await resp.write(chunk)
                await resp.write_eof()
                return resp
        finally:
            gate.inflight -= 1
            if gate.inflight == 0:
                gate.idle.set()

    async def render(request):
        data = await request.json()
        loop = asyncio.get_running_loop()
        futs = []
        for job in data.get("images") or []:
            fut = loop.create_future()
            await gate.queue.put((job, fut))
            futs.append(fut)
        return web.json_response({"images": list(await asyncio.gather(*futs))})

    async def status(request):
        return web.json_response({"state": gate.state, "queued": gate.queue.qsize(), "held_requests": gate.held,
                                  "image_model": IMAGE_MODEL, "ollama": OLLAMA})

    async def ollama_json(method, path, payload=None):
        async with gate.session.request(method, OLLAMA + path, json=payload) as r:
            text = await r.text()
            if r.status >= 400:
                raise RuntimeError(f"{path} {r.status}: {text[:200]}")
            return json.loads(text) if text.strip().startswith("{") else {}

    async def unload_ollama():
        """Unload every model Ollama has on the GPU. Returns what's needed to load them back."""
        ps = await ollama_json("GET", "/api/ps")
        restore = []
        for m in ps.get("models") or []:
            if not m.get("size_vram"):
                continue
            forever = int((m.get("expires_at") or "0000")[:4]) > 2100
            restore.append({"model": m["name"], "keep_alive": -1 if forever else "5m",
                            "num_ctx": m.get("context_length"), "embed": "embed" in m["name"]})
            path = "/api/embed" if restore[-1]["embed"] else "/api/generate"
            payload = {"model": m["name"], "keep_alive": 0}
            if restore[-1]["embed"]:
                payload["input"] = ""
            await ollama_json("POST", path, payload)
            log.info("unloaded %s", m["name"])
        for _ in range(60):  # wait until Ollama has actually let go of the VRAM
            ps = await ollama_json("GET", "/api/ps")
            if not any(m.get("size_vram") for m in ps.get("models") or []):
                break
            await asyncio.sleep(0.5)
        return restore

    async def reload_ollama(restore):
        for m in restore:
            payload = {"model": m["model"], "keep_alive": m["keep_alive"]}
            if m["num_ctx"]:
                payload["options"] = {"num_ctx": m["num_ctx"]}
            try:
                if m["embed"]:
                    payload["input"] = ""
                    await ollama_json("POST", "/api/embed", payload)
                else:
                    await ollama_json("POST", "/api/generate", payload)  # no prompt just loads it
                log.info("reloaded %s", m["model"])
            except Exception as e:
                log.warning("couldn't reload %s (%s), it will load on its next request", m["model"], e)

    async def next_job(timeout):
        try:
            return await asyncio.wait_for(gate.queue.get(), timeout)
        except asyncio.TimeoutError:
            return None

    async def worker():
        while True:
            job = await gate.queue.get()
            started = time.time()
            gate.open.clear()
            gate.state = "waiting for Ollama requests to finish"
            await gate.idle.wait()
            restore = []
            proc = None
            done = 0
            try:
                gate.state = "unloading Ollama"
                restore = await unload_ollama()
                gate.state = "loading image model"
                proc = await asyncio.create_subprocess_exec(
                    sys.executable, os.path.abspath(__file__), "--child",
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, limit=64 * 1024 * 1024)
                hello = json.loads(await proc.stdout.readline() or b'{"fatal": "image process died on startup"}')
                if "fatal" in hello:
                    raise RuntimeError(hello["fatal"])
                gate.state = "rendering"
                while job:
                    spec, fut = job
                    proc.stdin.write((json.dumps(spec) + "\n").encode())
                    await proc.stdin.drain()
                    line = await proc.stdout.readline()
                    res = json.loads(line) if line else {"error": "image process died"}
                    if not fut.done():
                        fut.set_result(res)
                    done += 1
                    if not line:
                        raise RuntimeError("image process died")
                    gate.state = "rendering" if not gate.queue.empty() else "waiting briefly for more images"
                    job = await next_job(BATCH_GRACE_S)
                    gate.state = "rendering"
            except Exception as e:
                log.error("image batch failed: %s", e)
                while job:  # fail this job and everything still queued, instead of leaving them hanging
                    if not job[1].done():
                        job[1].set_result({"error": str(e)})
                    job = gate.queue.get_nowait() if not gate.queue.empty() else None
            finally:
                if proc:
                    gate.state = "freeing the GPU"
                    if proc.stdin and not proc.stdin.is_closing():
                        proc.stdin.close()
                    try:
                        await asyncio.wait_for(proc.wait(), 30)
                    except asyncio.TimeoutError:
                        proc.kill()
                        await proc.wait()
                gate.state = "reloading Ollama"
                await reload_ollama(restore)
                gate.state = "passing through"
                gate.open.set()
                log.info("image batch of %d done in %.0fs, Ollama back", done, time.time() - started)

    async def on_start(app):
        gate.session = ClientSession(timeout=ClientTimeout(total=None, sock_connect=10))
        app["worker"] = asyncio.create_task(worker())

    async def on_stop(app):
        app["worker"].cancel()
        await gate.session.close()

    app = web.Application(client_max_size=512 * 1024 * 1024)
    app.router.add_post("/image/render", render)
    app.router.add_get("/gate/status", status)
    app.router.add_route("*", "/{tail:.*}", proxy)
    app.on_startup.append(on_start)
    app.on_cleanup.append(on_stop)
    return app


def main():
    if "--child" in sys.argv:
        child_main()
        return
    if "--download" in sys.argv:
        from huggingface_hub import snapshot_download
        path = snapshot_download(IMAGE_MODEL, allow_patterns=["*.json", "*.txt", "*fp16.safetensors", "*.model"])
        print("Downloaded to", path)
        return
    from aiohttp import web
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    log.info("gate on %s:%d, Ollama at %s", LISTEN_HOST, LISTEN_PORT, OLLAMA)
    web.run_app(make_app(), host=LISTEN_HOST, port=LISTEN_PORT, print=None, access_log=None)


if __name__ == "__main__":
    main()
