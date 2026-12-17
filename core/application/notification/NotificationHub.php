<?php

declare(strict_types=1);

namespace core\application\notification;

use Closure;
use core\application\notification\channel\EmailChannel;
use core\application\notification\channel\PushChannel;
use core\application\notification\channel\TelegramChannel;
use Yii;

class NotificationHub
{
    private EmailChannel $emailChannel;
    private TelegramChannel $telegramChannel;
    private PushChannel|Closure $pushChannel;

    /** @param PushChannel|Closure(): PushChannel $pushChannel */
    public function __construct(
        EmailChannel $emailChannel,
        TelegramChannel $telegramChannel,
        PushChannel|Closure $pushChannel,
    ) {
        $this->emailChannel     = $emailChannel;
        $this->telegramChannel  = $telegramChannel;
        $this->pushChannel      = $pushChannel;
    }

    public function send(INotification $notification): void
    {
        try {
            $success = match ($notification->getType()) {
                'email'     => $this->emailChannel->send($notification),
                'telegram'  => $this->telegramChannel->send($notification),
                'push' => $this->getPushChannel()->send($notification),
                default     => false,
            };

            if (!$success) {
                Yii::warning("Failed to send {$notification->getType()} notification to {$notification->getRecipient()}", 'notification');
            }
        } catch (\Throwable $e) {
            Yii::error("Notification error: " . $e->getMessage(), 'notification');
        }
    }

    private function getPushChannel(): PushChannel
    {
        if ($this->pushChannel instanceof Closure) {
            $this->pushChannel = ($this->pushChannel)();
        }

        return $this->pushChannel;
    }
}
