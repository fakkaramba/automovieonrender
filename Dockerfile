FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

WORKDIR /app

# Install system dependencies (ffmpeg for moviepy, libsndfile for audio)
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
       ffmpeg \
       libsndfile1 \
       build-essential \
    && rm -rf /var/lib/apt/lists/*

# Copy and install Python dependencies
COPY requirements.txt /app/requirements.txt
RUN pip install --upgrade pip \
    && pip install --no-cache-dir -r /app/requirements.txt

# Copy application
COPY . /app

ENV PORT=5000
EXPOSE 5000

# Use gunicorn as the production server. Bind to $PORT provided by hosting env (Render)
CMD ["sh", "-c", "gunicorn main:app -b 0.0.0.0:$PORT --workers 2"]
