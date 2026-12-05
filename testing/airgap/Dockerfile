# The air-gap box: a Docker daemon with no images, and what the API suite needs to run.
# Built before the box is cut off from the network; nothing in it is part of the product.
FROM docker:29.10.1-dind

RUN apk add --no-cache iproute2 openssh-keygen py3-httpx py3-lxml py3-pytest python3 tcpdump \
    && python3 -m venv --system-site-packages /opt/suite \
    && /opt/suite/bin/pip install --no-cache-dir "python-docx>=1.1"

COPY run.sh /usr/local/bin/airgap-run
ENTRYPOINT ["sh", "/usr/local/bin/airgap-run"]
