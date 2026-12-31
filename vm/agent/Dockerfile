# The container only assembles a Linux initramfs. No daemon at runtime.
FROM debian:trixie-slim@sha256:faa19aad47c2bab02ff384beff2e98af8a452d6a089015a639b502e123d48979 AS build
SHELL ["/bin/bash", "-euo", "pipefail", "-c"]
WORKDIR /tmp
# The host selects exact versions before the first install. Read each line as
# a single argument. Never evaluate recipe contents or downgrade the base.
COPY toolkit-packages /tmp/toolkit-packages
RUN <<'PACKAGES'
packages=()
while IFS= read -r package; do packages+=("$package"); done < toolkit-packages
apt-get update
apt-get install -y --no-remove --no-install-recommends \
    -o APT::Get::allow-downgrades=false "${packages[@]}"
PACKAGES
# Both cloud kernels have virtio-pci, virtio-console and devtmpfs built in.
# Extract only the kernel. Installing it would also run bootloader hooks.
RUN kernel=$(apt-cache depends linux-image-cloud-$(dpkg --print-architecture) | awk '/Depends: linux-image-/ {print $2}') && \
    apt-get download "$kernel" && dpkg-deb -x linux-image-*.deb /tmp/kernel && \
    mkdir /image && cp /tmp/kernel/boot/vmlinuz-* /image/vmlinuz && \
    python3 -m venv /tmp/build && /tmp/build/bin/pip install --no-cache-dir uv==0.13.9
WORKDIR /opt/raptor
COPY pyproject.toml uv.lock ./
RUN /tmp/build/bin/uv sync --frozen --no-dev --extra grammars --python /usr/bin/python3 --no-python-downloads
COPY core core/
COPY packages packages/
COPY libexec libexec/
COPY .claude/skills .claude/skills/
COPY vm/agent/init /guest/init
COPY vm/agent/probe /tmp/probe
COPY claude /guest/usr/local/bin/claude
# Refuse launchers that rely on host runtimes, and wrong-architecture CLIs.
RUN <<'CHECK'
cd /guest
if cmp -s usr/local/bin/claude /tmp/probe; then
    touch probe-only
else
    python3 - <<'PYTHON'
import platform
with open("usr/local/bin/claude", "rb") as file:
    header = file.read(20)
machine = {"aarch64": 183, "x86_64": 62}[platform.machine()]
if not header.startswith(b"\x7fELF\x02\x01") or int.from_bytes(header[18:20], "little") != machine:
    raise SystemExit("Expected a native Linux CLI for the guest architecture")
PYTHON
fi
CHECK
COPY vm/agent/toolkit.py /tmp/toolkit.py
COPY toolkit/ /opt/raptor/toolkit/
RUN python3 -I -S -B -c 'import runpy; runpy.run_path("/tmp/toolkit.py")["install"]()'
# Copy an explicit runtime tree. Never include Docker's injected network
# configuration, mounts, package caches, build tools in /tmp or user homes.
RUN cd /guest && mkdir -p etc/ssl/certs home dev proc sys run tmp agent_vm && \
    cp -a /bin /lib* /sbin /usr /opt . && \
    cp /etc/ssl/certs/ca-certificates.crt etc/ssl/certs/ && \
    cp /opt/raptor/core/sandbox/agent_vm/{__init__,protocol,guest}.py agent_vm/ && \
    printf 'root:x:0:0:root:/root:/bin/sh\nagent:x:1000:1000:Agent:/run/agent-home:/bin/bash\n' > etc/passwd && \
    printf 'root:x:0:\nagent:x:1000:\n' > etc/group && \
    printf '127.0.0.1 localhost\n::1 localhost\n' > etc/hosts && \
    chmod 755 init usr/local/bin/claude && chmod -R a+rX,go-w opt agent_vm && \
    find . -print0 | cpio --null --create --format=newc --owner=0:0 | gzip -1 > /image/initramfs.cpio.gz

FROM scratch
COPY --from=build /image/ /
