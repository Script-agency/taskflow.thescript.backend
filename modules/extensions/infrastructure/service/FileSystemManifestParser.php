<?php

declare(strict_types=1);

namespace modules\extensions\infrastructure\service;

use InvalidArgumentException;
use JsonException;
use modules\extensions\domain\entity\Extension;
use modules\extensions\domain\exception\ManifestValidationException;
use modules\extensions\domain\service\IExtensionManifestParser;
use modules\extensions\domain\valueObject\ContractVersion;
use modules\extensions\domain\valueObject\ExtensionEndpoint;
use modules\extensions\domain\valueObject\SemanticVersion;
use stdClass;

final class FileSystemManifestParser implements IExtensionManifestParser
{
    private const REQUIRED = ['name', 'version', 'language', 'entrypoint', 'port', 'contractVersion', 'endpoints', 'subscribedEvents'];
    private const OPTIONAL = ['description', 'permissions'];

    public function parse(string $directory): Extension
    {
        $file = rtrim($directory, '/') . '/manifest.json';
        if (!is_file($file) || !is_readable($file)) {
            throw new ManifestValidationException(["файл {$file} не найден или недоступен"]);
        }

        try {
            $json = json_decode((string)file_get_contents($file), false, 32, JSON_THROW_ON_ERROR);
        } catch (JsonException $e) {
            throw new ManifestValidationException(['некорректный JSON: ' . $e->getMessage()]);
        }
        if (!$json instanceof stdClass) {
            throw new ManifestValidationException(['манифест должен быть объектом']);
        }

        $data = (array)$json;
        $errors = [];
        foreach (array_diff(self::REQUIRED, array_keys($data)) as $field) {
            $errors[] = "отсутствует поле '{$field}'";
        }
        foreach (array_diff(array_keys($data), self::REQUIRED, self::OPTIONAL) as $field) {
            $errors[] = "неизвестное поле '{$field}'";
        }
        if ($errors !== []) {
            throw new ManifestValidationException($errors);
        }

        $patterns = [
            'name' => '/^[a-z][a-z0-9-]{1,63}$/D',
            'version' => '/^\d+\.\d+\.\d+$/D',
            'contractVersion' => '/^\d+\.\d+$/D',
            'language' => '/^(python|node)$/D',
            'entrypoint' => '/\S/',
        ];
        foreach ($patterns as $field => $pattern) {
            if (!is_string($data[$field]) || preg_match($pattern, $data[$field]) !== 1) {
                $errors[] = "неверное значение '{$field}'";
            }
        }
        if (!is_int($data['port']) || $data['port'] < 8081 || $data['port'] > 8099) {
            $errors[] = "'port' должен быть целым числом от 8081 до 8099";
        }

        $description = $data['description'] ?? null;
        if (array_key_exists('description', $data) && (!is_string($description) || mb_strlen($description) > 1024)) {
            $errors[] = "неверное значение 'description'";
        }

        $endpoints = $data['endpoints'] instanceof stdClass ? (array)$data['endpoints'] : [];
        if (
            !isset($endpoints['health'], $endpoints['events'])
            || array_diff(array_keys($endpoints), ['health', 'events', 'api']) !== []
            || array_filter($endpoints, 'is_string') !== $endpoints
        ) {
            $errors[] = "неверный объект 'endpoints'";
        }

        $events = $data['subscribedEvents'];
        if (!is_array($events) || array_filter($events, 'is_string') !== $events || count(array_unique($events)) !== count($events)) {
            $errors[] = "'subscribedEvents' должен быть массивом уникальных строк";
        }

        $permissions = [];
        if (array_key_exists('permissions', $data)) {
            $permissions = $data['permissions'] instanceof stdClass ? (array)$data['permissions'] : null;
            if ($permissions === null || array_filter($permissions, 'is_bool') !== $permissions) {
                $errors[] = "'permissions' должен быть объектом с булевыми значениями";
            }
        }

        if ($errors !== []) {
            throw new ManifestValidationException($errors);
        }

        try {
            return new Extension(
                name: $data['name'],
                version: SemanticVersion::fromString($data['version'])->value,
                language: $data['language'],
                entrypoint: $data['entrypoint'],
                port: $data['port'],
                contractVersion: ContractVersion::fromString($data['contractVersion']),
                endpoint: new ExtensionEndpoint($endpoints['health'], $endpoints['events'], $endpoints['api'] ?? null),
                subscribedEvents: $events,
                permissions: $permissions,
                description: $description,
            );
        } catch (InvalidArgumentException $e) {
            throw new ManifestValidationException([$e->getMessage()]);
        }
    }
}
