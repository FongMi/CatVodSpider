import json
import re
from collections import OrderedDict
from threading import Lock
from urllib.parse import quote, unquote, urljoin, urlsplit

from base.spider import Spider as BaseSpider


SORTS = {'name': '名稱', 'added': '最近上架', 'rating': '評分'}
LIVE_FORMATS = {'ts': 'video/mp2t', 'hls': 'application/x-mpegURL'}
SUBTITLE_FORMATS = {'.ass': 'text/x-ssa', '.srt': 'application/x-subrip', '.vtt': 'text/vtt'}


def identifier(value):
    value = str(value) if value is not None else ''
    return value if re.fullmatch(r'[1-9][0-9]*', value) else ''


def enabled(value):
    return value in (True, 1, '1', 'true')


def closed(row):
    return row.get('open') in (False, 0, '0') or enabled(row.get('lock'))


def movie_without_files(row):
    return enabled(row.get('is_movie')) and str(row.get('has_files')) == '0' and not row.get('series')


def stream_url(base, command, schemes=('http', 'https'), relative=False):
    if not isinstance(command, str):
        return ''
    url = re.sub(r'^(?:ffmpeg|ffrt|ffrt2|auto)\s+', '', command.strip(), count=1)
    if not url or any(char.isspace() or ord(char) < 32 for char in url):
        return ''
    try:
        if relative or url.startswith('/') and not url.startswith('//'):
            url = urljoin(base, url)
        parts = urlsplit(url)
        return url if parts.scheme in schemes and parts.hostname and parts.username is None else ''
    except ValueError:
        return ''


def rows(data):
    if isinstance(data, dict):
        data = data.get('data')
    if not isinstance(data, list) or any(not isinstance(row, dict) for row in data):
        raise ValueError('Stalker 清單格式無效')
    return data


def episode_name(value):
    return value.replace('$', '＄').replace('#', '＃')


class Spider(BaseSpider):
    def init(self, extend=''):
        options = json.loads(extend) if extend else {}
        if not isinstance(options, dict):
            raise ValueError('Stalker 的 ext 必須是 JSON 物件')
        self.url = str(options.get('url') or '').strip().rstrip('/')
        self.mac = str(options.get('mac') or '').strip().upper()
        self.credentials = {key: str(options.get(field) or '') for key, field in
                            (('login', 'username'), ('password', 'password'))}
        self.profile = {key: str(options[field]) for key, field in
                        (('sn', 'serial'), ('stb_type', 'model'), ('device_id', 'deviceId'), ('device_id2', 'deviceId2'))
                        if options.get(field)}
        self.live_format = str(options.get('liveFormat') or 'ts').lower()
        if self.live_format not in LIVE_FORMATS:
            raise ValueError('Stalker 的 ext.liveFormat 只支援 ts 或 hls')
        self.lock = Lock()
        self.session = None
        self.token = None
        self.cards = OrderedDict()
        self.channels = None

    def endpoint(self):
        parts = urlsplit(self.url)
        if parts.scheme not in ('http', 'https') or not parts.hostname or parts.username is not None or parts.query or parts.fragment:
            raise ValueError('請填寫 Stalker 的 ext.url')
        if not re.fullmatch(r'(?:[0-9A-F]{2}:){5}[0-9A-F]{2}', self.mac):
            raise ValueError('請填寫服務商登記的 Stalker ext.mac')
        if bool(self.credentials['login']) != bool(self.credentials['password']):
            raise ValueError('Stalker 的 ext.username 和 ext.password 必須一起設定')
        if parts.path.endswith(('/portal.php', '/load.php')):
            return self.url
        if parts.path.endswith('.php'):
            raise ValueError('請使用 Stalker Portal 的 portal.php 或 server/load.php API')
        if parts.path == '/c':
            return urljoin(self.url, '/portal.php')
        base = self.url.removesuffix('/c')
        if not urlsplit(base).path:
            base += '/stalker_portal'
        return base + '/server/load.php'

    def request(self, endpoint, kind, action, token, params):
        headers = {'Accept': 'application/json'}
        if token:
            headers['Authorization'] = 'Bearer ' + token
        response = self.session.req(endpoint, {'redirect': 0, 'headers': headers,
                                    'params': {'type': kind, 'action': action, 'JsHttpRequest': '1-xml', **params}})
        if response.get('error'):
            raise ValueError('Stalker Portal 連線失敗')
        status = response['code']
        if status == 401:
            raise PermissionError('Stalker Portal 未授權（HTTP 401）')
        if status != 200:
            raise ValueError(f'Stalker Portal 請求失敗（HTTP {status}）')
        content = response.get('content')
        if isinstance(content, str) and content.strip() == 'Authorization failed.':
            raise PermissionError('Stalker Portal 未授權')
        try:
            data = json.loads(content)
        except (TypeError, ValueError):
            raise ValueError('Stalker Portal 回應格式無效') from None
        if not isinstance(data, dict) or 'js' not in data:
            raise ValueError('Stalker Portal 回應格式無效')
        result = data['js']
        if data.get('error') or isinstance(result, dict) and result.get('error'):
            raise ValueError('Stalker Portal 拒絕此操作')
        return result

    def sign_in(self, endpoint):
        data = self.request(endpoint, 'stb', 'handshake', None, {'token': ''})
        token = data.get('token') if isinstance(data, dict) else None
        if not isinstance(token, str) or not re.fullmatch(r'[A-Za-z0-9._~+/=-]+', token) or enabled(data.get('not_valid')):
            raise PermissionError('Stalker Portal 未核發登入憑證')
        profile = self.request(endpoint, 'stb', 'get_profile', token, {**self.profile, 'auth_second_step': '0'})
        status = str(profile.get('status')) if isinstance(profile, dict) else ''
        if status == '2':
            if not self.credentials['login']:
                raise PermissionError('Stalker Portal 需要 ext.username 和 ext.password')
            device = {key: value for key, value in self.profile.items() if key in ('device_id', 'device_id2')}
            result = self.request(endpoint, 'stb', 'do_auth', token, {**device, **self.credentials})
            if not enabled(result):
                raise PermissionError('Stalker Portal 帳號登入失敗')
            profile = self.request(endpoint, 'stb', 'get_profile', token, {**self.profile, 'auth_second_step': '1'})
            status = str(profile.get('status')) if isinstance(profile, dict) else ''
        if status != '0':
            raise PermissionError('Stalker Portal 帳號或裝置未啟用')
        return token

    def api(self, kind, action, **params):
        endpoint = self.endpoint()
        with self.lock:
            if self.session is None:
                self.session = self.net.session()
                if not self.session.setCookie(endpoint, f"mac={quote(self.mac, safe='')}; Path=/"):
                    self.session.close()
                    self.session = None
                    raise ValueError('Stalker Portal 無法設定裝置 Cookie')
            if self.token is not None:
                try:
                    return self.request(endpoint, kind, action, self.token, params)
                except PermissionError:
                    self.token = None
            self.token = self.sign_in(endpoint)
            try:
                return self.request(endpoint, kind, action, self.token, params)
            except PermissionError:
                self.token = None
                raise

    def destroy(self):
        with self.lock:
            if self.session is not None:
                self.session.close()
            self.session = self.token = self.channels = None
            self.cards.clear()

    def vod_page(self, pg, **params):
        data = self.api('vod', 'get_ordered_list', p=pg, **params)
        if not isinstance(data, dict):
            raise ValueError('Stalker 點播分頁格式無效')
        items = rows(data)
        total, size = str(data.get('total_items')), identifier(data.get('max_page_items'))
        if not total.isascii() or not total.isdigit() or not size:
            raise ValueError('Stalker 點播分頁格式無效')
        total, size = int(total), int(size)
        if len(items) > size:
            raise ValueError('Stalker 點播分頁超過頁面大小')
        return items, total, size

    def all_vod_rows(self, **params):
        page = 1
        while True:
            items, total, size = self.vod_page(page, **params)
            yield from items
            if len(items) < size or page * size >= total:
                return
            page += 1

    def homeContent(self, filter):
        types = {'*': '全部點播'}
        for row in rows(self.api('vod', 'get_categories')):
            ident, name = identifier(row.get('id')), row.get('title')
            if ident and name and not enabled(row.get('censored')):
                types.setdefault(ident, name)
        result = {'class': [{'type_id': ident, 'type_name': name} for ident, name in types.items()]}
        if filter:
            sort = {'key': 'sort', 'name': '排序', 'value': [{'n': name, 'v': value} for value, name in SORTS.items()]}
            result['filters'] = {ident: [sort] for ident in types}
        return result

    def categoryContent(self, tid, pg, filter, extend):
        if tid != '*' and not identifier(tid):
            raise ValueError('Stalker 分類識別碼無效')
        sort = extend.get('sort') if filter and isinstance(extend, dict) else None
        return self.catalog(pg, category=tid, sortby=sort if sort in SORTS else 'name')

    def searchContent(self, key, quick, pg='1'):
        keyword = str(key or '').strip()
        return self.catalog(pg, category='*', search=keyword) if keyword else self.page([], pg or 1, 1)

    def catalog(self, pg, **params):
        page = max(1, int(pg or 1))
        entries, total, size = self.vod_page(page, **params)
        if len(entries) != min(size, max(0, total - (page - 1) * size)):
            raise ValueError('Stalker 點播分頁內容不完整')
        base = self.endpoint()
        cards = [self.card(base, row) for row in entries]
        with self.lock:
            for card in cards:
                ident = card['vod_id']
                if not identifier(ident):
                    continue
                self.cards[ident] = card
                self.cards.move_to_end(ident)
                if len(self.cards) > 256:
                    self.cards.popitem(last=False)
        return self.page(cards, page, size, total)

    @staticmethod
    def card(base, row):
        ident = identifier(row.get('id'))
        if not ident:
            raise ValueError('Stalker 影片識別碼無效')
        name = str(row.get('name') or ident)
        if movie_without_files(row):
            ident = f'movie/{ident}/{quote(name, safe="")}'
        return {'vod_id': ident, 'vod_name': name, 'vod_pic': stream_url(base, row.get('screenshot_uri'), relative=True),
                'vod_year': str(row.get('year') or ''), 'vod_content': row.get('description') or ''}

    def find_movie(self, ident):
        match = re.fullmatch(r'movie/([1-9][0-9]*)/(.+)', ident)
        if not match:
            raise ValueError('Stalker 電影識別碼無效')
        number, title = match.groups()
        for row in self.all_vod_rows(category='*', search=unquote(title)):
            if str(row.get('id')) == number and movie_without_files(row) and not closed(row) and row.get('cmd'):
                return row
        raise ValueError('Stalker 找不到可播放的電影')

    def detailContent(self, ids):
        return {'list': [self.detail(ident) for ident in ids]}

    def detail(self, ident):
        if ident.startswith('movie/'):
            row = self.find_movie(ident)
            card = self.card(self.endpoint(), row)
            return {**card, 'vod_id': ident, 'vod_play_from': 'Stalker Portal', 'vod_play_url': f'正片${ident}'}
        if not identifier(ident):
            raise ValueError('Stalker 影片識別碼無效')
        episodes = {}
        for item in self.all_vod_rows(movie_id=ident):
            key = identifier(item.get('id'))
            if not key or closed(item):
                continue
            if enabled(item.get('is_season')):
                season = str(item.get('name') or key)
                for entry in self.all_vod_rows(movie_id=ident, season_id=key):
                    episode = identifier(entry.get('id'))
                    if episode and not closed(entry):
                        episodes[f'{ident}/{key}/{episode}'] = f"{season} · {entry.get('name') or episode}"
            elif item.get('cmd'):
                episodes[f'{ident}/{key}'] = str(item.get('name') or '正片')
        if not episodes:
            raise ValueError('Stalker 沒有可播放的影片或集數')
        with self.lock:
            card = self.cards.get(ident, {'vod_id': ident})
        return {**card, 'vod_play_from': 'Stalker Portal',
                'vod_play_url': '#'.join(f'{episode_name(name)}${key}' for key, name in episodes.items())}

    def playerContent(self, flag, id, vipFlags):
        if id.startswith('movie/'):
            return self.vod_link(self.find_movie(id))
        parts = unquote(id).split('/')
        if len(parts) not in (2, 3) or not all(identifier(part) for part in parts):
            raise ValueError('Stalker 播放識別碼無效')
        movie, entry, *episode = parts
        params = {'movie_id': movie}
        if episode:
            params.update(season_id=entry, episode_id=episode[0])
        for row in self.all_vod_rows(**params):
            if closed(row) or not row.get('cmd') or str(row.get('video_id', movie)) != movie:
                continue
            if episode:
                if (enabled(row.get('is_file')) or row.get('file_type') == 'video') and str(row.get('series_id')) == episode[0]:
                    return self.vod_link(row)
            elif str(row.get('id')) == entry:
                return self.vod_link(row)
        raise ValueError('Stalker 沒有可播放的影片檔案')

    def vod_link(self, row):
        command = row['cmd']
        if not isinstance(command, str):
            raise ValueError('Stalker Portal 播放指令格式無效')
        if '://' in command and row.get('protocol') != 'custom':
            url = stream_url(self.endpoint(), command)
            if not url:
                raise ValueError('Stalker Portal 未提供可播放的 HTTP(S) 網址')
            return {'parse': 0, 'url': url}
        return self.create_link('vod', command)

    def create_link(self, kind, command):
        data = self.api(kind, 'create_link', cmd=command)
        url = stream_url(self.endpoint(), data.get('cmd')) if isinstance(data, dict) else ''
        if not url:
            raise ValueError('Stalker Portal 未提供可播放的 HTTP(S) 網址')
        result = {'parse': 0, 'url': url}
        tracks = data.get('subtitles')
        if kind != 'vod' or not isinstance(tracks, list):
            return result
        subtitles = []
        for row in tracks:
            if not isinstance(row, dict):
                continue
            file = stream_url(url, row.get('file'), relative=True)
            path = urlsplit(file).path.lower()
            mime = SUBTITLE_FORMATS.get('.' + path.rsplit('.', 1)[-1])
            if file and mime:
                language = str(row.get('lang') or '')
                subtitles.append({'url': file, 'name': language or '字幕', 'lang': language, 'format': mime})
        if subtitles:
            result['subs'] = subtitles
        return result

    def liveContent(self, url):
        genres = {str(row['id']): row['title'] for row in rows(self.api('itv', 'get_genres'))
                  if row.get('id') and row.get('title') and not enabled(row.get('censored'))}
        base = self.endpoint()
        channels = {}
        groups = {}
        for row in rows(self.api('itv', 'get_all_channels')):
            ident, name, command = identifier(row.get('id')), row.get('name'), row.get('cmd')
            if not ident or ident in channels or not name or not isinstance(command, str) or not command or closed(row):
                continue
            direct = stream_url(base, command, ('http', 'https', 'rtsp', 'udp', 'rtp'))
            parts = urlsplit(direct)
            temporary = any(enabled(row.get(key)) for key in ('use_http_tmp_link', 'http_temp_link', 'use_load_balancing', 'wowza_tmp_link'))
            temporary = temporary or not parts.query and parts.path == f'/ch/{ident}'
            channel = {'name': name, 'number': str(row.get('number') or ''), 'tvgId': str(row.get('xmltv_id') or ident),
                       'logo': stream_url(base, row.get('logo'), relative=True), 'parse': 0}
            if temporary or not direct:
                channel.update(urls=[self.proxyUrl({'channel': ident})], format=LIVE_FORMATS[self.live_format])
            else:
                channel['urls'] = [direct]
            channels[ident] = command
            group = genres.get(str(row.get('tv_genre_id')), '其他')
            groups.setdefault(group, []).append(channel)
        self.channels = channels
        return [{'name': name, 'channel': entries} for name, entries in groups.items()]

    def proxy(self, params):
        ident = identifier(params.get('channel'))
        if ident and self.channels is None:
            self.liveContent('')
        command = self.channels.get(ident) if self.channels else None
        if not command:
            return [404, 'text/plain', '找不到 Stalker 直播頻道']
        link = self.create_link('itv', command)
        return [302, 'text/plain', '', {'Location': link['url'], 'Cache-Control': 'no-store'}]
