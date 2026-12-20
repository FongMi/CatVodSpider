import json
import re
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit
from uuid import uuid4

from base.spider import Spider as BaseSpider


PAGE_SIZE = 40
TICKS_PER_MS = 10_000
CLIENT_NAME = 'TV'
CLIENT_VERSION = '1.0'
LIBRARY_TYPES = 'Movie,Series,Video'
PLEX_LIBRARY = 'com.plexapp.plugins.library'
PLEX_LIBRARY_TYPES = {'movie': '1', 'show': '2'}
SUBTITLE_FORMATS = {'ass': 'text/x-ssa', 'srt': 'application/x-subrip', 'vtt': 'text/vtt'}


def subtitle_codec(value):
    codec = str(value or '').lower()
    return {'subrip': 'srt', 'webvtt': 'vtt', 'ssa': 'ass'}.get(codec, codec)


def page_number(value):
    return max(1, int(value or 1))


def filter_row(key, name, choices, default='全部'):
    return {'key': key, 'name': name, 'value': [{'n': default, 'v': ''}] +
            [{'n': label, 'v': value} for label, value in choices]}


def year_value(value):
    return value if isinstance(value, str) and re.fullmatch(r'[0-9]{4}', value) else ''


def library_filters(genres, years):
    filters = []
    if genres:
        filters.append(filter_row('genre', '類型', sorted(genres.items(), key=lambda entry: entry[0].casefold())))
    years = {year for value in years if (year := year_value(str(value)))}
    if years:
        filters.append(filter_row('year', '年份', [(year, year) for year in sorted(years, reverse=True)]))
    filters.append(filter_row('watched', '觀看狀態', [('未看完', 'unwatched'), ('已看完', 'watched')]))
    filters.append(filter_row('sort', '排序', [('名稱', 'name'), ('最新加入', 'added'), ('上映日期', 'release')], '預設'))
    return filters


def segment(value):
    return quote(str(value), safe='')


def item_key(value):
    if not re.fullmatch(r'[A-Za-z0-9_-]+', str(value or '')):
        raise ValueError('媒體識別碼無效')
    return str(value)


def vod(ident, title, image=''):
    return {'vod_id': ident, 'vod_name': title, 'vod_pic': image}


def episodes(item, rows, source):
    names = [str(name).replace('#', '＃').replace('$', '＄') + '$' + segment(ident) for name, ident in rows]
    return {**item, 'vod_play_from': source, 'vod_play_url': '#'.join(names)}


def http_url(value):
    parts = urlsplit(value)
    return parts.scheme in ('http', 'https') and bool(parts.hostname) and parts.username is None and parts.password is None


def client_header(config, key, default):
    value = config.get(key, '')
    if not isinstance(value, str) or re.search(r'[^\x20-\x7e]|[,"=\\]', value):
        raise ValueError(f'ext.{key} 請使用可列印的 ASCII 字串，並避開逗號、引號、等號和反斜線')
    return value.strip() or default


def client_id(spider):
    key = 'media.client_id'
    ident = spider.local.get(key)
    if not isinstance(ident, str) or not re.fullmatch(r'[a-f0-9]{32}', ident):
        ident = uuid4().hex
        spider.local.set(key, ident)
    return ident


class MediaSource:
    def __init__(self, spider, config):
        self.spider = spider
        self.base = str(config.get('url') or '').strip().rstrip('/')
        self.headers = {}
        self.client = client_header(config, 'client', CLIENT_NAME)
        self.client_version = client_header(config, 'clientVersion', CLIENT_VERSION)

    def server(self):
        if not http_url(self.base) or urlsplit(self.base).query or urlsplit(self.base).fragment:
            raise ValueError('請在此站的 ext.url 設定伺服器 HTTP(S) 網址')
        return self.base

    def url(self, path):
        return self.server() + '/' + path.lstrip('/')

    def same_origin(self, url):
        base, target = urlsplit(self.server()), urlsplit(url)
        return http_url(url) and (base.scheme, base.netloc.lower()) == (target.scheme, target.netloc.lower())

    def json(self, path, params=None, headers=None):
        return self.spider.net.json(self.url(path), {
            'params': params or {}, 'headers': {**self.headers, **(headers or {})}, 'redirect': 0,
        })

    def report(self, path, payload, *, headers=None, params=None):
        response = self.spider.net.req(self.url(path), {
            'method': 'POST', 'redirect': 0, 'callTimeout': 4000, 'maxBytes': 4096, 'params': params or {},
            'headers': {**self.headers, **(headers or {}), 'Content-Type': 'application/json'},
            'body': json.dumps(payload),
        })
        return {'code': int(response.get('code') or 0)}

    def library_home(self, types, with_filters):
        result = {'class': types}
        if with_filters and types:
            ids = [entry['type_id'] for entry in types]
            choices = self.spider.net.map(ids, lambda ident, _: self.filters(ident))
            result['filters'] = dict(zip(ids, choices))
        return result

    def image(self, ident):
        return self.spider.proxyUrl({'image': ident})

    def asset(self, path, subtitle_format=None):
        from java import jclass

        limit = (4 if subtitle_format else 16) * 1024 * 1024
        try:
            with self.spider.net.openStream(self.url(path), {'headers': self.headers, 'redirect': 0}) as reader:
                code = reader.code
                if code != 200:
                    return [code if 400 <= code < 600 else 502, 'text/plain', '媒體附件讀取失敗']
                data = bytearray()
                while (chunk := reader.read(min(65536, limit + 1 - len(data)))) is not None:
                    data.extend(chunk)
                    if len(data) > limit:
                        return [413, 'text/plain', '媒體附件過大']
                return [200, subtitle_format or reader.contentType, bytes(data)]
        except jclass('java.io.IOException'):
            return [502, 'text/plain', '媒體附件讀取失敗']


class JellyfinSource(MediaSource):
    def __init__(self, spider, config, emby=False):
        super().__init__(spider, config)
        self.name = 'Emby' if emby else 'Jellyfin'
        self.emby = emby
        if emby and http_url(self.base) and not any((urlsplit(self.base).path, urlsplit(self.base).query, urlsplit(self.base).fragment)):
            self.base += '/emby'
        self.user_id = str(config.get('userId') or '')
        self.token = str(config.get('token') or '')
        username = str(config.get('username') or '').strip()
        if username or self.token:
            client, version = self.client, self.client_version
            if not self.emby:
                client, version = segment(client), segment(version)
            identity = f'Client="{client}", Device="Android", DeviceId="{client_id(spider)}", Version="{version}"'
            if emby:
                self.headers['X-Emby-Authorization'] = 'Emby ' + identity
            else:
                self.headers['Authorization'] = 'MediaBrowser ' + identity
            if username:
                self.user_id, self.token = self.login(username, str(config.get('password') or ''))
            if emby:
                self.headers['X-Emby-Token'] = self.token
            else:
                self.headers['Authorization'] += f', Token="{segment(self.token)}"'

    def login(self, username, password):
        response = self.spider.net.req(self.url('Users/AuthenticateByName'), {
            'method': 'POST', 'redirect': 0, 'callTimeout': 10000, 'maxBytes': 1024 * 1024,
            'headers': {**self.headers, 'Content-Type': 'application/json', 'Accept': 'application/json'},
            'body': json.dumps({'Username': username, 'Pw': password}),
        })
        code = int(response.get('code') or 0)
        if response.get('error'):
            raise ValueError(f'無法連線至 {self.name} 登入服務')
        if code in (401, 403):
            raise ValueError(f'{self.name} 拒絕登入（HTTP {code}），請檢查帳密與帳號權限')
        if code != 200:
            raise ValueError(f'{self.name} 登入失敗（HTTP {code}）')
        try:
            data = json.loads(response['content'])
            user_id = item_key(data['User']['Id'])
            token = data['AccessToken']
            if not isinstance(token, str) or not token.strip():
                raise ValueError
        except (KeyError, TypeError, ValueError):
            raise ValueError(f'{self.name} 登入回應無效') from None
        return user_id, token

    def account(self):
        if not self.user_id or not self.token:
            raise ValueError(f'請填寫 {self.name} 的 ext.username 與 ext.password，或 ext.userId 與 ext.token')
        return item_key(self.user_id)

    def home(self, with_filters=False):
        user = self.account()
        path = f'Users/{user}/Views' if self.emby else 'UserViews'
        data = self.json(path, {'userId': user} if not self.emby else None)
        libraries = [row for row in data['Items'] if row.get('CollectionType') in (None, 'movies', 'tvshows', 'mixed', 'homevideos')]
        types = [{'type_id': row['Id'], 'type_name': row['Name']} for row in libraries]
        return self.library_home(types, with_filters)

    def filters(self, ident):
        data = self.json('Items/Filters', {'UserId': self.account(), 'ParentId': item_key(ident),
                                          'IncludeItemTypes': LIBRARY_TYPES})
        genres = {name: name for name in data.get('Genres') or [] if isinstance(name, str) and name.strip() and '|' not in name}
        return library_filters(genres, data.get('Years') or [])

    def browse(self, number, **query):
        user = self.account()
        path = f'Users/{user}/Items' if self.emby else 'Items'
        params = {'userId': user, 'Recursive': True, 'IncludeItemTypes': LIBRARY_TYPES,
                  'StartIndex': (number - 1) * PAGE_SIZE, 'Limit': PAGE_SIZE, 'SortBy': 'SortName', **query}
        return self.json(path, params)

    def card(self, row):
        ident = row['Id']
        picture = self.image(ident) if (row.get('ImageTags') or {}).get('Primary') else ''
        return {**vod(ident, row['Name'], picture), 'vod_year': str(row.get('ProductionYear') or ''),
                'vod_content': row.get('Overview') or ''}

    def category(self, ident, number, filters=None):
        filters = filters or {}
        query = {'ParentId': item_key(ident)}
        genre, year = filters.get('genre'), year_value(filters.get('year'))
        if isinstance(genre, str) and genre.strip() and '|' not in genre:
            query['Genres'] = genre
        if year:
            query['Years'] = year
        watched = filters.get('watched')
        if watched in ('watched', 'unwatched'):
            query['IsPlayed'] = 'true' if watched == 'watched' else 'false'
        sort = {'added': 'DateCreated', 'release': 'PremiereDate'}.get(filters.get('sort'))
        if sort:
            query.update({'SortBy': sort + ',SortName', 'SortOrder': 'Descending,Ascending'})
        return self.catalog_page(number, **query)

    def search(self, key, number):
        return self.catalog_page(number, SearchTerm=key)

    def catalog_page(self, number, **query):
        data = self.browse(number, **query)
        items = [self.card(row) for row in data['Items']]
        return self.spider.page(items, number, PAGE_SIZE, data['TotalRecordCount'])

    def item_request(self, ident, user):
        if self.emby:
            return f'Users/{user}/Items/{ident}', {}
        return f'Items/{ident}', {'userId': user}

    def resume_position(self, ident, user):
        path, params = self.item_request(ident, user)
        response = self.spider.net.req(self.url(path), {
            'params': params, 'headers': self.headers, 'redirect': 0, 'callTimeout': 2000,
        })
        if response.get('error') or response.get('code') != 200:
            return None
        try:
            item = json.loads(response['content'])
        except (TypeError, ValueError):
            return None
        data = item.get('UserData') if isinstance(item, dict) else None
        ticks = data.get('PlaybackPositionTicks') if isinstance(data, dict) else None
        return ticks // TICKS_PER_MS if type(ticks) is int and ticks >= TICKS_PER_MS else None

    def detail(self, ident):
        user, ident = self.account(), item_key(ident)
        row = self.json(*self.item_request(ident, user))
        if row.get('Type') != 'Series':
            return episodes(self.card(row), [('正片', ident)], self.name)
        items = []
        number = 1
        while True:
            data = self.browse(number, ParentId=ident, IncludeItemTypes='Episode', SortBy='ParentIndexNumber,IndexNumber')
            chunk = data['Items']
            items.extend(chunk)
            if not chunk or len(items) >= data['TotalRecordCount']:
                break
            number += 1
        return episodes(self.card(row), [(entry['Name'], entry['Id']) for entry in items], self.name)

    def play(self, ident):
        user, ident = self.account(), item_key(ident)
        data = self.json(f'Items/{ident}/PlaybackInfo', {'UserId': user})
        error = data.get('ErrorCode')
        if error:
            reason = {
                'NotAllowed': '帳號無權播放',
                'NoCompatibleStream': '伺服器未提供相容的串流',
                'RateLimitExceeded': '播放請求超過伺服器限制',
            }.get(str(error))
            if reason:
                raise ValueError(f'{self.name}：{reason}（{error}）')
            raise ValueError(f'{self.name} 播放資訊錯誤')
        sources = data['MediaSources']
        source = next((item for item in sources if item.get('SupportsDirectPlay') and not item.get('RequiresOpening')), None)
        if source is None:
            raise ValueError(f'此媒體未提供 {self.name} 直連片源')
        media_id = item_key(source['Id'])
        session_id = data.get('PlaySessionId')
        if not isinstance(session_id, str) or not session_id.strip():
            if self.emby:
                raise ValueError('Emby 未提供有效的 PlaySessionId')
            session_id = None
        params = {'Static': 'true', 'MediaSourceId': media_id}
        report = {'ItemId': ident, 'MediaSourceId': media_id}
        if session_id:
            report['PlaySessionId'] = params['PlaySessionId'] = session_id
        url = self.url(f'Videos/{ident}/stream') + '?' + urlencode(params)
        result = {'parse': 0, 'url': url, 'header': self.headers, 'playbackReport': report}
        position = self.resume_position(ident, user)
        if position is not None:
            result['position'] = position
        subtitles = []
        for track in source.get('MediaStreams') or []:
            codec = subtitle_codec(track.get('Codec'))
            if track.get('Type') != 'Subtitle' or not track.get('IsExternal') or codec not in SUBTITLE_FORMATS:
                continue
            index = int(track['Index'])
            sub_path = f'Videos/{ident}/{media_id}/Subtitles/{index}/Stream.{codec}'
            subtitles.append({'url': self.spider.proxyUrl({'subtitle': sub_path}), 'name': track.get('DisplayTitle') or codec,
                              'lang': track.get('Language') or '', 'format': SUBTITLE_FORMATS[codec]})
        if subtitles:
            result['subs'] = subtitles
        return result

    def playback(self, action):
        event = action['event']
        item = action['item']
        body = {'ItemId': item_key(item['ItemId']), 'MediaSourceId': item_key(item['MediaSourceId']),
                'CanSeek': action['canSeek'], 'PositionTicks': action['positionMs'] * TICKS_PER_MS, 'PlayMethod': 'DirectPlay',
                'IsPaused': action['state'] == 'paused'}
        if item.get('PlaySessionId'):
            body['PlaySessionId'] = item['PlaySessionId']
        path = {'start': 'Sessions/Playing', 'stop': 'Sessions/Playing/Stopped'}.get(event, 'Sessions/Playing/Progress')
        if self.emby and path.endswith('/Progress'):
            body['EventName'] = {'pause': 'Pause', 'resume': 'Unpause'}.get(event, 'TimeUpdate')
        return self.report(path, body)

    def proxy(self, ident):
        return self.asset(f'Items/{item_key(ident)}/Images/Primary?maxWidth=320')


class PlexSource(MediaSource):
    def __init__(self, spider, config):
        super().__init__(spider, config)
        self.features = None
        token = str(config.get('token') or '')
        if token:
            self.headers.update({'X-Plex-Token': token, 'X-Plex-Client-Identifier': client_id(spider)})
        self.headers.update({'Accept': 'application/json', 'X-Plex-Product': self.client,
                             'X-Plex-Platform': 'Android', 'X-Plex-Version': self.client_version})

    def require_token(self):
        if not self.headers.get('X-Plex-Token'):
            raise ValueError('請填寫 Plex 的 ext.token')

    def endpoint(self, key, parent=''):
        parts = urlsplit(key)
        path = parts.path
        prefix = urlsplit(self.server()).path.rstrip('/') + '/'
        if parts.scheme or parts.netloc:
            if not self.same_origin(key) or not path.startswith(prefix):
                raise ValueError('Plex API 網址超出設定的伺服器')
            path = path[len(prefix):]
        elif path.startswith('/'):
            path = path[len(prefix):] if path.startswith(prefix) else path.lstrip('/')
        elif parent:
            path = f"{parent.rstrip('/')}/{path}"
        decoded = unquote(path)
        if not parts.path or parts.fragment or decoded.startswith('/') or any(
                part in ('.', '..') for part in decoded.split('/')) or '\\' in decoded:
            raise ValueError('Plex API 路徑無效')
        return path, dict(parse_qsl(parts.query, keep_blank_values=True))

    def container(self, key, params=None, parent=''):
        self.require_token()
        path, query = self.endpoint(key, parent)
        return self.json(path, {**query, **(params or {})})['MediaContainer']

    def provider_features(self, refresh=False):
        if self.features is None or refresh:
            data = self.container('media/providers')
            library = next((row for row in data.get('MediaProvider', []) if row.get('identifier') == PLEX_LIBRARY), None)
            if library is None:
                raise ValueError('Plex 未提供本機媒體庫')
            self.features = {row['type']: row for row in library.get('Feature', [])}
        return self.features

    def feature(self, kind):
        feature = self.provider_features().get(kind)
        if feature is None:
            raise ValueError(f'Plex 媒體庫未提供 {kind} API')
        return feature

    def sections(self):
        return {str(row['id']): row for row in self.feature('content').get('Directory', [])
                if row.get('type') in PLEX_LIBRARY_TYPES}

    def section(self, ident):
        section = self.sections().get(item_key(ident))
        if section is None:
            raise ValueError('找不到 Plex 媒體庫分類')
        return section

    def home(self, with_filters=False):
        self.provider_features(refresh=True)
        types = [{'type_id': ident, 'type_name': row['title']} for ident, row in self.sections().items()]
        return self.library_home(types, with_filters)

    def filters(self, ident):
        section = self.section(ident)
        parent, _ = self.endpoint(section['key'])
        details = self.container(section['key'], {'includeDetails': 1})
        kind = PLEX_LIBRARY_TYPES[section['type']]
        library_type = next((row for row in details.get('Directory', []) if str(row.get('type')) == kind), {})
        filters = {row['filter']: row['key'] for row in library_type.get('Filter', [])
                   if row.get('filter') in ('genre', 'year') and row.get('key')}
        genres = self.filter_choices(filters.get('genre'), parent)
        years = self.filter_choices(filters.get('year'), parent)
        return library_filters({row['title']: str(row['key']) for row in genres
                                if row.get('title') and re.fullmatch(r'[0-9]+', str(row.get('key')))},
                               [row['key'] for row in years if 'key' in row])

    def filter_choices(self, key, parent):
        if not key:
            return []
        return self.container(key, parent=parent).get('Directory') or []

    def item_path(self, ident):
        path, _ = self.endpoint(self.feature('metadata')['key'])
        return f"{path.rstrip('/')}/{item_key(ident)}"

    def card(self, row):
        ident = str(row['ratingKey'])
        return {**vod(ident, row['title'], self.image(ident) if row.get('thumb') else ''),
                'vod_content': row.get('summary') or '', 'vod_year': str(row.get('year') or '')}

    def request_page(self, path, offset, size, params):
        self.require_token()
        headers = {**self.headers, 'X-Plex-Container-Start': str(offset), 'X-Plex-Container-Size': str(size)}
        response = self.spider.net.req(self.url(path), {'headers': headers, 'params': params or {}, 'redirect': 0})
        code = int(response.get('code') or 0)
        if response.get('error') or not 200 <= code < 300:
            raise ValueError(f'Plex 請求失敗（HTTP {code}）')
        data = json.loads(response['content'])['MediaContainer']
        headers = {key.lower(): value for key, value in (response.get('headers') or {}).items()}
        start = data.get('offset', headers.get('x-plex-container-start'))
        total = data.get('totalSize', headers.get('x-plex-container-total-size'))
        return (data.get('Metadata', []), int(start) if start is not None else None,
                int(total) if total is not None else None)

    def metadata(self, path, number, params=None):
        offset = (number - 1) * PAGE_SIZE
        rows, start, total = self.request_page(path, offset, PAGE_SIZE, params)
        paginated = start is not None or total is not None
        if start is None:
            is_page = total is not None and len(rows) < total and len(rows) <= PAGE_SIZE
            start = offset if is_page else 0
        if start == 0 and rows and (offset or len(rows) > PAGE_SIZE) and (total is None or len(rows) == total):
            return self.spider.page(rows, number, PAGE_SIZE)
        if start != offset and rows:
            raise ValueError('Plex 分頁起點與請求不符')
        size = PAGE_SIZE if total is None else min(PAGE_SIZE, max(0, total - offset))
        if total is not None and size and not rows:
            raise ValueError('Plex 分頁資料不足')
        while paginated and 0 < len(rows) < size:
            next_offset = offset + len(rows)
            chunk, start, _ = self.request_page(path, next_offset, size - len(rows), params)
            if not chunk and total is None:
                break
            if not chunk or start not in (None, next_offset):
                raise ValueError('Plex 分頁資料不足或起點不符')
            rows.extend(chunk)
        if total is None:
            pagecount = number + 1 if len(rows) >= PAGE_SIZE else number
            return {'list': rows[:PAGE_SIZE], 'page': number, 'pagecount': pagecount, 'limit': PAGE_SIZE}
        return self.spider.page(rows[:size], number, PAGE_SIZE, total)

    def category(self, ident, number, filters=None):
        filters = filters or {}
        params = {}
        genre, year = filters.get('genre'), year_value(filters.get('year'))
        if isinstance(genre, str) and re.fullmatch(r'[0-9]+', genre):
            params['genre'] = genre
        if year:
            params['year'] = year
        watched = filters.get('watched')
        if watched in ('watched', 'unwatched'):
            params['unwatched'] = '1' if watched == 'unwatched' else '0'
        sort = {'name': 'titleSort', 'added': 'addedAt:desc,titleSort', 'release': 'originallyAvailableAt:desc,titleSort'}.get(filters.get('sort'))
        if sort:
            params['sort'] = sort
        section = self.section(ident)
        pivot = next((row for row in section.get('Pivot', []) if row.get('id') == 'library'), None)
        if pivot is None:
            raise ValueError('Plex 未提供媒體庫瀏覽路徑')
        parent, _ = self.endpoint(section['key'])
        path, query = self.endpoint(pivot['key'], parent)
        data = self.metadata(path, number, {**query, **params})
        return {**data, 'list': [self.card(row) for row in data['list']]}

    def search(self, key, number):
        data = self.container(self.feature('search')['key'], {'query': key, 'limit': 100})
        rows = {}
        for hub in data.get('Hub', []):
            for item in hub.get('Metadata', []):
                if item.get('type') in ('movie', 'show'):
                    rows.setdefault(str(item['ratingKey']), item)
        return self.spider.page([self.card(row) for row in rows.values()], number, PAGE_SIZE)

    def item(self, ident):
        items = self.container(self.item_path(ident)).get('Metadata', [])
        if not items:
            raise ValueError('找不到 Plex 媒體')
        return items[0]

    def detail(self, ident):
        row = self.item(ident)
        if row.get('type') != 'show':
            return episodes(self.card(row), [('正片', ident)], 'Plex')
        items = []
        number = 1
        while True:
            data = self.metadata(self.item_path(ident) + '/allLeaves', number)
            items.extend(data['list'])
            if not data['list'] or number >= data['pagecount']:
                break
            number += 1
        rows = [(f"S{int(item.get('parentIndex') or 0):02}E{int(item.get('index') or 0):02} {item['title']}", str(item['ratingKey'])) for item in items]
        return episodes(self.card(row), rows, 'Plex')

    def play(self, ident):
        ident = item_key(ident)
        item = self.item(ident)
        for media in item.get('Media', []):
            parts = media.get('Part') or []
            if len(parts) != 1 or not parts[0].get('key'):
                continue
            key = parts[0]['key']
            try:
                path, _ = self.endpoint(key)
            except ValueError:
                continue
            url = self.url(path)
            query = urlsplit(key).query
            if query:
                url += '?' + query
            result = {'parse': 0, 'url': url, 'header': self.headers, 'playbackReport': {
                'ratingKey': ident, 'duration': int(media.get('duration') or item.get('duration') or 0),
            }}
            position = item.get('viewOffset')
            if type(position) is int and position > 0:
                result['position'] = position
            subtitles = self.subtitles(parts[0])
            if subtitles:
                result['subs'] = subtitles
            return result
        raise ValueError('此 Plex 媒體沒有可直接播放的單一檔案')

    def subtitles(self, part):
        subtitles = []
        seen = set()
        for track in part.get('Stream') or []:
            if track.get('streamType') not in (3, '3') or not track.get('key'):
                continue
            try:
                path, _ = self.endpoint(track['key'])
            except ValueError:
                continue
            match = re.fullmatch(r'library/streams/\d+(?:\.([A-Za-z0-9]+))?', path)
            codec = subtitle_codec(track.get('codec') or (match.group(1) if match else ''))
            if not match or codec not in SUBTITLE_FORMATS or path in seen:
                continue
            seen.add(path)
            subtitles.append({'url': self.spider.proxyUrl({'plexSubtitle': path, 'codec': codec}),
                              'name': track.get('displayTitle') or track.get('title') or track.get('language') or codec,
                              'lang': track.get('languageTag') or track.get('languageCode') or '',
                              'format': SUBTITLE_FORMATS[codec]})
        return subtitles

    def playback(self, action):
        item = action['item']
        ident = item_key(item['ratingKey'])
        path, query = self.endpoint(self.feature('timeline')['key'])
        params = {**query, 'identifier': PLEX_LIBRARY, 'key': '/' + self.item_path(ident),
                  'ratingKey': ident, 'state': action['state'], 'time': action['positionMs'],
                  'duration': action['durationMs'] or item['duration']}
        return self.report(path, {}, headers={'X-Plex-Session-Identifier': action['sessionId']}, params=params)

    def proxy(self, ident):
        return self.asset(self.item_path(ident) + '/thumb')


class Spider(BaseSpider):
    def init(self, extend=''):
        config = json.loads(extend) if extend else {}
        kind = config.get('source')
        if kind in ('jellyfin', 'emby'):
            self.source = JellyfinSource(self, config, emby=kind == 'emby')
        elif kind == 'plex':
            self.source = PlexSource(self, config)
        else:
            raise ValueError('未知的媒體伺服器來源')

    def homeContent(self, filter):
        return self.source.home(filter)

    def categoryContent(self, tid, pg, filter, extend):
        filters = extend if filter and isinstance(extend, dict) else {}
        return self.source.category(tid, page_number(pg), filters)

    def searchContent(self, key, quick, pg='1'):
        return self.source.search(key, page_number(pg))

    def detailContent(self, ids):
        return {'list': [self.source.detail(ident) for ident in ids]}

    def playerContent(self, flag, id, vipFlags):
        return self.source.play(unquote(id))

    def action(self, action):
        data = json.loads(action)
        if data.get('type') == 'playbackReport':
            return self.source.playback(data)
        return {}

    def proxy(self, params):
        if 'image' in params:
            return self.source.proxy(params['image'])
        caption = params.get('subtitle') or ''
        if isinstance(self.source, JellyfinSource):
            match = re.fullmatch(r'Videos/[A-Za-z0-9_-]+/[A-Za-z0-9_-]+/Subtitles/\d+/Stream\.(ass|srt|vtt)', caption)
            if match:
                return self.source.asset(caption, SUBTITLE_FORMATS[match.group(1)])
        if isinstance(self.source, PlexSource):
            path = params.get('plexSubtitle') or ''
            mime = SUBTITLE_FORMATS.get(params.get('codec'))
            if mime and re.fullmatch(r'library/streams/\d+(?:\.[A-Za-z0-9]+)?', path):
                return self.source.asset(path, mime)
        return [404, 'text/plain', '']
