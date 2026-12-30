"""Snapshot a Google Scholar profile into results/*.json.

The page is fetched through ScraperAPI and only *parsed* with scholarly.
scholarly's own fetching is avoided on purpose: it sends profile pages through
scraped free proxies first (which crash when a proxy-list site changes layout),
hides the HTTP status of failures, and gives up after 60s, before ScraperAPI's
70s retry window ends (cancelled requests are billed).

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
from bs4 import BeautifulSoup
from scholarly.author_parser import AuthorParser

API = 'https://api.scraperapi.com'
TIMEOUT = 80  # ScraperAPI retries for up to 70s before answering
# Without retry_404, ScraperAPI bills a 404 (25 credits for Google). Scholar's
# "automated queries" block page shows up as a 404, so this keeps blocks free.
PARAMS = {'retry_404': 'true'}
WAITS = [0, 60]  # seconds to wait before each attempt
MAX_DROP = 0.2  # small citation drops are normal (Scholar merges duplicates)

logging.basicConfig(level=logging.INFO, format='%(message)s')
logging.getLogger('urllib3').setLevel(logging.WARNING)
log = logging.getLogger('crawler')


class CrawlError(Exception):
    pass


class ScraperNav:
    """The part of scholarly's Navigator that AuthorParser needs."""

    logger = log

    def __init__(self, key):
        self.key = key

    def _get(self, path, timeout, **params):
        # requests puts the full URL, key included, in its exception messages,
        # so only the exception type is ever reported.
        try:
            return requests.get(API + path, params={'api_key': self.key, **params},
                                timeout=timeout)
        except requests.RequestException as e:
            raise CrawlError(f'{type(e).__name__} calling ScraperAPI') from None

    def log_credits(self, when):
        """Best effort: usage numbers explain most failures."""
        try:
            r = self._get('/account', 30)
            info = r.json()
            log.info('ScraperAPI credits used %s: %s / %s (HTTP %s)', when,
                     info.get('requestCount'), info.get('requestLimit'), r.status_code)
        except (CrawlError, ValueError, AttributeError):
            log.info('ScraperAPI credits used %s: unavailable', when)

    def _fetch(self, url):
        """Return the profile page as soup, or raise CrawlError saying why not."""
        r = self._get('/', TIMEOUT, url=url, **PARAMS)
        soup = BeautifulSoup(r.text.replace('\xa0', ' '), 'html.parser')
        if r.status_code == 200 and soup.find('div', id='gsc_prf_in'):
            return soup
        for tag in soup(['style', 'script']):
            tag.decompose()
        text = ' '.join(soup.get_text(' ').replace(self.key, '***').split())[:200]
        raise CrawlError(f'HTTP {r.status_code}, not a profile page: {text}')

    def _get_soup(self, url):
        """Fetch a scholar.google.com path."""
        error = None
        for wait in WAITS:
            time.sleep(wait)
            try:
                return self._fetch('https://scholar.google.com' + url)
            except CrawlError as e:
                error = e
                log.info('Attempt failed: %s', e)
        raise CrawlError(f'Could not fetch the profile. {error}')


def previous_citedby():
    """Citation total in the published snapshot, or None if unavailable."""
    repo = os.environ.get('GITHUB_REPOSITORY')
    if not repo:
        return None
    try:
        return requests.get(f'https://raw.githubusercontent.com/{repo}/'
                            'google-scholar-stats/gs_data.json', timeout=30).json()['citedby']
    except (requests.RequestException, ValueError, KeyError):
        return None


def validate(author, previous):
    citedby = author.get('citedby')
    if not citedby or not author.get('publications'):
        raise CrawlError('Parsed profile has no citations or no publications')
    if previous and citedby < previous * (1 - MAX_DROP):
        raise CrawlError(f'Citations fell from {previous} to {citedby}; refusing to publish')


def crawl(nav, scholar_id):
    author = {'container_type': 'Author', 'filled': [], 'scholar_id': scholar_id,
              'source': 'AUTHOR_PROFILE_PAGE'}
    AuthorParser(nav).fill(author, sections=['basics', 'indices', 'counts', 'publications'])
    author['updated'] = str(datetime.now())
    author['publications'] = {p['author_pub_id']: p for p in author['publications']}
    return author


def main():
    nav = ScraperNav(os.environ['SCRAPERAPI_KEY'].strip())
    nav.log_credits('before')
    try:
        author = crawl(nav, os.environ['GOOGLE_SCHOLAR_ID'].strip())
        validate(author, previous_citedby())
    except CrawlError as e:
        sys.exit(f'::error::{e}')
    finally:
        nav.log_credits('after')

    shieldsio = {'schemaVersion': 1, 'label': 'citations', 'message': str(author['citedby'])}
    os.makedirs('results', exist_ok=True)
    for name, data in (('gs_data', author), ('gs_data_shieldsio', shieldsio)):
        with open(f'results/{name}.json', 'w') as f:
            json.dump(data, f, ensure_ascii=False)
    log.info('OK: %s citations, %d publications', author['citedby'], len(author['publications']))


if __name__ == '__main__':
    main()
