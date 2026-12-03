"""Public index pointers only. Publisher/date/body must be verified on WeChat."""
from datetime import datetime, timedelta
from html.parser import HTMLParser
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import Request, urlopen


DEFAULT_MAX_PAGES = 40
MAX_PAGE_BUDGET = 100
INCOMPLETE_STATUSES = frozenset({
    'fetch_failed', 'empty_or_structure_changed', 'page_repeated',
    'page_limit_reached', 'account_limit_reached',
})


def download(url):
    request = Request(url, headers={'User-Agent': 'EduTech-Digest/1.0'})
    for attempt in range(2):
        try:
            with urlopen(request, timeout=15) as response:
                return response.read(4 * 1024 * 1024).decode('utf-8', 'replace')
        except (URLError, TimeoutError) as error:
            if attempt or (isinstance(error, HTTPError) and not 500 <= error.code < 600):
                raise
            time.sleep(1)


def normalized(value):
    return ''.join(value.split()).casefold()


class Cards(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.cards, self.current = [], None
        self.in_header = self.in_title = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'article' and attrs.get('data-item-id'):
            self.current = {'source': '', 'title': '', 'href': '', 'indexed_at': ''}
        if self.current is not None:
            if tag == 'header':
                self.in_header = True
            if tag == 'h3':
                self.in_title = True
            if tag == 'a' and self.in_title:
                self.current['href'] = attrs.get('href', '')
            if tag == 'time':
                self.current['indexed_at'] = attrs.get('datetime', '')

    def handle_data(self, value):
        if self.current is not None:
            if self.in_header:
                self.current['source'] += value
            if self.in_title:
                self.current['title'] += value

    def handle_endtag(self, tag):
        if tag == 'header':
            self.in_header = False
        if tag == 'h3':
            self.in_title = False
        if tag == 'article' and self.current is not None:
            self.current['source'] = self.current['source'].split(' · ', 1)[0].strip()
            self.cards.append(self.current)
            self.current = None


class WeChatLinks(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.urls = []

    def handle_starttag(self, tag, attrs):
        url = dict(attrs).get('href', '')
        parts = urlsplit(url)
        if (tag == 'a' and parts.scheme in {'http', 'https'} and parts.hostname == 'mp.weixin.qq.com'
                and parts.path.startswith('/s') and url not in self.urls):
            self.urls.append(url)


class PublicArticleIndex:
    def __init__(self, base_url, now, start, fetch=download, max_pages=DEFAULT_MAX_PAGES,
                 *, url_key=None, excluded_keys=(), max_account_links=12):
        if not 1 <= max_pages <= MAX_PAGE_BUDGET:
            raise ValueError(f'max_pages must be in 1..{MAX_PAGE_BUDGET}')
        if max_account_links < 1:
            raise ValueError('max_account_links must be positive')
        self.base_url, self.now, self.start = base_url.rstrip('/'), now, start
        self.fetch, self.max_pages = fetch, max_pages
        self.url_key = url_key or (lambda url: url)
        self.excluded_keys = frozenset(excluded_keys)
        self.max_account_links = max_account_links
        self.cards, self.events, self.cache = None, [], {}

    def load(self):
        self.cards = []
        page_signatures = {}
        seen_details = set()
        for page in range(1, self.max_pages + 1):
            try:
                parser = Cards()
                parser.feed(self.fetch(f'{self.base_url}/all?page={page}'))
            except Exception:
                self.events.append({'stage': 'list', 'page': page, 'status': 'fetch_failed'})
                return
            details = frozenset(card['href'] for card in parser.cards if card['href'])
            if not details:
                self.events.append({'stage': 'list', 'page': page, 'status': 'empty_or_structure_changed'})
                return
            if details in page_signatures:
                # The upstream clamps out-of-range pages to its last page. This
                # does not establish coverage if that page is newer than start.
                self.events.append({'stage': 'list', 'page': page, 'status': 'page_repeated',
                                    'first_page': page_signatures[details]})
                return
            page_signatures[details] = page
            days = []
            for card in parser.cards:
                if card['href'] and card['href'] not in seen_details:
                    seen_details.add(card['href'])
                    self.cards.append(card)
                try:
                    stamp = datetime.fromisoformat(card['indexed_at'].replace('Z', '+00:00'))
                    if stamp.tzinfo is not None:
                        days.append(stamp.astimezone(self.now.tzinfo).date())
                except ValueError:
                    pass
            self.events.append({'stage': 'list', 'page': page, 'status': 'ok', 'cards': len(parser.cards)})
            # These dates are only pagination hints, never publication evidence.
            if len(days) == len(parser.cards) and max(days) < self.start - timedelta(days=1):
                self.events.append({'stage': 'list', 'page': page, 'status': 'window_boundary_reached',
                                    'newest_index_date': max(days).isoformat()})
                return
        self.events.append({'stage': 'list', 'page': self.max_pages, 'status': 'page_limit_reached'})

    def get(self, name):
        if self.cards is None:
            self.load()
        if name in self.cache:
            return self.cache[name]
        results, visited, result_keys = [], set(), set()
        for card in self.cards:
            if normalized(card['source']) != normalized(name):
                continue
            detail = urljoin(self.base_url + '/', card['href'])
            if (urlsplit(detail).netloc != urlsplit(self.base_url).netloc
                    or not urlsplit(detail).path.startswith('/items/') or detail in visited):
                continue
            visited.add(detail)
            try:
                parser = WeChatLinks()
                parser.feed(self.fetch(detail))
            except Exception:
                self.events.append({'stage': 'detail', 'account': name, 'status': 'fetch_failed'})
                continue
            self.events.append({'stage': 'detail', 'account': name, 'status': 'ok', 'links': len(parser.urls)})
            for url in parser.urls:
                key = self.url_key(url)
                if key in result_keys or key in self.excluded_keys:
                    continue
                if len(results) == self.max_account_links:
                    self.events.append({'stage': 'detail', 'account': name, 'status': 'account_limit_reached'})
                    self.cache[name] = results
                    return results
                result_keys.add(key)
                results.append({'url': url, 'title': card['title'], 'content': '', 'raw_content': '',
                                'search_provider': '公开文章索引（原文待核验）', 'discovery_page': detail})
        self.cache[name] = results
        return results
