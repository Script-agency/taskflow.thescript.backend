<?php

declare(strict_types=1);

// Test-only adapter for exercising the real PHP RedisEventPublisher from pytest.
if (PHP_SAPI !== 'cli-server' || getenv('QA_PHP_PUBLISHER_ENABLED') !== '1') {
    http_response_code(404);
    exit;
}

header('Content-Type: application/json');
if ($_SERVER['REQUEST_METHOD'] !== 'POST') {
    http_response_code(405);
    exit;
}

$request = json_decode(file_get_contents('php://input'), true);
$stream = $request['stream'] ?? null;
$event = $request['event'] ?? null;
if (!is_string($stream) || !str_starts_with($stream, 'test:qa02:') || !is_array($event)) {
    http_response_code(400);
    echo json_encode(['error' => 'Invalid test event']);
    exit;
}

require_once dirname(__DIR__, 3) . '/modules/analytics/infrastructure/queue/RedisEventPublisher.php';

try {
    $redis = new Redis();
    $redis->connect(getenv('QA_REDIS_HOST') ?: 'cache', 6379);
    $publisher = new modules\analytics\infrastructure\queue\RedisEventPublisher($redis, $stream);
    if (!$publisher->publish($event)) {
        throw new RuntimeException('PHP publisher rejected the event');
    }
    $messages = $redis->xRevRange($stream, '+', '-', 1);
    if ($messages === false || count($messages) !== 1) {
        throw new RuntimeException('Published Redis message was not found');
    }
    echo json_encode(['message_id' => array_key_first($messages)]);
} catch (Throwable $exception) {
    http_response_code(500);
    echo json_encode(['error' => $exception->getMessage()]);
}
