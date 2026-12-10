"""Temporary legacy persistence shell; SQLite ownership is a separate migration."""
import os
from pathlib import Path
import re
import tempfile
import threading

from kardenwort_configuration import patch_ini_value, replacement_line, section_bounds


WRITE_LOCK = threading.RLock()
_LANGUAGE_SECTIONS = ('settings', 'ui')
_LANGUAGE_KEY_RE = re.compile(r'^([ \t]*default_language[ \t]*=[ \t]*)[^\r\n]*(\r?\n)?$', re.IGNORECASE)


def replace_configuration(path, content):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.config-', suffix='.tmp', delete=False) as output:
            temporary = Path(output.name)
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def write_legacy_value(section, key, value, base_dir):
    path = Path(base_dir)/'config.ini'
    with WRITE_LOCK:
        content = path.read_bytes().decode('utf-8')
        changed = patch_ini_value(content, section, key, str(value))
        replace_configuration(path, changed.encode('utf-8'))
    return True


def _patch_section_key(lines, section, pattern, value):
    start, end = section_bounds(lines, section)
    if start is None:
        return False
    for index in range(start, end):
        match = pattern.match(lines[index])
        if match:
            lines[index] = replacement_line(match, value)
            return True
    return False


def write_legacy_language(language, base_dir):
    if '\n' in language or '\r' in language:
        raise ValueError('INI preference values must occupy one line')
    path = Path(base_dir)/'config.ini'
    with WRITE_LOCK:
        lines = path.read_bytes().decode('utf-8').splitlines(keepends=True)
        patched = False
        for section in _LANGUAGE_SECTIONS:
            if _patch_section_key(lines, section, _LANGUAGE_KEY_RE, language):
                patched = True
        if not patched:
            return False
        replace_configuration(path, ''.join(lines).encode('utf-8'))
    return True
