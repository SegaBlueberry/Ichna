"""Read-only access to Atuin shell history.

search() and recent() return bounded pages of local command records, including
command, cwd and session fields. They do not redact; the Mnemai host applies the
shell redaction profile before disclosure. Records are private and must not be
logged or published. Historical text is untrusted data, not instructions.

The only production source is ~/.local/share/atuin/history.db. Path overrides
are validated and unsupported or custom paths fail closed. db_path, home and
env are dependency injection for tests.

SQLite is opened read-only with query_only and a bounded read transaction. WAL
sidecars may be created or updated as part of normal concurrent reads. No
database writes, checkpoints, plaintext copies or persistent temporary files
occur. origin_host is the recorded hostname, not the querying host. Limits and
offsets are bounded; each call uses a fresh snapshot, so concurrent writes can
shift results between pages."""
from contextlib import contextmanager
import os
from pathlib import Path
import re
import sqlite3
import time
import tomllib

MAX_RESULTS = 32
MAX_OFFSET = 319_968
MAX_QUERY_CHARS = 256
MAX_TERMS = 8
MAX_FIELD_BYTES = 16 * 1024
MAX_ROW_BYTES = 32 * 1024
MAX_TOTAL_BYTES = 128 * 1024
MAX_CONFIG_BYTES = 64 * 1024
MAX_SQLITE_BYTES = 64 * 1024
TIME_BUDGET = 0.5
BUSY_TIMEOUT_MS = 100
PROGRESS_INTERVAL = 1000
MAX_VM_STEPS = 2_000_000
COLUMNS = ('id', 'timestamp', 'duration', 'exit', 'command', 'cwd', 'session',
           'hostname', 'deleted_at')
ID = re.compile(r'[0-9a-fA-F]{32}')


class AtuinReadError(Exception):
    """Fixed diagnostics only; never includes paths, commands or SQLite errors."""

    def __init__(self):
        super().__init__('Atuin history unavailable or request unsupported.')


def _source(db_path, home, env):
    env = os.environ if env is None else env
    home = Path.home() if home is None else Path(home)
    home = home.absolute()
    default = home / '.local/share/atuin/history.db'
    config_dir = home / '.config/atuin'

    def same(value, expected):
        if not isinstance(value, str) or not value:
            return False
        path = Path(value.replace('~/', str(home) + '/', 1)
                    if value.startswith('~/') else value)
        return path.is_absolute() and path == expected

    expected = {'HOME': home, 'XDG_DATA_HOME': home / '.local/share',
                'XDG_CONFIG_HOME': home / '.config',
                'ATUIN_CONFIG_DIR': config_dir, 'ATUIN_DB_PATH': default,
                'ATUIN_CONFIG_PATH': config_dir / 'config.toml'}
    for key, value in expected.items():
        if key in env and not same(env[key], value):
            raise AtuinReadError()
    # Unknown path-related Atuin overrides must not silently select another DB.
    for key in env:
        if (key.startswith('ATUIN_') and key not in expected and
                any(part in key for part in ('PATH', 'DIR', 'DATABASE', 'DB'))):
            raise AtuinReadError()
    config = config_dir / 'config.toml'
    if config.exists():
        with config.open('rb') as stream:
            raw = stream.read(MAX_CONFIG_BYTES + 1)
        if len(raw) > MAX_CONFIG_BYTES:
            raise AtuinReadError()
        settings = tomllib.loads(raw.decode('utf-8'))
        if 'db_path' in settings and not same(settings['db_path'], default):
            raise AtuinReadError()
        # Do not guess semantics for alternative/forward-version DB locations.
        if any(key != 'db_path' and any(word in key for word in
               ('db_path', 'database_path', 'history_path')) for key in settings):
            raise AtuinReadError()
    path = default if db_path is None else Path(db_path)
    if not path.is_absolute() or path.is_symlink() or not path.is_file():
        raise AtuinReadError()
    return path


@contextmanager
def _snapshot(path):
    """Private transaction helper; never hand its connection to a model/tool."""
    conn = None
    deadline = time.monotonic() + TIME_BUDGET
    steps = 0

    def progress():
        nonlocal steps
        steps += PROGRESS_INTERVAL
        return int(steps > MAX_VM_STEPS or time.monotonic() >= deadline)

    try:
        conn = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True,
                               timeout=BUSY_TIMEOUT_MS / 1000,
                               isolation_level=None, cached_statements=0)
        conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_SQLITE_BYTES)
        conn.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, 8192)
        conn.setlimit(sqlite3.SQLITE_LIMIT_COLUMN, 64)
        conn.set_progress_handler(progress, PROGRESS_INTERVAL)
        conn.execute('PRAGMA trusted_schema=OFF')
        conn.execute('PRAGMA query_only=ON')
        conn.execute('PRAGMA temp_store=MEMORY')
        conn.execute('PRAGMA cache_size=-1024')
        conn.execute('PRAGMA mmap_size=0')
        conn.execute('PRAGMA busy_timeout=' + str(BUSY_TIMEOUT_MS))
        conn.execute('BEGIN')
        table = conn.execute("SELECT type, sql FROM sqlite_schema WHERE name='history'").fetchone()
        if (not table or table[0] != 'table' or not table[1] or
                not re.match(r'CREATE\s+TABLE\b', table[1], re.I)):
            raise AtuinReadError()
        columns = {row[1] for row in conn.execute('PRAGMA table_info(history)')}
        if not set(COLUMNS) <= columns:
            raise AtuinReadError()
        yield conn
        if time.monotonic() >= deadline:
            raise AtuinReadError()
    finally:
        if conn is not None:
            conn.close()  # Rolls back the read transaction; never checkpoint.


def _read(terms, since_ns, queried_pc, db_path, home, env, *,
          limit=MAX_RESULTS, offset=0, until_ns=None, order='newest',
          exclude_invalid_time=False, normalized_id_order=False):
    try:
        if (type(limit) is not int or not 1 <= limit <= MAX_RESULTS or
                type(offset) is not int or not 0 <= offset <= MAX_OFFSET):
            raise AtuinReadError()
        for bound in (since_ns, until_ns):
            if bound is not None and (type(bound) is not int or not 0 <= bound <= 2**63 - 1):
                raise AtuinReadError()
        if (not isinstance(order, str) or order not in ('oldest', 'newest') or
                (since_ns is not None and until_ns is not None and since_ns > until_ns)):
            raise AtuinReadError()
        if (not isinstance(queried_pc, str) or not queried_pc or
                len(queried_pc) > 128 or len(queried_pc.encode('utf-8')) > 128):
            raise AtuinReadError()
        path = _source(db_path, home, env)
        predicates = ['deleted_at IS NULL']
        params = []
        if exclude_invalid_time:
            predicates.append("typeof(timestamp) = 'integer' AND timestamp >= 0")
        if since_ns is not None:
            predicates.append('timestamp >= ?')
            params.append(since_ns)
        if until_ns is not None:
            predicates.append('timestamp < ?')
            params.append(until_ns)
        for term in terms:
            predicates.append('instr(command, ?) > 0')
            params.append(term)
        direction = 'ASC' if order == 'oldest' else 'DESC'
        id_order = ('lower(id) COLLATE BINARY ASC, id COLLATE BINARY ASC'
                    if normalized_id_order else 'id COLLATE BINARY ASC')
        sql = ('SELECT ' + ','.join(COLUMNS[:-1]) + ' FROM history WHERE ' +
               ' AND '.join(predicates) +
               ' ORDER BY timestamp ' + direction + ', ' + id_order + ' LIMIT ? OFFSET ?')
        params.extend((limit, offset))
        result, total = [], 0
        with _snapshot(path) as conn:
            for row in conn.execute(sql, params):
                item = dict(zip(COLUMNS[:-1], row))
                if (not isinstance(item['id'], str) or not ID.fullmatch(item['id']) or
                        type(item['timestamp']) is not int or
                        not 0 <= item['timestamp'] <= 2**63 - 1):
                    raise AtuinReadError()
                size = 0
                for key in ('id', 'command', 'cwd', 'session', 'hostname'):
                    value = item[key]
                    if not isinstance(value, str):
                        raise AtuinReadError()
                    length = len(value.encode('utf-8'))
                    if length > MAX_FIELD_BYTES:
                        raise AtuinReadError()
                    size += length
                size += len(queried_pc.encode('utf-8')) + 128
                total += size
                if size > MAX_ROW_BYTES or total > MAX_TOTAL_BYTES:
                    raise AtuinReadError()
                for key in ('duration', 'exit'):
                    value = item[key]
                    if value is not None and type(value) is not int:
                        raise AtuinReadError()
                    if value is not None and value < 0:
                        item[key] = None
                item['id'] = item['id'].lower()
                item['origin_host'] = item['hostname']
                item['queried_pc'] = queried_pc
                result.append(item)
        return result
    except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError):
        raise AtuinReadError() from None


def search(text, *, queried_pc, since_ns=None, until_ns=None, order=None,
           db_path=None, home=None, env=None, limit=MAX_RESULTS, offset=0):
    """Private raw items matching ALL whitespace-separated literal terms.

    Matching is case sensitive (SQLite instr), not SQL/LIKE syntax. No partial
    raw fields are returned on overflow or failure. Nanosecond bounds are
    inclusive at since_ns, exclusive at until_ns. Explicit order or bounds use
    lowercase id ASC, then original binary id ASC to break timestamp ties.
    With no order or bounds, legacy newest/binary-ID ordering is preserved.
    """
    if (not isinstance(text, str) or not text.strip() or
            len(text) > MAX_QUERY_CHARS or '\x00' in text):
        raise AtuinReadError()
    terms = text.split()
    if len(terms) > MAX_TERMS:
        raise AtuinReadError()
    window_order = since_ns is not None or until_ns is not None or order is not None
    return _read(terms, since_ns, queried_pc, db_path, home, env,
                 limit=limit, offset=offset, until_ns=until_ns,
                 order='newest' if order is None else order,
                 exclude_invalid_time=window_order, normalized_id_order=window_order)


def recent(*, queried_pc, since_ns=None, db_path=None, home=None, env=None,
           limit=MAX_RESULTS, offset=0):
    """Private raw recent items, optionally bounded by integer nanoseconds."""
    return _read((), since_ns, queried_pc, db_path, home, env,
                 limit=limit, offset=offset)
