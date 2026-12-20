# syntax=docker/dockerfile:1
# Linux AMD64. Image digest and binary wheels pinned independently.
FROM python:3.11-slim-bookworm@sha256:868a6a1e674d0095a1d8b8c1521a647d7fe811ce10f30a25cad6ab056e921411
WORKDIR /service
COPY requirements-linux.lock /service/
RUN python -I -m pip --isolated install --disable-pip-version-check --no-cache-dir \
    --index-url https://pypi.org/simple --require-hashes --only-binary=:all: --no-deps \
    -r requirements-linux.lock && python -I -m pip check
COPY app/ /service/app/
COPY skills/ /service/skills/
COPY config/strategy.json /service/config/strategy.json
COPY installed-sha256.json LICENSE /service/
RUN test "$(uname -m)" = x86_64 && touch /service/.observer-only && \
    mkdir -p /data && chown 10001:10001 /data && chmod -R a-w /service
ENV HOME=/tmp OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1
USER 10001:10001
RUN python -I -B -X utf8 app/northflank.py check
HEALTHCHECK --interval=30s --timeout=8s --start-period=90s --retries=3 \
  CMD ["python","-I","-B","-X","utf8","/service/app/northflank.py","health"]
ENTRYPOINT ["python","-I","-B","-u","-X","utf8","/service/app/northflank.py"]
CMD ["check"]
