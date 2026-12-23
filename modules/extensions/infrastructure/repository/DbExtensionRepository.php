<?php

declare(strict_types=1);

namespace modules\extensions\infrastructure\repository;

use DateTimeImmutable;
use DateTimeZone;
use modules\extensions\domain\entity\Extension;
use modules\extensions\domain\repository\IExtensionRepository;
use modules\extensions\domain\valueObject\ContractVersion;
use modules\extensions\domain\valueObject\ExtensionEndpoint;
use modules\extensions\domain\valueObject\ExtensionId;
use modules\extensions\domain\valueObject\ExtensionStatus;
use modules\extensions\infrastructure\persistence\ExtensionAR;
use RuntimeException;

final class DbExtensionRepository implements IExtensionRepository
{
    public function findByName(string $name): ?Extension
    {
        $record = ExtensionAR::findOne(['name' => $name]);

        return $record === null ? null : $this->toEntity($record);
    }

    public function findPage(int $page = 1, int $perPage = 20): array
    {
        /** @var ExtensionAR[] $records */
        $records = ExtensionAR::find()
            ->orderBy(['name' => SORT_ASC])
            ->offset((max(1, $page) - 1) * max(1, $perPage))
            ->limit(max(1, $perPage))
            ->all();

        return array_map(fn (ExtensionAR $r): Extension => $this->toEntity($r), $records);
    }

    public function count(): int
    {
        return (int)ExtensionAR::find()->count();
    }

    public function save(Extension $extension): Extension
    {
        $now = $this->format(new DateTimeImmutable());
        $metadata = [
            'version' => $extension->version,
            'description' => $extension->description,
            'language' => $extension->language,
            'entrypoint' => $extension->entrypoint,
            'port' => $extension->port,
            'contract_version' => $extension->contractVersion->toString(),
            'endpoints_api' => $extension->endpoint->api,
            'endpoints_health' => $extension->endpoint->health,
            'endpoints_events' => $extension->endpoint->events,
            'subscribed_events' => $extension->subscribedEvents,
            'permissions' => $extension->permissions,
            'updated_at' => $now,
        ];

        ExtensionAR::getDb()->createCommand()->upsert(
            ExtensionAR::tableName(),
            $metadata + [
                'name' => $extension->name,
                'status' => $extension->status->value,
                'created_at' => $now,
            ],
            $metadata,
        )->execute();

        return $this->findByName($extension->name)
            ?? throw new RuntimeException("Не удалось сохранить расширение '{$extension->name}'.");
    }

    public function delete(string $name): bool
    {
        return ExtensionAR::deleteAll(['name' => $name]) > 0;
    }

    public function updateStatus(string $name, ExtensionStatus $status, ?string $error = null): bool
    {
        return $this->update($name, ['status' => $status->value, 'error_message' => $error]);
    }

    public function updateHealthCheck(string $name, DateTimeImmutable $checkedAt, bool $ok, ?string $error = null): bool
    {
        $values = ['health_last_check' => $this->format($checkedAt), 'error_message' => $ok ? null : $error];
        if ($ok) {
            $values['health_last_ok'] = $this->format($checkedAt);
        }

        return $this->update($name, $values);
    }

    /**
     * @param array<string, mixed> $values
     */
    private function update(string $name, array $values): bool
    {
        $values['updated_at'] = $this->format(new DateTimeImmutable());
        ExtensionAR::updateAll($values, ['name' => $name]);

        // Число изменённых строк в MySQL может быть 0 и для существующей записи.
        return ExtensionAR::find()->where(['name' => $name])->exists();
    }

    private function format(DateTimeImmutable $date): string
    {
        return $date->setTimezone(new DateTimeZone('UTC'))->format('Y-m-d H:i:s');
    }

    private function date(?string $value): ?DateTimeImmutable
    {
        return $value === null ? null : new DateTimeImmutable($value, new DateTimeZone('UTC'));
    }

    private function toEntity(ExtensionAR $r): Extension
    {
        return new Extension(
            name: $r->name,
            version: $r->version,
            language: $r->language,
            entrypoint: $r->entrypoint,
            port: (int)$r->port,
            contractVersion: ContractVersion::fromString($r->contract_version),
            endpoint: new ExtensionEndpoint((string)$r->endpoints_health, (string)$r->endpoints_events, $r->endpoints_api),
            subscribedEvents: $r->subscribed_events ?? [],
            permissions: $r->permissions ?? [],
            description: $r->description,
            status: ExtensionStatus::from($r->status),
            id: new ExtensionId((int)$r->id),
            containerId: $r->container_id,
            healthLastCheck: $this->date($r->health_last_check),
            healthLastOk: $this->date($r->health_last_ok),
            errorMessage: $r->error_message,
            createdAt: $this->date($r->created_at),
            updatedAt: $this->date($r->updated_at),
        );
    }
}
