FROM docker.litellm.ai/berriai/litellm@sha256:6cc08e60be3e4ebf0cfb41ef23aed97e9ba4f61702d1e95e533f47ee6d67865f

ADD --checksum=sha256:9f505dda5ac9f0c8309b5e8bd445a8c2bf7246f3ce950121e45ea15bc41d1494 \
    https://files.pythonhosted.org/packages/da/35/f2287558c17e29fafc8ef3daf819bb9834061cfa43bff8014f7df7f63bdc/anyio-4.14.2-py3-none-any.whl \
    /tmp/anyio-4.14.2-py3-none-any.whl
ADD --checksum=sha256:42d35340cc5b9ba78e818ddbff0c5b1c2b779de448a340fd1b989f5fa8670e1b \
    https://files.pythonhosted.org/packages/c4/51/29046e48f693c54e5b7412216d447a1d8362c9653148d98c02cdf65fa733/certifi-2026.10.19-py3-none-any.whl \
    /tmp/certifi-2026.10.19-py3-none-any.whl
ADD --checksum=sha256:33e4fb41ca352810eb4e9838aa0d82d6888a5f8bf682f43e99cce5faa666255c \
    https://files.pythonhosted.org/packages/3f/4b/77e8ad4ac42c9d93600f40541a50e9feb3a61d2bbee2d76f659346072051/pypdf-6.21.4-py3-none-any.whl \
    /tmp/pypdf-6.21.4-py3-none-any.whl
ADD --checksum=sha256:498a298876e996301950a5b053d12c31628bb7b895db03666430c69ce182eb61 \
    https://files.pythonhosted.org/packages/df/ef/3b8adde1b32a6f540758bff734d3442c621734c83708e5f02b0ba2f43b84/oauthlib-4.0.1-py3-none-any.whl \
    /tmp/oauthlib-4.0.1-py3-none-any.whl
ADD --checksum=sha256:4017b0fce125096b8573b39c989fdb1a4b19cf761e683398184550fea0e66587 \
    https://files.pythonhosted.org/packages/19/1f/3eefd5c84c35cae44549ce1c7f7e58f7945b34f5a6bce07a135438522073/pyasn1-0.6.5-py3-none-any.whl \
    /tmp/pyasn1-0.6.5-py3-none-any.whl
ADD --checksum=sha256:af15f7d385a6ae2fb35a796fde2138004c8c42c7389090e2addc83e3b3340fd8 \
    https://files.pythonhosted.org/packages/1e/0c/5346358b3a20275d256978c35203ddc2c8617f78c1b23795b79ba22ced6d/dnspython-2.9.2-py3-none-any.whl \
    /tmp/dnspython-2.9.2-py3-none-any.whl
COPY LiteLLM/runtime/security-requirements.txt /tmp/security-requirements.txt
RUN /app/.venv/bin/python -m ensurepip \
    && /app/.venv/bin/python -m pip install --no-cache-dir --no-deps --no-index \
        --find-links /tmp --require-hashes --requirement /tmp/security-requirements.txt \
    && /app/.venv/bin/python -m pip uninstall --yes pip \
    && rm /tmp/*.whl /tmp/security-requirements.txt

COPY --chown=10001:10001 LiteLLM/runtime /opt/llmgw/LiteLLM/runtime
ENV PYTHONPATH=/opt/llmgw \
    PYTHONDONTWRITEBYTECODE=1 \
    HOME=/tmp \
    LITELLM_LOCAL_MODEL_COST_MAP=True
USER 10001:10001
ENTRYPOINT ["/app/.venv/bin/python", "-m", "LiteLLM.runtime.application"]
CMD ["--config", "/app/config/config.yaml"]