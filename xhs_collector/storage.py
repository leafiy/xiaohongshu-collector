"""Where notes go: CSV files (default), one SQLite file, or a MongoDB collection.

Every store keeps one record per note_id. A note is a nested dict (see collector.py); CSV
flattens it into notes.csv plus comments.csv, SQLite keeps it as JSON, MongoDB keeps it as a document.
"""
import csv
import datetime as dt
import json
import os
import re
import shutil
import sqlite3
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

from .paths import IS_WINDOWS

ADDED, UPDATED = 'added', 'updated'   # what save() did; None means the note was already saved


class StorageError(Exception):
    """A storage problem. The message is shown to the user as is."""


class Store:
    def describe(self):
        raise NotImplementedError

    def known(self, ids):
        """The subset of `ids` already saved."""
        raise NotImplementedError

    def save(self, doc, overwrite=False):
        """ADDED for a new note. A note already saved is left alone (None), or replaced with
        `overwrite` (UPDATED)."""
        raise NotImplementedError

    def count(self):
        raise NotImplementedError

    def close(self):
        pass

    @contextmanager
    def claim(self, note_id, owner, overwrite=False):
        """Yield whether this run should collect the note. Only MongoDB is shared between machines."""
        yield True


def _mkdir(folder, label):
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise StorageError(f'无法创建{label} {folder}：{exc.strerror or exc}') from None


# ---------------------------------------------------------------- CSV

LIST_SEPARATOR = ' | '
NOTE_COLUMNS = (
    'note_id', 'url', 'title', 'desc', 'type', 'tags', 'likes', 'collects', 'comments_count',
    'date_display', 'author', 'user_id', 'author_red_id', 'author_ip_location', 'author_bio',
    'author_followers', 'author_following', 'author_likes_collects', 'image_count', 'image_urls',
    'image_files', 'comments_saved', 'search_keyword', 'collected_at',
)
COMMENT_COLUMNS = (
    'note_id', 'comment_id', 'parent_comment_id', 'is_reply', 'author', 'user_id', 'text', 'likes',
    'date_display', 'image_urls', 'image_files', 'collected_at',
)
# Free text written by other people. Spreadsheet apps run a cell that starts with = + - @ as a formula.
TEXT_COLUMNS = {'title', 'desc', 'tags', 'author', 'author_bio', 'text'}


def _cell(value):
    if value is None:
        return ''
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, (list, tuple)):
        return LIST_SEPARATOR.join(_cell(v) for v in value if v not in (None, ''))
    return str(value)


def _row(values):
    row = {}
    for key, value in values.items():
        text = _cell(value)
        if key in TEXT_COLUMNS and text[:1] in ('=', '+', '-', '@', '\t', '\r'):
            text = "'" + text
        row[key] = text
    return row


def note_row(doc):
    author = doc.get('author_profile') or {}
    counts = author.get('counts') or {}
    images = doc.get('images') or []
    return _row({
        'note_id': doc.get('note_id'),
        'url': doc.get('url'),
        'title': doc.get('title'),
        'desc': doc.get('desc'),
        'type': doc.get('type'),
        'tags': ' '.join(doc.get('tags') or []),
        'likes': doc.get('likes'),
        'collects': doc.get('collects'),
        'comments_count': doc.get('comments_display'),
        'date_display': doc.get('date_display'),
        'author': doc.get('author'),
        'user_id': doc.get('user_id'),
        'author_red_id': author.get('red_id'),
        'author_ip_location': author.get('ip_location'),
        'author_bio': author.get('bio'),
        'author_followers': counts.get('粉丝'),
        'author_following': counts.get('关注'),
        'author_likes_collects': counts.get('获赞与收藏'),
        'image_count': doc.get('image_count'),
        'image_urls': [image.get('url') for image in images],
        'image_files': [image.get('local_path') for image in images],
        'comments_saved': doc.get('comments_saved'),
        'search_keyword': doc.get('search_keyword'),
        'collected_at': doc.get('collected_at'),
    })


def comment_rows(doc):
    return [_row({
        'note_id': doc.get('note_id'),
        'comment_id': item.get('comment_id'),
        'parent_comment_id': item.get('thread_id') if item.get('is_reply') else '',
        'is_reply': bool(item.get('is_reply')),
        'author': item.get('author'),
        'user_id': item.get('user_id'),
        'text': item.get('text'),
        'likes': item.get('likes_display'),
        'date_display': item.get('date_display'),
        'image_urls': item.get('image_urls'),
        'image_files': item.get('image_paths'),
        'collected_at': doc.get('collected_at'),
    }) for item in doc.get('comment_items') or []]


class CsvStore(Store):
    """notes.csv and comments.csv, UTF-8 with BOM so Excel shows Chinese correctly."""

    def __init__(self, folder):
        self.folder = Path(folder)
        _mkdir(self.folder, '数据文件夹')
        self.notes_path = self.folder / 'notes.csv'
        self.comments_path = self.folder / 'comments.csv'
        self.ids = set()
        self.note_columns = self._header(self.notes_path, NOTE_COLUMNS, load_ids=True)
        self.comment_columns = self._header(self.comments_path, COMMENT_COLUMNS)

    def _header(self, path, columns, load_ids=False):
        """Append with the file's own header, so files from an older version stay aligned."""
        try:
            if not path.exists() or path.stat().st_size == 0:
                return list(columns)
            with path.open(encoding='utf-8-sig', newline='') as stream:
                reader = csv.reader(stream)
                header = next(reader, None)
                if not header:
                    return list(columns)
                if load_ids and 'note_id' in header:
                    index = header.index('note_id')
                    for row in reader:
                        if len(row) > index and row[index]:
                            self.ids.add(row[index])
                return header
        except (OSError, csv.Error, UnicodeDecodeError) as exc:
            raise self._read_error(path, exc) from None

    def describe(self):
        return f'CSV · {self.folder}'

    def known(self, ids):
        return {note_id for note_id in ids if note_id in self.ids}

    def count(self):
        return len(self.ids)

    def save(self, doc, overwrite=False):
        note_id = doc['note_id']
        comments = comment_rows(doc)
        if note_id in self.ids:
            if not overwrite:
                return None
            self._replace(self.notes_path, self.note_columns, note_id, [note_row(doc)])
            self._replace(self.comments_path, self.comment_columns, note_id, comments)
            return UPDATED
        self._append(self.notes_path, self.note_columns, [note_row(doc)])
        if comments:
            self._append(self.comments_path, self.comment_columns, comments)
        self.ids.add(note_id)
        return ADDED

    @staticmethod
    def _write(path, action):
        # Excel on Windows locks an open CSV file; give the user a moment to close it.
        attempts = 6 if IS_WINDOWS else 1
        for attempt in range(attempts):
            try:
                return action()
            except PermissionError as exc:
                if attempt + 1 == attempts:
                    hint = '（例如正在用 Excel 打开），请关闭后重新开始' if IS_WINDOWS else ''
                    raise StorageError(f'无法写入 {path}{hint}：{exc.strerror or exc}') from None
                time.sleep(2)
            except OSError as exc:
                raise StorageError(f'无法写入 {path}：{exc.strerror or exc}') from None

    def _append(self, path, columns, rows):
        def append():
            new = not path.exists() or path.stat().st_size == 0
            with path.open('a', encoding='utf-8-sig' if new else 'utf-8', newline='') as stream:
                writer = csv.DictWriter(stream, fieldnames=columns, restval='', extrasaction='ignore')
                if new:
                    writer.writeheader()
                writer.writerows(rows)
        self._write(path, append)

    @staticmethod
    def _read_error(path, exc):
        if isinstance(exc, UnicodeDecodeError):
            return StorageError(f'{path} 不是 UTF-8 编码（可能被 Excel 另存过）。'
                                '请把它改名备份，或换一个数据保存位置。')
        return StorageError(f'无法读取 {path}：{exc}')

    def _holds(self, path, note_id):
        """Whether the file has rows of this note."""
        try:
            if not path.exists():
                return False
            with path.open(encoding='utf-8-sig', newline='') as stream:
                reader = csv.reader(stream)
                header = next(reader, None)
                if not header or 'note_id' not in header:
                    return False
                index = header.index('note_id')
                return any(len(row) > index and row[index] == note_id for row in reader)
        except (OSError, csv.Error, UnicodeDecodeError) as exc:
            raise self._read_error(path, exc) from None

    def _replace(self, path, columns, note_id, rows):
        """Drop the note's earlier rows, then add `rows` at the end. Rewrites the whole file."""
        if not self._holds(path, note_id):
            if rows:
                self._append(path, columns, rows)
            return
        fd, temp = tempfile.mkstemp(prefix=f'.{path.stem}-', suffix='.csv', dir=self.folder)
        try:
            try:
                with os.fdopen(fd, 'w', encoding='utf-8-sig', newline='') as out, \
                        path.open(encoding='utf-8-sig', newline='') as stream:
                    reader, writer = csv.reader(stream), csv.writer(out)
                    header = next(reader)
                    index = header.index('note_id')
                    writer.writerow(header)
                    writer.writerows(row for row in reader if len(row) <= index or row[index] != note_id)
                    csv.DictWriter(out, fieldnames=columns, restval='', extrasaction='ignore').writerows(rows)
                shutil.copymode(path, temp)  # mkstemp makes the file private; keep the original's mode
            except UnicodeDecodeError as exc:
                raise self._read_error(path, exc) from None
            except (OSError, csv.Error) as exc:
                raise StorageError(f'无法更新 {path}：{getattr(exc, "strerror", None) or exc}') from None
            self._write(path, lambda: os.replace(temp, path))
        except BaseException:
            Path(temp).unlink(missing_ok=True)
            raise


# ---------------------------------------------------------------- SQLite

class SqliteStore(Store):
    """notes.sqlite3 with one table: posts(note_id, document JSON)."""

    def __init__(self, folder):
        folder = Path(folder)
        _mkdir(folder, '数据文件夹')
        self.path = folder / 'notes.sqlite3'
        try:
            self.db = sqlite3.connect(str(self.path), timeout=10, isolation_level=None)
            self.db.execute('CREATE TABLE IF NOT EXISTS posts (note_id TEXT PRIMARY KEY, document TEXT NOT NULL)')
        except sqlite3.Error as exc:
            raise StorageError(f'无法打开 SQLite 文件 {self.path}：{exc}') from None

    def describe(self):
        return f'SQLite · {self.path}'

    def known(self, ids):
        ids = list(ids)
        found = set()
        try:
            for start in range(0, len(ids), 500):
                chunk = ids[start:start + 500]
                marks = ','.join('?' * len(chunk))
                rows = self.db.execute(f'SELECT note_id FROM posts WHERE note_id IN ({marks})', chunk)
                found.update(row[0] for row in rows)
        except sqlite3.Error as exc:
            raise StorageError(f'SQLite 读取失败：{exc}') from None
        return found

    def save(self, doc, overwrite=False):
        note_id, document = doc['note_id'], json.dumps(doc, ensure_ascii=False)
        try:
            cursor = self.db.execute('INSERT OR IGNORE INTO posts (note_id, document) VALUES (?, ?)',
                                     (note_id, document))
            if cursor.rowcount == 1:
                return ADDED
            if not overwrite:
                return None
            self.db.execute('UPDATE posts SET document = ? WHERE note_id = ?', (document, note_id))
        except sqlite3.Error as exc:
            raise StorageError(f'SQLite 写入失败：{exc}') from None
        return UPDATED

    def count(self):
        try:
            return self.db.execute('SELECT count(*) FROM posts').fetchone()[0]
        except sqlite3.Error as exc:
            raise StorageError(f'SQLite 读取失败：{exc}') from None

    def close(self):
        self.db.close()


# ---------------------------------------------------------------- MongoDB

class MongoStore(Store):
    """The collection is created on first use, with a unique index on note_id.

    `<collection>_claims` keeps several machines that share the database from opening the
    same note at the same time; a crashed run's claim expires after an hour.
    """

    def __init__(self, uri, collection):
        try:
            from pymongo import MongoClient
            from pymongo import errors
        except ImportError:
            raise StorageError('缺少 pymongo。请重新运行启动脚本，它会自动安装依赖。') from None
        self.errors = errors
        self.collection = collection
        self.client = None
        try:
            self.client = MongoClient(uri, serverSelectionTimeoutMS=5000, connectTimeoutMS=5000)
            db = self.client.get_default_database(default='xhs')
            db.command('ping')
            if not db.list_collection_names(filter={'name': collection}):
                try:
                    db.create_collection(collection)
                except errors.CollectionInvalid:
                    pass  # another machine created it first
            self.posts = db[collection]
            self.posts.create_index('note_id', unique=True)
            self.claims = db[collection + '_claims']
            self.claims.create_index('expires', expireAfterSeconds=0)
        except (errors.PyMongoError, ValueError, TypeError) as exc:
            if self.client is not None:
                self.client.close()
            raise StorageError(f'MongoDB 连接失败：{self._reason(exc)}') from None
        self.db_name = db.name

    @staticmethod
    def _reason(exc):
        text = re.split(r', Timeout:| \(configured timeouts', str(exc))[0]
        return (text or type(exc).__name__)[:240]

    def _fail(self, exc):
        return StorageError(f'MongoDB 出错：{self._reason(exc)}')

    def describe(self):
        return f'MongoDB · {self.db_name}.{self.collection}'

    def known(self, ids):
        try:
            return set(self.posts.distinct('note_id', {'note_id': {'$in': list(ids)}}))
        except self.errors.PyMongoError as exc:
            raise self._fail(exc) from None

    def save(self, doc, overwrite=False):
        where = {'note_id': doc['note_id']}
        try:
            if overwrite:
                result = self.posts.replace_one(where, doc, upsert=True)
            else:
                result = self.posts.update_one(where, {'$setOnInsert': doc}, upsert=True)
        except self.errors.DuplicateKeyError:
            return None
        except self.errors.PyMongoError as exc:
            raise self._fail(exc) from None
        if result.upserted_id is not None:
            return ADDED
        return UPDATED if overwrite else None

    def count(self):
        try:
            return self.posts.estimated_document_count()
        except self.errors.PyMongoError as exc:
            raise self._fail(exc) from None

    def close(self):
        self.client.close()

    @contextmanager
    def claim(self, note_id, owner, overwrite=False):
        now = dt.datetime.now(dt.timezone.utc)
        try:
            # Matches only a missing or expired claim; a live claim makes the upsert collide.
            self.claims.update_one({'_id': note_id, 'expires': {'$lte': now}},
                                   {'$set': {'owner': owner, 'expires': now + dt.timedelta(hours=1)}},
                                   upsert=True)
        except self.errors.DuplicateKeyError:
            yield False
            return
        except self.errors.PyMongoError as exc:
            raise self._fail(exc) from None
        try:
            try:
                fresh = overwrite or self.posts.find_one({'note_id': note_id}, {'_id': 1}) is None
            except self.errors.PyMongoError as exc:
                raise self._fail(exc) from None
            yield fresh
        finally:
            try:
                self.claims.delete_one({'_id': note_id, 'owner': owner})
            except self.errors.PyMongoError:
                pass  # expires by itself


def count_saved(settings):
    """(count, description) without creating folders or files that do not exist yet."""
    kind = settings['storage']
    if kind in ('csv', 'sqlite'):
        folder = Path(settings['data_dir'])
        name = 'notes.csv' if kind == 'csv' else 'notes.sqlite3'
        if not (folder / name).exists():
            return 0, f'CSV · {folder}' if kind == 'csv' else f'SQLite · {folder / name}'
    store = open_store(settings)
    try:
        return store.count(), store.describe()
    finally:
        store.close()


def open_store(settings):
    kind = settings['storage']
    if kind == 'csv':
        return CsvStore(settings['data_dir'])
    if kind == 'sqlite':
        return SqliteStore(settings['data_dir'])
    if kind == 'mongo':
        return MongoStore(settings['mongo_uri'], settings['mongo_collection'])
    raise StorageError(f'未知的存储方式：{kind}')
