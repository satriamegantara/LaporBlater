FROM python:3.11-slim

# System dependencies for OpenCV & ONNX Runtime
RUN apt-get update && apt-get install -y --no-install-recommends \
    libgl1 \
    libglib2.0-0 \
    libgomp1 \
    && rm -rf /var/lib/apt/lists/*

# Create non-root user (required by Hugging Face Spaces)
RUN useradd -m -u 1000 user
ENV HOME=/home/user \
    PATH=/home/user/.local/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PORT=7860

WORKDIR /app

COPY --chown=user:user requirements.txt .
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -r requirements.txt

COPY --chown=user:user . .

RUN mkdir -p uploads/photos/original uploads/photos/public && \
    chown -R user:user /app

USER user

# Pre-download YOLOv9 license plate model into user cache during image build
RUN python -c "from open_image_models import create_detector; create_detector('yolo-v9-s-608-license-plate-end2end', conf_thresh=0.18)"

EXPOSE 7860

CMD ["sh", "-c", "if [ \"$AUTO_SEED\" = \"true\" ]; then python seed_survey_data.py; fi && exec gunicorn --workers 1 --threads 4 --timeout 120 --bind 0.0.0.0:${PORT:-7860} app:app"]
