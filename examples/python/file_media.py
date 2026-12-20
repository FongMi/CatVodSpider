import base64
import json
import mimetypes
import re
import stat
from contextlib import ExitStack, contextmanager
from datetime import datetime
from email.utils import parsedate_to_datetime
from pathlib import Path, PurePosixPath
from urllib.parse import quote, unquote, urljoin, urlsplit
from xml.etree import ElementTree as XML
from xml.sax.saxutils import escape

from base.spider import Spider as BaseSpider


PAGE_SIZE = 40
PLAYLIST = 'playlist:'
PLAYLIST_NAME = '播放此資料夾'
VIDEO_EXTENSIONS = set('mp4 mkv webm avi mov m4v mpg mpeg ts m2ts mts wmv flv m3u8 mpd'.split())
AUDIO_EXTENSIONS = set('mp3 m4a aac flac ogg opus wav wma ac3'.split())
MEDIA_EXTENSIONS = VIDEO_EXTENSIONS | AUDIO_EXTENSIONS
SUBTITLE_FORMATS = {'ass': 'text/x-ssa', 'ssa': 'text/x-ssa', 'srt': 'application/x-subrip', 'vtt': 'text/vtt'}
SUBTITLE_MAX_BYTES = 4 * 1024 * 1024
POSTER_FORMATS = {'jpg': 'image/jpeg', 'jpeg': 'image/jpeg', 'png': 'image/png', 'webp': 'image/webp'}
POSTER_MAX_BYTES = 8 * 1024 * 1024
DIRECTORY_EXTENSIONS = MEDIA_EXTENSIONS | POSTER_FORMATS.keys()
SMB_INVALID_NAME = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
FOLDER_ICON = (
    'data:image/png;base64,'
    'iVBORw0KGgoAAAANSUhEUgAAADAAAAAwCAYAAABXAvmHAAAAAXNSR0IArs4c6QAAAARnQU1BAACx'
    'jwv8YQUAAAAJcEhZcwAADsMAAA7DAcdvqGQAAAEnSURBVGhD7dghTgNRFIXhc16DQyARLICQQSJw'
    '3UFTwQ5YAJUIdCUkLISQkCokogmiIQyOBXQBo5phDgbMfQ0hkM6dSe8nzzXzZzqmQAghhG1GOwCA'
    'yrNdcTWFNCRZ2PtP1GCSju9v7L4pWcDXwz8TOLS332ozItlBXE3/8/AAwITr5nV0YfdNyAIgDe30'
    'F21F5D+ht5Hs5klSCWJO1VcsZkt7z99Ax5AsCJ6LO4vmZXxg750P+EZgH4OPW7v3JgAAQGTfZ68C'
    'CO7ZrVcB60SAtwjwFgHeIsBbBHiLAG8R4C0CvEWAtyxAwLvdukJQZbcsANCTXTpDnNspC6DqSwHZ'
    'P2DeBFVIaWL3PKCYLVGnEwEP615Z2wRVEh7BwWk6uivtPYQQwnb7BDR1UWRn4PTbAAAAAElFTkSu'
    'QmCC'
)


class SearchUnavailable(ValueError):
    pass


def page_number(value):
    return max(1, int(value or 1))


def page(items, number, total):
    return {'list': items, 'page': number, 'pagecount': (total + PAGE_SIZE - 1) // PAGE_SIZE, 'limit': PAGE_SIZE, 'total': total}


def search_page(items, number):
    items = sorted(items, key=lambda row: (row['vod_name'].casefold(), row['vod_id']))
    start = (number - 1) * PAGE_SIZE
    return page(items[start:start + PAGE_SIZE], number, len(items))


def folder_filters(sortable, metadata_sort=False):
    filters = [{'key': 'kind', 'name': '項目類型', 'value': [
        {'n': '全部', 'v': ''}, {'n': '資料夾', 'v': 'folder'},
        {'n': '影片', 'v': 'video'}, {'n': '音訊', 'v': 'audio'},
    ]}]
    if sortable:
        order = [{'n': '名稱遞增', 'v': ''}, {'n': '名稱遞減', 'v': 'descending'}]
        if metadata_sort:
            order.extend([{'n': '由小到大', 'v': 'size'}, {'n': '由大到小', 'v': 'size-desc'},
                          {'n': '最早修改', 'v': 'modified'}, {'n': '最近修改', 'v': 'modified-desc'}])
        filters.append({'key': 'sort', 'name': '排序', 'value': order})
    return filters


def directory_items(items, filters):
    kind = filters.get('kind')
    extensions = {'video': VIDEO_EXTENSIONS, 'audio': AUDIO_EXTENSIONS}.get(kind)
    if kind == 'folder':
        items = [row for row in items if row.get('vod_tag') == 'folder']
    elif extensions is not None:
        items = [row for row in items if row.get('vod_tag') == 'folder' or
                 PurePosixPath(media_path(row['vod_id'])).suffix.lower().lstrip('.') in extensions]
    sort = filters.get('sort') or ''
    items.sort(key=lambda row: row['vod_name'].casefold(), reverse=sort == 'descending')
    field = sort.removesuffix('-desc')
    if field in ('size', 'modified'):
        key = '_' + field
        order = -1 if sort.endswith('-desc') else 1
        items.sort(key=lambda row: (key not in row, order * row.get(key, 0)))
    items.sort(key=lambda row: row.get('vod_tag') != 'folder')
    return [{key: value for key, value in row.items() if key not in ('_size', '_modified')} for row in items]


def playlist_id(ident, filters):
    kind = filters.get('kind')
    sort = filters.get('sort')
    kind = kind if kind in ('audio', 'video') else ''
    sort = sort if sort in ('descending', 'size', 'size-desc', 'modified', 'modified-desc') else ''
    return PLAYLIST + ':'.join((kind, sort, ident))


def segment(value):
    return quote(str(value), safe='')


def item_key(value):
    if not re.fullmatch(r'[A-Za-z0-9_-]+', str(value or '')):
        raise ValueError('媒體識別碼無效')
    return str(value)


def vod(ident, title, image='', folder=False):
    item = {'vod_id': ident, 'vod_name': title, 'vod_pic': image}
    if folder:
        item.update(vod_tag='folder', vod_pic=image or FOLDER_ICON)
    return item


def episodes(item, rows, source):
    names = [str(name).replace('#', '＃').replace('$', '＄') + '$' + segment(ident) for name, ident in rows]
    return {**item, 'vod_play_from': source, 'vod_play_url': '#'.join(names)}


def http_url(value):
    parts = urlsplit(value)
    return parts.scheme in ('http', 'https') and bool(parts.hostname) and parts.username is None and parts.password is None


def media_path(ident):
    path = unquote(ident)
    if not path.startswith('/') or any(part in ('.', '..') for part in path.split('/')) or '\\' in path or '\0' in path:
        raise ValueError('NAS 檔案路徑無效')
    return path


def subtitle_format(video, caption):
    video = PurePosixPath(video)
    caption = PurePosixPath(caption)
    stem = video.stem if video.suffix.lower()[1:] in MEDIA_EXTENSIONS else video.name
    name = caption.stem.casefold()
    stem = stem.casefold()
    if stem and (name == stem or name.startswith(stem + '.')):
        return SUBTITLE_FORMATS.get(caption.suffix.lower()[1:])


def sidecars(video, files, url_for):
    results = []
    for file in sorted(files, key=lambda path: path.name.casefold()):
        mime = subtitle_format(video, file)
        if mime:
            results.append({'url': url_for(file), 'name': file.stem, 'format': mime})
    return results


def add_subtitles(result, load):
    try:
        subs = load()
    except (OSError, ValueError, XML.ParseError) as error:
        print(f'外掛字幕清單讀取失敗（{type(error).__name__}）')
        return result
    if subs:
        result['subs'] = subs
    return result


class MediaSource:
    root_id = '/'
    sortable = True
    metadata_sort = False

    def __init__(self, spider, config):
        self.spider = spider
        self.base = str(config.get('url') or '').strip().rstrip('/')
        self.headers = {}

    def server(self):
        if not http_url(self.base) or urlsplit(self.base).query or urlsplit(self.base).fragment:
            raise ValueError('請在此站的 ext.url 設定伺服器 HTTP(S) 網址')
        return self.base

    def same_origin(self, url):
        base, target = urlsplit(self.server()), urlsplit(url)
        return http_url(url) and (base.scheme, base.netloc.lower()) == (target.scheme, target.netloc.lower())

    def request(self, url, method, headers, body):
        options = {'method': method, 'redirect': 0, 'headers': {**self.headers, **(headers or {})}}
        if body is not None:
            options['body'] = body
        return self.spider.net.req(url, options)

    def xml(self, url, method='GET', headers=None, body=None, *, expected_code=None):
        return self.xml_response(self.request(url, method, headers, body), expected_code)

    @staticmethod
    def xml_response(response, expected_code=None):
        code = int(response.get('code') or 0)
        if response.get('error') or not 200 <= code < 300 or (expected_code is not None and code != expected_code):
            raise ValueError(f'媒體伺服器請求失敗（HTTP {code}）')
        return XML.fromstring(response['content'])

    def search(self, key, number):
        return page([], number, 0)

    def proxy(self, params):
        return [404, 'text/plain', '']


class DlnaSource(MediaSource):
    root_id = '0'
    sortable = False

    def __init__(self, spider, config):
        super().__init__(spider, config)
        self.description_url = str(config.get('url') or '').strip()
        self.control = None
        self.service = None
        self.resource_base = None
        self.search_caps = None

    def connect(self):
        location = self.resolve_url('', self.description_url)
        if not location or urlsplit(location).fragment:
            raise ValueError('請在此站的 ext.url 設定 DLNA 設備描述 HTTP(S) 網址')
        description = self.xml(location)
        hint = description.findtext('{*}URLBase', '').strip()
        base = self.resolve_url(location, hint) if hint else location
        if not base:
            raise ValueError('DLNA 描述的 URLBase 無效')
        for service in description.findall('.//{*}service'):
            kind = service.findtext('{*}serviceType', '').strip()
            if re.fullmatch(r'urn:schemas-upnp-org:service:ContentDirectory:\d+', kind):
                address = self.resolve_url(base, service.findtext('{*}controlURL'))
                if address:
                    self.service, self.resource_base, self.control = kind, base, address
                    return
        raise ValueError('找不到 DLNA ContentDirectory 服務')

    @staticmethod
    def resolve_url(base, value):
        value = (value or '').strip()
        if not value:
            return ''
        try:
            url = urljoin(base, value)
            return url if http_url(url) else ''
        except ValueError:
            return ''

    def home(self):
        if self.control is None:
            self.connect()
        return {'class': [{'type_id': self.root_id, 'type_name': '媒體目錄', 'type_flag': '1'}]}

    def browse(self, ident, flag, start=0, limit=0):
        values = {'ObjectID': ident, 'BrowseFlag': flag, 'Filter': '*', 'StartingIndex': str(start),
                  'RequestedCount': str(limit), 'SortCriteria': ''}
        return self.didl_result(self.soap('Browse', values))

    def soap(self, name, values):
        if self.control is None:
            self.connect()
        ns = 'http://schemas.xmlsoap.org/soap/envelope/'
        envelope = XML.Element(f'{{{ns}}}Envelope', {f'{{{ns}}}encodingStyle': 'http://schemas.xmlsoap.org/soap/encoding/'})
        action = XML.SubElement(XML.SubElement(envelope, f'{{{ns}}}Body'), f'{{{self.service}}}{name}')
        for key, value in values.items():
            XML.SubElement(action, key).text = value
        data = self.xml(self.control, 'POST', {'Content-Type': 'text/xml; charset=utf-8', 'SOAPAction': f'"{self.service}#{name}"'},
                        XML.tostring(envelope, encoding='unicode'))
        response = data.find(f'{{*}}Body/{{*}}{name}Response')
        if response is None:
            raise ValueError(f'DLNA 回應缺少 {name}Response')
        return response

    def didl_result(self, response):
        result = response.find('{*}Result')
        if result is None or len(result):
            raise ValueError('DLNA 回應缺少 DIDL-Lite 文字')
        count = response.findtext('{*}NumberReturned')
        total = response.findtext('{*}TotalMatches')
        total = int(total) if total is not None else None
        if total is not None and total < 0:
            raise ValueError('DLNA 回應的 TotalMatches 無效')
        text = (result.text or '').strip()
        rows = self.didl_rows(text) if text else []
        if (not text and count is None) or (count is not None and int(count) != len(rows)):
            raise ValueError('DLNA 回應的 NumberReturned 與 DIDL-Lite 不符')
        return rows, total

    @staticmethod
    def didl_rows(text):
        didl = XML.fromstring(text)
        if didl.tag.rsplit('}', 1)[-1] != 'DIDL-Lite':
            raise ValueError('DLNA 回應缺少 DIDL-Lite')
        return [row for row in didl if row.tag.rsplit('}', 1)[-1] in ('container', 'item')]

    def card(self, row):
        art = self.resolve_url(self.resource_base, row.findtext('{*}albumArtURI'))
        return vod(row.attrib['id'], row.findtext('{*}title') or row.attrib['id'],
                   art, row.tag.rsplit('}', 1)[-1] == 'container')

    def category(self, ident, number, filters=None):
        kind = (filters or {}).get('kind')
        if kind in ('folder', 'video', 'audio'):
            return self.filtered_category(ident, number, kind)
        return self.content_page(number, lambda offset, limit: self.browse(ident, 'BrowseDirectChildren', offset, limit))

    def search(self, key, number):
        if self.search_caps is None:
            caps = self.soap('GetSearchCapabilities', {}).find('{*}SearchCaps')
            if caps is None:
                raise ValueError('DLNA 回應缺少 SearchCaps')
            self.search_caps = {part.strip() for part in (caps.text or '').split(',')}
        if not self.search_caps.intersection(('dc:title', '*')):
            raise SearchUnavailable('此 DLNA 伺服器不支援標題搜尋')
        literal = key.replace('\\', '\\\\').replace('"', '\\"')
        return self.content_page(number, lambda offset, limit: self.title_matches(literal, offset, limit))

    def title_matches(self, literal, offset, limit):
        values = {'ContainerID': self.root_id, 'SearchCriteria': f'dc:title contains "{literal}"', 'Filter': '*',
                  'StartingIndex': str(offset), 'RequestedCount': str(limit), 'SortCriteria': ''}
        return self.didl_result(self.soap('Search', values))

    def content_page(self, number, fetch):
        start = (number - 1) * PAGE_SIZE
        items = {}
        while len(items) < PAGE_SIZE:
            offset = start + len(items)
            remaining = PAGE_SIZE - len(items)
            rows, total = fetch(offset, remaining)
            if len(rows) > remaining:
                raise ValueError('DLNA 回應超過 RequestedCount')
            for row in rows:
                ident = row.attrib['id']
                if ident in items:
                    raise ValueError('DLNA 分頁回傳重複的媒體項目')
                items[ident] = self.card(row)
            if not rows or (total and offset + len(rows) >= total):
                break
        entries = list(items.values())
        if total or (number == 1 and not items):
            return page(entries, number, total or 0)
        pagecount = number + int(len(items) == PAGE_SIZE) if items else number - 1
        return {'list': entries, 'page': number, 'pagecount': pagecount, 'limit': PAGE_SIZE}

    def filtered_category(self, ident, number, kind):
        start = (number - 1) * PAGE_SIZE
        end = start + PAGE_SIZE
        offset = 0
        matched = 0
        items = []
        page_starts = set()
        while True:
            rows, total = self.browse(ident, 'BrowseDirectChildren', offset, PAGE_SIZE)
            if len(rows) > PAGE_SIZE:
                raise ValueError('DLNA 回應超過 RequestedCount')
            if rows:
                first_id = rows[0].attrib['id']
                if first_id in page_starts:
                    raise ValueError('DLNA 回傳重複的目錄分頁')
                page_starts.add(first_id)
            for row in rows:
                if not self.matches(row, kind):
                    continue
                if matched == end:
                    return {'list': items, 'page': number, 'pagecount': number + 1, 'limit': PAGE_SIZE}
                if matched >= start:
                    items.append(self.card(row))
                matched += 1
            offset += len(rows)
            if not rows or (total and offset >= total):
                return page(items, number, matched)

    @staticmethod
    def matches(row, kind):
        if row.tag.rsplit('}', 1)[-1] == 'container':
            return True
        if kind == 'folder':
            return False
        media_class = row.findtext('{*}class', '').lower().split('.')
        if len(media_class) > 2 and media_class[2] in ('audioitem', 'videoitem', 'imageitem'):
            return media_class[2] == kind + 'item'
        for resource in row.findall('{*}res'):
            protocol = resource.get('protocolInfo', '').split(':', 3)
            if len(protocol) > 2 and protocol[2].lower().startswith(kind + '/'):
                return True
        return False

    def item(self, ident):
        rows, _ = self.browse(ident, 'BrowseMetadata')
        if len(rows) != 1:
            raise ValueError('找不到 DLNA 媒體')
        return rows[0]

    def detail(self, ident):
        return episodes(self.card(self.item(ident)), [('播放', ident)], 'DLNA')

    def play(self, ident):
        item = self.item(ident)
        result = self.select_resource(item)
        if result['format'].split('/', 1)[0].lower() == 'video':
            return add_subtitles(result, lambda: self.subtitles(item, result['url']))
        return result

    def select_resource(self, item):
        kind = item.findtext('{*}class', '').strip()
        preferred = 'audio' if kind == 'object.item.audioItem' or kind.startswith('object.item.audioItem.') else 'video'
        fallback = None
        for resource in item.findall('{*}res'):
            playable = self.playable_resource(resource)
            if playable is None:
                continue
            if playable['format'].split('/', 1)[0].lower() == preferred:
                return playable
            if fallback is None:
                fallback = playable
        if fallback is not None:
            return fallback
        raise ValueError('此 DLNA 項目沒有 HTTP 音訊或影片串流')

    def subtitles(self, item, video):
        result = {}
        for res in item:
            kind = res.tag.rsplit('}', 1)[-1]
            if kind not in ('res', 'CaptionInfo', 'CaptionInfoEx', 'subtitleFileUri'):
                continue
            url = self.subtitle_resource(res)
            if not url:
                continue
            codec = self.resource_name(url).suffix.lower()[1:]
            if kind != 'res' and codec not in SUBTITLE_FORMATS:
                codec = next((v.lower() for k, v in res.attrib.items() if k.rsplit('}', 1)[-1] == 'type'), '')
            mime = SUBTITLE_FORMATS.get(codec)
            if mime:
                name = self.resource_name(url).stem or codec
                result[url] = {'url': url, 'name': name, 'format': mime}
        if result or not item.get('parentID') or item.get('parentID') == '-1':
            return list(result.values())

        video_names = (self.resource_name(video), item.findtext('{*}title') or '')
        seen = set()
        offset = 0
        while True:
            rows, total = self.browse(item.get('parentID'), 'BrowseDirectChildren', offset, PAGE_SIZE)
            ids = {row.get('id') for row in rows}
            if not ids.difference(seen):
                break
            seen.update(ids)
            for row in rows:
                for res in row.findall('{*}res'):
                    url = self.subtitle_resource(res)
                    if not url:
                        continue
                    titles = (self.resource_name(url), PurePosixPath(row.findtext('{*}title') or ''))
                    for title in titles:
                        mime = next((value for video_name in video_names if (value := subtitle_format(video_name, title))), None)
                        if mime:
                            result[url] = {'url': url, 'name': title.stem, 'format': mime}
                            break
            offset += len(rows)
            if total and offset >= total:
                break
        return list(result.values())

    @staticmethod
    def resource_name(url):
        return PurePosixPath(unquote(urlsplit(url).path))

    def subtitle_resource(self, resource):
        protocol = resource.get('protocolInfo', '').split(':', 3)
        if len(protocol) == 4 and (protocol[0].lower() != 'http-get' or protocol[2].lower().startswith(('audio/', 'video/'))):
            return ''
        return self.resolve_url(self.resource_base, resource.text)

    def playable_resource(self, resource):
        protocol = resource.get('protocolInfo', '').split(':', 3)
        if len(protocol) != 4 or protocol[0].lower() != 'http-get':
            return None
        mime = protocol[2].strip()
        kind, _, subtype = mime.partition('/')
        if kind.lower() not in ('audio', 'video') or not subtype:
            return None
        url = self.resolve_url(self.resource_base, resource.text)
        return {'parse': 0, 'url': url, 'format': mime} if url else None


class DirectorySource(MediaSource):
    def __init__(self, spider, config):
        super().__init__(spider, config)
        self.mount = config.get('id')

    def catalog(self, ident, filters):
        items, images = [], []
        for row in self.list_directory(ident):
            if row.get('vod_tag') != 'folder':
                path = PurePosixPath(media_path(row['vod_id']))
                if path.suffix.lower()[1:] in POSTER_FORMATS:
                    images.append(path)
                    continue
            items.append(row)
        return directory_items(items, filters), images

    @staticmethod
    def poster_index(files):
        priority = tuple(POSTER_FORMATS)
        images = {}
        posters = (file for file in files if file.suffix.lower()[1:] in POSTER_FORMATS)
        for file in sorted(posters, key=lambda path: (priority.index(path.suffix.lower()[1:]), path.name)):
            images.setdefault((file.parent, file.stem.casefold()), file)
        return images

    def poster_url(self, ident, images):
        media = PurePosixPath(media_path(ident))
        image = images.get((media.parent, media.stem.casefold()))
        if image is None:
            return ''
        params = {'filePoster': quote(image.as_posix(), safe='/'), 'video': ident}
        if self.mount:
            params['mount'] = self.mount
        return self.spider.proxyUrl(params)

    def detail_poster(self, ident):
        media = PurePosixPath(media_path(ident))
        try:
            files = self.sidecar_files(media.parent, POSTER_FORMATS)
        except (OSError, ValueError, XML.ParseError):
            return ''
        return self.poster_url(ident, self.poster_index(files))

    def category(self, ident, number, filters=None):
        filters = filters or {}
        items, files = self.catalog(ident, filters)
        if sum(row.get('vod_tag') != 'folder' for row in items) > 1:
            items.insert(0, vod(playlist_id(ident, filters), PLAYLIST_NAME))
        start = (number - 1) * PAGE_SIZE
        rows = items[start:start + PAGE_SIZE]
        images = self.poster_index(files)
        if images:
            for row in rows:
                path = row['vod_id']
                if row.get('vod_tag') != 'folder' and not path.startswith(PLAYLIST):
                    row['vod_pic'] = self.poster_url(path, images) or row['vod_pic']
        return page(rows, number, len(items))

    def proxy(self, params):
        if 'filePoster' not in params:
            return super().proxy(params)
        try:
            media = PurePosixPath(media_path(params.get('video') or ''))
            image = PurePosixPath(media_path(params['filePoster'] or ''))
        except ValueError:
            return [404, 'text/plain', '']
        mime = POSTER_FORMATS.get(image.suffix.lower()[1:])
        if not mime or media.suffix.lower()[1:] not in MEDIA_EXTENSIONS:
            return [404, 'text/plain', '']
        if (image.parent, image.stem.casefold()) != (media.parent, media.stem.casefold()):
            return [404, 'text/plain', '']
        return self.asset_content(quote(image.as_posix(), safe='/'), mime, POSTER_MAX_BYTES)

    def playlist(self, ident, encode):
        kind, separator, pending = ident[len(PLAYLIST):].partition(':')
        sort, delimiter, directory = pending.partition(':')
        if not separator or not delimiter or not directory.startswith('/'):
            raise ValueError('資料夾播放清單無效')
        rows, _ = self.catalog(directory, {'kind': kind, 'sort': sort})
        clips = [(row['vod_name'], encode(row['vod_id'])) for row in rows if row.get('vod_tag') != 'folder']
        if not clips:
            raise ValueError('資料夾內沒有符合的媒體檔案')
        return episodes(vod(encode(ident), PLAYLIST_NAME), clips, '播放')


class NasSource(DirectorySource):
    def nas_subtitles(self, ident):
        video = PurePosixPath(media_path(ident))

        def url_for(file):
            params = {'fileSubtitle': quote(file.as_posix(), safe='/'), 'video': ident}
            if self.mount:
                params['mount'] = self.mount
            return self.spider.proxyUrl(params)

        return sidecars(video, self.sidecar_files(video.parent, SUBTITLE_FORMATS), url_for)

    def proxy(self, params):
        if 'fileSubtitle' not in params:
            return super().proxy(params)
        try:
            video = PurePosixPath(media_path(params.get('video') or ''))
            caption = PurePosixPath(media_path(params.get('fileSubtitle') or ''))
        except ValueError:
            return [404, 'text/plain', '']
        mime = subtitle_format(video, caption)
        if not mime or video.parent != caption.parent or video.suffix.lower()[1:] not in MEDIA_EXTENSIONS:
            return [404, 'text/plain', '']
        return self.asset_content(quote(caption.as_posix(), safe='/'), mime, SUBTITLE_MAX_BYTES)


class WebDavSource(NasSource):
    metadata_sort = True

    def __init__(self, spider, config):
        super().__init__(spider, config)
        self.proxy_media = config.get('proxyMedia') is True
        user = str(config.get('username') or '')
        if user:
            credentials = f"{user}:{config.get('password') or ''}".encode('utf-8')
            self.headers['Authorization'] = 'Basic ' + base64.b64encode(credentials).decode('ascii')

    def home(self):
        self.server()
        return {'class': [{'type_id': '/', 'type_name': 'NAS 目錄', 'type_flag': '1'}]}

    def file_url(self, ident):
        return self.server() + quote(media_path(ident), safe='/')

    def relative_path(self, url, href):
        if not href:
            return None
        target = urljoin(url, href)
        parts = urlsplit(target)
        if not self.same_origin(target) or parts.query or parts.fragment or '%2f' in parts.path.lower():
            return None
        try:
            path = media_path(parts.path)
        except ValueError:
            return None
        prefix = unquote(urlsplit(self.server()).path).rstrip('/') + '/'
        if path.startswith(prefix):
            return '/' + path[len(prefix):].rstrip('/')

    def card(self, response, path, extensions, metadata):
        properties = {}
        for propstat in response.findall('{DAV:}propstat'):
            status = propstat.findtext('{DAV:}status', '').split()
            props = propstat.find('{DAV:}prop')
            if status[1:2] == ['200'] and props is not None:
                properties.update((prop.tag, prop) for prop in props)
        resource_type = properties.get('{DAV:}resourcetype')
        if resource_type is None:
            return None
        folder = resource_type.find('{DAV:}collection') is not None
        if not folder and PurePosixPath(path).suffix.lower().lstrip('.') not in extensions:
            return None
        display_name = properties.get('{DAV:}displayname')
        name = display_name.text if display_name is not None and display_name.text else PurePosixPath(path).name
        item = vod(quote(path.rstrip('/') + ('/' if folder else ''), safe='/'), name, folder=folder)
        if metadata:
            size = properties.get('{DAV:}getcontentlength')
            if size is not None and re.fullmatch(r'[0-9]+', size.text or ''):
                item['_size'] = int(size.text)
            modified = properties.get('{DAV:}getlastmodified')
            if modified is not None and modified.text:
                try:
                    item['_modified'] = parsedate_to_datetime(modified.text).timestamp()
                except (ValueError, OverflowError, OSError):
                    pass
        return item

    def cards(self, ident, depth, extensions=MEDIA_EXTENSIONS, metadata=False):
        url = self.file_url(ident)
        headers = {'Depth': str(depth), 'Content-Type': 'application/xml; charset=utf-8'}
        props = '<displayname/><resourcetype/>'
        if metadata:
            props += '<getcontentlength/><getlastmodified/>'
        body = f'<propfind xmlns="DAV:"><prop>{props}</prop></propfind>'
        root = self.xml(url, 'PROPFIND', headers, body, expected_code=207)
        if root.tag != '{DAV:}multistatus':
            raise ValueError('WebDAV 目錄回應格式錯誤')
        requested = media_path(ident).rstrip('/') or '/'
        items = []
        for response in root.findall('{DAV:}response'):
            path = self.relative_path(url, response.findtext('{DAV:}href'))
            if path is None:
                continue
            if path == requested:
                status = response.findtext('{DAV:}status', '').split()
                if len(status) > 1 and status[1][:1] in ('4', '5'):
                    raise ValueError(f'WebDAV 媒體讀取失敗（HTTP {status[1]}）')
                if depth:
                    continue
            elif not depth or PurePosixPath(path).parent.as_posix() != requested:
                continue
            item = self.card(response, path, extensions, metadata)
            if item is not None:
                items.append(item)
        return items

    def list_directory(self, ident):
        return self.cards(ident, 1, DIRECTORY_EXTENSIONS, metadata=True)

    def search(self, key, number):
        url, scope = self.search_target()
        pattern = key.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
        body = (
            '<searchrequest xmlns="DAV:"><basicsearch>'
            '<select><prop><displayname/><resourcetype/></prop></select>'
            f'<from><scope><href>{escape(scope)}</href><depth>infinity</depth></scope></from>'
            f'<where><like><prop><displayname/></prop><literal>%{escape(pattern)}%</literal></like></where>'
            '</basicsearch></searchrequest>'
        )
        response = self.request(url, 'SEARCH', {'Content-Type': 'application/xml; charset=utf-8'}, body)
        if not response.get('error') and int(response.get('code') or 0) in (405, 501):
            raise SearchUnavailable('此 WebDAV 伺服器不支援 SEARCH')
        return search_page(self.search_cards(url, self.xml_response(response, 207)), number)

    def search_target(self):
        url = self.file_url('/')
        parts = urlsplit(url)
        match = re.fullmatch(r'(.*?/remote\.php/dav)(/files/[^/]+(?:/.*)?)', parts.path)
        if match:
            return parts._replace(path=match[1] + '/').geturl(), match[2].rstrip('/')
        return url, url

    def search_cards(self, url, root):
        if root.tag != '{DAV:}multistatus':
            raise ValueError('WebDAV 搜尋回應格式錯誤')
        items = {}
        for response in root.findall('{DAV:}response'):
            href = response.findtext('{DAV:}href')
            status = response.findtext('{DAV:}status', '').split()[1:2]
            if status == ['507'] and href and urljoin(url, href).rstrip('/') == url.rstrip('/'):
                raise ValueError('WebDAV 搜尋結果超過伺服器上限，請縮小搜尋範圍')
            path = self.relative_path(url, href)
            if not path or path == '/':
                continue
            item = self.card(response, path, MEDIA_EXTENSIONS, False)
            if item is not None:
                items[item['vod_id']] = item
        return items.values()

    def detail(self, ident):
        path = media_path(ident)
        media = PurePosixPath(path)
        siblings = []
        if not path.endswith('/') and media.suffix.lower()[1:] in MEDIA_EXTENSIONS:
            try:
                siblings = self.directory_cards(media.parent, DIRECTORY_EXTENSIONS)
            except (OSError, ValueError, XML.ParseError):
                pass
        item = next((row for row in siblings if media_path(row['vod_id']) == path), None)
        if item is None:
            rows = self.cards(ident, 0)
            if not rows:
                raise ValueError('找不到 WebDAV 媒體')
            item = rows[0]
        if item.get('vod_tag') != 'folder':
            files = (PurePosixPath(media_path(row['vod_id'])) for row in siblings if row.get('vod_tag') != 'folder')
            item['vod_pic'] = self.poster_url(ident, self.poster_index(files))
        return episodes(item, [('播放', ident)], 'NAS')

    def play(self, ident):
        url = self.file_url(ident)
        result = {'parse': 0, 'url': url, 'header': self.headers}
        if self.proxy_media:
            params = {'media': ident}
            if self.mount:
                params['mount'] = self.mount
            result = {'parse': 0, 'url': self.spider.proxyUrl(params)}
        mime = mimetypes.guess_type(urlsplit(url).path)[0]
        if mime and mime.split('/')[0] in ('audio', 'video'):
            result['format'] = mime
        return add_subtitles(result, lambda: self.nas_subtitles(ident))

    def proxy(self, params):
        if not self.proxy_media or 'media' not in params:
            return super().proxy(params)
        try:
            path = media_path(params['media'])
        except ValueError:
            return [404, 'text/plain', '']
        if PurePosixPath(path).suffix.lower().lstrip('.') not in MEDIA_EXTENSIONS:
            return [404, 'text/plain', '']
        allowed = ('range', 'if-range', 'referer', 'icy-metadata', 'accept-encoding', 'user-agent')
        headers = {key: value for key, value in params.items() if key.lower() in allowed}
        response = self.spider.net.stream(self.file_url(params['media']), {
            'headers': {**headers, **self.headers}, 'redirect': 0, 'timeout': 15000,
        })
        return [response['code'], response['contentType'], response['stream'], response['headers']]

    def directory_cards(self, parent, extensions):
        directory = quote(parent.as_posix().rstrip('/') + '/', safe='/')
        return self.cards(directory, 1, extensions)

    def sidecar_files(self, parent, extensions):
        return [PurePosixPath(media_path(row['vod_id'])) for row in self.directory_cards(parent, extensions)
                if row.get('vod_tag') != 'folder']

    def asset_content(self, ident, mime, max_bytes):
        from java import jclass

        try:
            with self.spider.net.openStream(self.file_url(ident), {'headers': self.headers, 'redirect': 0}) as reader:
                code = reader.code
                if code != 200:
                    return [code if 400 <= code < 600 else 502, 'text/plain', '檔案讀取失敗']
                data = bytearray()
                while (chunk := reader.read(min(65536, max_bytes + 1 - len(data)))) is not None:
                    data.extend(chunk)
                    if len(data) > max_bytes:
                        return [413, 'text/plain', '檔案過大']
                return [200, mime, bytes(data)]
        except jclass('java.io.IOException'):
            return [502, 'text/plain', '檔案讀取失敗']


class SambaSource(NasSource):
    def __init__(self, spider, config):
        super().__init__(spider, config)
        self.username = str(config.get('username') or '')
        self.password = str(config.get('password') or '')

    def server(self):
        try:
            parts = urlsplit(self.base)
            host, port = parts.hostname, parts.port
        except ValueError:
            raise ValueError('SMB 主機或連接埠無效') from None
        if parts.scheme != 'smb' or not host or re.search(r'[\\%\s]', host) or port == 0 or parts.username is not None or parts.query or parts.fragment:
            raise ValueError('請設定 smb://主機/分享名稱，帳密填在 ext.username 與 ext.password')
        root = self.path(parts.path or '/').strip('/')
        if not root:
            raise ValueError('請設定 SMB 分享名稱')
        if ':' in self.username:
            raise ValueError('SMB 帳號不能包含冒號')
        return parts, root.split('/')

    @staticmethod
    def valid_name(name):
        return bool(name) and not name.endswith(('.', ' ')) and not SMB_INVALID_NAME.search(name)

    def path(self, ident):
        path = media_path(ident)
        if path != '/' and not all(self.valid_name(part) for part in path[1:].removesuffix('/').split('/')):
            raise ValueError('SMB 檔案路徑無效')
        return path

    @contextmanager
    def share(self):
        from java import jclass

        parts, path = self.server()
        seconds = jclass('java.util.concurrent.TimeUnit').SECONDS
        settings = jclass('com.hierynomus.smbj.SmbConfig').builder().withTimeout(8, seconds).withSoTimeout(8, seconds).build()
        auth = jclass('com.hierynomus.smbj.auth.AuthenticationContext')
        credentials = auth(self.username, jclass('java.lang.String')(self.password).toCharArray(), None) if self.username else auth.guest()
        with ExitStack() as open_resources:
            client = jclass('com.hierynomus.smbj.SMBClient')(settings)
            open_resources.callback(client.close)
            connection = client.connect(parts.hostname, parts.port or 445)
            open_resources.callback(connection.close)
            session = connection.authenticate(credentials)
            open_resources.callback(session.close)
            share = session.connectShare(path[0])
            open_resources.callback(share.close)
            yield share, '\\'.join(path[1:])

    def home(self):
        self.server()
        return {'class': [{'type_id': '/', 'type_name': 'NAS 目錄', 'type_flag': '1'}]}

    def list_directory(self, ident, pattern=None, extensions=DIRECTORY_EXTENSIONS):
        path = self.path(ident).strip('/')
        items = []
        with self.share() as (share, root):
            directory = self.share_path(root, path)
            entries = share.list(directory, pattern) if pattern is not None else share.list(directory)
            for entry in entries.toArray():
                name = str(entry.getFileName())
                if not self.valid_name(name):
                    continue
                folder = bool(entry.getFileAttributes() & 0x10)
                if folder or PurePosixPath(name).suffix.lower()[1:] in extensions:
                    relative = '/' + '/'.join(part for part in (path, name) if part)
                    items.append(vod(quote(relative + ('/' if folder else ''), safe='/'), name, folder=folder))
        return items

    def search(self, key, number):
        if SMB_INVALID_NAME.search(key):
            return page([], number, 0)
        items = self.list_directory(self.root_id, f'*{key}*', MEDIA_EXTENSIONS)
        return search_page(items, number)

    @staticmethod
    def share_path(root, path):
        return '\\'.join(part for part in (root, path.strip('/').replace('/', '\\')) if part)

    def file_path(self, ident):
        path = self.path(ident)
        if path.endswith('/') or PurePosixPath(path).suffix.lower().lstrip('.') not in MEDIA_EXTENSIONS:
            raise ValueError('找不到 SMB 媒體')
        return path

    def detail(self, ident):
        path = self.file_path(ident)
        return episodes(vod(ident, PurePosixPath(path).name, self.detail_poster(ident)), [('播放', ident)], 'SMB')

    def play(self, ident):
        path = self.file_path(ident)
        parts, root = self.server()
        authority = parts.netloc
        if self.username:
            authority = f'{segment(self.username)}:{segment(self.password)}@{authority}'
        url = f'smb://{authority}' + quote('/' + '/'.join(root) + path, safe='/')
        return add_subtitles({'parse': 0, 'url': url}, lambda: self.nas_subtitles(ident))

    def sidecar_files(self, parent, extensions):
        from java import jclass

        try:
            with self.share() as (share, root):
                entries = share.list(self.share_path(root, parent.as_posix())).toArray()
                return [parent / name for entry in entries if not entry.getFileAttributes() & 0x10
                        and self.valid_name(name := str(entry.getFileName()))
                        and PurePosixPath(name).suffix.lower()[1:] in extensions]
        except jclass('java.lang.Exception') as error:
            raise OSError('SMB 目錄讀取失敗') from error

    def asset_content(self, ident, mime, max_bytes):
        from java import jarray, jbyte, jclass

        access = jclass('java.util.EnumSet')
        mask = jclass('com.hierynomus.msdtyp.AccessMask')
        share_access = jclass('com.hierynomus.mssmb2.SMB2ShareAccess')
        disposition = jclass('com.hierynomus.mssmb2.SMB2CreateDisposition')
        with self.share() as (share, root), ExitStack() as opened:
            path = self.share_path(root, self.path(ident))
            file = share.openFile(path, access.of(mask.GENERIC_READ), None, access.of(share_access.FILE_SHARE_READ),
                                  disposition.FILE_OPEN, None)
            opened.callback(file.close)
            length = int(file.getLength())
            if length > max_bytes:
                return [413, 'text/plain', '檔案過大']
            data = jarray(jbyte)(b'\0' * length)
            offset = 0
            while offset < length:
                count = file.read(data, offset, offset, length - offset)
                if count <= 0:
                    return [502, 'text/plain', '檔案讀取不完整']
                offset += count
            return [200, mime, bytes(data)]


class LocalSource(DirectorySource):
    def __init__(self, spider, config):
        super().__init__(spider, config)
        self.path = str(config.get('path') or 'Movies')

    def root(self):
        from java import jclass

        if jclass('android.os.Build$VERSION').SDK_INT >= 30:
            context = jclass('com.github.catvod.Runtime').context()
            manager = context.getSystemService('storage')
            directory = manager.getPrimaryStorageVolume().getDirectory()
        else:
            directory = jclass('android.os.Environment').getExternalStorageDirectory()
        if directory is None:
            raise ValueError('裝置的共用儲存空間未掛載')
        primary = Path(str(directory.getAbsolutePath())).resolve()
        root = (primary / self.path).resolve()
        if root.is_relative_to(primary):
            volume = primary
        elif len(root.parts) >= 3 and root.parts[1] == 'storage' and root.parts[2] not in ('emulated', 'self'):
            volume = Path(*root.parts[:3])
        else:
            raise ValueError('請選擇裝置的共用儲存空間或已掛載的外接磁碟')
        relative = root.relative_to(volume).parts
        if relative[:2] in (('Android', 'data'), ('Android', 'obb')):
            raise ValueError('請選擇可讀取的共用資料夾')
        if not root.is_dir():
            raise ValueError('找不到本機媒體資料夾')
        return root, volume

    def resolve(self, ident):
        root, volume = self.root()
        target = (root / media_path(ident).lstrip('/')).resolve()
        if not target.is_relative_to(root) or target.relative_to(volume).parts[:2] in (('Android', 'data'), ('Android', 'obb')):
            raise ValueError('本機檔案超出設定的資料夾')
        return target, root, volume

    def home(self):
        return {'class': [{'type_id': '/', 'type_name': '本機檔案', 'type_flag': '1'}]}

    def list_directory(self, ident):
        directory, root, volume = self.resolve(ident)
        items = []
        for child in directory.iterdir():
            if child.name.startswith('.') or child.relative_to(volume).parts[:2] in (('Android', 'data'), ('Android', 'obb')):
                continue
            try:
                info = child.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            folder = stat.S_ISDIR(info.st_mode)
            suffix = child.suffix.lower()[1:]
            if folder or stat.S_ISREG(info.st_mode) and suffix in DIRECTORY_EXTENSIONS:
                relative = '/' + child.relative_to(root).as_posix() + ('/' if folder else '')
                item = vod(quote(relative, safe='/'), child.name, folder=folder)
                item['vod_remarks'] = datetime.fromtimestamp(info.st_mtime).strftime('%Y/%m/%d %H:%M:%S')
                if not folder and suffix in VIDEO_EXTENSIONS:
                    params = {'thumbnail': item['vod_id']}
                    if self.mount:
                        params['mount'] = self.mount
                    item['vod_pic'] = self.spider.proxyUrl(params)
                items.append(item)
        return items

    def file(self, ident):
        target, _, _ = self.resolve(ident)
        if not target.is_file() or target.suffix.lower()[1:] not in MEDIA_EXTENSIONS:
            raise ValueError('找不到本機媒體檔案')
        return target

    def detail(self, ident):
        file = self.file(ident)
        return episodes(vod(ident, file.name, self.detail_poster(ident)), [('播放', ident)], '本機檔案')

    def sidecar_files(self, parent, extensions):
        directory, _, _ = self.resolve(quote(parent.as_posix(), safe='/'))
        return [parent / child.name for child in directory.iterdir() if child.suffix.lower()[1:] in extensions
                and not child.name.startswith('.') and not child.is_symlink() and child.is_file()]

    def asset_content(self, ident, mime, max_bytes):
        try:
            target, root, _ = self.resolve(ident)
            if target != root / media_path(ident).lstrip('/') or not target.is_file():
                return [404, 'text/plain', '']
            with target.open('rb') as stream:
                data = stream.read(max_bytes + 1)
        except (OSError, ValueError):
            return [404, 'text/plain', '']
        if len(data) > max_bytes:
            return [413, 'text/plain', '檔案過大']
        return [200, mime, data]

    def play(self, ident):
        file = self.file(ident)
        files = (child for child in file.parent.iterdir() if not child.is_symlink() and child.is_file())
        return {'parse': 0, 'url': file.as_uri(), 'subs': sidecars(file, files, Path.as_uri)}

    def proxy(self, params):
        ident = params.get('thumbnail')
        if not ident:
            return super().proxy(params)
        try:
            file = self.file(ident)
        except ValueError:
            return [404, 'text/plain', '']
        if file.suffix.lower()[1:] not in VIDEO_EXTENSIONS:
            return [404, 'text/plain', '']
        from java import jclass

        thumbs = jclass('android.media.ThumbnailUtils')
        if jclass('android.os.Build$VERSION').SDK_INT >= 29:
            try:
                bitmap = thumbs.createVideoThumbnail(jclass('java.io.File')(str(file)), jclass('android.util.Size')(320, 180), None)
            except jclass('java.io.IOException'):
                return [404, 'text/plain', '']
        else:
            bitmap = thumbs.createVideoThumbnail(str(file), jclass('android.provider.MediaStore$Images$Thumbnails').MINI_KIND)
        if bitmap is None:
            return [404, 'text/plain', '']
        output = jclass('java.io.ByteArrayOutputStream')()
        try:
            if not bitmap.compress(jclass('android.graphics.Bitmap$CompressFormat').JPEG, 85, output):
                return [404, 'text/plain', '']
            return [200, 'image/jpeg', bytes(output.toByteArray())]
        finally:
            output.close()
            bitmap.recycle()


def removable_volumes():
    from java import jclass

    context = jclass('com.github.catvod.Runtime').context()
    states = ('mounted', 'mounted_ro')
    if jclass('android.os.Build$VERSION').SDK_INT >= 30:
        manager = context.getSystemService('storage')
        for volume in manager.getStorageVolumes().toArray():
            if not volume.isRemovable() or volume.isEmulated() or str(volume.getState()) not in states:
                continue
            directory = volume.getDirectory()
            if directory is not None:
                label = str(volume.getDescription(context) or '')
                ident = str(volume.getUuid() or directory.getName())
                yield ident, label or f'外接儲存 {ident}', str(directory.getAbsolutePath())
        return

    environment = jclass('android.os.Environment')
    suffix = ('Android', 'data', str(context.getPackageName()), 'files')
    for directory in context.getExternalFilesDirs(None):
        if directory is None or not environment.isExternalStorageRemovable(directory):
            continue
        if str(environment.getExternalStorageState(directory)) not in states:
            continue
        path = Path(str(directory.getAbsolutePath()))
        if path.parts[-4:] == suffix:
            root = path.parents[3]
            yield root.name, f'外接儲存 {root.name}', str(root)


FILE_SOURCES = {'local': LocalSource, 'webdav': WebDavSource, 'smb': SambaSource, 'dlna': DlnaSource}


def file_source(config):
    kind = config.get('source') if isinstance(config, dict) else None
    source = FILE_SOURCES.get(kind) if isinstance(kind, str) else None
    if source is None:
        raise ValueError('檔案來源只支援 local、webdav、smb 和 dlna')
    return source


class FileLibrarySource:
    def __init__(self, spider, sources):
        self.spider = spider
        self.mounts = {}
        for row in sources:
            source = file_source(row)
            if source is not LocalSource and not str(row.get('url') or '').strip():
                continue
            key = item_key(row.get('id'))
            if key in self.mounts:
                raise ValueError('本機與區網來源的 id 不能重複')
            self.mounts[key] = (row.get('name') or key, source(spider, row))

    @staticmethod
    def encode(key, ident):
        return key + '/' + segment(ident)

    def external_mounts(self):
        for ident, label, path in removable_volumes():
            if re.fullmatch(r'[A-Za-z0-9_-]+', ident):
                key = 'external-' + ident.casefold()
                yield key, (label, LocalSource(self.spider, {'path': path, 'id': key}))

    def get_mount(self, key):
        mount = self.mounts.get(key)
        if mount is None and key and key.startswith('external-'):
            return dict(self.external_mounts()).get(key)
        return mount

    def route(self, ident):
        key, separator, value = ident.partition('/')
        mount = self.get_mount(key)
        if not separator or mount is None:
            raise ValueError('找不到指定的媒體來源')
        return key, mount[1], unquote(value)

    def home(self, with_filters=False):
        mounts = dict(self.mounts)
        for key, mount in self.external_mounts():
            mounts.setdefault(key, mount)
        types, filters = [], {}
        for key, (name, source) in mounts.items():
            ident = self.encode(key, source.root_id)
            types.append({'type_id': ident, 'type_name': name, 'type_flag': '1'})
            if with_filters:
                filters[ident] = folder_filters(source.sortable, source.metadata_sort)
        return {'class': types, 'filters': filters} if with_filters else {'class': types}

    def category(self, ident, number, filters=None):
        key, source, category = self.route(ident)
        result = source.category(category, number, filters)
        return {**result, 'list': [{**row, 'vod_id': self.encode(key, row['vod_id'])} for row in result['list']]}

    def search(self, key, number):
        items, pagecount, limit = [], 0, 0
        unavailable = False
        for mount, (_, source) in self.mounts.items():
            if isinstance(source, LocalSource):
                continue
            try:
                result = source.search(key, number)
            except SearchUnavailable:
                unavailable = True
                continue
            items.extend({**row, 'vod_id': self.encode(mount, row['vod_id'])} for row in result['list'])
            pagecount = max(pagecount, result['pagecount'])
            limit += result['limit']
        if not limit:
            if unavailable:
                raise SearchUnavailable('已設定的區網來源皆不支援搜尋')
            return page([], number, 0)
        return {'list': items, 'page': number, 'pagecount': pagecount, 'limit': limit}

    def detail(self, ident):
        key, source, value = self.route(ident)
        if isinstance(source, DirectorySource) and value.startswith(PLAYLIST):
            return source.playlist(value, lambda entry: self.encode(key, entry))
        item = source.detail(value)
        return episodes({**item, 'vod_id': ident}, [('播放', ident)], item['vod_play_from'])

    def play(self, ident):
        _, source, value = self.route(ident)
        return source.play(value)

    def proxy(self, params):
        mount = self.get_mount(params.get('mount'))
        return mount[1].proxy(params) if mount else [404, 'text/plain', '']


class DeviceSource(FileLibrarySource):
    def __init__(self, spider):
        super().__init__(spider, [{'id': 'device', 'source': 'local', 'path': '.', 'name': '本地文件'}])

    def device_mounts(self):
        mounts = dict(self.mounts)
        for key, mount in self.external_mounts():
            mounts.setdefault(key, mount)
        for name, source in mounts.values():
            root, _ = source.root()
            yield root, name, source

    def home(self, with_filters=False):
        types, filters = [], {}
        for root, name, source in self.device_mounts():
            ident = str(root)
            types.append({'type_id': ident, 'type_name': name, 'type_flag': '1'})
            if with_filters:
                filters[ident] = folder_filters(source.sortable, source.metadata_sort)
        return {'class': types, 'filters': filters} if with_filters else {'class': types}

    def local_route(self, absolute):
        path = Path(absolute)
        if not path.is_absolute():
            raise ValueError('本機檔案路徑無效')
        for root, _, source in self.device_mounts():
            if path.is_relative_to(root):
                relative = path.relative_to(root).parts
                return root, source, quote('/' + '/'.join(relative), safe='/')
        raise ValueError('找不到本機檔案所在的儲存裝置')

    @staticmethod
    def absolute_id(root, ident):
        if ident.startswith(PLAYLIST):
            prefix, directory = ident.rsplit(':', 1)
            return prefix + ':' + quote(str(root / media_path(directory).lstrip('/')), safe='/')
        return str(root / media_path(ident).lstrip('/'))

    def category(self, ident, number, filters=None):
        root, source, relative = self.local_route(ident)
        result = source.category(relative, number, filters)
        return {**result, 'list': [{**row, 'vod_id': self.absolute_id(root, row['vod_id'])} for row in result['list']]}

    def detail(self, ident):
        if http_url(ident):
            name = unquote(urlsplit(ident).path.rsplit('/', 1)[-1]) or '播放'
            return episodes(vod(ident, name), [('播放', ident)], '播放')
        if ident.startswith(PLAYLIST):
            _, kind, sort, encoded = ident.split(':', 3)
            root, source, relative = self.local_route(unquote(encoded))
            return source.playlist(playlist_id(relative, {'kind': kind, 'sort': sort}),
                                   lambda entry: self.absolute_id(root, entry))
        root, source, relative = self.local_route(ident)
        item = source.detail(relative)
        return episodes({**item, 'vod_id': ident}, [('播放', self.absolute_id(root, relative))], item['vod_play_from'])

    def play(self, ident):
        if http_url(ident):
            return {'parse': 0, 'url': ident}
        _, source, relative = self.local_route(ident)
        return source.play(relative)


class Spider(BaseSpider):
    def init(self, extend=''):
        config = json.loads(extend) if extend else {}
        if isinstance(config, list):
            self.source = FileLibrarySource(self, config)
        elif isinstance(config, dict):
            self.source = file_source(config)(self, config) if config else DeviceSource(self)
        else:
            raise ValueError('檔案來源設定必須是 JSON 物件或陣列')

    def homeContent(self, filter):
        if isinstance(self.source, FileLibrarySource):
            return self.source.home(filter)
        result = self.source.home()
        if filter:
            result['filters'] = {self.source.root_id: folder_filters(self.source.sortable, self.source.metadata_sort)}
        return result

    def categoryContent(self, tid, pg, filter, extend):
        filters = extend if filter and isinstance(extend, dict) else {}
        return self.source.category(tid, page_number(pg), filters)

    def searchContent(self, key, quick, pg='1'):
        number = page_number(pg)
        key = key.strip()
        return self.source.search(key, number) if key else page([], number, 0)

    def detailContent(self, ids):
        if isinstance(self.source, DirectorySource):
            return {'list': [self.source.playlist(ident, lambda entry: entry) if ident.startswith(PLAYLIST)
                             else self.source.detail(ident) for ident in ids]}
        return {'list': [self.source.detail(ident) for ident in ids]}

    def playerContent(self, flag, id, vipFlags):
        return self.source.play(unquote(id))

    def proxy(self, params):
        return self.source.proxy(params)
