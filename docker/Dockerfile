# Container image for running aisb on a Linux host.
#
#   docker build -f docker/Dockerfile -t aisb .
#   docker run --rm -p 127.0.0.1:8787:8787 -v aisb-data:/data \
#              -e AISB_HTTP_TOKEN=change-me aisb
#
# Included: Python 3, Wine (windows/wine backend), Xvfb + xdotool + ImageMagick
# (GUI screenshots and input), busybox (linux/rootfs rootfs source), dpkg-deb.
# Not included: Docker CLI/daemon (linux/docker and android/redroid need the
# host socket or a privileged sidecar), adb/waydroid/QEMU (install on demand),
# KVM (mount /dev/kvm if you run QEMU backends).
FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    AISB_HOME=/data

RUN apt-get update && apt-get install -y --no-install-recommends \
      python3 python3-pip ca-certificates \
      wine wine64 \
      xvfb xdotool imagemagick \
      busybox-static \
      curl git \
    && rm -rf /var/lib/apt/lists/* \
    && ln -sf /usr/bin/python3 /usr/local/bin/python

WORKDIR /opt/aisb
COPY pyproject.toml README.md LICENSE ./
COPY aisb ./aisb
COPY docs ./docs
COPY examples ./examples
COPY scripts ./scripts
COPY skills ./skills
COPY tests ./tests

RUN python3 -m pip install --break-system-packages --no-cache-dir . \
    && mkdir -p /data \
    && useradd --create-home --uid 1000 aisb \
    && chown -R aisb:aisb /data /opt/aisb

USER aisb
VOLUME ["/data"]
EXPOSE 8787

# Serve the HTTP JSON API on all container interfaces. ALWAYS set
# AISB_HTTP_TOKEN when publishing the port beyond 127.0.0.1.
HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
  CMD python3 -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8787/health', timeout=3).status==200 else 1)"

ENTRYPOINT ["aisb"]
CMD ["serve", "--host", "0.0.0.0", "--port", "8787"]
