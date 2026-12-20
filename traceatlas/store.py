"""Immutable snapshots and transactional observation history."""
import json
import sqlite3
from pathlib import Path
from .models import atomic_write, digest, canonical
class Store:
    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / 'snapshots').mkdir(exist_ok=True)
        self.db = sqlite3.connect(self.root / 'history.sqlite3')
        self.db.executescript('''
        CREATE TABLE IF NOT EXISTS observations (
          id INTEGER PRIMARY KEY, org TEXT, checked_at TEXT, state TEXT, envelope TEXT);
        CREATE TABLE IF NOT EXISTS latest (org TEXT PRIMARY KEY, envelope TEXT);
        ''')

    def save(self, result, body):
        org = result.get('entity_id', result['organisation_number'])
        prior_row = self.db.execute('SELECT envelope FROM latest WHERE org=?', (org,)).fetchone()
        prior = json.loads(prior_row[0]) if prior_row else None
        snapshots = body if isinstance(body, list) else [(body, '.json')] if body is not None else []
        for content, suffix in snapshots:
            if suffix not in ('.json', '.html', '.pdf'):
                raise ValueError('invalid_snapshot_type')
            key = digest(content)
            path = self.root / 'snapshots' / (key + suffix)
            if not path.exists():
                atomic_write(path, content)
            elif digest(path.read_bytes()) != key:
                raise ValueError('stored_snapshot_integrity_failure')
        changes = []
        if prior and result['state'] == 'available':
            prior_evidence = {
                item['id']: item for item in (
                    prior['evidence'] + prior.get('evidence_history', [])
                    + prior.get('last_known', {}).get('evidence', [])
                )
            }
            checked_sources = {
                (item.get('source_class'), item.get('source_url'))
                for item in result['evidence']
            }
            def prior_subject(claim):
                subject = claim.get('subject', claim['field'])
                value = claim.get('value')
                if (claim.get('field') == 'financials' and isinstance(value, dict)
                        and 'revenue' in value and 'metric' not in value):
                    return subject + ':revenue'
                return subject

            def same_value(before, after):
                if before['value'] == after['value']:
                    return True
                old_value, new_value = before.get('value'), after.get('value')
                if (before.get('field') != 'financials' or after.get('field') != 'financials'
                        or not isinstance(old_value, dict) or not isinstance(new_value, dict)
                        or new_value.get('metric') != 'revenue'):
                    return False
                return all((old_value.get('revenue') if key == 'amount' else old_value.get(key))
                           == new_value.get(key)
                           for key in ('amount', 'period_start', 'period_end', 'currency',
                                       'report_type', 'organisation_number'))

            old = {prior_subject(c): c for c in prior['claims']}
            new = {c.get('subject', c['field']): c for c in result['claims']}
            for subject in sorted(old.keys() | new.keys()):
                before, after = old.get(subject), new.get(subject)
                if before and after and same_value(before, after):
                    continue
                if before and after is None:
                    source = prior_evidence.get(before['evidence_id'])
                    if source is None or (
                        source.get('source_class'), source.get('source_url')
                    ) not in checked_sources:
                        continue
                changes.append({'field': (after or before)['field'], 'subject': subject,
                                'kind': 'added' if before is None else
                                'no_longer_reported' if after is None else 'changed',
                                'before': before, 'after': after})
            before_ids = {change['before']['evidence_id'] for change in changes
                          if change['before'] is not None}
            if before_ids:
                result['evidence_history'] = [prior_evidence[key] for key in sorted(before_ids)]
        result['refresh']['changes'] = changes
        if prior:
            result['refresh']['previous_success_at'] = prior['refresh']['checked_at']
        if prior and result['state'] == 'available':
            # A successful registry refresh does not make an unsuccessful or
            # unrequested website refresh evidence of real-world disappearance.
            current = {c.get('subject', c['field']) for c in result['claims']}
            historical = prior.get('last_known', {}).get('claims', []) + prior['claims']
            stale = {c.get('subject', c['field']): c for c in historical
                     if c['field'] in ('website_identity', 'company_page', 'company_description', 'social_pages', 'leadership', 'locations', 'financials', 'jobs', 'legal_cases', 'news')
                     and prior_subject(c) not in current}
            if stale:
                evidence = {e['id']: e for e in prior['evidence']
                            + prior.get('evidence_history', [])
                            + prior.get('last_known', {}).get('evidence', [])}
                result['last_known'] = {'as_of': prior['refresh']['checked_at'], 'legal_identity': prior['legal_identity'],
                    'claims': list(stale.values()),
                    'evidence': [evidence[key] for key in sorted({c['evidence_id'] for c in stale.values()})]}
        if prior and result['state'] != 'available':
            result['last_known'] = {'as_of': prior['refresh']['checked_at'], 'legal_identity': prior['legal_identity'],
                                   'claims': prior['claims'] + prior.get('last_known', {}).get('claims', []),
                                   'evidence': prior['evidence'] + prior.get('last_known', {}).get('evidence', [])}
            result['summary'] = 'Refresh unsuccessful; previous supported facts retained as last_known, not current.'
        elif result['state'] == 'available':
            from .models import company_summary
            result['summary'] = company_summary(result)
        with self.db:
            self.db.execute('INSERT INTO observations(org,checked_at,state,envelope) VALUES(?,?,?,?)',
                (org, result['refresh']['checked_at'], result['state'], canonical(result)))
            if result['state'] == 'available':
                self.db.execute('INSERT OR REPLACE INTO latest VALUES(?,?)', (org, canonical(result)))
        return result

    def close(self):
        self.db.close()


