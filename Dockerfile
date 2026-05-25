FROM python:3.10-slim

# Install system dependencies for processing media and phonemes
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    espeak-ng \
    libsndfile1 \
    build-essential \
    gcc \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Upgrade core build utilities
RUN pip install --no-cache-dir --upgrade pip setuptools wheel

# Install dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy source assets
COPY . .

# Setup persistent directory tracks
RUN mkdir -p static

EXPOSE 5000

CMD ["python", "main.py"]
