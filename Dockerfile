# syntax=docker/dockerfile:1
FROM alpine:3.25

# restic + rclone + python3 are all in Alpine community/main for 3.25.
# Scheduling is done in-process by the Python CLI (`serve`), so no dcron
# and no crontab file are needed. tzdata needed for schedule correctness.
RUN apk add --no-cache \
      ca-certificates \
      py3-pip \
      python3 \
      rclone \
      restic \
      tzdata \
    && python3 --version && restic version && rclone version | head -1 && pip3 --version

# Install the CLI (no third-party runtime deps; stdlib only).
WORKDIR /opt/cold-archive
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip3 install --no-cache-dir --break-system-packages . \
    && agentsview-cold-archive --help >/dev/null \
    && addgroup -S coldarchive \
    && adduser -S -G coldarchive -h /home/coldarchive coldarchive

RUN mkdir -p /var/lib/cold-archive && chown coldarchive:coldarchive /var/lib/cold-archive
VOLUME ["/var/lib/cold-archive"]
ENV PYTHONUNBUFFERED=1

ENTRYPOINT ["agentsview-cold-archive"]
# Resident Python scheduler by default; override with a one-shot subcommand
# e.g. `docker compose run --rm cold-archive backup`.
CMD ["serve"]
