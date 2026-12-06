FROM eclipse-temurin:21-jre-jammy

ARG JMETER_VERSION=5.6.3
RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 python3-venv curl ca-certificates tzdata \
 && rm -rf /var/lib/apt/lists/*

# JMeter, checked against the Apache SHA-512
RUN cd /tmp \
 && curl -fsSLO https://archive.apache.org/dist/jmeter/binaries/apache-jmeter-${JMETER_VERSION}.tgz \
 && curl -fsSLO https://archive.apache.org/dist/jmeter/binaries/apache-jmeter-${JMETER_VERSION}.tgz.sha512 \
 && sha512sum -c apache-jmeter-${JMETER_VERSION}.tgz.sha512 \
 && tar xzf apache-jmeter-${JMETER_VERSION}.tgz -C /opt \
 && mv /opt/apache-jmeter-${JMETER_VERSION} /opt/jmeter \
 && rm -f /tmp/apache-jmeter-*

COPY app/requirements.txt /app/requirements.txt
RUN python3 -m venv /opt/venv && /opt/venv/bin/pip install --no-cache-dir -r /app/requirements.txt
COPY app /app

RUN useradd -m -u 10001 loadlab && mkdir -p /data && chown loadlab /data
USER loadlab
ENV DATA_DIR=/data JMETER_HOME=/opt/jmeter PYTHONUNBUFFERED=1
WORKDIR /app
EXPOSE 8080
CMD ["/opt/venv/bin/uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8080", "--proxy-headers"]
