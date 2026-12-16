"""Pure, bounded provider diagnostics; never return raw envelopes or prompts."""
import re


CAUSES = {
    'timeout': ('TIMEOUT', 'IntelliFiller provider request timed out'),
    'unavailable': ('DEPENDENCY_MISSING', 'IntelliFiller service is unavailable'),
    'configuration': ('CONFIGURATION_ERROR', 'IntelliFiller endpoint is not configured'),
    'malformed_response': ('DESK_FAILED', 'IntelliFiller returned an invalid response'),
    'invalid_batch': ('DESK_FAILED', 'IntelliFiller returned an invalid enrichment batch'),
    'provider_rejected': ('DESK_FAILED', 'IntelliFiller rejected the enrichment request'),
}


def redact_values(text, values):
    for value in values:
        if isinstance(value, str) and value:
            text = re.sub(re.escape(value), '[redacted]', text, flags=re.IGNORECASE)
    return text


def redact_sources(text, values):
    for value in values:
        if isinstance(value, str) and value:
            text = re.sub(r'(?<!\w)' + re.escape(value) + r'(?!\w)', '[redacted]', text, flags=re.IGNORECASE)
    return text


def safe_message(value, fallback, secrets=(), sources=()):
    text = value if isinstance(value, str) else ''
    if '<' in text or '>' in text:
        return fallback
    text = re.split(r'(?i)\b(?:prompt|source_text|request_body|payload|SentenceSource)\s*[:=]', text, maxsplit=1)[0]
    text = re.sub(r'https?://[^\s]+', '[endpoint]', text, flags=re.IGNORECASE)
    text = re.sub(r'(?i)\bauthorization\s*[:=]\s*(?:bearer\s+|basic\s+)?\S+', 'authorization=[redacted]', text)
    secret_pattern = (
        r'''(?ix)\b(api[-_\s]?key|api[-_]?token|password|token|secret)["']?\s*[:=]\s*'''
        r'''(?:"[^"]*"|'[^']*'|[^\s,;]+)'''
    )
    text = re.sub(secret_pattern, r'\1=[redacted]', text)
    text = redact_sources(redact_values(text, secrets), sources)
    text = re.sub(r'[\x00-\x1f\x7f]', ' ', text)
    return (' '.join(text.split())[:400] or fallback)


def safe_trace(value, fallback='', secrets=(), sources=()):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,96}', value):
        return fallback
    if redact_sources(redact_values(value, secrets), sources) != value:
        return fallback
    return value


def failure(kind, envelope=None, trace_id='', secrets=(), sources=()):
    code, fallback = CAUSES[kind]
    envelope = envelope if isinstance(envelope, dict) else {}
    return {'status': 'error', 'error_code': code, 'diagnostic_kind': kind,
            'message': safe_message(envelope.get('message'), fallback, secrets, sources),
            'trace_id': safe_trace(envelope.get('trace_id'), safe_trace(trace_id), secrets, sources),
            'retryable': envelope.get('retryable') is True}
