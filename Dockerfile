FROM python:3.12-slim

# CPU wheels by default (small image). For GPU: --build-arg TORCH_INDEX=https://download.pytorch.org/whl/cu128
ARG TORCH_INDEX=https://download.pytorch.org/whl/cpu
RUN pip install --no-cache-dir torch torchvision --index-url ${TORCH_INDEX}

COPY app/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Bake the model weights into the image so new pods start fast (no download at scale-out time).
ENV HF_HOME=/models
RUN python -c "from transformers import AutoProcessor, Florence2ForConditionalGeneration as M; \
id='florence-community/Florence-2-base'; AutoProcessor.from_pretrained(id); M.from_pretrained(id)"
ENV HF_HUB_OFFLINE=1

WORKDIR /app
COPY app/ .
EXPOSE 7860
CMD ["python", "app.py"]
