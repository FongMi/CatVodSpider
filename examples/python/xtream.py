import json
import re
from urllib.parse import quote, unquote, urlsplit

from base.spider import Spider as BaseSpider


PAGE_SIZE = 40
CACHE_TTL_MS = 60000
LIVE_FORMATS = ('m3u8', 'ts')
VOD_TYPES = {'vod': ('電影', 'get_vod_categories', 'get_vod_streams', 'stream_id'),
             'series': ('影集', 'get_series_categories', 'get_series', 'series_id')}


def identifier(value):
    ident = str(value) if value is not None else ''
    return ident if re.fullmatch(r'[0-9]+', ident) else ''


def numeric_order(value):
    number = identifier(value)
    return not number, int(number or 0)


def extension(value, default='mp4'):
    ext = str(value or default).lower()
    if not re.fullmatch(r'[a-z0-9]{1,10}', ext):
        raise ValueError('Xtream 串流格式無效')
    return ext


def matches_category(row, category):
    if category == 'all':
        return True
    categories = [row.get('category_id')]
    extra = row.get('category_ids')
    if isinstance(extra, list):
        categories.extend(extra)
    ids = {ident for value in categories if (ident := identifier(value))}
    return not ids or category in ids


def title(value):
    return str(value or '').replace('#', '＃').replace('$', '＄')


def art(value):
    if isinstance(value, str) and value.startswith(('https://', 'http://')):
        return value
    return ''


class Spider(BaseSpider):
    def init(self, extend=''):
        try:
            options = json.loads(extend) if extend else {}
        except json.JSONDecodeError:
            raise ValueError('Xtream 的 ext 必須是 JSON 物件') from None
        if not isinstance(options, dict):
            raise ValueError('Xtream 的 ext 必須是 JSON 物件')
        self.base = str(options.get('url') or '').strip().rstrip('/')
        self.params = {'username': str(options.get('username') or ''), 'password': str(options.get('password') or '')}
        self.credential_path = '/'.join(quote(value, safe='') for value in self.params.values())
        self.output = str(options.get('output') or 'm3u8').strip().lower()
        if self.output not in LIVE_FORMATS:
            raise ValueError('Xtream 的 ext.output 只支援 ts 或 m3u8')
        self.xmltv = options.get('xmltv', True)
        if not isinstance(self.xmltv, bool):
            raise ValueError('Xtream 的 ext.xmltv 必須是布林值')

    def server(self):
        parts = urlsplit(self.base)
        if parts.scheme not in ('http', 'https') or not parts.hostname or parts.username is not None or parts.query or parts.fragment:
            raise ValueError('請填寫 Xtream 的 ext.url')
        if not all(self.params.values()):
            raise ValueError('請填寫 Xtream 的 ext.username 和 ext.password')
        return self.base

    def api(self, action=None, **params):
        if action:
            params['action'] = action
        response = self.net.req(self.server() + '/player_api.php', {
            'params': {**self.params, **params}, 'redirect': 0, 'headers': {'Accept': 'application/json'},
        })
        if response.get('error'):
            raise ValueError('Xtream API 連線失敗')
        status = response['code']
        if status != 200:
            raise ValueError(f'Xtream API 請求失敗（HTTP {status}）')
        try:
            data = json.loads(response['content'])
        except (KeyError, TypeError, ValueError):
            raise ValueError('Xtream API 回應格式無效') from None
        if action is None or isinstance(data, dict) and 'user_info' in data:
            self.check_account(data.get('user_info') if isinstance(data, dict) else None)
        if isinstance(data, dict) and data.get('error'):
            raise ValueError('Xtream API 回傳錯誤')
        return data

    @staticmethod
    def check_account(user):
        if not isinstance(user, dict):
            raise ValueError('Xtream 登入回應格式無效')
        if user.get('auth') not in (1, '1') or str(user.get('status') or 'Active').casefold() != 'active':
            raise ValueError('Xtream 帳號未授權或已停用')

    def cached(self, key, load):
        return self.net.cached('xtream.' + key, {'ttl': CACHE_TTL_MS, 'stale': False, 'persist': False}, load)

    def account(self):
        return self.cached('account_formats', lambda: self.api()['user_info'].get('allowed_output_formats'))

    def live_format(self):
        formats = self.account()
        if formats is None:
            return self.output
        if not isinstance(formats, list):
            raise ValueError('Xtream 直播格式回應無效')
        formats = [fmt.strip().lower() for fmt in formats if isinstance(fmt, str)]
        supported = [fmt for fmt in formats if fmt in LIVE_FORMATS]
        if not supported:
            raise ValueError('Xtream 帳號未提供可用的直播格式')
        return self.output if self.output in supported else supported[0]

    def rows(self, action, **params):
        data = self.api(action, **params)
        if not isinstance(data, list):
            raise ValueError('Xtream 清單回應格式無效')
        return [row for row in data if isinstance(row, dict)]

    def card(self, kind, row):
        ident = identifier(row.get(VOD_TYPES[kind][3]))
        if not ident:
            return None
        return {'vod_id': f'{kind}/{ident}', 'vod_name': row.get('name') or row.get('title') or ident,
                'vod_pic': art(row.get('stream_icon') or row.get('cover')), 'vod_remarks': str(row.get('year') or '')}

    def homeContent(self, filter):
        self.account()
        types = []
        for kind, (label, action, _, _) in VOD_TYPES.items():
            types.append({'type_id': f'{kind}/all', 'type_name': f'全部{label}'})
            for row in self.rows(action):
                ident = identifier(row.get('category_id'))
                if ident and row.get('category_name'):
                    types.append({'type_id': f'{kind}/{ident}', 'type_name': f"{label} · {row['category_name']}"})
        return {'class': types}

    def categoryContent(self, tid, pg, filter, extend):
        kind, _, category = tid.partition('/')
        if kind not in VOD_TYPES or (category != 'all' and not identifier(category)):
            raise ValueError('Xtream 分類識別碼無效')
        self.account()
        return self.page(self.catalog(kind, category), pg or 1, PAGE_SIZE)

    def catalog(self, kind, category='all'):
        return self.cached(f'catalog.{kind}.{category}', lambda: self.load_catalog(kind, category))

    def load_catalog(self, kind, category):
        params = {} if category == 'all' else {'category_id': category}
        cards = {}
        for row in self.rows(VOD_TYPES[kind][2], **params):
            if not matches_category(row, category):
                continue
            card = self.card(kind, row)
            if card:
                cards.setdefault(card['vod_id'], card)
        return list(cards.values())

    def searchContent(self, key, quick, pg='1'):
        match = str(key or '').strip().casefold()
        if not match:
            return self.page([], pg or 1, PAGE_SIZE)
        self.account()
        items = [card for kind in VOD_TYPES for card in self.catalog(kind) if match in str(card['vod_name']).casefold()]
        return self.page(items, pg or 1, PAGE_SIZE)

    def detailContent(self, ids):
        self.account()
        return {'list': [self.detail(ident) for ident in ids]}

    def detail(self, ident):
        kind, _, key = ident.partition('/')
        if kind not in VOD_TYPES or not identifier(key):
            raise ValueError('Xtream 影片識別碼無效')
        data = self.api('get_vod_info', vod_id=key) if kind == 'vod' else self.api('get_series_info', series_id=key)
        if not isinstance(data, dict) or not data:
            raise ValueError('Xtream 未提供影片詳情')
        info = data.get('info') or {}
        if not isinstance(info, dict):
            raise ValueError('Xtream 影片詳情回應格式無效')
        if kind == 'vod':
            movie = data.get('movie_data') or {}
            if not isinstance(movie, dict):
                raise ValueError('Xtream 電影回應格式無效')
            if not info and not movie:
                raise ValueError('Xtream 未提供影片詳情')
            name = info.get('name') or info.get('title') or movie.get('name') or key
            ext = extension(movie.get('container_extension') or info.get('container_extension'))
            episodes = [f'正片$movie/{key}/{ext}']
        else:
            name = info.get('name') or info.get('title') or key
            episodes = self.series_episodes(data.get('episodes'))
        if not episodes:
            raise ValueError('Xtream 未提供可播放集數')
        return {'vod_id': ident, 'vod_name': name, 'vod_pic': art(info.get('movie_image') or info.get('cover')),
                'vod_content': info.get('plot') or info.get('description') or '', 'vod_play_from': 'Xtream',
                'vod_play_url': '#'.join(episodes)}

    @staticmethod
    def series_episodes(data):
        if isinstance(data, list):
            seasons = {}
            for row in data:
                if isinstance(row, dict):
                    seasons.setdefault(identifier(row.get('season')), []).append(row)
        elif isinstance(data, dict):
            seasons = data
        elif data is None:
            return []
        else:
            raise ValueError('Xtream 集數回應格式無效')

        episodes = []
        for season in sorted(seasons, key=numeric_order):
            entries = seasons[season]
            if entries is None:
                continue
            if not isinstance(entries, list):
                raise ValueError('Xtream 集數回應格式無效')
            rows = [row for row in entries if isinstance(row, dict)]
            for row in sorted(rows, key=lambda row: numeric_order(row.get('episode_num'))):
                ident = identifier(row.get('id'))
                if not ident:
                    continue
                name = row.get('title') or f"第 {row.get('episode_num') or ident} 集"
                label = f'{season} 季 · {name}' if season else name
                episodes.append(f"{title(label)}$series/{ident}/{extension(row.get('container_extension'))}")
        return episodes

    def stream_url(self, kind, ident, ext):
        return f'{self.server()}/{kind}/{self.credential_path}/{ident}.{ext}'

    def playerContent(self, flag, id, vipFlags):
        match = re.fullmatch(r'(movie|series)/([0-9]+)/([a-z0-9]{1,10})', unquote(id))
        if not match:
            raise ValueError('Xtream 播放識別碼無效')
        self.account()
        return {'parse': 0, 'url': self.stream_url(*match.groups())}

    def liveContent(self, url):
        output = self.live_format()
        names = {ident: name for row in self.rows('get_live_categories')
                 if (ident := identifier(row.get('category_id'))) and (name := str(row.get('category_name') or '').strip())}
        groups = {}
        epg = self.proxyUrl({'xmltv': '1'}) if self.xmltv else ''
        for row in self.rows('get_live_streams'):
            ident = identifier(row.get('stream_id'))
            name = str(row.get('name') or '').strip()
            if not ident or not name:
                continue
            group = names.get(identifier(row.get('category_id')), '其他')
            channels = groups.setdefault(group, {})
            if ident not in channels:
                channels[ident] = {'name': name, 'logo': '', 'parse': 0, 'urls': [self.stream_url('live', ident, output)]}
            item = channels[ident]
            item['logo'] = item['logo'] or art(row.get('stream_icon'))
            tvg_id = str(row.get('epg_channel_id') or '').strip()
            if tvg_id and 'tvgId' not in item:
                item['tvgId'] = tvg_id
                if epg:
                    item['epg'] = epg
        return [{'name': group, 'channel': list(channels.values())} for group, channels in groups.items()]

    def proxy(self, params):
        if not self.xmltv or params.get('xmltv') != '1':
            return [404, 'text/plain', '']
        response = self.net.stream(self.server() + '/xmltv.php', {'params': self.params, 'redirect': 0})
        status = response['code']
        mime = response['contentType'].partition(';')[0].strip().lower()
        invalid_mime = mime in ('text/html', 'application/xhtml+xml') or mime.endswith(('/json', '+json'))
        if status == 200 and not invalid_mime:
            return [status, response['contentType'], response['stream'], response['headers']]
        response['stream'].close()
        return [status if 400 <= status < 600 else 502, 'text/plain; charset=utf-8', 'Xtream 節目表讀取失敗']
