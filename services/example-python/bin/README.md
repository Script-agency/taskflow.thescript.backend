# example-python

Reference FastAPI extension on port 8081. Endpoints: `GET /health`,
`POST /__events` (requires `X-Extension-Token`), and `GET /api/example`.
The sample keeps seen `eventId` values in memory; use persistent storage for
production deployments with restarts or multiple replicas.
