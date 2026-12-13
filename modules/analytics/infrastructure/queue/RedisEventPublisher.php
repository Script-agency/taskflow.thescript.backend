<?php

declare(strict_types=1);

namespace modules\analytics\infrastructure\queue;

use Redis;
use Exception;

class RedisEventPublisher
{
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
        'occurred_at'
    ];

    private array $notNullKeys = [
        'action_log_id',
        'event_type',
        'entity_type',
        'entity_id',
        'user_id',
        'occurred_at'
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

    public function publish(array $eventData): bool
    {
        $eventData["event_id"] = $this->uuidV4();

        $missingKeys = array_filter(
            $this->requiredKeys,
            fn(string $key): bool => !array_key_exists($key, $eventData)
        );

        $nullKeys = array_filter(
            $this->notNullKeys,
            fn(string $key): bool => array_key_exists($key, $eventData)
                && $eventData[$key] === null
        );

        $invalidKeys = array_values(array_unique([
            ...$missingKeys,
            ...$nullKeys,
        ]));

        if (count($invalidKeys) > 0) {
            \Yii::error('Не хватает аргументов для публикации в редис: ' . implode(";", $invalidKeys), 'RedisEventPublisher');
            return false;
        }

        $message = json_encode($eventData, JSON_UNESCAPED_UNICODE);
        if ($message === false) {
            $this->writeFallbackLog($eventData, 'JSON_ENCODE_ERROR');
            return false;
        }

        try {
            $result = $this->redis->xadd($this->streamKey, '*', ['data' => $message]);
            if ($result === false) {
                $this->writeFallbackLog($eventData, 'XADD_FAILED');
            }
            return $result !== false;
        } catch (Exception $e) {
            $this->writeFallbackLog($eventData, $e->getMessage());
            return false;
        }
    }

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
