from .timeutil import iso


def write(conn, now, actor, action, entity_type, entity_id, old=None, new=None, reason=None):
    conn.execute(
        "INSERT INTO audit_log(actor,action,entity_type,entity_id,old_value,new_value,reason,at) VALUES(?,?,?,?,?,?,?,?)",
        (actor, action, entity_type, entity_id, None if old is None else str(old), None if new is None else str(new), reason, iso(now)),
    )
