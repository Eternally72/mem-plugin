"""Session evidence indexes and local, version-bound decisions. No inferred backfill."""

from alembic import op

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
CREATE TABLE memory_session_cards (
    node_id UUID PRIMARY KEY NOT NULL REFERENCES memory_nodes(id) ON DELETE CASCADE,
    version INTEGER NOT NULL CHECK (version > 0),
    session_id TEXT NOT NULL,
    origin TEXT NOT NULL CHECK (origin IN ('note','user','declared')),
    signal TEXT NOT NULL DEFAULT ''
)
""")
    op.execute("""
CREATE INDEX memory_cards_session ON memory_session_cards(session_id,node_id)
""")
    op.execute("""
CREATE INDEX memory_cards_signals ON memory_session_cards(node_id) WHERE signal<>''
""")
    op.execute("""
CREATE TABLE memory_card_entities (
    node_id UUID NOT NULL REFERENCES memory_session_cards(node_id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('project','person','place','organization','work')),
    name TEXT NOT NULL,
    PRIMARY KEY (node_id,kind,name)
)
""")
    op.execute("""
CREATE INDEX memory_card_names ON memory_card_entities(name,kind,node_id)
""")
    op.execute("""
CREATE TABLE memory_profile_reviews (
    user_id TEXT NOT NULL, namespace TEXT NOT NULL, agent_id TEXT NOT NULL,
    claim TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN ('confirmed','rejected')),
    evidence TEXT NOT NULL,
    PRIMARY KEY (user_id,namespace,agent_id,claim)
)
""")


def downgrade():
    op.drop_table("memory_profile_reviews")
    op.drop_table("memory_card_entities")
    op.drop_table("memory_session_cards")
