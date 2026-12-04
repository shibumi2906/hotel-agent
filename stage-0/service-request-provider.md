# Контракт ServiceRequestProvider

Это прикладной интерфейс. Контекст формирует сервер после проверки прав. HTTP-представление приложения описано в [OpenAPI](openapi.yaml).

## Поля

| Контракт | Поля |
| --- | --- |
| `ActorScope` | `hotel_id`, `actor_id`, активная `role`, разрешённая область чтения или записи и `request_id` трассировки. Для гостя сервер проверяет владельца, для техника — актуальное назначение |
| `CreateInput` | `scope`, `idempotency_key`, `type` (`service` или `escalation`), `description`, `priority`, `category`, `place_id`, `owner_id`, `reservation_id`, `conversation_id` и `draft_id` с `draft_version` для гостевого подтверждения. Для эскалации допустимы отсутствие проживания и контекст передачи с причиной, фактами и необязательным резюме |
| `RequestRecord` | `id`, `number`, `provider_ref`, `hotel_id`, `type`, `owner_id`, `reservation_id`, `conversation_id`, `description`, `place_id`, `category`, `assignee_id`, `priority`, `status`, `version`, `cycle`, `registered_at`, `updated_at`, `cycle_started_at`, `sla_version`, `deadlines`, времена первого назначения, начала и решения, публичные и служебные комментарии, `allowed_actions` |
| `Event` | `event_id`, `hotel_id`, `service_request_id`, `request_id`, `actor_id`, `action`, `cycle`, `version`, `at`, прежнее и новое значения, причина при необходимости |
| `ReopenRequest` | `id`, `hotel_id`, `service_request_id`, `cycle`, `owner_id`, `comment`, `status`, `version`, `created_at`, `decided_at`, `decided_by`, `public_reason` для отказа |
| `ComplaintGroup` | `id`, `hotel_id`, `place_id`, `category`, `window_start`. Уникальность сочетания гостиницы, места, категории и начала UTC-окна |
| `ProviderError` | `code`, `request_id` и допустимая ссылка для авторизованного пользователя |
| `PendingReconciliation` | `status: pending_reconciliation`, `operation_id`, `idempotency_key`, `request_id`, `last_confirmed_at` при наличии. Используется внешним провайдером этапа 6 после потери исхода записи |

Временные метки событий и SLA хранятся в UTC. При выдаче `RequestRecord` сервер применяет проекцию по роли. Гостю доступны своё состояние и публичный комментарий. Группировка и служебные поля выдаются сотрудникам по их правам.

## Операции

| Операция | Вход и результат |
| --- | --- |
| `create` | `CreateInput` → подтверждённый `RequestRecord`, ошибка или ожидание сверки для внешнего режима. Внутренний провайдер атомарно сохраняет заявку, событие и результат идемпотентной операции |
| `get` | `ActorScope`, `id` → разрешённое представление `RequestRecord` или единый 404 для скрытой и отсутствующей заявки |
| `list` | `ActorScope`, фильтры `status`, `type`, `assignee_id`, `overdue` → разрешённые записи по убыванию приоритета и возрастанию времени регистрации |
| `transition` | `ActorScope`, `id`, `expected_version`, действие и поля из матрицы переходов → запись с новой версией либо ошибка. Назначение, статус и комментарий используют один механизм версий |
| `request_reopen` | `ActorScope`, `id`, `cycle`, комментарий, `idempotency_key` → `ReopenRequest` либо конфликт. Уникальность по заявке и циклу |
| `get_reopen` | `ActorScope`, `id`, `reopen_id` → разрешённое представление запроса на возврат либо 404 |
| `decide_reopen` | `ActorScope`, `id`, `reopen_id`, `expected_version`, решение и публичная причина при отказе → решение и атомарное изменение заявки при принятии |
| `capabilities` | `ActorScope` → поддерживаемые возможности провайдера. Конкретные допустимые действия дополнительно вычисляются по роли и состоянию |
| `get_updates` | Проверенный системный контекст гостиницы, непрозрачный курсор → изменения `Event` и следующий курсор. Внешний адаптер на этапе 6 получает события или опрашивает поставщика |

Идемпотентность записи привязана к гостинице, инициатору, операции и ключу. Совпадение тела восстанавливает результат после повторной проверки доступа. Изменение тела с тем же ключом возвращает 409. Уникальность связи с подтверждённым черновиком исключает вторую заявку даже при смене ключа. При возврате гостя второй ключ в том же цикле даёт 409 со ссылкой владельцу. При конкурентном решении один результат фиксируется, а второй получает 409. Прямой возврат при ожидающем запросе одновременно помечает его принятым.

## Примеры

| Вызов | Результат |
| --- | --- |
| `create` от `guest-cedar` с `draft-cedar-1@1` и ключом `demo-confirm-001` | `{id: sr-cedar-001, provider_ref: sr-cedar-001, status: new, version: 1, cycle: 1}`. Повтор вернёт исходный результат |
| `transition` от `desk-cedar` с ожидаемой версией 1 и назначением `tech-cedar` | `{id: sr-cedar-001, status: assigned, assignee_id: tech-cedar, version: 2, cycle: 1}` |
| Повтор начального назначения на версию 1 после записи версии 2 | `409 {code: version_conflict, request_id: example-version}` |
| `get` для той же заявки от `desk-birch` | `404 {code: not_found, request_id: example-hidden}` |
| Внешний режим этапа 6, запись отправлена, ответ потерян | `{status: pending_reconciliation, operation_id: op-01, idempotency_key: demo-confirm-001, request_id: example-pending}`. Сверка по ключу или внешнему ID без повторного создания |

Внешний режим хранит связь гостиницы, локальной ссылки и внешнего ID, последнюю подтверждённую версию и время обновления. Входящие обновления применяются идемпотентно. Интерфейс отражает время последнего подтверждения, пока состояние уточняется.
