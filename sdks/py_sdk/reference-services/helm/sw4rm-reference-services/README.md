# Helm chart for the Python reference services

Runs the Registry, Router and Scheduler in Kubernetes, one pod each. It is meant
for development and trusted networks: the services do not check who a client is,
and use no TLS.

## Build the images

No image is published, so the chart has no default. Build the images from the
repository root and push them to a registry that your cluster can pull from:

```bash
export IMAGES=registry.example.com/me
export TAG=0.7.0
for service in registry router scheduler; do
  docker build -t "$IMAGES/sw4rm-reference-$service:$TAG" \
    -f "sdks/py_sdk/reference-services/docker/Dockerfile.$service" .
  docker push "$IMAGES/sw4rm-reference-$service:$TAG"
done
```

For a local cluster, load them instead, for example with `kind load docker-image`.

## Install or upgrade

```bash
cd sdks/py_sdk/reference-services
helm upgrade --install sw4rm helm/sw4rm-reference-services \
  --namespace sw4rm --create-namespace \
  --set image.tag="$TAG" \
  --set services.registry.repository="$IMAGES/sw4rm-reference-registry" \
  --set services.router.repository="$IMAGES/sw4rm-reference-router" \
  --set services.scheduler.repository="$IMAGES/sw4rm-reference-scheduler"
```

An upgrade stops the old pod before it starts the new one, so each service is
away for a moment. Clients must retry.

## Settings

| Value | Default | Meaning |
|---|---|---|
| `services.<name>.repository` | none, required | Image without its tag |
| `image.tag` | the chart's `appVersion` | Tag of all three images |
| `image.pullPolicy` | `IfNotPresent` | |
| `imagePullSecrets` | `[]` | For a private registry: `[{name: my-registry}]` |
| `persistence.enabled` | `true` | One volume claim per service. If off, state is lost with the pod |
| `persistence.size`, `persistence.storageClass` | `1Gi`, cluster default | |
| `podSecurityContext` | user, group and `fsGroup` 10001 | Must match the user of the images |
| `services.<name>.enabled` | `true` | |
| `services.<name>.port`, `.metricsPort` | 50051-50053, 9100-9102 | Used for the container, the service and the peers. `metricsPort: null` leaves the metrics port out of both |
| `services.<name>.env`, `env` | `[]` | More [service options](../../README.md#service-options), as `{name, value}` |
| `services.<name>.resources` | `{}` | |
| `service.type` | `ClusterIP` | |

There is no replica count: each service keeps its state in one SQLite file.

## Remove

`helm uninstall` keeps the volume claims, and with them the queued messages.
Delete them with `kubectl delete pvc` when you no longer need the state.

## Change from chart 0.1.0

`services.<name>.image.repository` is now `services.<name>.repository`, the tag
and pull policy moved to `image`, `metrics_port` is `metricsPort`, and
`global.env` is `env`. `global.imagePullSecrets` and `global.dbMountPath` had no
effect before. The first is now `imagePullSecrets`; the second is gone. Chart
0.1.0 had no volumes, so there is no state to carry over.
