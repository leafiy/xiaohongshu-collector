"""One collection run of one platform in a background thread, with live progress for the console.

Flow (Xiaohongshu, Instagram): for each keyword, search, then open the unseen posts one at a
time, spaced by the configured interval; scroll for more results until a few screens bring
nothing new. Card mode (Weibo and X, see Platform.card_mode): for each keyword, read result page after
result page, spaced by the interval, and save the posts straight from each page (with ip_location
on, first asking weibo.com where the page's new posts were sent from, see _card_regions).
By author (Xiaohongshu, setting `source`): the posts come from the chosen authors' profile pages
instead of a search, see _author_posts; author screening does not apply to them.
With author screening on (authors.py), an author not screened before has their profile page
opened first, in their post's turn, unless the result card or the post itself shows enough
(Platform.hint_covers); posts by excluded authors are not opened or saved.
A run opens each post at most once. With `dedupe` off, posts saved by earlier runs are
collected again and their saved record is replaced. With `account_rest` on, a full batch
(see rest.py) pauses the run for hours; it then searches the keyword again from the top.
Each platform runs in a collector of its own; several may run at the same time.
"""
import copy
import datetime as dt
import random
import re
import threading
import time
import traceback
import uuid

from . import authors, media, platforms, rest
from .ego import Blocked, Browser, BrowserError, Cancelled, EgoError, NoteUnavailable
from .platforms.base import minutes_text
from .settings import by_author, image_folder, saves_videos, targets
from .storage import UPDATED, StorageError, open_store
from .system import keep_awake

REPEAT_WAIT = 600     # repeat mode: pause before searching all keywords again
STALE_SCREENS = 3     # consecutive screens (or pages) without a new post that end a keyword
GIVE_UP_AFTER = 3     # consecutive browser failures that end the run
RECENT_SIZE = 12
LOG_SIZE = 200


class Stopped(Exception):
    """The user asked to stop."""


class Finished(Exception):
    """A configured limit was reached. The message says which."""


class Abort(Exception):
    """The run cannot go on. The message says why."""


class Excluded(Exception):
    """The post's author is screened out (see authors.py)."""

    def __init__(self, why, uid, name):
        super().__init__(why)
        self.why, self.uid, self.name = why, uid, name


def utc_now():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')


def safe_name(value, fallback='unknown'):
    return re.sub(r'[^A-Za-z0-9_-]', '_', str(value or ''))[:64] or fallback


def short_error(exc):
    text = re.sub(r'https?://\S+', '[URL]', str(exc)).strip()
    return text[:300] or type(exc).__name__


def when(timestamp):
    """`14:30` today, `12月8日 02:30` on another day."""
    moment, today = time.localtime(timestamp), time.localtime()
    hour = f'{moment.tm_hour:02d}:{moment.tm_min:02d}'
    return hour if moment[:3] == today[:3] else f'{moment.tm_mon}月{moment.tm_mday}日 {hour}'


class Collector(threading.Thread):
    def __init__(self, settings, origin='manual', echo=True, takeover=None):
        """`settings` is one platform's run settings (see settings.run_settings)."""
        self.platform = platforms.get(settings['platform'])
        super().__init__(name=f'{self.platform.key}-collector', daemon=True)
        self.settings = settings
        self.takeover = takeover  # see Browser: resume / claim the ego lite task space on the first call
        self.echo = echo
        self.stop_event = threading.Event()
        self.lock = threading.Lock()
        self.run_id = uuid.uuid4().hex
        self.browser = None
        self.store = None
        self.seen = set()
        self.authors = {}
        self.avatars = {}
        self.by_author = by_author(settings)
        self.walked = set()   # authors whose whole profile page was read in this run
        # Authors the user chose by hand are never left out.
        self.screening = authors.active(settings) and not self.by_author
        self.wanted = authors.wanted(settings)
        self.author_cache = authors.AuthorCache(self.platform.key) if self.screening else None
        self.failures = 0
        self.next_at = 0.0
        started = time.time()
        minutes = settings['duration_minutes']
        self.deadline = started + minutes * 60 if minutes else None
        self.save_images = settings['download_images']
        self.save_videos = saves_videos(settings)
        self.image_root = image_folder(settings) if self.save_images or self.save_videos else None
        batch = rest.status(settings)
        self.state = {
            'platform': self.platform.key,
            'run_id': self.run_id, 'origin': origin, 'running': True, 'phase': 'starting',
            'message': '正在准备…', 'keyword': '', 'keyword_index': 0,
            'source': settings['source'], 'keyword_total': len(targets(settings)), 'keywords': targets(settings),
            'saved': 0, 'updated': 0, 'attempted': 0, 'skipped': 0, 'excluded': 0, 'duplicates': 0, 'failed': 0,
            'pages': 0, 'target': settings['max_notes'], 'total': None, 'interval': settings['interval_seconds'],
            'started_at': started, 'deadline': self.deadline, 'ended_at': None, 'next_at': None,
            'storage': '', 'image_dir': str(self.image_root) if self.image_root else '',
            'save_images': self.save_images, 'save_videos': self.save_videos,
            'batch': batch['count'], 'batch_cap': batch['cap'],
            'current': None, 'recent': [], 'log': [], 'result': None, 'result_level': None,
        }

    # ------------------------------------------------------------ shared state

    def snapshot(self):
        with self.lock:
            return copy.deepcopy(self.state)

    def _set(self, **values):
        with self.lock:
            self.state.update(values)

    def _step(self, **values):
        with self.lock:
            if self.state['current'] is not None:
                self.state['current'].update(values)

    def _bump(self, key):
        with self.lock:
            self.state[key] += 1

    def log(self, text, level='info'):
        with self.lock:
            self.state['log'].append({'t': time.time(), 'level': level, 'text': text})
            del self.state['log'][:-LOG_SIZE]
        if self.echo:
            print(time.strftime('%H:%M:%S'), f'[{self.platform.name}]', text, flush=True)

    def cover_file(self, post_id):
        """(cover image path, image folder) for a post shown in the console, or (None, None)."""
        with self.lock:
            items = [self.state['current']] if self.state['current'] else []
            for item in items + self.state['recent']:
                if item.get('id') == post_id and item.get('cover_file'):
                    return item['cover_file'], self.image_root
        return None, None

    def stop(self):
        self.stop_event.set()
        browser = self.browser
        if browser is not None:
            browser.cancel()

    def _batch_text(self, count):
        """`本批已采 120 条` or `本批已读 30 页`."""
        return f'本批已{self.platform.batch_word} {count} {self.platform.unit}'

    # ------------------------------------------------------------ run

    def run(self):
        result, level = '采集结束', 'info'
        try:
            with keep_awake():
                self._run()
        except Finished as exc:
            result = str(exc)
        except (Stopped, Cancelled):
            result = '已停止'
        except (Abort, EgoError, StorageError) as exc:
            result, level = str(exc), 'error'
            # Leave the page to the user in ego lite: they can verify or look around there, and the
            # next start in the console takes the space back without asking.
            if isinstance(exc, (Abort, Blocked)) and self.browser is not None and self.browser.hand_off():
                result += (f'已把 ego lite 中的「{self.platform.collect_space}」交给你，可直接在其中处理；'
                           '处理好后点「开始采集」继续。')
        except Exception as exc:  # keep the console alive and show the cause
            traceback.print_exc()
            result, level = '意外错误：' + short_error(exc), 'error'
        finally:
            if self.store is not None:
                try:
                    self.store.close()
                except Exception:
                    pass
        self.log(result, level)
        with self.lock:
            self.state.update(running=False, phase='finished', message=result, result=result,
                              result_level=level, current=None, next_at=None, ended_at=time.time())

    def _run(self):
        s, p = self.settings, self.platform
        self.browser = Browser(self.stop_event, self.takeover, p)
        self._check()
        self._set(message='正在打开数据存储…')
        self.store = open_store(s)
        self._set(storage=self.store.describe(), total=self.store.count())
        self.log(f'数据保存到：{self.store.describe()}')
        if self.image_root:
            what = '和'.join(name for name, on in (('图片', self.save_images), ('视频', self.save_videos)) if on)
            try:
                self.image_root.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise StorageError(f'无法创建{what}文件夹 {self.image_root}：{exc.strerror or exc}') from None
            self.log(f'{what}保存到：{self.image_root}')
            if p.video_switch and not self.save_videos:
                self.log(f'保存视频已关闭：视频{p.item}只存封面，视频地址照常记录')
        if s['interval_seconds'] < p.safe_interval:
            self.log(p.say(f'采集间隔 {s["interval_seconds"]} 秒，低于 {minutes_text(p.safe_interval)}，'
                           f'可能触发{p.name}风控'), 'warn')
        if p.card_mode:
            self.log(p.say(f'{p.name}直接从搜索结果页保存，不逐条打开：采集间隔和分批休息都按读取的页数计算'
                           '（每页约 20 条）'))
        if p.fuzzy_switch:
            self.log('模糊搜索已开启：帖子里有关键词的每个词就算匹配，不要求连在一起' if s['fuzzy_search']
                     else '模糊搜索已关闭：只搜索与关键词完全一致的说法')
        if p.filter_switch and s['search_filters'] != p.clean_filters({}):
            self.log(f'筛选条件已加到每个关键词后面，第一个实际搜索：{p.query(s["keywords"][0], s)}')
        if not s['dedupe']:
            self.log(f'去重已关闭：以前采过的{p.item}也会重新采集，并用最新数据覆盖原记录')
        if self.screening:
            self.log(f'排除{authors.describe(s, p)}的{p.item}。{p.screen_note(s)}')
        elif self.by_author and authors.active(s):
            self.log('按作者采集：指定的作者全部采集，「排除」选项不起作用')
        batch = rest.status(s)
        if batch['cap']:
            self.log(f'分批休息：每{p.batch_verb} {batch["cap"]} {p.unit}休息 {batch["hours"]} 小时，'
                     f'不受采集间隔影响。当前账号{self._batch_text(batch["count"])}')
        else:
            self.log('分批休息已关闭：账号会一直连续采集，长时间运行更容易触发风控', 'warn')
        while True:
            for index, keyword in enumerate(s['authors'] if self.by_author else s['keywords'], 1):
                self._set(keyword=p.author_id(keyword) if self.by_author else keyword, keyword_index=index)
                if self.by_author:
                    self._author_posts(keyword)
                elif p.card_mode:
                    self._keyword_cards(keyword)
                else:
                    self._keyword(keyword)
            what = '作者' if self.by_author else '关键词'
            if not s['repeat']:
                raise Finished(f'全部{what}已采集完毕')
            self.log(f'本轮{what}已采完，{REPEAT_WAIT // 60} 分钟后重新{"查看" if self.by_author else "搜索"}新{p.item}')
            self._set(phase='waiting', current=None, next_at=time.time() + REPEAT_WAIT,
                      message='等待下一轮采集')
            self._sleep(REPEAT_WAIT)
            self._set(next_at=None)

    def _check(self):
        if self.stop_event.is_set():
            raise Stopped()
        if self.deadline and time.time() >= self.deadline:
            raise Finished(f'已运行 {self.settings["duration_minutes"]} 分钟，按设置停止')
        target = self.settings['max_notes']
        if target and self.state['saved'] >= target:
            raise Finished(f'已采集 {target} 条，达到数量上限')

    def _sleep(self, seconds):
        end = time.monotonic() + seconds
        while True:
            self._check()
            left = end - time.monotonic()
            if left <= 0:
                return
            if self.stop_event.wait(min(left, 1.0)):
                raise Stopped()

    def _rest_due(self):
        """When the account's rest ends if its batch is full, else None."""
        return rest.status(self.settings)['until']

    def _rest_if_due(self):
        """Pause the run until the account has rested. True if it rested."""
        batch = rest.status(self.settings)
        until = batch['until']
        if until is None:
            return False
        text = self._batch_text(batch['count'])
        self.log(f'当前账号{text}，按设置休息 {batch["hours"]} 小时，{when(until)} 后自动继续')
        self._set(phase='resting', current=None, next_at=until, batch=batch['count'],
                  message=f'{text}，账号休息到 {when(until)}')
        # Wall-clock time, not _sleep's monotonic clock: on macOS that stops while the computer sleeps.
        while time.time() < until:
            self._sleep(min(until - time.time(), 60))
        self._set(next_at=None, batch=0)
        self.log(f'休息结束，重新{"打开作者主页" if self.by_author else "搜索"}后继续采集')
        return True

    def _failed(self, message):
        self.failures += 1
        if self.failures >= GIVE_UP_AFTER:
            raise Abort(f'连续 {self.failures} 次出错，已停止。最后一次：{message}。'
                        + self.platform.say(f'请在 ego lite 中检查{self.platform.name}页面是否正常。'))
        self.log(message, 'warn')

    def _count_page(self):
        """Count one page the account opens toward its batch (see rest.py)."""
        self._set(batch=rest.record(self.settings))

    # ------------------------------------------------------------ search

    def _keyword(self, keyword):
        p = self.platform
        navigate, previous, stale, screens, idle = True, None, 0, 0, False
        while screens < p.max_screens:
            self._check()
            if self._rest_if_due():
                # Result links from hours ago may have expired: start the keyword over.
                navigate, previous, stale, screens, idle = True, None, 0, 0, False
            if idle:
                # Every new post on the last screen was left out without opening a page (their
                # authors were screened before): load more results at the collecting pace.
                self._pace()
            screens += 1
            self._set(phase='searching', current=None, next_at=None,
                      message=f'正在搜索「{keyword}」' if navigate else f'正在加载「{keyword}」的更多结果')
            hits = self._search(keyword, navigate)
            if hits is None:  # the search failed; start again from the top
                navigate = True
                continue
            fresh = self._fresh(hits)
            if navigate:
                if not hits:
                    self.log(f'「{keyword}」没有搜索结果，跳过', 'warn')
                    return
                self.log(f'「{keyword}」：首屏 {len(hits)} 条，其中 {len(fresh)} 条'
                         + ('未采集' if self.settings['dedupe'] else '本次待采集（去重已关闭）'))
            navigate = False
            signature = tuple(hit['id'] for hit in hits)
            stale = stale + 1 if not fresh or signature == previous else 0
            previous = signature
            paced = False
            for hit in fresh:
                if hit['id'] in self.seen:
                    continue
                if self._rest_due():
                    break  # the account rests at the top of the loop, then searches again
                if self._skip(hit, load=False):
                    continue
                self._pace()
                paced = True
                if not self._skip(hit, load=True):
                    self._note(hit, keyword)
            idle = bool(fresh) and not paced
            if stale >= STALE_SCREENS:
                self.log(f'「{keyword}」暂时没有更多新{p.item}')
                return
        self.log(f'「{keyword}」已加载 {p.max_screens} 屏结果，换下一个关键词')

    def _search(self, keyword, navigate):
        try:
            hits = self.browser.call('search', 90, kw=self.platform.query(keyword, self.settings),
                                     navigate=navigate, scroll=not navigate)
        except BrowserError as exc:
            self._search_failed(keyword, exc)
            return None
        self.failures = 0
        return self.platform.clean_hits(hits) if isinstance(hits, list) else []

    def _search_failed(self, keyword, exc):
        self._failed(f'搜索「{keyword}」出错：{exc}')
        self._set(phase='waiting', next_at=time.time() + 30, message='搜索出错，30 秒后重试')
        self._sleep(30)

    # ------------------------------------------------------------ chosen authors

    def _author_posts(self, author):
        """Open an author's profile page and collect the posts it lists, newest first.

        Unlike a search, the list has an end and all of it is wanted: screens showing only posts
        saved before are scrolled past, so an interrupted run gets to the older ones. Once the
        whole list was read, later rounds of a repeating run stop at the first few such screens.
        """
        p = self.platform
        uid = name = p.author_id(author)
        navigate, listed, stale, screens, tries, paced = True, set(), 0, 0, 0, False
        while screens < p.max_author_screens:
            self._check()
            if self._rest_if_due():
                # Post links from hours ago may have expired: start from the top.
                navigate, listed, stale, screens = True, set(), 0, 0
            if navigate:
                self._pace()
            elif not paced:
                self._sleep(random.uniform(3, 6))  # nothing opened since the last scroll
            screens += 1
            self._set(phase='searching', current=None, next_at=None,
                      message=f'正在打开作者「{name}」的主页' if navigate else f'正在加载作者「{name}」的更多{p.item}')
            if navigate:
                self._count_page()
            try:
                page = self.browser.call('author_notes', 90, uid=uid, url=p.author_url(author), navigate=navigate)
                if not isinstance(page, dict) or not isinstance(page.get('notes'), list):
                    raise BrowserError('页面上没有找到作者信息')
            except BrowserError as exc:
                tries += 1
                self._failed(f'作者「{name}」的主页读取失败：{exc}')
                if tries >= 2:  # a wrong id or a closed account must not end the whole run
                    self.log(f'跳过作者「{name}」，请检查 ID 是否正确、账号是否还在', 'warn')
                    return
                self._set(phase='waiting', next_at=time.time() + 30, message='作者主页读取失败，30 秒后重试')
                self._sleep(30)
                navigate, listed, stale = True, set(), 0
                continue
            self.failures = tries = 0
            info = page.get('author')
            if isinstance(info, dict) and info.get('user_id') == uid:
                self.authors[uid] = info  # 采集作者主页信息 uses it too
                name = info.get('nickname') or uid
                self._set(keyword=name)
            hits = p.clean_hits(page['notes'])
            fresh = self._fresh(hits)
            if navigate:
                if not hits:
                    self.log(f'作者「{name}」没有公开的{p.item}，跳过', 'warn')
                    return
                self.log(f'作者「{name}」：首屏 {len(hits)} 条，其中 {len(fresh)} 条'
                         + ('未采集' if self.settings['dedupe'] else '本次待采集（去重已关闭）'))
            navigate = paced = False
            ids = {hit['id'] for hit in hits}
            grew = bool(ids - listed)
            listed |= ids
            stale = 0 if fresh or (grew and uid not in self.walked) else stale + 1
            for hit in fresh:
                if self._rest_due():
                    break  # the account rests at the top of the loop, then opens the profile again
                self._pace()
                paced = True
                self._note(hit, '')
            if self._rest_due():
                continue
            if stale >= STALE_SCREENS or (not grew and page.get('more') is False):
                self.walked.add(uid)
                self.log(f'作者「{name}」的{p.item}已全部看完，主页共列出 {len(listed)} 条' if page.get('more') is False
                         else f'作者「{name}」暂时没有更多新{p.item}')
                return
        self.log(f'作者「{name}」的主页已加载 {p.max_author_screens} 屏，换下一位作者')

    def _fresh(self, hits):
        unseen = {hit['id'] for hit in hits} - self.seen
        if unseen and self.settings['dedupe']:
            self.seen.update(self.store.known(unseen))
        fresh, ids = [], set()
        for hit in hits:
            if hit['id'] not in self.seen and hit['id'] not in ids:
                ids.add(hit['id'])
                fresh.append(hit)
        return fresh

    def _pace(self):
        """Wait out the interval since the previous post (or page) started, with ±15% jitter."""
        wait = self.next_at - time.time()
        if wait > 0:
            self._set(phase='waiting', current=None, next_at=self.next_at,
                      message=f'按采集间隔等待，约 {int(wait + 0.5)} 秒后{self.platform.next_text}')
            self._sleep(wait)
        self._check()
        self.next_at = time.time() + self.settings['interval_seconds'] * random.uniform(0.85, 1.15)
        self._set(next_at=None)

    # ------------------------------------------------------------ card mode (Weibo, X)

    def _keyword_cards(self, keyword):
        """Read the keyword's result pages one by one and save the posts they show."""
        p = self.platform
        number, stale = 1, 0
        while number <= p.max_screens:
            self._check()
            if self._rest_if_due():
                number, stale = 1, 0   # hours later the first pages have changed: start over
            self._pace()
            self._set(phase='searching', current=None, next_at=None,
                      message=f'正在读取「{keyword}」第 {number} 页搜索结果')
            page = self._search_page(keyword, number)
            if page is None:  # the page failed to load; try it again
                continue
            hits, last = page
            fresh = self._fresh(hits)
            if number == 1:
                if not hits:
                    self.log(f'「{keyword}」没有搜索结果，跳过', 'warn')
                    return
                self.log(f'「{keyword}」：第 1 页 {len(hits)} 条，其中 {len(fresh)} 条'
                         + ('未采集' if self.settings['dedupe'] else '本次待采集（去重已关闭）'))
            stale = 0 if fresh else stale + 1
            if fresh and self.settings['ip_location']:
                self._card_regions(fresh)
            for hit in fresh:
                self._check()
                self._card(hit, keyword)
            if last or not hits:
                self.log(f'「{keyword}」的搜索结果已读完（共 {number} 页）')
                return
            if stale >= STALE_SCREENS:
                self.log(f'「{keyword}」连续 {stale} 页没有新{p.item}，换下一个关键词')
                return
            number += 1
        capped = f'（{p.name}最多显示这么多）' if p.screens_capped_by_site else ''
        self.log(f'「{keyword}」已读完 {p.max_screens} 页结果{capped}，换下一个关键词')

    def _search_page(self, keyword, number):
        """(hits, whether this is the last page), or None if the page failed to load."""
        try:
            page = self.browser.call('search', 90, kw=self.platform.query(keyword, self.settings), page=number)
        except BrowserError as exc:
            self._search_failed(keyword, exc)
            return None
        self.failures = 0
        self._count_page()
        self._bump('pages')
        if not isinstance(page, dict):
            return [], True
        posts = page.get('posts')
        return self.platform.clean_hits(posts if isinstance(posts, list) else []), bool(page.get('last'))

    def _card_regions(self, hits):
        """Where the page's new posts were sent from (IP属地), into hit['ip_location']. Cards do
        not show it, so the page script asks weibo.com for each post that may be saved: authors
        known to be left out are skipped. A failure leaves the field empty and the posts are
        saved anyway; a login wall or a rate limit stops the run like anywhere else."""
        p = self.platform
        wanted = [hit for hit in hits if hit['id'] not in self.seen and hit['bid']
                  and not (self.screening and self._judge(hit['user_id'], hit['profile'], load=False,
                                                          hint=p.card_hint(hit)))]
        if not wanted:
            return
        self._set(phase='collecting', current=None, message=f'正在读取 {len(wanted)} 条{p.item}的发布 IP 属地')
        try:
            answer = self.browser.call('regions', 60 + 3 * len(wanted),
                                       posts=[{'bid': hit['bid'], 'url': hit['url']} for hit in wanted])
        except BrowserError as exc:
            self.log(f'发布 IP 属地读取失败，{p.item}照常保存：{exc}', 'warn')
            return
        answer = answer if isinstance(answer, dict) else {}
        regions = answer.get('regions') if isinstance(answer.get('regions'), dict) else {}
        for hit in wanted:
            hit['ip_location'] = regions.get(hit['bid'])
        missing = sum(1 for hit in wanted if hit['bid'] not in regions)
        if answer.get('error') and missing:
            self.log(f'{missing} 条{p.item}没能读取发布 IP 属地（{str(answer["error"])[:80]}），照常保存', 'warn')

    def _card(self, hit, keyword):
        """Save one post from a result page, unless its author is screened out."""
        post_id = hit['id']
        if post_id in self.seen:
            return
        if self.screening and self._card_excluded(hit):
            return
        self.seen.add(post_id)
        overwrite = not self.settings['dedupe']
        with self.store.claim(post_id, self.run_id, overwrite=overwrite) as acquired:
            if not acquired:
                return
            self._bump('attempted')
            doc = self.platform.card_doc(hit)
            if not self.settings['ip_location']:
                doc.pop('ip_location', None)
            cover = doc['images'][0]['url'] if doc['images'] else ''
            self._set(phase='collecting', message=f'正在保存{self.platform.item}', current={
                'id': post_id, 'url': doc['url'], 'title': self.platform.doc_title(doc) or '（无文字）',
                'author': doc.get('author') or '', 'type': doc.get('type') or '', 'cover_url': cover,
                'cover_file': '', 'step': '整理内容'})
            if self.image_root:
                self._download(doc)
            doc.update(search_keyword=keyword, collected_at=utc_now(), collector='xhs-collector',
                       collection_run=self.run_id)
            self._step(step='保存')
            outcome = self.store.save(doc, overwrite=overwrite)
        self._saved(doc, outcome)

    def _card_excluded(self, hit):
        """Whether to leave out a result card's post for its author. The card's badge decides
        by itself when it covers the switches that are on; otherwise the author's profile page
        is opened once, at the collecting pace, and counts toward the account's batch."""
        uid, profile = hit['user_id'], hit['profile']
        hint = self.platform.card_hint(hit)
        why = self._judge(uid, profile, load=False, hint=hint)
        if why is None and uid and profile:
            self._rest_if_due()
            self._pace()
            self._set(phase='collecting', current=None, message='正在查看作者主页，确认是否需要排除')
            why = self._judge(uid, profile, load=True, hint=hint)
            self._count_page()
        if why == '':
            return False
        self.seen.add(hit['id'])
        self._left_out(hit['id'], uid, hit['author'] or uid, why, hint.get('followers'))
        return True

    # ------------------------------------------------------------ author screening

    def _skip(self, hit, load):
        """Whether to leave out a search hit for its author (see authors.py).

        Without `load` only authors screened before are judged. With it, an unknown author's
        profile page is opened; the caller has waited out the interval, and a post left out
        after that counts toward the account's batch in its place.
        """
        uid = hit.get('user_id')
        if not self.screening or not uid:
            return False  # judged once the post is open, see _collect
        if load:
            self._set(phase='collecting', current=None, message='正在查看作者主页，确认是否需要排除')
        why = self._judge(uid, hit.get('profile'), load)
        if why == '' or (why is None and not load):
            return False
        self.seen.add(hit['id'])
        if load:
            self._count_page()
        self._left_out(hit['id'], uid, hit.get('author') or uid, why)
        return True

    def _judge(self, uid, profile, load, hint=None):
        """Why to leave out posts by this author (see authors.reason), or '' to collect them.

        `hint` holds what the result card or the open post shows about the author; when it
        covers every switch that is on, the profile page is not needed. None when the answer is
        unknown: the author was not screened before and `load` is unset, or their profile page
        could not be read.
        """
        p = self.platform
        if hint is not None:
            why = authors.reason(self.settings, hint, p)
            if why or self.wanted <= p.hint_covers:
                return why
        known = self.author_cache.get(uid) if uid else None
        if known is not None:
            return authors.reason(self.settings, known, p)
        if not load or not profile or not uid:
            return None
        if p.profile_gap and self.state['current'] is not None:
            # The post was opened just now: let a moment pass, as a person would, before the profile.
            self._step(step='稍等后查看作者主页')
            self._sleep(p.profile_gap * random.uniform(0.8, 1.4))
        self._step(step='查看作者主页')
        try:
            page = self.browser.call('author', p.author_timeout, url=profile)
        except BrowserError as exc:
            self._failed(f'作者主页读取失败：{exc}')
            return None
        if not isinstance(page, dict) or page.get('user_id') != uid:
            self._failed('作者主页读取失败：页面上没有找到作者信息')
            return None
        self.failures = 0
        self.authors[uid] = page  # 采集作者主页信息 uses it too
        return authors.reason(self.settings, self.author_cache.put(uid, page), p)

    def _left_out(self, post_id, uid, name, why, followers=None):
        item = self.platform.item
        if why is None:
            self._bump('skipped')
            self.log(f'{item} {post_id} 先跳过：没能确认作者「{name}」是否需要排除，以后采集时会再试', 'warn')
            return
        self._bump('excluded')
        if followers is None and uid:
            followers = (self.author_cache.get(uid) or {}).get('followers')
        creator = why == self.platform.reasons['creator']
        fans = f'（粉丝 {authors.follower_text(followers)}）' if creator and followers is not None else ''
        self.log(f'跳过{why}「{name}」{fans}的{item}')

    # ------------------------------------------------------------ one post

    def _note(self, hit, keyword):
        p = self.platform
        note_id = hit['id']
        overwrite = not self.settings['dedupe']
        self.seen.add(note_id)
        with self.store.claim(note_id, self.run_id, overwrite=overwrite) as acquired:
            if not acquired:
                return
            self._bump('attempted')
            self._count_page()
            self._set(phase='collecting', message=f'正在采集{p.item}', current={
                'id': note_id, 'url': p.post_url(hit), 'title': '', 'author': '',
                'type': '', 'cover_url': '', 'cover_file': '', 'step': f'打开{p.item}'})
            try:
                doc = self._collect(hit, keyword)
            except NoteUnavailable:
                self._bump('skipped')
                self.log(f'{p.item} {note_id} 无法打开（可能已删除或不可见），跳过', 'warn')
                return
            except Excluded as exc:
                self._left_out(note_id, exc.uid, exc.name, exc.why)
                return
            except BrowserError as exc:
                self._bump('failed')
                self._failed(f'{p.item} {note_id} 采集失败：{exc}')
                return
            self.failures = 0
            self._step(step='保存')
            outcome = self.store.save(doc, overwrite=overwrite)
        self._saved(doc, outcome)

    def _saved(self, doc, outcome):
        """Count and show a post the store took (or found already saved)."""
        if outcome is None:
            self._bump('duplicates')
            return
        updated = outcome == UPDATED
        with self.lock:
            item = dict(self.state['current'] or {}, step='已保存', at=time.time(), updated=updated,
                        images=sum(1 for image in doc['images'] if image.get('local_path')),
                        image_total=len(doc['images']), comments=len(doc.get('comment_items') or []),
                        videos=sum(1 for video in doc.get('videos') or [] if video.get('local_path')),
                        video_total=len(doc.get('videos') or []), ip=doc.get('ip_location') or '')
            self.state['saved'] += 1
            self.state['updated'] += updated
            self.state['recent'].insert(0, item)
            del self.state['recent'][RECENT_SIZE:]
            saved = self.state['saved']
        self._set(total=self.store.count())
        self.log(f'已保存第 {saved} 条{"（覆盖了以前的记录）" if updated else ""}：'
                 f'{item.get("title") or doc[self.platform.id_field]}')

    def _collect(self, hit, keyword):
        s, p = self.settings, self.platform
        note_id = hit['id']
        doc = self.browser.call('note', 90, id=note_id, url=hit['url'])
        if not isinstance(doc, dict):
            raise BrowserError(f'{p.item}内容读取失败')
        doc = p.finish_note(doc, hit)
        if not s['ip_location']:
            doc.pop('ip_location', None)
        profile = doc.pop('profile_link', None)
        uid = doc.get('user_id')
        if self.screening and not hit.get('user_id') and uid:
            # The search card showed no author: judge them now that the post is open.
            why = self._judge(uid, profile, load=True, hint=p.note_hint(doc))
            if why != '':
                raise Excluded(why, uid, doc.get('author') or uid)
        doc['images'] = [image for image in doc.get('images') or [] if isinstance(image, dict)]
        cover = doc['images'][0].get('url') or '' if doc['images'] else ''
        self._step(title=p.doc_title(doc) or '（无标题）', author=doc.get('author') or '',
                   type=doc.get('type') or '', cover_url=cover)
        if s['comments']:
            self._comments(doc)
        if s['author_profile'] and profile:
            self._author(doc, profile)
        if self.image_root:
            self._download(doc)
        doc.update(search_keyword=keyword, url=p.post_url(hit), collected_at=utc_now(),
                   collector='xhs-collector', collection_run=self.run_id)
        return doc

    def _comments(self, doc):
        limit = self.settings['comment_limit']
        self._step(step=f'读取评论（最多 {limit} 条）')
        budget = int(min(120, 30 + limit * 0.4))  # seconds the page script may scroll
        try:
            extra = self.browser.call('comments', budget + 30, id=doc['note_id'], limit=limit,
                                      deadline_ms=budget * 1000)
        except BrowserError as exc:
            self.log(f'评论读取失败，笔记照常保存：{exc}', 'warn')
            extra = {'comment_warning': 'comment_read_error'}
        if not isinstance(extra, dict):
            extra = {'comment_warning': 'comment_read_error'}
        items = [item for item in extra.get('comment_items') or [] if isinstance(item, dict)][:limit]
        doc.update(comment_items=items, comments_page_total=extra.get('comments_page_total'),
                   comment_warning=extra.get('comment_warning'), comment_limit=limit,
                   comments_saved=len(items))

    def _author(self, doc, profile):
        uid = doc.get('user_id')
        author = self.authors.get(uid)
        if author is None:
            self._step(step='读取作者主页')
            try:
                author = self.browser.call('author', self.platform.author_timeout, url=profile)
            except BrowserError as exc:
                self.log(f'作者主页读取失败：{exc}', 'warn')
                author = None
            if isinstance(author, dict) and author.get('user_id') == uid:
                self.authors[uid] = author
        doc['author_profile'] = dict(author) if isinstance(author, dict) else {}

    def _download(self, doc):
        root = self.image_root
        folder = root / safe_name(doc[self.platform.id_field])
        tasks = []  # (url, path without extension, dict to update, field, is a video)
        if self.save_images:
            for index, image in enumerate(doc['images'], 1):
                tasks.append((image.get('url'), folder / f'{index:02d}', image, 'local_path', False))
        if self.save_videos:
            for index, video in enumerate(doc.get('videos') or [], 1):
                tasks.append((video.get('url'), folder / f'video{index:02d}', video, 'local_path', True))
        for item in doc.get('comment_items') or []:
            item['image_paths'] = []
            if not self.save_images:
                continue
            name = safe_name(item.get('comment_id'))
            for index, url in enumerate(item.get('image_urls') or [], 1):
                tasks.append((url, folder / 'comments' / f'{name}-{index}', item, 'image_paths', False))
        author = doc.get('author_profile') or {}
        avatar_key = safe_name(author.get('user_id') or doc.get('user_id'))
        if author.get('avatar_url') and self.save_images:
            if avatar_key in self.avatars:
                author['avatar_path'] = self.avatars[avatar_key]
            else:
                tasks.append((author['avatar_url'], root / 'avatars' / avatar_key, author, 'avatar_path', False))
        failed = {False: 0, True: 0}
        cover = doc['images'][0] if doc['images'] else None
        for number, (url, stem, target, field, video) in enumerate(tasks, 1):
            if self.stop_event.is_set():
                raise Stopped()
            self._step(step=f'下载{"视频" if video else "图片"} {number}/{len(tasks)}')
            try:
                saved = media.save(url, stem, self.platform, video=video, cancelled=self.stop_event.is_set,
                                   timeout=60 if video else 25)
            except media.MediaError as exc:
                if self.stop_event.is_set():
                    raise Stopped() from None
                failed[video] += 1
                target.setdefault('download_errors', []).append(str(exc))
                continue
            if field == 'local_path':
                target.update(local_path=saved['path'], bytes=saved['bytes'], sha256=saved['sha256'])
                if target is cover:
                    self._step(cover_file=saved['path'])
            elif field == 'avatar_path':
                target['avatar_path'] = self.avatars[avatar_key] = saved['path']
            else:
                target['image_paths'].append(saved['path'])
        if failed[False]:
            doc['image_errors'] = failed[False]
        if failed[True]:
            doc['video_errors'] = failed[True]
        if failed[False] or failed[True]:
            parts = [f'{failed[False]} 张图片'] if failed[False] else []
            parts += [f'{failed[True]} 个视频'] if failed[True] else []
            self.log(f'{"和".join(parts)}下载失败，{self.platform.item}照常保存', 'warn')
