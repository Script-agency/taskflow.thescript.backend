<?php

declare(strict_types=1);

namespace modules\projects\application\handler;

use core\application\port\IUserRepository;
use core\domain\exception\UserNotFoundException;
use core\domain\exception\ValidationException;
use core\domain\valueObject\UserId;
use modules\projectRbac\application\port\IProjectRoleRepository;
use modules\projects\application\command\AcceptInvitationCommand;
use modules\projects\domain\entity\ProjectUser;
use modules\projects\domain\event\IEventDispatcher;
use modules\projects\domain\event\InvitationAcceptedEvent;
use modules\projects\domain\repository\IInvitationRepository;
use modules\projects\domain\repository\IProjectUserRepository;
use modules\projects\domain\valueObject\UserRole;
use RuntimeException;
use DateTimeImmutable;

class AcceptInvitationHandler
{
    public function __construct(
        private readonly IInvitationRepository  $invitationRepository,
        private readonly IProjectUserRepository $projectUserRepository,
        private readonly IEventDispatcher       $eventDispatcher,
        private readonly IUserRepository        $userRepository,
        private readonly IProjectRoleRepository $roleRepository,
    ) {
    }

    /**
     * @throws ValidationException
     * @throws UserNotFoundException
     */
    public function handle(AcceptInvitationCommand $command): void
    {
        $invitation = $this->invitationRepository->findByToken($command->token);
        if (!$invitation) {
            throw new RuntimeException('Invalid invitation token');
        }

        if (!$invitation->isPending()) {
            throw new RuntimeException('Invitation is no longer valid');
        }

        $userEmail = $this->userRepository->findById(
            new UserId($command->userId),
        )->getEmail();

        if ($userEmail->value() !== $invitation->getEmail()) {
            throw new RuntimeException('This invitation was sent to a different email address');
        }

        $projectId = $invitation->getProjectId()->value();
        $memberRole = $this->roleRepository->findSystemRole($projectId, 'member');
        if ($memberRole === null) {
            throw new RuntimeException('Project member role is missing');
        }

        $invitation->accept();
        $this->invitationRepository->save($invitation);
        $projectUser = new ProjectUser(
            $invitation->getProjectId(),
            new UserId($command->userId),
            new UserRole(UserRole::MEMBER),
            $memberRole->getId(),
            $invitation->getInvitedBy(),
            $invitation->getCreatedAt(),
            new DateTimeImmutable(),
            new DateTimeImmutable(),
        );
        $this->projectUserRepository->save($projectUser);

        $this->eventDispatcher->dispatch(new InvitationAcceptedEvent($invitation, new UserId($command->userId)));
    }
}
