"""Create the internal service request provider and reception controls."""

import sqlalchemy as sa
from alembic import op

revision = "0003_service_requests"
down_revision = "0002_knowledge_dialog"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('complaint_groups',
    sa.Column('id', sa.String(length=64), nullable=False),
    sa.Column('hotel_id', sa.String(length=64), nullable=False),
    sa.Column('place_id', sa.String(length=64), nullable=False),
    sa.Column('category', sa.String(length=64), nullable=False),
    sa.Column('window_start', sa.BigInteger(), nullable=False),
    sa.ForeignKeyConstraint(['hotel_id'], ['hotels.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('hotel_id', 'place_id', 'category', 'window_start', name='complaint_window')
    )
    op.create_table('service_request_idempotency',
    sa.Column('hotel_id', sa.String(length=64), nullable=False),
    sa.Column('actor_kind', sa.String(length=10), nullable=False),
    sa.Column('actor_id', sa.String(length=64), nullable=False),
    sa.Column('operation', sa.String(length=16), nullable=False),
    sa.Column('key', sa.String(length=128), nullable=False),
    sa.Column('fingerprint', sa.String(length=64), nullable=False),
    sa.Column('response', sa.JSON(), nullable=False),
    sa.ForeignKeyConstraint(['hotel_id'], ['hotels.id'], ),
    sa.PrimaryKeyConstraint('hotel_id', 'actor_kind', 'actor_id', 'operation', 'key')
    )
    op.create_table('conversation_control',
    sa.Column('conversation_id', sa.String(length=64), nullable=False),
    sa.Column('reception_id', sa.String(length=64), nullable=False),
    sa.ForeignKeyConstraint(['conversation_id'], ['conversations.id'], ),
    sa.ForeignKeyConstraint(['reception_id'], ['users.id'], ),
    sa.PrimaryKeyConstraint('conversation_id')
    )
    op.create_table('service_request_drafts',
    sa.Column('id', sa.String(length=64), nullable=False),
    sa.Column('hotel_id', sa.String(length=64), nullable=False),
    sa.Column('owner_id', sa.String(length=64), nullable=False),
    sa.Column('reservation_id', sa.String(length=64), nullable=False),
    sa.Column('conversation_id', sa.String(length=64), nullable=True),
    sa.Column('version', sa.Integer(), nullable=False),
    sa.ForeignKeyConstraint(['conversation_id'], ['conversations.id'], ),
    sa.ForeignKeyConstraint(['hotel_id'], ['hotels.id'], ),
    sa.ForeignKeyConstraint(['owner_id'], ['users.id'], ),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_table('service_request_draft_versions',
    sa.Column('draft_id', sa.String(length=64), nullable=False),
    sa.Column('version', sa.Integer(), nullable=False),
    sa.Column('expires_at', sa.BigInteger(), nullable=False),
    sa.Column('category', sa.String(length=64), nullable=True),
    sa.Column('place_id', sa.String(length=64), nullable=True),
    sa.Column('description', sa.Text(), nullable=False),
    sa.ForeignKeyConstraint(['draft_id'], ['service_request_drafts.id'], ),
    sa.PrimaryKeyConstraint('draft_id', 'version')
    )
    op.create_table('service_requests',
    sa.Column('id', sa.String(length=64), nullable=False),
    sa.Column('hotel_id', sa.String(length=64), nullable=False),
    sa.Column('number', sa.String(length=32), nullable=False),
    sa.Column('type', sa.String(length=16), nullable=False),
    sa.Column('owner_kind', sa.String(length=10), nullable=False),
    sa.Column('owner_id', sa.String(length=64), nullable=False),
    sa.Column('reservation_id', sa.String(length=64), nullable=True),
    sa.Column('conversation_id', sa.String(length=64), nullable=True),
    sa.Column('draft_id', sa.String(length=64), nullable=True),
    sa.Column('draft_version', sa.Integer(), nullable=True),
    sa.Column('group_id', sa.String(length=64), nullable=True),
    sa.Column('description', sa.Text(), nullable=False),
    sa.Column('category', sa.String(length=64), nullable=True),
    sa.Column('place_id', sa.String(length=64), nullable=True),
    sa.Column('assignee_id', sa.String(length=64), nullable=True),
    sa.Column('priority', sa.String(length=10), nullable=False),
    sa.Column('status', sa.String(length=16), nullable=False),
    sa.Column('version', sa.Integer(), nullable=False),
    sa.Column('cycle', sa.Integer(), nullable=False),
    sa.Column('registered_at', sa.BigInteger(), nullable=False),
    sa.Column('updated_at', sa.BigInteger(), nullable=False),
    sa.Column('cycle_started_at', sa.BigInteger(), nullable=False),
    sa.Column('sla_version', sa.String(length=32), nullable=False),
    sa.Column('deadlines', sa.JSON(), nullable=False),
    sa.Column('milestones', sa.JSON(), nullable=False),
    sa.Column('public_comment', sa.Text(), nullable=True),
    sa.Column('staff_comments', sa.JSON(), nullable=False),
    sa.Column('handoff', sa.JSON(), nullable=True),
    sa.ForeignKeyConstraint(['assignee_id'], ['users.id'], ),
    sa.ForeignKeyConstraint(['conversation_id'], ['conversations.id'], ),
    sa.ForeignKeyConstraint(['draft_id'], ['service_request_drafts.id'], ),
    sa.ForeignKeyConstraint(['group_id'], ['complaint_groups.id'], ),
    sa.ForeignKeyConstraint(['hotel_id'], ['hotels.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('draft_id'),
    sa.UniqueConstraint('hotel_id', 'number', name='hotel_request_number')
    )
    op.create_index('service_requests_assignee', 'service_requests', ['hotel_id', 'assignee_id'], unique=False)
    op.create_index('service_requests_group', 'service_requests', ['group_id'], unique=False)
    op.create_index('service_requests_owner', 'service_requests', ['hotel_id', 'owner_kind', 'owner_id'], unique=False)
    op.create_table('service_request_events',
    sa.Column('event_id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('hotel_id', sa.String(length=64), nullable=False),
    sa.Column('service_request_id', sa.String(length=64), nullable=False),
    sa.Column('request_id', sa.String(length=64), nullable=False),
    sa.Column('actor_id', sa.String(length=64), nullable=False),
    sa.Column('action', sa.String(length=32), nullable=False),
    sa.Column('cycle', sa.Integer(), nullable=False),
    sa.Column('version', sa.Integer(), nullable=False),
    sa.Column('at', sa.BigInteger(), nullable=False),
    sa.Column('previous', sa.JSON(), nullable=True),
    sa.Column('current', sa.JSON(), nullable=True),
    sa.Column('reason', sa.Text(), nullable=True),
    sa.ForeignKeyConstraint(['hotel_id'], ['hotels.id'], ),
    sa.ForeignKeyConstraint(['service_request_id'], ['service_requests.id'], ),
    sa.PrimaryKeyConstraint('event_id')
    )
    op.create_index('request_events_hotel_cursor', 'service_request_events', ['hotel_id', 'event_id'], unique=False)
    op.create_table('service_request_reopens',
    sa.Column('id', sa.String(length=64), nullable=False),
    sa.Column('service_request_id', sa.String(length=64), nullable=False),
    sa.Column('hotel_id', sa.String(length=64), nullable=False),
    sa.Column('cycle', sa.Integer(), nullable=False),
    sa.Column('owner_id', sa.String(length=64), nullable=False),
    sa.Column('comment', sa.Text(), nullable=False),
    sa.Column('status', sa.String(length=16), nullable=False),
    sa.Column('version', sa.Integer(), nullable=False),
    sa.Column('created_at', sa.BigInteger(), nullable=False),
    sa.Column('decided_at', sa.BigInteger(), nullable=True),
    sa.Column('decided_by', sa.String(length=64), nullable=True),
    sa.Column('public_reason', sa.Text(), nullable=True),
    sa.ForeignKeyConstraint(['hotel_id'], ['hotels.id'], ),
    sa.ForeignKeyConstraint(['service_request_id'], ['service_requests.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('service_request_id', 'cycle', name='reopen_per_cycle')
    )


def downgrade():
    op.drop_table('service_request_reopens')
    op.drop_index('request_events_hotel_cursor', table_name='service_request_events')
    op.drop_table('service_request_events')
    op.drop_index('service_requests_owner', table_name='service_requests')
    op.drop_index('service_requests_group', table_name='service_requests')
    op.drop_index('service_requests_assignee', table_name='service_requests')
    op.drop_table('service_requests')
    op.drop_table('service_request_draft_versions')
    op.drop_table('service_request_drafts')
    op.drop_table('conversation_control')
    op.drop_table('service_request_idempotency')
    op.drop_table('complaint_groups')
