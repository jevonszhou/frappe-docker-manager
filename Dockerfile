FROM python:3.12-slim AS builder
WORKDIR /src
COPY fdm.py install.sh ./
COPY fdm_lib/ fdm_lib/
RUN sh install.sh

FROM python:3.12-slim
LABEL org.opencontainers.image.source="https://github.com/jevonszhou/frappe-docker-manager"
COPY --from=builder /root/.local/bin/fdm /usr/local/bin/fdm
ENTRYPOINT ["/usr/local/bin/fdm"]
CMD ["--version"]
