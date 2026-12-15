CREATE VIRTUAL TABLE memory_fts USING fts5(node_id UNINDEXED, body);
INSERT INTO memory_fts(node_id, body)
    SELECT id, memory_terms(content) FROM memory_nodes WHERE lifecycle_status='active';

CREATE TRIGGER memory_fts_insert AFTER INSERT ON memory_nodes
WHEN NEW.lifecycle_status='active'
BEGIN
    INSERT INTO memory_fts(node_id, body) VALUES(NEW.id, memory_terms(NEW.content));
END;

CREATE TRIGGER memory_fts_update AFTER UPDATE OF content,lifecycle_status ON memory_nodes
WHEN OLD.content<>NEW.content OR OLD.lifecycle_status<>NEW.lifecycle_status
BEGIN
    DELETE FROM memory_fts WHERE node_id=OLD.id;
    INSERT INTO memory_fts(node_id, body)
        SELECT NEW.id, memory_terms(NEW.content) WHERE NEW.lifecycle_status='active';
END;

CREATE TRIGGER memory_fts_delete AFTER DELETE ON memory_nodes
BEGIN
    DELETE FROM memory_fts WHERE node_id=OLD.id;
END;
