"""Where posts go: CSV files (default), one SQLite file, or a MongoDB collection.

Every store keeps one record per post id: `note_id` for Xiaohongshu, `post_id` for the other
platforms. A post is a nested dict (see collector.py); CSV flattens it with the platform's columns
(notes.csv plus comments.csv for Xiaohongshu, posts.csv for the others), SQLite keeps it as JSON,
MongoDB keeps it as a document. Each platform has its own files (see settings.data_folder) or
MongoDB collection.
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

from . import platforms
from .paths import IS_WINDOWS
from .settings import data_folder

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
        """ADDED for a new post. A post already saved is left alone (None), or replaced with
        `overwrite` (UPDATED)."""
        raise NotImplementedError

    def count(self):
        raise NotImplementedError

    def close(self):
        pass

    @contextmanager
    def claim(self, post_id, owner, overwrite=False):
        """Yield whether this run should collect the post. Only MongoDB is shared between machines."""
        yield True


def _mkdir(folder, label):
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise StorageError(f'无法创建{label} {folder}：{exc.strerror or exc}') from None


# ---------------------------------------------------------------- CSV

class CsvStore(Store):
    """The platform's posts file (and comments file), UTF-8 with BOM so Excel shows Chinese correctly."""

    def __init__(self, folder, platform, writable=True):
        self.folder = Path(folder)
        self.platform = platform
        self.id_field = platform.id_field
        self.writable = writable  # false only to count the saved posts: never rewrites the files
        _mkdir(self.folder, '数据文件夹')
        self.notes_path = self.folder / platform.csv_name
        self.comments_path = self.folder / platform.comment_csv_name if platform.comment_csv_name else None
        self.ids = set()
        self.note_columns = self._header(self.notes_path, platform.columns, load_ids=True)
        self.comment_columns = (self._header(self.comments_path, platform.comment_columns)
                                if self.comments_path else None)

    def _header(self, path, columns, load_ids=False):
        """Append with the file's own header, so files from an older version stay aligned.
        Columns a later version added go at the end of that header, once (see _add_columns)."""
        try:
            if not path.exists() or path.stat().st_size == 0:
                return list(columns)
            with path.open(encoding='utf-8-sig', newline='') as stream:
                reader = csv.reader(stream)
                header = next(reader, None)
                if not header:
                    return list(columns)
                if load_ids and self.id_field in header:
                    index = header.index(self.id_field)
                    for row in reader:
                        if len(row) > index and row[index]:
                            self.ids.add(row[index])
        except (OSError, csv.Error, UnicodeDecodeError) as exc:
            raise self._read_error(path, exc) from None
        missing = [column for column in columns if column not in header]
        if missing and self.writable and self.id_field in header:
            self._add_columns(path, missing)
            header += missing
        return header

    def _add_columns(self, path, missing):
        """Rewrite the file with `missing` as new empty columns at the end."""
        def write(reader, out):
            writer = csv.writer(out)
            header = next(reader)
            width = len(header) + len(missing)
            writer.writerow(header + missing)
            writer.writerows(row + [''] * (width - len(row)) if len(row) < width else row for row in reader)
        self._rewrite(path, write)

    def describe(self):
        return f'CSV · {self.folder}'

    def known(self, ids):
        return {note_id for note_id in ids if note_id in self.ids}

    def count(self):
        return len(self.ids)

    def save(self, doc, overwrite=False):
        note_id = doc[self.id_field]
        row = self.platform.row(doc)
        comments = self.platform.comment_rows(doc) if self.comments_path else []
        if note_id in self.ids:
            if not overwrite:
                return None
            self._replace(self.notes_path, self.note_columns, note_id, [row])
            if self.comments_path:
                self._replace(self.comments_path, self.comment_columns, note_id, comments)
            return UPDATED
        self._append(self.notes_path, self.note_columns, [row])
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
        """Whether the file has rows of this post."""
        try:
            if not path.exists():
                return False
            with path.open(encoding='utf-8-sig', newline='') as stream:
                reader = csv.reader(stream)
                header = next(reader, None)
                if not header or self.id_field not in header:
                    return False
                index = header.index(self.id_field)
                return any(len(row) > index and row[index] == note_id for row in reader)
        except (OSError, csv.Error, UnicodeDecodeError) as exc:
            raise self._read_error(path, exc) from None

    def _replace(self, path, columns, note_id, rows):
        """Drop the post's earlier rows, then add `rows` at the end. Rewrites the whole file."""
        if not self._holds(path, note_id):
            if rows:
                self._append(path, columns, rows)
            return

        def write(reader, out):
            writer = csv.writer(out)
            header = next(reader)
            index = header.index(self.id_field)
            writer.writerow(header)
            writer.writerows(row for row in reader if len(row) <= index or row[index] != note_id)
            csv.DictWriter(out, fieldnames=columns, restval='', extrasaction='ignore').writerows(rows)
        self._rewrite(path, write)

    def _rewrite(self, path, write):
        """Replace the file with what `write(csv reader of the file, output stream)` writes."""
        fd, temp = tempfile.mkstemp(prefix=f'.{path.stem}-', suffix='.csv', dir=self.folder)
        try:
            try:
                with os.fdopen(fd, 'w', encoding='utf-8-sig', newline='') as out, \
                        path.open(encoding='utf-8-sig', newline='') as stream:
                    write(csv.reader(stream), out)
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
    """One SQLite file with one table: posts(<id field>, document JSON). Xiaohongshu's is
    notes.sqlite3 with posts(note_id, document)."""

    def __init__(self, folder, platform):
        folder = Path(folder)
        _mkdir(folder, '数据文件夹')
        self.path = folder / platform.sqlite_name
        self.id_field = field = platform.id_field
        try:
            self.db = sqlite3.connect(str(self.path), timeout=10, isolation_level=None)
            self.db.execute(f'CREATE TABLE IF NOT EXISTS posts ({field} TEXT PRIMARY KEY, document TEXT NOT NULL)')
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
                rows = self.db.execute(f'SELECT {self.id_field} FROM posts WHERE {self.id_field} IN ({marks})', chunk)
                found.update(row[0] for row in rows)
        except sqlite3.Error as exc:
            raise StorageError(f'SQLite 读取失败：{exc}') from None
        return found

    def save(self, doc, overwrite=False):
        field = self.id_field
        note_id, document = doc[field], json.dumps(doc, ensure_ascii=False)
        try:
            cursor = self.db.execute(f'INSERT OR IGNORE INTO posts ({field}, document) VALUES (?, ?)',
                                     (note_id, document))
            if cursor.rowcount == 1:
                return ADDED
            if not overwrite:
                return None
            self.db.execute(f'UPDATE posts SET document = ? WHERE {field} = ?', (document, note_id))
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
    """The collection is created on first use, with a unique index on the post id field.

    `<collection>_claims` keeps several machines that share the database from opening the
    same post at the same time; a crashed run's claim expires after an hour.
    """

    def __init__(self, uri, collection, id_field):
        try:
            from pymongo import MongoClient
            from pymongo import errors
        except ImportError:
            raise StorageError('缺少 pymongo。请重新运行启动脚本，它会自动安装依赖。') from None
        self.errors = errors
        self.collection = collection
        self.id_field = id_field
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
            self.posts.create_index(id_field, unique=True)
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
            return set(self.posts.distinct(self.id_field, {self.id_field: {'$in': list(ids)}}))
        except self.errors.PyMongoError as exc:
            raise self._fail(exc) from None

    def save(self, doc, overwrite=False):
        where = {self.id_field: doc[self.id_field]}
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
    def claim(self, post_id, owner, overwrite=False):
        now = dt.datetime.now(dt.timezone.utc)
        try:
            # Matches only a missing or expired claim; a live claim makes the upsert collide.
            self.claims.update_one({'_id': post_id, 'expires': {'$lte': now}},
                                   {'$set': {'owner': owner, 'expires': now + dt.timedelta(hours=1)}},
                                   upsert=True)
        except self.errors.DuplicateKeyError:
            yield False
            return
        except self.errors.PyMongoError as exc:
            raise self._fail(exc) from None
        try:
            try:
                fresh = overwrite or self.posts.find_one({self.id_field: post_id}, {'_id': 1}) is None
            except self.errors.PyMongoError as exc:
                raise self._fail(exc) from None
            yield fresh
        finally:
            try:
                self.claims.delete_one({'_id': post_id, 'owner': owner})
            except self.errors.PyMongoError:
                pass  # expires by itself


def count_saved(run):
    """(count, description) of a run's store, without creating folders or files that do not exist yet."""
    platform = platforms.get(run['platform'])
    kind = run['storage']
    if kind in ('csv', 'sqlite'):
        folder = data_folder(run)
        name = platform.csv_name if kind == 'csv' else platform.sqlite_name
        if not (folder / name).exists():
            return 0, f'CSV · {folder}' if kind == 'csv' else f'SQLite · {folder / name}'
    store = open_store(run, writable=False)
    try:
        return store.count(), store.describe()
    finally:
        store.close()


def open_store(run, writable=True):
    """The store for a run's settings (see settings.run_settings). Without `writable` it is
    opened only to count: a CSV file from an older version keeps its columns as they are."""
    platform = platforms.get(run['platform'])
    kind = run['storage']
    if kind == 'csv':
        return CsvStore(data_folder(run), platform, writable)
    if kind == 'sqlite':
        return SqliteStore(data_folder(run), platform)
    if kind == 'mongo':
        return MongoStore(run['mongo_uri'], run['mongo_collection'], platform.id_field)
    raise StorageError(f'未知的存储方式：{kind}')
