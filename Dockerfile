FROM python:3.12-slim
WORKDIR /opt/literature-lab
COPY requirements.txt .
RUN python -m pip install --no-cache-dir --disable-pip-version-check -r requirements.txt \
    && groupadd -g 10002 litlab \
    && useradd -u 10002 -g 10002 -M -s /usr/sbin/nologin litlab \
    && install -d -o 10002 -g 10002 -m 0750 /var/lib/literature-lab
COPY app/*.py app/
COPY app/static/app.js app/static/boot.js app/static/index.html app/static/style.css app/static/
COPY config.example.json LICENSE ./
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    LITERATURE_LAB_DATA_DIR=/var/lib/literature-lab \
    LITERATURE_LAB_HOST=0.0.0.0 \
    LITERATURE_LAB_PORT=8765
USER 10002:10002
EXPOSE 8765
CMD ["python", "-EBs", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8765"]
