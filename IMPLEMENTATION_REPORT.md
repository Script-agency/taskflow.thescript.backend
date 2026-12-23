# Extension module and SDK implementation report

## What was already present and what was corrected

- `modules/extensions/` already contained the module skeleton, DI/routing configs, the `ext_extension` migration, ActiveRecord, domain entity/status, and repository interface/implementation.
- The extension module was already registered in `config/modules.php`; its DI/routing files were already included in web/console config, and its migration namespace was already registered.
- The global event dispatcher was registered as a transient service. `Module::bootstrap()` could therefore register listeners on one dispatcher instance while application services received another. Changed the binding to a singleton so bootstrap subscriptions and runtime dispatch use the same instance.
- Added the console controller namespace for the extensions module, bounded repository pagination to 1–100 rows, and added the missing extension discovery and API proxy controllers.
- The MariaDB 11 database service and host mapping `3307:3306` were already present. Preserved that configuration and added the example services plus the shared `taskflow-network`.

## Added

- `sdk/nodejs/`: TypeScript SDK with axios client, Zod-validated Express event middleware, `X-Extension-Token` authentication, eventId deduplication, response contract helpers, public types/errors, and a simple Express example.
- `services/_template/bin/`: starter manifest, FastAPI app, Dockerfile, requirements, and README.
- `services/example-python/bin/`: FastAPI reference extension with `/health`, `/__events`, `/api/example`, and `taskflow_ext` helpers.
- `services/example-node/bin/`: Express reference extension using the Node SDK.
- `modules/extensions/presentation/controller/DiscoverController.php`: scans `services/*/bin/manifest.json` (excluding `_template`) and upserts discovered extensions by name.
- `modules/extensions/presentation/controller/ProxyController.php`: forwards `/api/ext/<name>/*` requests to the registered extension base URL.

## Validation performed

- PHP syntax checks passed for all files in `modules/extensions/` and the changed PHP bootstrap/config files.
- Python compilation passed; TestClient smoke tests passed for the template and Python example (`/health`, `/__events`, duplicate eventId, unauthorized token, `/api/example`, and 404 contract).
- Docker Compose YAML parsed successfully; MariaDB port mapping, extension network membership, and both manifests were checked.
- TypeScript files passed TypeScript transpilation/syntax checks.

## Validation not possible in this environment

- Full `npm run build` type-check could not be completed: npm dependency installation timed out, so axios/Express/Zod/Node type declarations were unavailable locally. The Docker build itself was not run because Docker is not installed here.
- `php yii migrate`, `php yii migrate/down 1`, and runtime DI/discovery checks were not run: Composer/vendor dependencies, Docker, and the PDO MySQL driver are absent in this environment.
- `composer lint` and `composer unclestan:6` are not defined in the uploaded `composer.json` scripts, and Composer is not installed here.
- The uploaded materials include the code-style guide and a PASSPORT authentication document, but not the full extension TЗ sections 5.1, 5.3, 5.4, and 5.5. The implementation was checked against the task details supplied in the message; exact field-by-field comparison with those missing TЗ sections remains pending.

## Runtime limitation

Event idempotency in the SDK/examples is process-local (in-memory). It prevents duplicate handling while the process is running, but it does not persist across restarts or coordinate multiple replicas. A production deployment requiring durable idempotency should back this store with Redis or a database.
