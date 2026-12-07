import io
import os
import threading
import time

import gradio as gr
import torch
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from PIL import Image
from transformers import AutoProcessor, Florence2ForConditionalGeneration

MODEL_ID = os.getenv("MODEL_ID", "florence-community/Florence-2-base")
POD = os.getenv("HOSTNAME", "local")  # pod name in k8s -> shows which replica answered
device = "cuda" if torch.cuda.is_available() else "cpu"
dtype = torch.float16 if device == "cuda" else torch.float32

processor = AutoProcessor.from_pretrained(MODEL_ID)
model = Florence2ForConditionalGeneration.from_pretrained(MODEL_ID, dtype=dtype).to(device).eval()

# One inference at a time per pod; extra requests wait. Without this, a burst of parallel
# generate() calls blows past the memory limit (OOMKilled). More throughput = more pods (HPA).
model_lock = threading.Lock()

MODES = {"Short caption": "<CAPTION>", "Detailed caption": "<DETAILED_CAPTION>", "More detailed caption": "<MORE_DETAILED_CAPTION>"}


@torch.inference_mode()
def run_model(image: Image.Image, task: str, max_tokens: int):
    image = image.convert("RGB")
    if device == "cuda": torch.cuda.synchronize()
    start = time.perf_counter()
    inputs = processor(text=task, images=image, return_tensors="pt")
    inputs = {k: v.to(device=device, dtype=dtype) if v.is_floating_point() else v.to(device) for k, v in inputs.items()}
    ids = model.generate(**inputs, max_new_tokens=int(max_tokens), num_beams=3, do_sample=False)
    raw = processor.batch_decode(ids, skip_special_tokens=False)[0]
    result = processor.post_process_generation(raw, task=task, image_size=image.size)
    if device == "cuda": torch.cuda.synchronize()
    return str(result[task]), time.perf_counter() - start


def caption(image, mode, max_tokens):
    if image is None:
        raise gr.Error("Please upload an image.")
    with model_lock:
        text, latency = run_model(image, MODES[mode], max_tokens)
    return text, f"Model: {MODEL_ID} | Device: {device} | Pod: {POD} | Latency: {latency:.3f} s"


demo = gr.Interface(
    fn=caption,
    inputs=[
        gr.Image(type="pil", label="Upload image", sources=["upload"]),
        gr.Radio(list(MODES), value="Detailed caption", label="Captioning mode"),
        gr.Slider(32, 512, value=128, step=32, label="Maximum new tokens"),
    ],
    outputs=[gr.Textbox(label="Generated caption"), gr.Textbox(label="Inference metrics")],
    title="Florence-2 Image Captioning",
)

# Plain REST endpoints next to the UI: /healthz for k8s probes, /predict for the load test.
api = FastAPI()


@api.get("/healthz")
def healthz():
    return {"ok": True, "pod": POD, "device": device}


MAX_UPLOAD_BYTES = 10 * 1024 * 1024  # this endpoint is public via the NLB, so validate inputs


@api.post("/predict")
def predict(file: UploadFile = File(...), task: str = Form("<CAPTION>"), max_tokens: int = Form(64, ge=1, le=512)):
    if task not in MODES.values():
        raise HTTPException(400, f"task must be one of {list(MODES.values())}")
    data = file.file.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, "image too large (max 10 MB)")
    image = Image.open(io.BytesIO(data))
    with model_lock:
        text, latency = run_model(image, task, max_tokens)
    return {"caption": text, "pod": POD, "latency_s": round(latency, 3)}


if __name__ == "__main__":
    if os.getenv("GRADIO_SHARE") == "true":  # local / single-pod only: public *.gradio.live link
        demo.queue().launch(server_name="0.0.0.0", server_port=7860, share=True)
    else:
        import uvicorn
        uvicorn.run(gr.mount_gradio_app(api, demo.queue(), path="/"), host="0.0.0.0", port=7860)
