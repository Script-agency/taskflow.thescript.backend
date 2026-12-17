<?php

declare(strict_types=1);

namespace tests\unit\notification;

use Codeception\Test\Unit;
use core\application\notification\channel\EmailChannel;
use core\application\notification\channel\PushChannel;
use core\application\notification\channel\TelegramChannel;
use core\application\notification\Notification;
use core\application\notification\NotificationHub;

class NotificationHubTest extends Unit
{
    public function testEmailDoesNotInitializePushChannel(): void
    {
        $email = $this->createMock(EmailChannel::class);
        $email->expects($this->once())->method('send')->willReturn(true);
        $push = $this->createMock(PushChannel::class);
        $initializations = 0;
        $hub = new NotificationHub(
            $email,
            $this->createMock(TelegramChannel::class),
            static function () use ($push, &$initializations): PushChannel {
                $initializations++;
                return $push;
            },
        );

        $hub->send(new Notification('email', 'qa@example.test', 'Subject', 'Body'));
        self::assertSame(0, $initializations);
    }

    public function testPushChannelIsInitializedOnlyOnceWhenUsed(): void
    {
        $push = $this->createMock(PushChannel::class);
        $push->expects($this->exactly(2))->method('send')->willReturn(true);
        $initializations = 0;
        $hub = new NotificationHub(
            $this->createMock(EmailChannel::class),
            $this->createMock(TelegramChannel::class),
            static function () use ($push, &$initializations): PushChannel {
                $initializations++;
                return $push;
            },
        );

        $notification = new Notification('push', '123', 'Subject', 'Body');
        $hub->send($notification);
        $hub->send($notification);
        self::assertSame(1, $initializations);
    }
}
