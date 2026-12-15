CREATE TABLE memory_embeddings (
    user_id TEXT NOT NULL, namespace TEXT NOT NULL, node_id MEM_UUID_TEXT NOT NULL,
    node_version INTEGER NOT NULL CHECK (node_version>0),
    embedding_model TEXT NOT NULL, embedding_dimension INTEGER NOT NULL,
    content_hash TEXT NOT NULL, embedding TEXT NOT NULL,
    updated_at MEM_TIMESTAMP_TEXT NOT NULL DEFAULT (now()),
    PRIMARY KEY (node_id,embedding_model,embedding_dimension),
    FOREIGN KEY (user_id,namespace,node_id) REFERENCES memory_nodes(user_id,namespace,id),
    CHECK (
        (embedding_model='qwen3.7-text-embedding-flash' AND embedding_dimension=1024)
        OR (embedding_model='BAAI/bge-small-zh-v1.5' AND embedding_dimension=512)
    ),
    CHECK (json_array_length(embedding)=embedding_dimension)
);

CREATE INDEX memory_embeddings_access ON memory_embeddings(user_id,namespace);
