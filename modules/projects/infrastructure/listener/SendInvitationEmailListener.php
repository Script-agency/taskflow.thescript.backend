<?php

declare(strict_types=1);

namespace modules\projects\infrastructure\listener;

use core\application\notification\Notification;
use core\application\notification\NotificationHub;
use core\application\port\IUserRepository;
use core\domain\exception\UserNotFoundException;
use core\domain\exception\ValidationException;
use core\domain\valueObject\UserId;
use modules\projects\domain\event\InvitationCreatedEvent;
use modules\projects\domain\repository\IProjectRepository;
use modules\projects\domain\valueObject\ProjectId;

class SendInvitationEmailListener
{
    public function __construct(
        private readonly NotificationHub    $notificationHub,
        private readonly IProjectRepository $projectRepository,
        private readonly IUserRepository    $userRepository,
    ) {
    }

    /**
     * @throws ValidationException
     * @throws UserNotFoundException
     */
    public function handle(InvitationCreatedEvent $event): void
    {
        $frontendUrl = $_ENV['FRONTEND_URL'];

        $project = $this->projectRepository->findById(new ProjectId($event->getProjectId()));
        $projectName = $project ? $project->getName() : 'Project';

        $inviterData = $this->userRepository->findById(new UserId($event->getInvitedBy()));
        $inviterName = $inviterData->getUiName() ?? '';
        // TODO: update user avatar from passport cache
        $inviterAvatar = '';

        $params = [
            't'     => $event->getToken(),
            'pid'   => $event->getProjectId(),
            'pname' => $projectName,
            'iby'   => json_encode([
                'name'      => $inviterName,
                'avatar'    => $inviterAvatar,
            ]),
            'email' => $event->getEmail(),
        ];
        $acceptUrl = rtrim($frontendUrl, '/') . '/accept?' . http_build_query($params);

        $subject = 'Invitation to project';
        $body = "You have been invited to join the project. Click here to accept: {$acceptUrl}";

        $notification = new Notification(
            'email',
            $event->getEmail(),
            $subject,
            $body,
            ['invitationId' => $event->getAggregateId()],
        );
        $this->notificationHub->send($notification);
    }
}
