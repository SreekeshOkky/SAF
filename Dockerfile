# syntax=docker/dockerfile:1
# The SAF image for clusters you deploy yourself (`saf k8s`); `saf up` builds the same one.
#   docker build -t ghcr.io/<you>/saf-agent:<version> .
FROM python:3.12-slim
# Only what the package needs: never a developer's .env or other local files.
COPY pyproject.toml README.md LICENSE NOTICE /src/
COPY src /src/src
RUN --mount=type=secret,id=build_ca,required=false \
    if [ -f /run/secrets/build_ca ]; then export PIP_CERT=/run/secrets/build_ca; fi; \
    pip install --no-cache-dir --disable-pip-version-check "/src[registry,graph]"
ENTRYPOINT ["saf"]
