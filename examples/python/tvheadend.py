import base64
import json
import re
from urllib.parse import urlencode, urljoin, urlsplit
from xml.etree.ElementTree import ParseError, fromstring

from base.spider import Spider as BaseSpider


PAGE_SIZE = 256
CHANNEL_ID = re.compile(r'[a-fA-F0-9]{32}')


def is_xmltv(content):
    try:
        return fromstring(content).tag == 'tv'
    except (ParseError, LookupError, ValueError):
        return False


class Spider(BaseSpider):
    def init(self, extend=''):
        config = json.loads(extend) if extend else {}
        self.base = str(config.get('url') or '').strip().rstrip('/')
        self.profile = str(config.get('profile') or 'pass')
        self.headers = {}
        if config.get('username'):
            credentials = f"{config['username']}:{config.get('password') or ''}".encode('utf-8')
            self.headers['Authorization'] = 'Basic ' + base64.b64encode(credentials).decode('ascii')

    def server(self, url=''):
        url = self.base or (url or '').strip().rstrip('/')
        parts = urlsplit(url)
        if parts.scheme not in ('http', 'https') or not parts.hostname or parts.username or parts.password or parts.query or parts.fragment:
            raise ValueError('請設定 TVHeadend 的 HTTP(S) 伺服器網址')
        return url

    def _channel_page(self, base, start):
        options = {
            'headers': self.headers,
            'redirect': 0,
            'params': {'start': start, 'limit': PAGE_SIZE, 'sort': 'number'},
        }
        data = self.net.json(base + '/api/channel/grid', options)
        if not isinstance(data, dict):
            raise ValueError('TVHeadend 頻道清單格式錯誤')
        rows, total = data.get('entries'), data.get('total')
        if not isinstance(rows, list) or type(total) is not int or total < 0:
            raise ValueError('TVHeadend 頻道清單格式錯誤')
        remaining = max(0, total - start)
        if (not rows and remaining > 0) or len(rows) > remaining:
            raise ValueError('TVHeadend 頻道清單分頁錯誤')
        return rows, total

    def liveContent(self, url):
        base = self.server(url)
        channels = []
        seen = set()
        start = 0
        while True:
            rows, total = self._channel_page(base, start)
            for row in rows:
                ident, name = row['uuid'], row['name']
                if row.get('enabled') is False or not CHANNEL_ID.fullmatch(ident) or not name:
                    continue
                key = ident.lower()
                if key in seen:
                    continue
                seen.add(key)
                stream = base + '/stream/channel/' + ident + '?' + urlencode({'profile': self.profile})
                epg = self.proxyUrl({'epg': ident}) + '&date={date}'
                icon = row.get('icon_public_url') or row.get('icon') or ''
                channels.append({'name': name, 'tvgId': ident, 'tvgName': name, 'number': str(row.get('number') or ''),
                                 'logo': urljoin(base + '/', icon) if icon else '', 'urls': [stream], 'epg': epg,
                                 'header': self.headers, 'parse': 0})
            start += len(rows)
            if start >= total:
                break
        self.base = base
        return [{'name': 'TVHeadend', 'channel': channels}]

    def proxy(self, params):
        ident = params.get('epg') or ''
        if not CHANNEL_ID.fullmatch(ident):
            return [404, 'text/plain', '']
        options = {'headers': self.headers, 'redirect': 0, 'buffer': 3}
        response = self.net.req(self.server() + '/xmltv/channel/' + ident, options)
        code = int(response.get('code') or 0)
        if response.get('error') or code != 200:
            return [code if 400 <= code < 600 else 502, 'text/plain', 'TVHeadend 節目表讀取失敗']
        content = response['content']
        if not is_xmltv(content):
            return [502, 'text/plain', 'TVHeadend 節目表格式錯誤']
        return [200, 'application/xml', content]
