# Build from the repository root:
#   docker build -f a2a_gateway/Dockerfile .
FROM python:3.11-slim

RUN useradd --create-home --uid 10001 sw4rm

WORKDIR /app

COPY sdks/py_sdk/requirements.txt ./sdk-requirements.txt
COPY a2a_gateway/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r sdk-requirements.txt -r requirements.txt

COPY protos ./protos
COPY sdks/py_sdk ./sdks/py_sdk
COPY a2a_gateway ./a2a_gateway

# The protobuf stubs are not in Git, so generate them as `make protos` does.
# The service user must be able to read files copied from a private checkout.
RUN out=sdks/py_sdk/sw4rm/protos && mkdir -p "$out" \
    && python -m grpc_tools.protoc -Iprotos --python_out="$out" --grpc_python_out="$out" protos/*.proto \
    && sed -i 's/^import \(.*_pb2\)/from . import \1/' "$out"/*_pb2.py "$out"/*_pb2_grpc.py \
    && pip install --no-cache-dir --no-deps -e ./sdks/py_sdk \
    && chmod -R a+rX sdks a2a_gateway

USER sw4rm

EXPOSE 8080

CMD ["python", "-m", "a2a_gateway.server"]
