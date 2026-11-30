ARG BUILD_FROM=ghcr.io/home-assistant/base:latest
FROM ${BUILD_FROM}

# HA base image = Alpine (musl). scipy/scikit-learn bauen auf musl/aarch64 nicht
# zuverlaessig aus Source -> ML-Pakete als apk-Pakete installieren. Das venv
# wird mit --system-site-packages erstellt und uebernimmt diese Pakete.
RUN apk add --no-cache \
        python3 \
        py3-pip \
        py3-setuptools \
        py3-wheel \
        py3-numpy \
        py3-scipy \
        py3-joblib \
        py3-scikit-learn

WORKDIR /app

COPY pyproject.toml README.md ./
COPY src/ ./src/

# WICHTIG (Build-Falle):
#  1) --system-site-packages macht numpy/scipy/scikit-learn/joblib aus apk sichtbar.
#  2) Reine Python-Deps explizit installieren (keine ML-Abhaengigkeit).
#  3) pip install --no-deps . -> das Add-on selbst, OHNE ML-Pakete erneut
#     aus PyPI zu ziehen und auf Alpine/musl aus Source zu kompilieren.
RUN python3 -m venv --system-site-packages /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir \
        "pydantic>=2.9,<3.0" \
        "pydantic-settings>=2.5,<3.0" \
        "httpx>=0.27,<1.0" \
        "websockets>=12.0,<15.0" \
        "aiomqtt>=2.3,<3.0" \
        "aiosqlite>=0.20,<1.0" \
        "fastapi>=0.115,<1.0" \
        "uvicorn[standard]>=0.32,<1.0" \
    && /opt/venv/bin/pip install --no-deps --no-cache-dir .

# init: false in config.yaml -> s6 nicht als EntryPoint; /run.sh direkt ausfuehren.
ENTRYPOINT []
ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TMPDIR=/tmp

# Persistent: /data/models fuer trainierte Quantil-Modelle (FA-04.5/NFA-03).
RUN mkdir -p /data/logs /data/db /data/models /tmp/hems_cache

COPY run.sh /run.sh
RUN chmod a+x /run.sh

CMD ["/run.sh"]
