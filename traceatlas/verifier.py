"""Deterministic grounding verifier and offline auditor for LLM-extracted spans."""
from __future__ import annotations

import re
from urllib.parse import urlsplit

from .entity import clean_domain, normalize_company_name, strip_legal_suffix
from .models import canonical, digest

EXTRACTION_METHOD = 'llm_verified_span_v1'
MIN_QUOTE_LEN = 12

ALLOWED_FIELDS = {
    'legal_name',
    'website_identity',
    'company_description',
    'products_services',
    'founded_at',
    'headquarters',
    'industry',
    'identifiers',
    'leadership',
    'locations',
    'financials',
    'funding',
    'investors',
    'employee_estimate',
    'news',
    'legal_cases',
    'parent_company',
    'subsidiaries',
    'social_pages',
    'jobs',
}

_STOPWORDS = {
    'the', 'and', 'for', 'with', 'that', 'this', 'from', 'into', 'over', 'under',
    'more', 'than', 'also', 'such', 'their', 'they', 'them', 'have', 'has', 'had',
    'are', 'was', 'were', 'been', 'being', 'will', 'would', 'about', 'which',
    'while', 'where', 'when', 'whose', 'other', 'some', 'many', 'most', 'only',
    'company', 'companies', 'provides', 'provide', 'offers', 'offer', 'based',
    'including', 'across', 'through', 'global', 'leading', 'solutions', 'platform',
    'services', 'service', 'products', 'product', 'known', 'serving', 'helps',
    'founded', 'headquartered', 'located', 'operates', 'operating', 'currently',
    'approx', 'approximately', 'around', 'nearly', 'about', 'estimate', 'estimated',
}

_QUOTE_TRANSLATE = str.maketrans({
    '\u2018': "'", '\u2019': "'", '\u201c': '"', '\u201d': '"',
    '\u2013': '-', '\u2014': '-', '\u00a0': ' ',
})

_SCALE_WORDS = {
    'thousand': 1_000,
    'k': 1_000,
    'million': 1_000_000,
    'mn': 1_000_000,
    'm': 1_000_000,
    'billion': 1_000_000_000,
    'bn': 1_000_000_000,
    'b': 1_000_000_000,
    'trillion': 1_000_000_000_000,
    'tn': 1_000_000_000_000,
    't': 1_000_000_000_000,
}


def _match_tokens_span(text: str, document_text: str) -> tuple[int, int] | None:
    cleaned = re.sub(r'[\u200b\u00ad\ufeff]+', '', text.translate(_QUOTE_TRANSLATE))
    tokens = cleaned.split()
    if not tokens:
        return None
    # Tolerate arbitrary whitespace, invisible chars, and curly vs straight quotes/dashes.
    def token_regex(tok: str) -> str:
        parts = []
        for ch in tok:
            if ch == "'":
                parts.append("['\u2018\u2019]")
            elif ch == '"':
                parts.append('["\u201c\u201d]')
            elif ch == '-':
                parts.append('[-\u2013\u2014]')
            else:
                parts.append(re.escape(ch))
        return r'[\u200b\u00ad\ufeff]*'.join(parts)

    pattern = r'(?:[\s\u200b\u00ad\ufeff]+)'.join(token_regex(t) for t in tokens)
    try:
        match = re.search(pattern, document_text)
        if match and match.end() - match.start() >= MIN_QUOTE_LEN:
            return match.start(), match.end()
        match = re.search(pattern, document_text, re.I)
        if match and match.end() - match.start() >= MIN_QUOTE_LEN:
            return match.start(), match.end()
    except re.error:
        return None
    return None


def anchor_quote(quote: str, document_text: str) -> tuple[int, int] | None:
    """Locate `quote` inside `document_text`, returning exact `[start, end]` offsets."""
    if not isinstance(quote, str) or not isinstance(document_text, str):
        return None
    stripped = quote.strip()
    if len(stripped) < MIN_QUOTE_LEN:
        return None

    # 1. Exact substring match.
    idx = document_text.find(quote)
    if idx >= 0:
        return idx, idx + len(quote)
    idx = document_text.find(stripped)
    if idx >= 0:
        return idx, idx + len(stripped)

    # 2. Whitespace/punctuation/zero-width-normalized match preserving original offsets.
    span = _match_tokens_span(stripped, document_text)
    if span is not None:
        return span

    # 3. If the quote contains an ellipsis, anchor the longest contiguous segment (>= 16 chars).
    if '...' in stripped or '\u2026' in stripped:
        segments = sorted(
            (seg.strip() for seg in re.split(r'\.\.\.|\u2026', stripped) if len(seg.strip()) >= 16),
            key=len,
            reverse=True,
        )
        for seg in segments:
            idx = document_text.find(seg)
            if idx >= 0:
                return idx, idx + len(seg)
            span = _match_tokens_span(seg, document_text)
            if span is not None:
                return span
    return None


def _host_matches_domain(source_url: str, domain: str | None) -> bool:
    if not domain:
        return False
    target = clean_domain(domain)
    if not target:
        return False
    try:
        host = (urlsplit(source_url).hostname or '').lower().rstrip('.')
    except ValueError:
        return False
    if host.startswith('www.'):
        host = host[4:]
    return host == target or host.endswith('.' + target)


def check_entity_attribution(
    document_text: str,
    source_url: str,
    entity_name: str | None,
    domain: str | None = None,
) -> bool:
    """Confirm the source belongs to the target company or explicitly names it."""
    if _host_matches_domain(source_url, domain):
        return True
    if not entity_name:
        return False
    doc_norm = normalize_company_name(document_text)
    if not doc_norm:
        return False
    full = normalize_company_name(entity_name)
    core = strip_legal_suffix(entity_name)
    for candidate in (full, core):
        if len(candidate) >= 2 and re.search(r'(?<!\w)' + re.escape(candidate) + r'(?!\w)', doc_norm):
            return True
    return False


def _extract_scaled_numbers(text: str) -> list[float]:
    values: list[float] = []
    # Match numbers optionally followed by scale words (e.g. "1.5 billion", "$50M", "1,200").
    for match in re.finditer(r'(?<![\w])(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)\s*(thousand|million|billion|trillion|mn|bn|tn|[kmbt])?(?![a-z])', text, re.I):
        num_str = match.group(1).replace(',', '')
        suffix = (match.group(2) or '').casefold()
        try:
            num = float(num_str)
        except ValueError:
            continue
        if suffix in _SCALE_WORDS:
            values.append(num * _SCALE_WORDS[suffix])
        values.append(num)
    return values


def _number_in_quote(target: float | int, quote: str) -> bool:
    if isinstance(target, bool):
        return False
    val = float(target)
    raw_int = str(int(round(val)))
    if raw_int in re.sub(r'[,\s]', '', quote):
        return True
    quote_nums = _extract_scaled_numbers(quote)
    for qn in quote_nums:
        if val == 0 and qn == 0:
            return True
        if val != 0 and abs(qn - val) / max(abs(val), 1.0) <= 0.02:
            return True
    return False


def _tokens_match(text: str, quote_norm: str, min_ratio: float = 0.5, min_len: int = 4) -> bool:
    words = [w for w in re.findall(r'\w+', text.casefold()) if len(w) >= min_len and w not in _STOPWORDS]
    if not words:
        return True
    hits = sum(1 for w in words if w in quote_norm)
    return (hits / len(words)) >= min_ratio


def _all_years_in_quote(value_text: str, quote: str) -> bool:
    years = re.findall(r'\b(?:1[89]\d{2}|20\d{2})\b', value_text)
    return all(year in quote for year in years)


def _check_value_grounded(field: str, value, quote: str, source_url: str = '', html_body: bytes | None = None) -> tuple[bool, str | None]:
    if value is None or value == '' or value == [] or value == {}:
        return False, 'empty_value'
    quote_norm = normalize_company_name(quote)

    if field == 'website_identity':
        from .web import normalize_url

        if not isinstance(value, str):
            return False, 'website_url_not_grounded'
        try:
            normalize_url(value)
        except ValueError:
            return False, 'website_url_not_grounded'
        val_dom = clean_domain(value)
        src_dom = clean_domain(source_url) if source_url else None
        if not val_dom:
            return False, 'website_url_not_grounded'
        if src_dom and (val_dom == src_dom or val_dom.endswith('.' + src_dom) or src_dom.endswith('.' + val_dom)):
            return True, None
        if val_dom in quote.casefold():
            return True, None
        return False, 'website_url_not_grounded'

    if field == 'social_pages':
        from urllib.parse import urljoin
        from .web import Document, normalize_social_url

        if not isinstance(value, str):
            return False, 'social_url_not_grounded'
        try:
            norm_social = normalize_social_url(value)
        except ValueError:
            return False, 'social_url_not_grounded'
        quote_cf = quote.casefold()
        path_tail = urlsplit(norm_social).path.rstrip('/').rsplit('/', 1)[-1].casefold()
        if norm_social.casefold() in quote_cf or (len(path_tail) >= 3 and path_tail in quote_cf):
            return True, None
        if html_body is not None:
            for href in Document(html_body).links:
                try:
                    if normalize_social_url(urljoin(source_url, href)) == norm_social:
                        return True, None
                except ValueError:
                    continue
        return False, 'social_url_not_grounded'

    if field == 'founded_at':
        text = str(value)
        years = re.findall(r'\b(?:1[6-9]\d{2}|20\d{2})\b', text)
        if not years:
            return False, 'founded_at_missing_year'
        if not all(y in quote for y in years):
            return False, 'founded_year_not_in_quote'
        return True, None

    if field == 'employee_estimate':
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return (True, None) if _number_in_quote(value, quote) else (False, 'employee_number_not_in_quote')
        if isinstance(value, dict):
            count = value.get('count', value.get('value'))
            if isinstance(count, (int, float)) and not isinstance(count, bool):
                return (True, None) if _number_in_quote(count, quote) else (False, 'employee_number_not_in_quote')
            if isinstance(value.get('text'), str):
                return _check_value_grounded('company_description', value['text'], quote)
        text = str(value)
        nums = _extract_scaled_numbers(text)
        if not nums:
            return False, 'employee_estimate_missing_number'
        if any(_number_in_quote(n, quote) for n in nums):
            return True, None
        return False, 'employee_number_not_in_quote'

    if field == 'leadership':
        if isinstance(value, dict):
            name = value.get('name')
            if not isinstance(name, str) or len(name.strip()) < 3:
                return False, 'leadership_missing_name'
            name_tokens = [t for t in normalize_company_name(name).split() if len(t) >= 2]
            if not name_tokens or not all(re.search(r'(?<!\w)' + re.escape(t) + r'(?!\w)', quote_norm) for t in name_tokens):
                return False, 'leader_name_not_in_quote'
            role = value.get('role')
            if isinstance(role, str) and role.strip():
                role_norm = normalize_company_name(role)
                # Accept standard abbreviations (CEO/CFO/CTO/COO) or token overlap.
                abbrevs = {
                    'ceo': ('ceo', 'chief executive', 'managing director'),
                    'cfo': ('cfo', 'chief financial'),
                    'cto': ('cto', 'chief technology'),
                    'coo': ('coo', 'chief operating'),
                    'chair': ('chair', 'chairman', 'chairwoman', 'chairperson'),
                    'founder': ('founder', 'cofounder', 'co founder', 'founded', 'co founded', 'established'),
                }
                role_ok = role_norm in quote_norm
                if not role_ok:
                    for alts in abbrevs.values():
                        if any(a in role_norm for a in alts) and any(a in quote_norm for a in alts):
                            role_ok = True
                            break
                if not role_ok and not _tokens_match(role, quote_norm, min_ratio=0.5, min_len=3):
                    return False, 'leader_role_not_in_quote'
            return True, None
        return False, 'leadership_must_be_object'

    if field == 'financials':
        if isinstance(value, dict):
            amount = value.get('amount')
            if isinstance(amount, (int, float)) and not isinstance(amount, bool):
                if not _number_in_quote(amount, quote):
                    return False, 'financial_amount_not_in_quote'
                period = str(value.get('period_end') or value.get('period') or '')
                if period and not _all_years_in_quote(period, quote):
                    return False, 'financial_period_not_in_quote'
                return True, None
            if isinstance(value.get('text'), str):
                return _check_value_grounded('company_description', value['text'], quote)
        return False, 'financials_missing_numeric_amount'

    if field == 'funding':
        if isinstance(value, dict):
            checked = False
            amount = value.get('amount')
            if isinstance(amount, (int, float)) and not isinstance(amount, bool):
                if not _number_in_quote(amount, quote):
                    return False, 'funding_amount_not_in_quote'
                checked = True
            elif isinstance(amount, str) and amount.strip():
                nums = _extract_scaled_numbers(amount)
                if nums and not any(_number_in_quote(n, quote) for n in nums):
                    return False, 'funding_amount_not_in_quote'
                checked = True
            rnd = value.get('round')
            if isinstance(rnd, str) and rnd.strip():
                if normalize_company_name(rnd) not in quote_norm:
                    return False, 'funding_round_not_in_quote'
                checked = True
            date_str = str(value.get('date') or '')
            if date_str and not _all_years_in_quote(date_str, quote):
                return False, 'funding_date_not_in_quote'
            return (True, None) if checked else (False, 'funding_missing_amount_or_round')
        return _check_value_grounded('company_description', str(value), quote)

    if field == 'investors':
        items = value if isinstance(value, list) else [value]
        if not items:
            return False, 'investors_empty'
        for item in items:
            name = item.get('name') if isinstance(item, dict) else item
            if not isinstance(name, str) or len(name.strip()) < 2:
                return False, 'investor_missing_name'
            if normalize_company_name(name) not in quote_norm:
                return False, 'investor_not_in_quote'
        return True, None

    if field == 'identifiers':
        if isinstance(value, dict):
            compact_quote = re.sub(r'[\s\-_.:/]+', '', quote.casefold())
            found_any = False
            for val in value.values():
                if val in (None, ''):
                    continue
                compact_val = re.sub(r'[\s\-_.:/]+', '', str(val).casefold())
                if len(compact_val) < 2 or compact_val not in compact_quote:
                    return False, 'identifier_value_not_in_quote'
                found_any = True
            return (True, None) if found_any else (False, 'identifiers_empty')
        compact_quote = re.sub(r'[\s\-_.:/]+', '', quote.casefold())
        compact_val = re.sub(r'[\s\-_.:/]+', '', str(value).casefold())
        return (True, None) if compact_val and compact_val in compact_quote else (False, 'identifier_value_not_in_quote')

    if field in ('legal_name', 'parent_company', 'subsidiaries'):
        names = value if isinstance(value, list) else [value]
        for entry in names:
            label = entry.get('name') if isinstance(entry, dict) else entry
            if not isinstance(label, str) or not label.strip():
                return False, 'entity_name_empty'
            core = strip_legal_suffix(label)
            if not core or not re.search(r'(?<!\w)' + re.escape(core) + r'(?!\w)', quote_norm):
                return False, 'entity_name_not_in_quote'
        return True, None

    if field == 'headquarters':
        text = (
            ', '.join(str(v) for v in value.values() if v)
            if isinstance(value, dict)
            else str(value)
        )
        if not text.strip():
            return False, 'headquarters_empty'
        tokens = [t for t in normalize_company_name(text).split() if len(t) >= 2 and t not in _STOPWORDS]
        if not tokens or not any(re.search(r'(?<!\w)' + re.escape(t) + r'(?!\w)', quote_norm) for t in tokens):
            return False, 'headquarters_not_in_quote'
        return True, None

    if field in ('news', 'legal_cases'):
        if isinstance(value, dict):
            headline = str(value.get('headline') or value.get('reported_text') or value.get('title') or '')
            date_str = str(value.get('datePublished') or value.get('published_at') or value.get('date') or '')
            if date_str and not _all_years_in_quote(date_str, quote):
                return False, 'event_date_not_in_quote'
            if headline and not _tokens_match(headline, quote_norm, min_ratio=0.5, min_len=4):
                return False, 'event_text_not_in_quote'
            return (True, None) if (headline or date_str) else (False, 'event_missing_content')
        return _check_value_grounded('company_description', str(value), quote)

    if field == 'locations':
        text = (
            ' '.join(str(v) for v in value.values() if v)
            if isinstance(value, dict)
            else str(value)
        )
        return (True, None) if _tokens_match(text, quote_norm, min_ratio=0.5, min_len=3) else (False, 'location_not_in_quote')

    # Default prose/list fields: company_description, products_services, industry, etc.
    if isinstance(value, list):
        text = ' '.join(str(v) for v in value if v)
    elif isinstance(value, dict):
        text = ' '.join(str(v) for v in value.values() if v)
    else:
        text = str(value)
    if not _all_years_in_quote(text, quote):
        return False, 'year_in_value_not_in_quote'
    # Any multi-digit number (>10) in value should appear in quote.
    for num in _extract_scaled_numbers(text):
        if num >= 10 and not _number_in_quote(num, quote):
            return False, 'number_in_value_not_in_quote'
    if not _tokens_match(text, quote_norm, min_ratio=0.4, min_len=4):
        return False, 'value_not_supported_by_quote'
    return True, None


def _build_subject(field: str, value, source_url: str) -> str:
    if field == 'leadership' and isinstance(value, dict) and value.get('name'):
        return f'leadership:{normalize_company_name(value["name"])}:{normalize_company_name(value.get("role", ""))}'
    if field == 'financials' and isinstance(value, dict):
        metric = value.get('metric', 'metric')
        period = value.get('period_end', value.get('period', 'unknown'))
        return f'financials:{period}:{metric}'
    if field == 'funding' and isinstance(value, dict):
        rnd = normalize_company_name(str(value.get('round', 'round')))
        dt = str(value.get('date', 'unknown'))
        return f'funding:{rnd}:{dt}'
    if field == 'news' and isinstance(value, dict) and value.get('headline'):
        return f'news:{source_url}:{normalize_company_name(value["headline"])[:60]}'
    if field in ('company_description', 'website_identity', 'founded_at', 'headquarters', 'employee_estimate', 'parent_company'):
        return field
    return f'{field}:{digest(canonical(value).encode())[:16]}'


def verify_extracted_claim(
    candidate: dict,
    document_text: str,
    source_url: str,
    evidence_id: str,
    entity_name: str | None,
    domain: str | None,
    entity_id: str,
    source_class: str,
    model: str,
    page_number: int | None = None,
    html_body: bytes | None = None,
) -> tuple[dict | None, str | None]:
    """Verify an LLM-proposed claim against exact archived document text."""
    if not isinstance(candidate, dict):
        return None, 'invalid_candidate_object'
    field = candidate.get('field')
    if not isinstance(field, str) or field not in ALLOWED_FIELDS:
        return None, 'unsupported_field'
    value = candidate.get('value')
    quote = candidate.get('evidence_quote')
    if not isinstance(quote, str) or len(quote.strip()) < MIN_QUOTE_LEN:
        return None, 'quote_missing_or_too_short'

    span = anchor_quote(quote, document_text)
    if span is None:
        return None, 'quote_not_found_in_snapshot'
    start, end = span
    exact_quote = document_text[start:end]

    if not check_entity_attribution(document_text, source_url, entity_name, domain):
        return None, 'entity_attribution_failed'

    ok, reason = _check_value_grounded(field, value, exact_quote, source_url=source_url, html_body=html_body)
    if not ok:
        return None, reason

    subject = candidate.get('subject')
    if not isinstance(subject, str) or not subject.strip():
        subject = _build_subject(field, value, source_url)
    else:
        subject = subject.strip()

    official = _host_matches_domain(source_url, domain) or source_class == 'verified_company_website'
    confidence = 0.85 if official else 0.75
    claim_id = digest((entity_id + ':' + subject + ':' + canonical(value)).encode())
    claim = {
        'id': claim_id,
        'field': field,
        'subject': subject,
        'value': value,
        'evidence_id': evidence_id,
        'text_span': [start, end],
        'evidence_quote': exact_quote,
        'reporting_period': candidate.get('reporting_period'),
        'effective_date': candidate.get('effective_date'),
        'extraction_method': EXTRACTION_METHOD,
        'model': model,
        'page_number': page_number,
        'confidence': confidence,
    }
    return claim, None


def audit_verified_span_claim(claim: dict, evidence_item: dict, body: bytes, result: dict) -> tuple[bool, str | None]:
    """Deterministically re-verify an `llm_verified_span_v1` claim against raw snapshot bytes."""
    if claim.get('extraction_method') != EXTRACTION_METHOD:
        return False, 'unknown_extraction_method'
    field = claim.get('field')
    if field not in ALLOWED_FIELDS:
        return False, 'unsupported_field'
    span = claim.get('text_span')
    if not isinstance(span, list) or len(span) != 2 or not all(type(x) is int for x in span):
        return False, 'invalid_text_span'

    source_class = evidence_item.get('source_class')
    if source_class == 'verified_pdf_document':
        from .pdf import extract_pdf_text

        document_text, _ = extract_pdf_text(body)
    elif source_class == 'wikipedia_article':
        from .registries.wikidata import extract_wikipedia_text

        document_text = extract_wikipedia_text(body)
    else:
        from .web import Document

        document_text = Document(body).text

    start, end = span
    if not (0 <= start < end <= len(document_text)):
        return False, 'text_span_out_of_bounds'
    exact_quote = document_text[start:end]
    if claim.get('evidence_quote') != exact_quote:
        return False, 'evidence_quote_mismatch'

    entity_id = result.get('entity_id', result.get('organisation_number', ''))
    entity_name = (
        evidence_item.get('legal_name')
        or result.get('legal_identity', {}).get('name')
        or (result.get('query') or {}).get('name')
    )
    domain = evidence_item.get('target_domain') or (result.get('query') or {}).get('domain')
    source_url = evidence_item.get('source_url', '')
    if not check_entity_attribution(document_text, source_url, entity_name, domain):
        return False, 'entity_attribution_failed'

    ok, reason = _check_value_grounded(
        field,
        claim.get('value'),
        exact_quote,
        source_url=source_url,
        html_body=body if source_class not in ('verified_pdf_document', 'wikipedia_article') else None,
    )
    if not ok:
        return False, reason

    expected_id = digest((entity_id + ':' + claim.get('subject', field) + ':' + canonical(claim['value'])).encode())
    if claim.get('id') != expected_id:
        return False, 'wrong_claim_id'
    return True, None
