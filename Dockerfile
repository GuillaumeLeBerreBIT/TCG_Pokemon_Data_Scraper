# One image for the web app and the worker. The video stack (ffmpeg, moviepy) comes from
# the existing requirements.txt; the homelab stack is listed in requirements-homelab.txt.
FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt requirements-homelab.txt ./
RUN pip install --no-cache-dir -r requirements.txt -r requirements-homelab.txt

COPY . .
ENV PYTHONUNBUFFERED=1
EXPOSE 8000
CMD ["uvicorn", "homelab.web.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
