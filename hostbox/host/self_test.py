from hostbox import durable
from hostbox.host.box import Box
from hostbox.host.own import DATABASE, OPT, check_home, database_id, foreign, is_home


def passed(box: Box, version: str) -> bool:
    return result(box, version) == b"passed\n"


def result(box: Box, version: str) -> bytes:
    try:
        return (box.at(OPT) / version / "self-test").read_bytes()
    except OSError:
        return b"pending\n"


def ran_guest(box: Box) -> bool:
    # A self-test machine that is still there holds a slot and never passed.
    sql = (
        "SELECT id FROM execs WHERE exit_code = 0 AND timed_out = 0 AND NOT EXISTS ("
        "SELECT 1 FROM machines WHERE machines.id = execs.machine_id AND "
        "state <> 'deleted' AND name LIKE 'hostbox-self-test-%') LIMIT 1"
    )
    return database_id(box.at(DATABASE), sql) is not None


def save(box: Box, version: str, result: bytes) -> None:
    target = box.at(OPT) / version / "self-test"
    if not is_home(target.parent):
        raise foreign(target.parent)
    check_home(target.parent)
    durable.write(target, result)
