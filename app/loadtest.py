"""Hammer /predict with N concurrent workers for D seconds and print which pods answered."""
import collections
import io
import os
import threading
import time

import httpx
from PIL import Image, ImageDraw

URL = os.getenv("TARGET_URL", "http://florence/predict")
WORKERS = int(os.getenv("WORKERS", "4"))
DURATION = int(os.getenv("DURATION", "600"))

img = Image.new("RGB", (512, 384), "skyblue")
d = ImageDraw.Draw(img)
d.rectangle([0, 280, 512, 384], fill="green")
d.ellipse([380, 30, 460, 110], fill="yellow")
d.rectangle([120, 180, 260, 280], fill="brown")
d.polygon([(100, 180), (190, 110), (280, 180)], fill="red")
buf = io.BytesIO()
img.save(buf, format="JPEG")
IMAGE = buf.getvalue()

pods, errors, lock = collections.Counter(), [0], threading.Lock()


def worker(stop):
    while time.time() < stop:
        try:
            # New connection per request so the Service spreads load across pods.
            r = httpx.post(URL, files={"file": ("x.jpg", IMAGE, "image/jpeg")}, timeout=120)
            r.raise_for_status()
            with lock:
                pods[r.json()["pod"]] += 1
        except Exception:
            with lock:
                errors[0] += 1
            time.sleep(1)


stop = time.time() + DURATION
for _ in range(WORKERS):
    threading.Thread(target=worker, args=(stop,), daemon=True).start()
while time.time() < stop:
    time.sleep(15)
    with lock:
        print(f"requests per pod: {dict(pods)} | errors: {errors[0]}", flush=True)
