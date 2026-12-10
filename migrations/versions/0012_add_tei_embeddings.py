"""Preserve Qwen vectors and add a cosine-indexed BGE space."""

from alembic import op

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        ALTER TABLE memory_embeddings
            DROP CONSTRAINT memory_embeddings_pkey,
            DROP CONSTRAINT memory_embeddings_embedding_model_check,
            DROP CONSTRAINT memory_embeddings_embedding_dimension_check,
            ALTER COLUMN embedding DROP NOT NULL,
            ADD COLUMN embedding_512 vector(512),
            ADD PRIMARY KEY (node_id, embedding_model, embedding_dimension),
            ADD CONSTRAINT memory_embeddings_space CHECK (
                (embedding_model='qwen3.7-text-embedding-flash' AND embedding_dimension=1024
                 AND embedding IS NOT NULL AND embedding_512 IS NULL)
                OR
                (embedding_model='BAAI/bge-small-zh-v1.5' AND embedding_dimension=512
                 AND embedding IS NULL AND embedding_512 IS NOT NULL)
            )
    """)
    op.execute("""
        CREATE INDEX memory_embeddings_bge_cosine ON memory_embeddings
        USING hnsw (embedding_512 vector_cosine_ops)
    """)


def downgrade():
    raise RuntimeError("Removing the BGE vector space requires a reviewed rebuild plan")
