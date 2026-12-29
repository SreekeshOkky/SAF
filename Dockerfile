# syntax=docker/dockerfile:1
# The SAF image for clusters you deploy yourself (`saf k8s`); `saf up` builds the same one.
#   docker build --pull -t ghcr.io/<you>/saf-agent:<version> .
FROM python:3.12-slim AS build
COPY src/saf/deploy/image/build-requirements.txt /lock/
RUN --mount=type=secret,id=build_ca,required=false \
    if [ -f /run/secrets/build_ca ]; then export PIP_CERT=/run/secrets/build_ca; fi; \
    pip install --no-cache-dir --disable-pip-version-check --require-hashes -r /lock/build-requirements.txt
# Only what the package needs: never a developer's .env or other local files.
COPY pyproject.toml README.md LICENSE NOTICE /src/
COPY src /src/src
RUN pip wheel --no-index --no-deps --no-build-isolation -w /wheel /src

FROM python:3.12-slim
COPY src/saf/deploy/image/requirements.txt /lock/
RUN --mount=type=secret,id=build_ca,required=false \
    if [ -f /run/secrets/build_ca ]; then export PIP_CERT=/run/secrets/build_ca; fi; \
    pip install --no-cache-dir --disable-pip-version-check --require-hashes -r /lock/requirements.txt
COPY --from=build /wheel /wheel
RUN pip install --no-cache-dir --no-index --no-deps /wheel/*.whl
ENTRYPOINT ["saf"]
