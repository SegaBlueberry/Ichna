"""Deterministic, best-effort redaction for local recall output.

This is not a security boundary: positional secrets, path components, encoding
tricks and new credential formats cannot be identified reliably. Call before
sending data to a model or report, and never execute returned text. Ambiguous
syntax, control characters, oversized input and malformed fields become
``[withheld]``.

Assignment values and recognized credential flag values are hidden. URL
userinfo, queries and fragments are hidden. Cwd metadata keeps its path structure
except home usernames and recognizable secret components; host metadata accepts
valid hostnames or IP literals. Callers decide whether to include metadata at
all."""

import ipaddress
import re
import shlex
import unicodedata
from urllib.parse import urlsplit


MAX_INPUT = 8192  # UTF-8 bytes as well as characters
MAX_OUTPUT = 8192
MAX_TOKENS = 256
MAX_METADATA = 1024
REDACTED = '[redacted]'
WITHHELD = '[withheld]'

# Common public token prefixes, not an exhaustive secret detector.
_KNOWN = re.compile(
    r'(?i)(?:github_pat_[a-z0-9_]+|gh[pousr]_[a-z0-9]+'
    r'|glpat-[a-z0-9_-]+|sk-(?:proj-|test-|live-)?[a-z0-9_-]+'
    r'|xox[baprs]-[a-z0-9-]+|(?:akia|asia)[a-z0-9]{16}'
    r'|npm_[a-z0-9]+|pypi-[a-z0-9_-]+|hf_[a-z0-9]+'
    r'|aiza[a-z0-9_-]{10,})'
)
_ASSIGNMENT = re.compile(r'^([a-zA-Z_][a-zA-Z0-9_.-]*|--?[a-zA-Z0-9][a-zA-Z0-9_.-]*)=(.*)$', re.DOTALL)
_FLAG = re.compile(r'^--?[a-zA-Z0-9][a-zA-Z0-9_.-]*$')
_SECRET_PART = re.compile(r'(?:^|[-_.])(?:pass(?:word|wd|phrase)?|token|secret|key|apikey|credential|auth)(?:$|[-_.])', re.I)
_FIELD = re.compile(r'^([a-zA-Z_][a-zA-Z0-9_.-]*):(.*)$', re.DOTALL)
_AUTH = re.compile(r'^authorization\s*:\s*(.*)$', re.I)
_SCHEME = re.compile(r'^[a-zA-Z][a-zA-Z0-9+.-]*://')
_HOST = re.compile(r'^[a-zA-Z0-9](?:[a-zA-Z0-9.-]*[a-zA-Z0-9])?$')
_OPERATORS = frozenset('();<>|&')
_SHELLS = frozenset(('sh', 'bash', 'dash', 'zsh', 'ksh', 'fish', 'csh', 'tcsh', 'ash'))


def _valid_text(value, limit):
    if type(value) is not str or not value or len(value) > limit:
        return False
    try:
        if len(value.encode('utf-8')) > limit:
            return False
    except UnicodeError:
        return False
    # Includes C0/C1, escapes, bidi controls, zero-width format controls,
    # Unicode line separators and unpaired surrogates.
    return not any(unicodedata.category(c) in ('Cc', 'Cf', 'Cs', 'Zl', 'Zp') for c in value)


def _mask_known(value):
    return _KNOWN.sub(REDACTED, value)


def _valid_host(host):
    if not host or len(host) > 253 or not host.isascii():
        return False
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    if not _HOST.fullmatch(host):
        return False
    return all(0 < len(label) <= 63 and not label.startswith('-') and not label.endswith('-')
               for label in host.split('.'))


def _url(token):
    """Return a sanitized absolute URL, or None for an ambiguous URL."""
    try:
        parts = urlsplit(token)
        if not parts.netloc or not parts.hostname or not _valid_host(parts.hostname):
            return None
        # Accessing port validates it. Retain the original bracket/port spelling.
        parts.port
        authority = parts.netloc.rsplit('@', 1)[-1]
        if '@' in parts.netloc:
            authority = REDACTED + '@' + authority
        if ('?' in token and not parts.query) or ('#' in token and not parts.fragment):
            return None
        result = parts.scheme + '://' + authority + parts.path
        if '?' in token:
            result += '?' + REDACTED
        if '#' in token:
            result += '#' + REDACTED
        return _mask_known(result)
    except ValueError:
        return None


def redact_command(text):
    """Return bounded sanitized presentation text, or the fixed WITHHELD marker.

    This intentionally does not interpret shell syntax. Operators, substitutions,
    heredocs, multiline content, empty fields and opaque command strings are
    withheld. Quoting in the result is for presentation only, not execution.
    """
    if not _valid_text(text, MAX_INPUT) or not text.strip():
        return WITHHELD
    if '$' in text or '`' in text or re.search(r'-----\s*(?:BEGIN|END)\b', text, re.I):
        return WITHHELD
    try:
        lexer = shlex.shlex(text, posix=True, punctuation_chars='();<>|&')
        lexer.whitespace_split = True
        lexer.commenters = ''
        tokens = list(lexer)
    except (ValueError, UnicodeError):
        return WITHHELD
    if not tokens or len(tokens) > MAX_TOKENS or any(not token for token in tokens):
        return WITHHELD
    # Any shell operator parsed outside quotes has semantics we do not model.
    if any(all(c in _OPERATORS for c in token) for token in tokens):
        return WITHHELD
    # Nested shell programs are not ordinary arguments, even if they fit in one token.
    # Fish/csh set exported variables with separate name and value arguments.
    if any(token.rsplit('/', 1)[-1].lower() in _SHELLS or
           token.lower() in ('eval', 'source', 'set', 'setenv') for token in tokens):
        return WITHHELD
    if tokens[0] == 'export' and any(not _ASSIGNMENT.fullmatch(t) for t in tokens[1:]):
        return WITHHELD
    # Do not echo shell comments as if they were command arguments.
    if any('#' in token and not _SCHEME.match(token) and
           not _ASSIGNMENT.fullmatch(token) for token in tokens):
        return WITHHELD

    result = []
    i = 0
    while i < len(tokens):
        token = tokens[i]
        auth = _AUTH.fullmatch(token)
        if token.lower() == 'authorization':
            return WITHHELD
        if auth:
            value = auth.group(1).strip()
            if not value:
                if i + 1 >= len(tokens) or not tokens[i + 1] or tokens[i + 1].startswith('-'):
                    return WITHHELD
                i += 1
                value = tokens[i]
            # Bearer / Basic can be either in the same token or the next token.
            if value.lower() in ('bearer', 'basic'):
                if i + 1 >= len(tokens) or not tokens[i + 1] or tokens[i + 1].startswith('-'):
                    return WITHHELD
                i += 1
            result.append('Authorization: ' + REDACTED)
        elif token.lower() in ('bearer', 'basic'):
            if i + 1 >= len(tokens) or not tokens[i + 1] or tokens[i + 1].startswith('-'):
                return WITHHELD
            i += 1
            result.extend((token, REDACTED))
        elif _SCHEME.match(token):
            sanitized = _url(token)
            if sanitized is None:
                return WITHHELD
            result.append(sanitized)
        else:
            assignment = _ASSIGNMENT.fullmatch(token)
            if assignment:
                name, value = assignment.groups()
                if not value:
                    return WITHHELD
                result.append(_mask_known(name) + '=' + REDACTED)
            elif _FLAG.fullmatch(token) and (token in ('-u', '--user') or
                                             _SECRET_PART.search(token.lstrip('-'))):
                if (i + 1 >= len(tokens) or not tokens[i + 1] or
                        tokens[i + 1].startswith('-') or tokens[i + 1] == '='):
                    return WITHHELD
                i += 1
                result.extend((_mask_known(token), REDACTED))
            elif _FIELD.fullmatch(token):
                name, value = _FIELD.fullmatch(token).groups()
                if not value:
                    if i + 1 >= len(tokens) or not tokens[i + 1] or tokens[i + 1].startswith('-'):
                        return WITHHELD
                    i += 1
                result.append(_mask_known(name) + ':' + REDACTED)
            else:
                # Opaque fields and compound arguments can contain syntax or
                # assignments whose boundaries shlex cannot establish.
                if (any(c.isspace() for c in token) or '://' in token or
                        any(c in token for c in '={}')):
                    return WITHHELD
                result.append(_mask_known(token))
        i += 1
    # shlex.join makes field boundaries visible without claiming executable safety.
    output = shlex.join(result)
    return output if len(output.encode('utf-8')) <= MAX_OUTPUT else WITHHELD


def redact_metadata(cwd, host):
    """Return bounded {'cwd', 'host'} strings; invalid fields are withheld.

    Cwd must be an absolute POSIX path or ~/ path. Home usernames are removed,
    assignment and known-token components hidden; other components remain.
    Host must be a plain DNS name or IP address without userinfo or port.
    """
    safe_cwd = WITHHELD
    if _valid_text(cwd, MAX_METADATA) and (cwd.startswith('/') or cwd.startswith('~/')):
        if all(not c.isspace() and c not in '\\$`?\"\'<>|&;#' for c in cwd):
            pieces = cwd.split('/')
            if all(part not in ('.', '..') for part in pieces) and all(pieces[1:]):
                if len(pieces) >= 3 and pieces[0] == '' and pieces[1] in ('home', 'Users'):
                    pieces = ['~'] + pieces[3:]
                pieces = [REDACTED if '=' in part else _mask_known(part) for part in pieces]
                safe_cwd = '/'.join(pieces)
            elif cwd == '/':
                safe_cwd = '/'
    safe_host = WITHHELD
    if _valid_text(host, MAX_METADATA) and _valid_host(host):
        safe_host = _mask_known(host)
    if len(safe_cwd.encode('utf-8')) > MAX_METADATA:
        safe_cwd = WITHHELD
    if len(safe_host.encode('utf-8')) > MAX_METADATA:
        safe_host = WITHHELD
    return {'cwd': safe_cwd, 'host': safe_host}
