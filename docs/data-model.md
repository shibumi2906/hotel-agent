# Модель данных Hotel Agent

Alembic создаёт схему приложения. Текущая ревизия — `0007_controlled_extensions`. Compose хранит данные приложения в PostgreSQL. У PMS и симулятора внешних заявок отдельные тома с журналами SQLite.

```mermaid
erDiagram
    HOTELS ||--o{ HOTEL_MEMBERSHIPS : authorizes
    USERS ||--o{ HOTEL_MEMBERSHIPS : belongs
    HOTEL_MEMBERSHIPS ||--o{ SESSIONS : authenticates
    HOTEL_MEMBERSHIPS ||--o{ GUEST_RESERVATION_LINKS : owns
    HOTELS ||--o{ CONVERSATIONS : scopes
    CONVERSATIONS ||--o{ CONVERSATION_TURNS : records
    HOTELS ||--o{ KNOWLEDGE_DOCUMENTS : publishes
    KNOWLEDGE_DOCUMENTS ||--o{ KNOWLEDGE_VERSIONS : versions
    KNOWLEDGE_VERSIONS ||--o{ KNOWLEDGE_CHUNKS : indexes
    SERVICE_REQUEST_DRAFTS ||--|{ SERVICE_REQUEST_DRAFT_VERSIONS : versions
    SERVICE_REQUEST_DRAFTS o|--o| SERVICE_REQUESTS : confirms
    COMPLAINT_GROUPS o|--o{ SERVICE_REQUESTS : groups
    SERVICE_REQUESTS ||--o{ SERVICE_REQUEST_EVENTS : audits
    SERVICE_REQUESTS ||--o{ SERVICE_REQUEST_REOPENS : tracks
    SERVICE_REQUESTS ||--o| EXTERNAL_SERVICE_REQUESTS : projects
    SERVICE_REQUESTS ||--o{ NOTIFICATION_OUTBOX : schedules
    NOTIFICATION_OUTBOX ||--o{ NOTIFICATION_ATTEMPTS : tries
    NOTIFICATION_OUTBOX ||--o| NOTIFICATION_RECEIPTS : delivers
    HOTELS ||--o{ EXTENSION_OPERATIONS : scopes
    EXTENSION_OPERATIONS ||--|{ EXTENSION_EVENTS : audits
```

| Область | Граница данных и проверка целостности |
| --- | --- |
| Доступ | Роль определяется парой `hotel_id` и `user_id`. Связь гостя с бронированием проверяется перед обращением к PMS. |
| Заявки | На черновик приходится максимум одна зарегистрированная заявка. Идемпотентность привязана к гостинице, инициатору, операции и ключу. Переходы проверяют ожидаемую версию. |
| Внешние заявки | Связь с внешним ID уникальна в пределах гостиницы. До подтверждения операции используется локальный ключ. Проекция обновляется по подтверждённой версии поставщика. |
| Уведомления | У события доставки постоянный ключ. Очередь, попытки и подтверждения доставки переживают перезапуск. |
| Продления | Версионное предложение, согласие, решение и аудит хранятся в Hotel Agent. PMS хранит окончательный результат по ключу операции и вычисляет дату выезда по подтверждённым записям. |
| Знания и модели | Гостю выдаются доступные опубликованные версии. Суточные резервы и фактический расход токенов записываются в `openai_daily_usage`. |

Физическую схему задают [миграции Alembic](../migrations/versions/). Модели таблиц находятся в [ядре](../stayops/db.py), [данных заявок](../stayops/request_tables.py), [операциях продления](../stayops/extension_tables.py) и [очереди уведомлений](../stayops/notification_store.py).
