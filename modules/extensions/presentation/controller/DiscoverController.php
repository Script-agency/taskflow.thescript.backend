<?php

declare(strict_types=1);

namespace modules\extensions\presentation\controller;

use modules\extensions\domain\entity\Extension;
use modules\extensions\domain\repository\IExtensionRepository;
use yii\console\Controller;
use yii\console\ExitCode;
use Yii;
use RuntimeException;

/** Discovers extension manifests from the local services directory. */
final class DiscoverController extends Controller {
    /**
     * Reads extension manifests from services and upserts each extension by name.
     *
     * @return int Exit status.
     */
    public function actionRun(): int {
        $servicesPath = dirname(Yii::getAlias('@modules')) . '/services';
        if (!is_dir($servicesPath)) {
            $this->stderr("Services directory not found: {$servicesPath}\n");
            return ExitCode::UNSPECIFIED_ERROR;
        }

        /** @var IExtensionRepository $repository */
        $repository = Yii::$container->get(IExtensionRepository::class);
        $discovered = 0;

        foreach (glob($servicesPath . '/*/bin/manifest.json') ?: [] as $manifestPath) {
            if (basename(dirname(dirname($manifestPath))) === '_template') {
                continue;
            }
            $manifest = json_decode((string)file_get_contents($manifestPath), true, 512, JSON_THROW_ON_ERROR);
            if (!is_array($manifest)) {
                throw new RuntimeException("Invalid extension manifest: {$manifestPath}");
            }

            foreach (['name', 'version', 'baseUrl'] as $requiredField) {
                if (!isset($manifest[$requiredField]) || !is_string($manifest[$requiredField])) {
                    throw new RuntimeException("Missing manifest field '{$requiredField}' in {$manifestPath}");
                }
            }

            $extension = new Extension(
                name: $manifest['name'],
                version: $manifest['version'],
                baseUrl: $manifest['baseUrl'],
                subscribedEvents: $this->stringList($manifest['subscribedEvents'] ?? []),
                permissions: $this->stringList($manifest['permissions'] ?? []),
                description: isset($manifest['description']) ? (string)$manifest['description'] : null,
                contractVersion: (string)($manifest['contractVersion'] ?? '1.1'),
                healthEndpoint: (string)($manifest['healthEndpoint'] ?? '/health'),
            );
            $repository->save($extension);
            $discovered++;
            $this->stdout("Discovered {$extension->getName()} from {$manifestPath}\n");
        }

        $this->stdout("Discovery complete: {$discovered} extension(s).\n");
        return ExitCode::OK;
    }

    /**
     * Filters a manifest value to a list of strings.
     *
     * @param mixed $value
     * @return list<string>
     */
    private function stringList(mixed $value): array {
        if (!is_array($value)) {
            return [];
        }

        return array_values(array_filter($value, 'is_string'));
    }
}
