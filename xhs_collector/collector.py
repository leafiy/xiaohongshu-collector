"""One collection run in a background thread, with live progress for the console.

Flow: for each keyword, search, then open the unseen notes one at a time, spaced by the
configured interval; scroll for more results until a few screens bring nothing new.
With author screening on (authors.py), an author not screened before has their profile page
opened first, in their note's turn; notes by excluded authors are not opened or saved.
A run opens each note at most once. With `dedupe` off, notes saved by earlier runs are
collected again and their saved record is replaced. With `account_rest` on, a full batch
(see rest.py) pauses the run for hours; it then searches the keyword again from the top.
"""
import copy
import datetime as dt
import random
import re
import threading
import time
import traceback
import uuid

from . import authors, media, rest
from .ego import COLLECT_SPACE, Blocked, Browser, BrowserError, Cancelled, EgoError, NoteUnavailable
from .settings import SAFE_INTERVAL, image_folder
from .storage import UPDATED, StorageError, open_store
from .system import keep_awake

NOTE_URL = 'https://www.xiaohongshu.com/explore/'
NOTE_ID = re.compile(r'[0-9a-f]{24}')
USER_ID = re.compile(r'[0-9a-f]{24}')
PROFILE_URL = 'https://www.xiaohongshu.com/user/profile/'
REPEAT_WAIT = 600     # repeat mode: pause before searching all keywords again
MAX_SCREENS = 60      # search result screens loaded per keyword
STALE_SCREENS = 3     # consecutive screens without a new note that end a keyword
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
    """The note's author is screened out (see authors.py)."""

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
        super().__init__(name='xhs-collector', daemon=True)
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
        self.screening = authors.active(settings)
        self.author_cache = authors.AuthorCache() if self.screening else None
        self.failures = 0
        self.next_at = 0.0
        started = time.time()
        minutes = settings['duration_minutes']
        self.deadline = started + minutes * 60 if minutes else None
        self.image_root = image_folder(settings) if settings['download_images'] else None
        batch = rest.status(settings)
        self.state = {
            'run_id': self.run_id, 'origin': origin, 'running': True, 'phase': 'starting',
            'message': '正在准备…', 'keyword': '', 'keyword_index': 0,
            'keyword_total': len(settings['keywords']), 'keywords': list(settings['keywords']),
            'saved': 0, 'updated': 0, 'attempted': 0, 'skipped': 0, 'excluded': 0, 'duplicates': 0, 'failed': 0,
            'target': settings['max_notes'], 'total': None, 'interval': settings['interval_seconds'],
            'started_at': started, 'deadline': self.deadline, 'ended_at': None, 'next_at': None,
            'storage': '', 'image_dir': str(self.image_root) if self.image_root else '',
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
            print(time.strftime('%H:%M:%S'), text, flush=True)

    def cover_file(self, note_id):
        """(cover image path, image folder) for a note shown in the console, or (None, None)."""
        with self.lock:
            items = [self.state['current']] if self.state['current'] else []
            for item in items + self.state['recent']:
                if item.get('note_id') == note_id and item.get('cover_file'):
                    return item['cover_file'], self.image_root
        return None, None

    def stop(self):
        self.stop_event.set()
        browser = self.browser
        if browser is not None:
            browser.cancel()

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
                result += f'已把 ego lite 中的「{COLLECT_SPACE}」交给你，可直接在其中处理；处理好后点「开始采集」继续。'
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
        s = self.settings
        self.browser = Browser(self.stop_event, self.takeover)
        self._check()
        self._set(message='正在打开数据存储…')
        self.store = open_store(s)
        self._set(storage=self.store.describe(), total=self.store.count())
        self.log(f'数据保存到：{self.store.describe()}')
        if self.image_root:
            try:
                self.image_root.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise StorageError(f'无法创建图片文件夹 {self.image_root}：{exc.strerror or exc}') from None
            self.log(f'图片保存到：{self.image_root}')
        if s['interval_seconds'] < SAFE_INTERVAL:
            self.log(f'采集间隔 {s["interval_seconds"]} 秒，低于 1 分钟，可能触发小红书风控', 'warn')
        if not s['dedupe']:
            self.log('去重已关闭：以前采过的笔记也会重新采集，并用最新数据覆盖原记录')
        if self.screening:
            self.log(f'排除{authors.describe(s)}的笔记。每位新作者先打开一次主页确认，结果保留 '
                     f'{authors.KEEP_SECONDS // 86400} 天')
        batch = rest.status(s)
        if batch['cap']:
            self.log(f'分批休息：每采集 {batch["cap"]} 条休息 {batch["hours"]} 小时，不受采集间隔影响。'
                     f'当前账号本批已采 {batch["count"]} 条')
        else:
            self.log('分批休息已关闭：账号会一直连续采集，长时间运行更容易触发风控', 'warn')
        while True:
            for index, keyword in enumerate(s['keywords'], 1):
                self._set(keyword=keyword, keyword_index=index)
                self._keyword(keyword)
            if not s['repeat']:
                raise Finished('全部关键词已采集完毕')
            self.log(f'本轮关键词已采完，{REPEAT_WAIT // 60} 分钟后重新搜索新笔记')
            self._set(phase='waiting', current=None, next_at=time.time() + REPEAT_WAIT,
                      message='等待下一轮搜索')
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
        self.log(f'当前账号本批已采 {batch["count"]} 条，按设置休息 {batch["hours"]} 小时，'
                 f'{when(until)} 后自动继续')
        self._set(phase='resting', current=None, next_at=until, batch=batch['count'],
                  message=f'本批已采 {batch["count"]} 条，账号休息到 {when(until)}')
        # Wall-clock time, not _sleep's monotonic clock: on macOS that stops while the computer sleeps.
        while time.time() < until:
            self._sleep(min(until - time.time(), 60))
        self._set(next_at=None, batch=0)
        self.log('休息结束，重新搜索后继续采集')
        return True

    def _failed(self, message):
        self.failures += 1
        if self.failures >= GIVE_UP_AFTER:
            raise Abort(f'连续 {self.failures} 次出错，已停止。最后一次：{message}。'
                        '请在 ego lite 中检查小红书页面是否正常。')
        self.log(message, 'warn')

    # ------------------------------------------------------------ search

    def _keyword(self, keyword):
        navigate, previous, stale, screens, idle = True, None, 0, 0, False
        while screens < MAX_SCREENS:
            self._check()
            if self._rest_if_due():
                # Result links from hours ago may have expired: start the keyword over.
                navigate, previous, stale, screens, idle = True, None, 0, 0, False
            if idle:
                # Every new note on the last screen was left out without opening a page (their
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
                self.log(f'「{keyword}」暂时没有更多新笔记')
                return
        self.log(f'「{keyword}」已加载 {MAX_SCREENS} 屏结果，换下一个关键词')

    def _search(self, keyword, navigate):
        try:
            hits = self.browser.call('search', 90, kw=keyword, navigate=navigate, scroll=not navigate)
        except BrowserError as exc:
            self._failed(f'搜索「{keyword}」出错：{exc}')
            self._set(phase='waiting', next_at=time.time() + 30, message='搜索出错，30 秒后重试')
            self._sleep(30)
            return None
        self.failures = 0
        if not isinstance(hits, list):
            return []
        hits = [hit for hit in hits if isinstance(hit, dict) and isinstance(hit.get('id'), str)
                and NOTE_ID.fullmatch(hit['id']) and isinstance(hit.get('url'), str)]
        for hit in hits:
            # The card's author, for screening; without it the author is judged once the note is open.
            uid, profile = hit.get('user_id'), hit.get('profile')
            if not (isinstance(uid, str) and USER_ID.fullmatch(uid)
                    and isinstance(profile, str) and profile.startswith(PROFILE_URL + uid)):
                hit['user_id'] = hit['profile'] = ''
            if not isinstance(hit.get('author'), str):
                hit['author'] = ''
        return hits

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
        """Wait out the interval since the previous note started, with ±15% jitter."""
        wait = self.next_at - time.time()
        if wait > 0:
            self._set(phase='waiting', current=None, next_at=self.next_at,
                      message=f'按采集间隔等待，约 {int(wait + 0.5)} 秒后采集下一条')
            self._sleep(wait)
        self._check()
        self.next_at = time.time() + self.settings['interval_seconds'] * random.uniform(0.85, 1.15)
        self._set(next_at=None)

    # ------------------------------------------------------------ author screening

    def _skip(self, hit, load):
        """Whether to leave out a search hit for its author (see authors.py).

        Without `load` only authors screened before are judged. With it, an unknown author's
        profile page is opened; the caller has waited out the interval, and a note left out
        after that counts toward the account's batch in its place.
        """
        uid = hit.get('user_id')
        if not self.screening or not uid:
            return False  # judged once the note is open, see _collect
        if load:
            self._set(phase='collecting', current=None, message='正在查看作者主页，确认是否需要排除')
        why = self._judge(uid, hit.get('profile'), load)
        if why == '' or (why is None and not load):
            return False
        self.seen.add(hit['id'])
        if load:
            self._set(batch=rest.record(self.settings))
        self._left_out(hit['id'], uid, hit.get('author') or uid, why)
        return True

    def _judge(self, uid, profile, load):
        """Why to leave out notes by this author: '企业号', '官方认证号', '达人', or '' to collect them.

        None when that is unknown: the author was not screened before and `load` is unset, or
        their profile page could not be read.
        """
        known = self.author_cache.get(uid)
        if known is not None:
            return authors.reason(self.settings, known)
        if not load or not profile:
            return None
        self._step(step='查看作者主页')
        try:
            page = self.browser.call('author', 60, url=profile)
        except BrowserError as exc:
            self._failed(f'作者主页读取失败：{exc}')
            return None
        if not isinstance(page, dict) or page.get('user_id') != uid:
            self._failed('作者主页读取失败：页面上没有找到作者信息')
            return None
        self.failures = 0
        self.authors[uid] = page  # 采集作者主页信息 uses it too
        return authors.reason(self.settings, self.author_cache.put(uid, page))

    def _left_out(self, note_id, uid, name, why):
        if why is None:
            self._bump('skipped')
            self.log(f'笔记 {note_id} 先跳过：没能确认作者「{name}」是否需要排除，以后采集时会再试', 'warn')
            return
        self._bump('excluded')
        followers = (self.author_cache.get(uid) or {}).get('followers')
        fans = f'（粉丝 {authors.follower_text(followers)}）' if why == '达人' and followers is not None else ''
        self.log(f'跳过{why}「{name}」{fans}的笔记')

    # ------------------------------------------------------------ one note

    def _note(self, hit, keyword):
        note_id = hit['id']
        overwrite = not self.settings['dedupe']
        self.seen.add(note_id)
        with self.store.claim(note_id, self.run_id, overwrite=overwrite) as acquired:
            if not acquired:
                return
            self._bump('attempted')
            self._set(batch=rest.record(self.settings))
            self._set(phase='collecting', message='正在采集笔记', current={
                'note_id': note_id, 'url': NOTE_URL + note_id, 'title': '', 'author': '',
                'type': '', 'cover_url': '', 'cover_file': '', 'step': '打开笔记'})
            try:
                doc = self._collect(hit, keyword)
            except NoteUnavailable:
                self._bump('skipped')
                self.log(f'笔记 {note_id} 无法打开（可能已删除或不可见），跳过', 'warn')
                return
            except Excluded as exc:
                self._left_out(note_id, exc.uid, exc.name, exc.why)
                return
            except BrowserError as exc:
                self._bump('failed')
                self._failed(f'笔记 {note_id} 采集失败：{exc}')
                return
            self.failures = 0
            self._step(step='保存')
            outcome = self.store.save(doc, overwrite=overwrite)
        if outcome is None:
            self._bump('duplicates')
            return
        updated = outcome == UPDATED
        with self.lock:
            item = dict(self.state['current'] or {}, step='已保存', at=time.time(), updated=updated,
                        images=sum(1 for image in doc['images'] if image.get('local_path')),
                        image_total=len(doc['images']), comments=len(doc.get('comment_items') or []))
            self.state['saved'] += 1
            self.state['updated'] += updated
            self.state['recent'].insert(0, item)
            del self.state['recent'][RECENT_SIZE:]
            saved = self.state['saved']
        self._set(total=self.store.count())
        self.log(f'已保存第 {saved} 条{"（覆盖了以前的记录）" if updated else ""}：{item.get("title") or note_id}')

    def _collect(self, hit, keyword):
        s = self.settings
        note_id = hit['id']
        doc = self.browser.call('note', 90, id=note_id, url=hit['url'])
        if not isinstance(doc, dict):
            raise BrowserError('笔记内容读取失败')
        profile = doc.pop('profile_link', None)
        uid = doc.get('user_id')
        if self.screening and not hit.get('user_id') and uid:
            # The search card showed no author: judge them now that the note is open.
            why = self._judge(uid, profile, load=True)
            if why != '':
                raise Excluded(why, uid, doc.get('author') or uid)
        doc['images'] = [image for image in doc.get('images') or [] if isinstance(image, dict)]
        title = doc.get('title') or (doc.get('desc') or '')[:60]
        cover = doc['images'][0].get('url') or '' if doc['images'] else ''
        self._step(title=title or '（无标题）', author=doc.get('author') or '', type=doc.get('type') or '',
                   cover_url=cover)
        if s['comments']:
            self._comments(doc)
        if s['author_profile'] and profile:
            self._author(doc, profile)
        if self.image_root:
            self._download(doc)
        doc.update(search_keyword=keyword, url=NOTE_URL + note_id, collected_at=utc_now(),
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
                author = self.browser.call('author', 60, url=profile)
            except BrowserError as exc:
                self.log(f'作者主页读取失败：{exc}', 'warn')
                author = None
            if isinstance(author, dict) and author.get('user_id') == uid:
                self.authors[uid] = author
        doc['author_profile'] = dict(author) if isinstance(author, dict) else {}

    def _download(self, doc):
        root = self.image_root
        folder = root / doc['note_id']
        tasks = []  # (url, path without extension, dict to update, field)
        for index, image in enumerate(doc['images'], 1):
            tasks.append((image.get('url'), folder / f'{index:02d}', image, 'local_path'))
        for item in doc.get('comment_items') or []:
            item['image_paths'] = []
            name = safe_name(item.get('comment_id'))
            for index, url in enumerate(item.get('image_urls') or [], 1):
                tasks.append((url, folder / 'comments' / f'{name}-{index}', item, 'image_paths'))
        author = doc.get('author_profile') or {}
        avatar_key = safe_name(author.get('user_id') or doc.get('user_id'))
        if author.get('avatar_url'):
            if avatar_key in self.avatars:
                author['avatar_path'] = self.avatars[avatar_key]
            else:
                tasks.append((author['avatar_url'], root / 'avatars' / avatar_key, author, 'avatar_path'))
        failed = 0
        for number, (url, stem, target, field) in enumerate(tasks, 1):
            if self.stop_event.is_set():
                raise Stopped()
            self._step(step=f'下载图片 {number}/{len(tasks)}')
            try:
                saved = media.save_image(url, stem)
            except media.MediaError as exc:
                failed += 1
                target.setdefault('download_errors', []).append(str(exc))
                continue
            if field == 'local_path':
                target.update(local_path=saved['path'], bytes=saved['bytes'], sha256=saved['sha256'])
                if target is doc['images'][0]:
                    self._step(cover_file=saved['path'])
            elif field == 'avatar_path':
                target['avatar_path'] = self.avatars[avatar_key] = saved['path']
            else:
                target['image_paths'].append(saved['path'])
        if failed:
            doc['image_errors'] = failed
            self.log(f'{failed} 张图片下载失败，笔记照常保存', 'warn')
