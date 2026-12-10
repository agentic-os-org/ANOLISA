# BuildKit plain-progress fixtures

These fixtures came from Docker Engine 29.7.2 and Buildx 0.36.1-desktop.1.
Each build used `--network=none --progress=plain --output type=local,dest=...`.
Build details IDs and cache reference IDs use stable sample values.

- Cold and cached use a `FROM scratch` Dockerfile with 24 `COPY` instructions.
  Each copy moves `chunk-NN.txt` to `/logs/chunk-NN.txt`. The cold build adds
  `--no-cache`, and the second run uses the same context and existing cache.
- Multi-stage divides the same files between `compile` and `docs` stages.
  A third stage copies both directories with `COPY --from`.
- Failed copy uses `FROM scratch` followed by
  `COPY deliberately-missing.txt /missing.txt` with an empty context.
- Public docs exports 29 published Tokenless Markdown files from ANOLISA
  `6d4db3f9b988a11295ed636977bbe044920a829a`. Its `FROM scratch` Dockerfile
  copies each file to the corresponding path under `/documentation/`.
- Metadata image uses the cold fixture with Docker's local image exporter
  and `--metadata-file`. Image digests and the generated image tag use
  stable sample values.
- Late package uses a locally compiled validation program in a named
  `package` stage. After copying the progress files, the program checks an
  empty payload, prints its diagnostic and exits with status 24.
