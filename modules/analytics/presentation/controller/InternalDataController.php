<?php

declare(strict_types=1);

namespace modules\analytics\presentation\controller;

use Yii;
use yii\web\Controller;
use yii\web\ForbiddenHttpException;
use yii\web\NotFoundHttpException;
use yii\web\MethodNotAllowedHttpException;
use yii\web\Response;

/**
 * Read-only data for the analytics background service. Disabled unless a key is configured.
 * User-facing controllers continue to enforce their own project permissions.
 */
class InternalDataController extends Controller
{
    /** @return array<string, mixed> */
    public function actionIndex(string $resource, int $id): array
    {
        Yii::$app->response->format = Response::FORMAT_JSON;
        if (!Yii::$app->request->isGet) {
            throw new MethodNotAllowedHttpException();
        }
        $expected = $_ENV['ANALYTICS_SERVICE_KEY'] ?? getenv('ANALYTICS_SERVICE_KEY') ?: '';
        $provided = Yii::$app->request->headers->get('X-Analytics-Service-Key', '');
        if (strlen($expected) < 32 || !hash_equals($expected, $provided)) {
            throw new ForbiddenHttpException('Analytics service access denied');
        }
        if ($id < 1) {
            throw new NotFoundHttpException();
        }

        // Fixed queries only. Resource names and IDs never become SQL fragments.
        $queries = [
            'projects' => 'SELECT id, name, type, owner_id AS ownerId FROM {{%project}} WHERE :id > 0',
            'project' => 'SELECT id, name, type, owner_id AS ownerId FROM {{%project}} WHERE id = :id',
            'boards' => 'SELECT id, project_id AS projectId, name FROM {{%board}} WHERE project_id = :id',
            'board' => 'SELECT id, project_id AS projectId, name FROM {{%board}} WHERE id = :id',
            'columns' => 'SELECT id, board_id AS boardId, name, label, sort_order AS sortOrder,
                is_active AS isActive, is_final AS isFinal FROM {{%board_columns}} WHERE board_id = :id',
            'members' => 'SELECT u.project_id AS projectId, u.user_id AS userId,
                COALESCE(r.slug, u.role) AS role, u.role_id AS roleId
                FROM {{%project_user}} u LEFT JOIN {{%project_roles}} r ON r.id = u.role_id
                WHERE u.project_id = :id',
            'company-members' => 'SELECT company_id AS companyId, user_id AS userId, role FROM {{%company_member}} WHERE company_id = :id',
            'company' => 'SELECT id, name, owner_id AS ownerId FROM {{%company}} WHERE id = :id',
            'task' => 'SELECT t.id, t.title, t.column_id AS columnId, t.priority_id AS priorityId,
                t.assigned_to AS assignedTo, t.created_by AS createdBy, t.board_id AS boardId,
                t.created_at AS createdAt, t.updated_at AS updatedAt, t.deleted_at AS deletedAt,
                c.is_final AS complete FROM {{%tasks}} t
                LEFT JOIN {{%board_columns}} c ON c.id = t.column_id WHERE t.id = :id',
            'tasks' => 'SELECT t.id, t.title, t.column_id AS columnId, t.priority_id AS priorityId,
                t.assigned_to AS assignedTo, t.created_by AS createdBy, t.board_id AS boardId,
                t.created_at AS createdAt, t.updated_at AS updatedAt, t.deleted_at AS deletedAt,
                c.is_final AS complete FROM {{%tasks}} t
                LEFT JOIN {{%board_columns}} c ON c.id = t.column_id
                WHERE t.board_id = :id AND t.deleted_at IS NULL',
            'stickers' => 'SELECT s.id, s.name, s.type, s.project_id AS projectId, s.data
                FROM {{%stickers}} s JOIN {{%task_sticker_map}} m ON m.sticker_id = s.id
                WHERE m.task_id = :id',
            'priority' => 'SELECT id, value, label FROM {{%task_priorities}} WHERE id = :id',
            'priorities' => 'SELECT id, value, label FROM {{%task_priorities}} WHERE :id > 0',
            'role' => 'SELECT id, name FROM {{%roles}} WHERE id = :id',
        ];
        if (!isset($queries[$resource])) {
            throw new NotFoundHttpException();
        }
        $rows = Yii::$app->db->createCommand($queries[$resource], [':id' => $id])->queryAll();
        foreach ($rows as &$row) {
            foreach (['isActive', 'isFinal', 'complete'] as $field) {
                if (isset($row[$field])) {
                    $row[$field] = (bool)$row[$field];
                }
            }
            if ($resource === 'stickers' && is_string($row['data'] ?? null)) {
                $row['data'] = json_decode($row['data'], true, 512, JSON_THROW_ON_ERROR);
            }
        }
        unset($row);
        if (in_array($resource, ['project', 'board', 'task', 'company', 'priority', 'role'], true)) {
            if (!$rows) {
                throw new NotFoundHttpException();
            }
            return ['item' => $rows[0]];
        }
        return ['items' => $rows];
    }
}
