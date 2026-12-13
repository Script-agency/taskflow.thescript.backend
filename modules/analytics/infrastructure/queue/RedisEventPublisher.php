<?php

declare(strict_types=1);

namespace modules\analytics\infrastructure\queue;

use Redis;
use Exception;

class RedisEventPublisher
{
    private Redis $redis;
    private string $streamKey;
    private string $fallbackLogFile;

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
        $logEntry = [
            'timestamp' => date('Y-m-d H:i:s'),
            'reason' => $reason,
            'event' => $eventData,
        ];

        $logLine = json_encode($logEntry, JSON_UNESCAPED_UNICODE) . "\n";

        // Resolve alias path
        $logPath = \Yii::getAlias($this->fallbackLogFile);

        // Create directory if not exists
        $dir = dirname($logPath);
        if (!is_dir($dir)) {
            mkdir($dir, 0755, true);
        }

        file_put_contents($logPath, $logLine, FILE_APPEND | LOCK_EX);
    }

    public function getStreamKey(): string
    {
        return $this->streamKey;
    }
}
