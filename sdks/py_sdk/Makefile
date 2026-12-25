.PHONY: protos clean

# The target in the repository root also makes the imports relative.
protos:
	$(MAKE) -C ../.. protos

clean:
	rm -f sw4rm/protos/*_pb2.py sw4rm/protos/*_pb2_grpc.py sw4rm/protos/*_pb2.pyi
