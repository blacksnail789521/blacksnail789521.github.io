"""Snapshot a Google Scholar profile into results/*.json, via SerpApi.

Uses https://serpapi.com/google-scholar-author-api and keeps the field names of
the scholarly package, which the website and the sync-pubs skill read.

Any failure exits non-zero before results/ is written, so the workflow never
pushes and the last good snapshot stays in place.
"""
import json
import logging
import os
import sys
import time
from datetime import datetime

import requests

API = 'https://serpapi.com'
TIMEOUT = 90
WAITS = [0, 60, 180]  # seconds before each attempt; failed searches are not billed
PAGE = 100  # most articles SerpApi returns per search
MAX_DROP = 0.2  # small drops are normal (Scholar merges duplicates)

logging.basicConfig(level=logging.INFO, format='%(message)s')
log = logging.getLogger('crawler')


class CrawlError(Exception):
    pass


class SerpApi:
    def __init__(self, key):
        self.key = key

    def _get(self, path, **params):
        """Return (HTTP status, JSON object); an empty object if it is not JSON."""
        # requests puts the full URL, key included, in its exception messages,
        # so only the exception type is ever reported.
        try:
            r = requests.get(API + path, params={**params, 'api_key': self.key},
                             timeout=TIMEOUT)
        except requests.RequestException as e:
            raise CrawlError(f'{type(e).__name__} calling SerpApi') from None
        try:
            data = r.json()
        except ValueError:
            data = None
        return r.status_code, data if isinstance(data, dict) else {}

    def log_usage(self):
        """Best effort and free. The reply also holds the key, so log only counts."""
        try:
            status, info = self._get('/account.json')
            log.info('SerpApi searches left: %s of %s (HTTP %s)',
                     info.get('total_searches_left'), info.get('searches_per_month'), status)
        except CrawlError as e:
            log.info('SerpApi searches left: unknown (%s)', e)

    def author(self, author_id, start):
        """Return one page of the profile, retrying transient failures."""
        reason = None
        for wait in WAITS:
            time.sleep(wait)
            try:
                status, data = self._get('/search', engine='google_scholar_author',
                                         author_id=author_id, hl='en', num=PAGE, start=start)
            except CrawlError as e:
                reason = str(e)
            else:
                error = data.get('error')  # can be set even with HTTP 200
                if status == 200 and not error and data.get('author'):
                    return data
                reason = f'HTTP {status}: {error or "no author in the reply"}'
                reason = reason.replace(self.key, '***')[:300]
                if status in (400, 401, 403, 429):
                    raise CrawlError(f'SerpApi refused the search (key or quota?). {reason}')
            log.info('Attempt failed: %s', reason)
        raise CrawlError(f'Could not fetch the profile. {reason}')


def to_publication(article):
    cited_by = article.get('cited_by') or {}
    pub = {
        'container_type': 'Publication',
        'source': 'AUTHOR_PUBLICATION_ENTRY',
        'bib': {
            'title': article['title'],
            'pub_year': str(article.get('year') or ''),
            'citation': article.get('publication') or '',
        },
        'filled': False,
        'author_pub_id': article['citation_id'],
        'num_citations': int(cited_by.get('value') or 0),
    }
    if cited_by.get('link'):
        pub['citedby_url'] = cited_by['link']
    if cited_by.get('cites_id'):
        pub['cites_id'] = str(cited_by['cites_id']).split(',')
    return pub


def index_fields(table):
    """Flatten cited_by.table; the "since <year>" key changes, so match its prefix."""
    names = {'citations': 'citedby', 'h_index': 'hindex', 'i10_index': 'i10index'}
    out = {}
    for row in table:
        for key, name in names.items():
            values = row.get(key) or {}
            if values.get('all') is not None:
                out[name] = int(values['all'])
            for k, v in values.items():
                if k.startswith('since_') and v is not None:
                    out[name + '5y'] = int(v)
    return out


def crawl(api, scholar_id):
    first = page = api.author(scholar_id, 0)
    articles = list(page.get('articles') or [])
    while len(page.get('articles') or []) == PAGE:
        page = api.author(scholar_id, len(articles))
        articles += page.get('articles') or []

    profile, cited_by = first['author'], first.get('cited_by') or {}
    author = {
        'container_type': 'Author',
        'filled': ['publications', 'indices', 'counts', 'basics'],
        'scholar_id': scholar_id,
        'source': 'AUTHOR_PROFILE_PAGE',
        'name': profile.get('name'),
        'affiliation': profile.get('affiliations'),
        'interests': [i['title'] for i in profile.get('interests') or []],
        **index_fields(cited_by.get('table') or []),
        'cites_per_year': {str(g['year']): int(g['citations'])
                           for g in cited_by.get('graph') or []},
        'publications': {a['citation_id']: to_publication(a) for a in articles},
        'updated': str(datetime.now()),
    }
    if profile.get('thumbnail'):
        author['url_picture'] = profile['thumbnail']
    if profile.get('website'):
        author['homepage'] = profile['website']
    if (profile.get('email') or '').startswith('Verified email at '):
        author['email_domain'] = '@' + profile['email'].split()[3]
    return author


def previous_snapshot():
    """The published snapshot, or None if unavailable."""
    repo = os.environ.get('GITHUB_REPOSITORY')
    if not repo:
        return None
    try:
        return requests.get(f'https://raw.githubusercontent.com/{repo}/'
                            'google-scholar-stats/gs_data.json', timeout=30).json()
    except (requests.RequestException, ValueError):
        return None


def totals(author):
    pubs = author.get('publications') or {}
    return {
        'citations': author.get('citedby') or 0,
        'papers': len(pubs),
        'citations summed over papers': sum(p.get('num_citations') or 0 for p in pubs.values()),
    }


def validate(author, previous):
    new, old = totals(author), totals(previous or {})
    for name, value in new.items():
        if not value:
            raise CrawlError(f'The reply has no {name}')
        if value < old[name] * (1 - MAX_DROP):
            raise CrawlError(f'{name} fell from {old[name]} to {value}; refusing to publish')


def main():
    key = os.environ.get('SERPAPI_KEY', '').strip()
    if not key:
        sys.exit('::error::The SERPAPI_KEY secret is not set')
    api = SerpApi(key)
    try:
        author = crawl(api, os.environ['GOOGLE_SCHOLAR_ID'].strip())
        validate(author, previous_snapshot())
    except CrawlError as e:
        sys.exit(f'::error::{e}')
    except (KeyError, TypeError, ValueError, AttributeError) as e:
        sys.exit(f'::error::Unexpected SerpApi reply format ({type(e).__name__}: {e})')
    finally:
        api.log_usage()

    shieldsio = {'schemaVersion': 1, 'label': 'citations', 'message': str(author['citedby'])}
    os.makedirs('results', exist_ok=True)
    for name, data in (('gs_data', author), ('gs_data_shieldsio', shieldsio)):
        with open(f'results/{name}.json', 'w') as f:
            json.dump(data, f, ensure_ascii=False)
    log.info('OK: %s citations, %d publications', author['citedby'], len(author['publications']))


if __name__ == '__main__':
    main()
