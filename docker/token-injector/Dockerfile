# Syn137 Token Injector
# HTTP ext_authz service that injects credentials into agent requests (ISS-43, ADR-080).
# Uses Python stdlib only — no external packages needed.
#
# Build (context is docker/):
#   docker build -f docker/token-injector/Dockerfile -t token-injector:latest docker

FROM python:3.12-slim

WORKDIR /app
COPY syn_tools_schema.py .
COPY token-injector/token_injector.py .

EXPOSE 9002

CMD ["python", "token_injector.py"]
