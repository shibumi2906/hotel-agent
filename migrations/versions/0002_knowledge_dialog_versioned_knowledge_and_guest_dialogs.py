"""Create versioned knowledge and guest dialogs."""

from alembic import op
import sqlalchemy as sa


revision = '0002_knowledge_dialog'
down_revision = '0001_stage01'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('conversations',
        sa.Column('id', sa.String(length=64), nullable=False),
        sa.Column('hotel_id', sa.String(length=64), nullable=False),
        sa.Column('owner_kind', sa.String(length=10), nullable=False),
        sa.Column('owner_id', sa.String(length=64), nullable=False),
        sa.Column('next_turn', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.BigInteger(), nullable=False),
        sa.ForeignKeyConstraint(['hotel_id'], ['hotels.id'], ),
        sa.PrimaryKeyConstraint('id')
    )
    op.create_table('knowledge_documents',
        sa.Column('id', sa.String(length=64), nullable=False),
        sa.Column('hotel_id', sa.String(length=64), nullable=False),
        sa.Column('source_key', sa.String(length=96), nullable=False),
        sa.Column('language', sa.String(length=2), nullable=False),
        sa.Column('next_version', sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(['hotel_id'], ['hotels.id'], ),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('hotel_id', 'source_key', 'language', name='knowledge_document_identity')
    )
    op.create_table('visitor_sessions',
        sa.Column('token_digest', sa.String(length=64), nullable=False),
        sa.Column('hotel_id', sa.String(length=64), nullable=False),
        sa.Column('csrf_token', sa.String(length=64), nullable=False),
        sa.Column('expires_at', sa.BigInteger(), nullable=False),
        sa.ForeignKeyConstraint(['hotel_id'], ['hotels.id'], ),
        sa.PrimaryKeyConstraint('token_digest')
    )
    op.create_table('conversation_turns',
        sa.Column('conversation_id', sa.String(length=64), nullable=False),
        sa.Column('position', sa.Integer(), nullable=False),
        sa.Column('question', sa.Text(), nullable=False),
        sa.Column('result', sa.Text(), nullable=False),
        sa.Column('trace_json', sa.Text(), nullable=False),
        sa.Column('created_at', sa.BigInteger(), nullable=False),
        sa.ForeignKeyConstraint(['conversation_id'], ['conversations.id'], ),
        sa.PrimaryKeyConstraint('conversation_id', 'position')
    )
    op.create_table('knowledge_versions',
        sa.Column('id', sa.String(length=64), nullable=False),
        sa.Column('document_id', sa.String(length=64), nullable=False),
        sa.Column('version', sa.Integer(), nullable=False),
        sa.Column('kind', sa.String(length=20), nullable=False),
        sa.Column('visibility', sa.String(length=10), nullable=False),
        sa.Column('owner_id', sa.String(length=64), nullable=False),
        sa.Column('valid_from', sa.Date(), nullable=False),
        sa.Column('valid_until', sa.Date(), nullable=True),
        sa.Column('status', sa.String(length=10), nullable=False),
        sa.CheckConstraint("status IN ('preview','published','withdrawn')", name='knowledge_version_status'),
        sa.ForeignKeyConstraint(['document_id'], ['knowledge_documents.id'], ),
        sa.ForeignKeyConstraint(['owner_id'], ['users.id'], ),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('document_id', 'version', name='knowledge_version_number')
    )
    op.create_table('knowledge_chunks',
        sa.Column('id', sa.String(length=64), nullable=False),
        sa.Column('version_id', sa.String(length=64), nullable=False),
        sa.Column('position', sa.Integer(), nullable=False),
        sa.Column('heading', sa.Text(), nullable=False),
        sa.Column('question_key', sa.Text(), nullable=True),
        sa.Column('body', sa.Text(), nullable=False),
        sa.ForeignKeyConstraint(['version_id'], ['knowledge_versions.id'], ),
        sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_knowledge_chunks_version_id'), 'knowledge_chunks', ['version_id'], unique=False)
    if op.get_bind().dialect.name == "postgresql":
        op.execute(
            "CREATE INDEX ix_knowledge_chunks_search ON knowledge_chunks "
            "USING gin (to_tsvector('simple', heading || ' ' || body))"
        )


def downgrade():
    op.drop_index(op.f('ix_knowledge_chunks_version_id'), table_name='knowledge_chunks')
    op.drop_table('knowledge_chunks')
    op.drop_table('knowledge_versions')
    op.drop_table('conversation_turns')
    op.drop_table('visitor_sessions')
    op.drop_table('knowledge_documents')
    op.drop_table('conversations')

