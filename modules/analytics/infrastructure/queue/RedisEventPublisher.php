<?php

declare(strict_types=1);

namespace modules\analytics\infrastructure\queue;

use Redis;
use Exception;

class RedisEventPublisher
{
    /** @var list<string> */
    private array $requiredKeys = [
        'action_log_id',
        'event_type',
        'entity_type',
        'entity_id',
        'user_id',
        'project_id',
        'board_id',
        'company_id',
        'payload',
        'occurred_at',
    ];

    /** @var list<string> */
    private array $notNullKeys = [
        'action_log_id',
        'event_type',
        'entity_type',
        'entity_id',
        'user_id',
        'occurred_at',
    ];

    private Redis $redis;
    private string $streamKey;
    private string $fallbackLogFile;

    private function uuidV4(): string
    {
        $bytes = random_bytes(16);

        $bytes[6] = chr((ord($bytes[6]) & 0x0f) | 0x40);
        $bytes[8] = chr((ord($bytes[8]) & 0x3f) | 0x80);

        return vsprintf('%s%s-%s-%s-%s-%s%s%s', str_split(bin2hex($bytes), 4));
    }

    public function __construct(
        Redis $redis,
        string $streamKey = 'analytics:events',
        string $fallbackLogFile = '@runtime/logs/analytics_fallback.log',
    ) {
        $this->redis = $redis;
        $this->streamKey = $streamKey;
        $this->fallbackLogFile = $fallbackLogFile;
    }

    /**
     * @param array<string, mixed> $eventData
     */
    public function publish(array $eventData): bool
    {
        $eventDataCorrected = $eventData;
        $eventDataCorrected['event_id'] = $this->uuidV4();

        if (array_key_exists('action_type', $eventDataCorrected)) {
            $eventDataCorrected['event_type'] = $eventDataCorrected['action_type'];
        }

        if (array_key_exists('created_at', $eventDataCorrected)) {
            $eventDataCorrected['occurred_at'] = $eventDataCorrected['created_at'];
        }

        if (array_key_exists('metadata', $eventDataCorrected)) {
            $eventDataCorrected['payload'] = $eventDataCorrected['metadata'];
        }

        $missingKeys = array_filter(
            $this->requiredKeys,
            fn (string $key): bool => !array_key_exists($key, $eventDataCorrected),
        );

        $nullKeys = array_filter(
            $this->notNullKeys,
            fn (string $key): bool => array_key_exists($key, $eventDataCorrected)
                && $eventDataCorrected[$key] === null,
        );

        $invalidKeys = array_values(array_unique([
            ...$missingKeys,
            ...$nullKeys,
        ]));

        if (count($invalidKeys) > 0) {
            \Yii::error('Не хватает аргументов для публикации в редис: ' . implode(";", $invalidKeys), 'RedisEventPublisher');
            return false;
        }

        $message = json_encode($eventDataCorrected, JSON_UNESCAPED_UNICODE);
        if ($message === false) {
            $this->writeFallbackLog($eventDataCorrected, 'JSON_ENCODE_ERROR');
            return false;
        }

        try {
            $result = $this->redis->xadd($this->streamKey, '*', ['data' => $message]);
            if ($result === false) {
                $this->writeFallbackLog($eventDataCorrected, 'XADD_FAILED');
            }
            return $result !== false;
        } catch (Exception $e) {
            $this->writeFallbackLog($eventDataCorrected, $e->getMessage());
            return false;
        }
    }

    /** @param array<string, mixed> $eventData */
    private function writeFallbackLog(array $eventData, string $reason): void
    {
        try {
            $logEntry = [
                'timestamp' => date('Y-m-d H:i:s'),
                'reason' => $reason,
                'event' => $eventData,
            ];

            $logLine = json_encode($logEntry, JSON_UNESCAPED_UNICODE) . "\n";

            $logPath = \Yii::getAlias($this->fallbackLogFile);

            $dir = dirname($logPath);
            if (!is_dir($dir)) {
                mkdir($dir, 0755, true);
            }

            file_put_contents($logPath, $logLine, FILE_APPEND | LOCK_EX);
        } catch (Exception $e) {
            return;
        }
    }

    public function getStreamKey(): string
    {
        return $this->streamKey;
    }
}
