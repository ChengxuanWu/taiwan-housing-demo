FROM python:3.12-slim

RUN useradd -m -u 1000 user
WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY --chown=user:user . /app
USER user

# Download pinned 115q1-q3 Taichung public CSVs (~12 MB) to stay comfortably within Render 512MB RAM
ENV RENDER_LITE=1
RUN python /app/download_taichung_csvs.py

EXPOSE 10000
CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-10000}"]
