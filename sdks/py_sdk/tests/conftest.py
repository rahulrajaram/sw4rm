import os
import sys

# On Python 3.9, subprocess.run() runs gRPC's fork handlers, which can abort the new
# process before it starts. gRPC reads this when it is imported.
os.environ.setdefault("GRPC_ENABLE_FORK_SUPPORT", "0")


def pytest_sessionstart(session):
    # Ensure generated *_pb2 modules (which use absolute imports like 'import common_pb2') are importable
    here = os.path.dirname(__file__)
    protos_dir = os.path.normpath(os.path.join(here, '..', 'sw4rm', 'protos'))
    if protos_dir not in sys.path:
        sys.path.insert(0, protos_dir)

