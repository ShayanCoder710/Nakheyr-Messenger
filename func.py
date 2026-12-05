import json
import os
import re
import secrets
import threading
import time
from datetime import datetime, date, timedelta
from functools import wraps

from flask import session, redirect, url_for, current_app, flash, abort, request
from models.models import db, User, Chat, ChatMember, Message, Report, Block, HiddenMessage, Avatar, Poll, PollVote, Gif, UserSession
from config import ADMIN_USERNAME
from sqlalchemy.orm import joinedload

IMAGE_EXT = {'png', 'jpg', 'jpeg', 'gif', 'webp', 'svg', 'bmp', 'avif', 'heic', 'heif', 'tiff'}
VIDEO_EXT = {'mp4', 'mov', 'webm', 'mkv', 'avi', 'm4v', '3gp', 'mpeg', 'mpg', 'ogv'}
AUDIO_EXT = {'mp3', 'wav', 'ogg', 'oga', 'm4a', 'aac', 'flac', 'opus', 'weba', 'wma', 'amr'}
DOC_EXT = {'pdf', 'txt', 'md', 'csv', 'json', 'xml', 'log', 'rtf', 'doc', 'docx', 'odt',
           'xls', 'xlsx', 'ods', 'ppt', 'pptx', 'odp', 'epub'}
ARCHIVE_EXT = {'zip', 'rar', '7z', 'tar', 'gz', 'tgz', 'bz2', 'xz', 'cab', 'iso', 'jar', 'war'}
CODE_EXT = {
    'html', 'htm', 'xhtml', 'css', 'scss', 'sass', 'less', 'styl', 'vue', 'svelte', 'astro',
    'js', 'mjs', 'cjs', 'ts', 'mts', 'cts', 'jsx', 'tsx', 'jsonc', 'json5', 'webmanifest',
    'py', 'pyw', 'pyi', 'rb', 'rbw', 'php', 'phtml', 'pl', 'pm', 'lua', 'r', 'rmd', 'jl',
    'tcl', 'awk', 'sed', 'vbs', 'vba', 'ps1', 'psm1',
    'c', 'h', 'cc', 'cpp', 'cxx', 'c++', 'hh', 'hpp', 'hxx', 'cs', 'go', 'rs', 'java',
    'kt', 'kts', 'scala', 'sc', 'swift', 'm', 'mm', 'dart', 'nim', 'zig', 'v', 'd',
    'f', 'f90', 'f95', 'for', 'pas', 'pp', 'groovy', 'gradle', 'clj', 'cljs', 'cljc',
    'el', 'lisp', 'scm', 'rkt', 'ml', 'mli', 'hs', 'lhs', 'erl', 'hrl', 'ex', 'exs', 'eex', 'heex',
    'fs', 'fsx', 'fsi', 'asm', 's', 'sol', 'mat', 'stan', 'pde', 'ino', 'qml', 'vala', 'vapi',
    'hx', 'glsl', 'hlsl', 'wgsl', 'frag', 'vert', 'jsp', 'asp', 'aspx', 'cfm', 'ejs', 'hbs',
    'pug', 'jade', 'njk', 'liquid', 'twig', 'mustache', 'haml', 'slim', 'erb', 'astro',
    'sh', 'bash', 'zsh', 'fish', 'ksh', 'csh', 'bat', 'cmd', 'mk', 'cmake',
    'tf', 'tfvars', 'hcl', 'bicep', 'nginx',
    'yml', 'yaml', 'toml', 'ini', 'cfg', 'conf', 'properties', 'json', 'xml', 'env',
    'sql', 'graphql', 'gql', 'proto', 'prisma', 'avsc',
    'tex', 'bib', 'rst', 'adoc', 'asciidoc', 'org', 'ipynb', 'gitignore', 'gitattributes',
    'editorconfig', 'dockerignore',
}
CODE_NAMES = {'makefile', 'dockerfile', 'jenkinsfile', 'rakefile', 'gemfile', 'procfile',
              'vagrantfile', 'justfile', 'brewfile', 'cmakelists', 'license', 'readme',
              'changelog', 'authors', 'notice', 'todo'}
ALLOWED_EXT = IMAGE_EXT | VIDEO_EXT | AUDIO_EXT | DOC_EXT | ARCHIVE_EXT | CODE_EXT
INLINE_UNSAFE_EXT = {'html', 'htm', 'xhtml', 'svg', 'js', 'mjs', 'cjs', 'xml'}
AVATAR_EXT = IMAGE_EXT - {'svg'}
MAX_FILE_MB = 50


def allowed_upload(filename):
    name = (filename or '').strip()
    if not name:
        return False
    ext = name.rsplit('.', 1)[-1].lower() if '.' in name else ''
    return ext in ALLOWED_EXT or name.lower() in CODE_NAMES



def kind_for(filename, mimetype=''):
    ext = filename.rsplit('.', 1)[-1].lower() if filename and '.' in filename else ''
    if ext in IMAGE_EXT or (mimetype or '').startswith('image/'):
        return 'image'
    if ext in VIDEO_EXT or (mimetype or '').startswith('video/'):
        return 'video'
    if ext in AUDIO_EXT or (mimetype or '').startswith('audio/'):
        return 'audio'
    return 'file'



def init_db():
    _ensure_utf8mb4()
    db.create_all()
    _ensure_columns()
    _ensure_chat_usernames()
    _ensure_poll_tables()
    _backfill_avatars()
    admin = User.query.filter_by(username=ADMIN_USERNAME).first()
    if not admin:
        admin = User(
            username=ADMIN_USERNAME,
            display_name='',
            bio='',
            password_hash='',
            is_admin=True,
        )
        db.session.add(admin)
        db.session.commit()
    elif admin.display_name or admin.bio or admin.password_hash:
        admin.display_name = ''
        admin.bio = ''
        admin.password_hash = ''
        db.session.commit()


def _ensure_utf8mb4():
    from sqlalchemy import text
    with db.engine.begin() as conn:
        db_name = conn.execute(text("SELECT DATABASE()")).scalar()
        conn.execute(text(
            f"ALTER DATABASE `{db_name}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
        ))
        stale = conn.execute(text(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = DATABASE() AND table_collation NOT LIKE 'utf8mb4%'"
        )).scalars().all()
        for table in stale:
            conn.execute(text(
                f"ALTER TABLE `{table}` CONVERT TO CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
            ))


def _ensure_columns():
    from sqlalchemy import text
    spec = [
        ('chat_members', 'title', "VARCHAR(30) NOT NULL DEFAULT ''"),
        ('messages', 'pinned', "BOOLEAN NOT NULL DEFAULT 0"),
        ('messages', 'reply_to', "INTEGER NULL"),
        ('chats', 'is_public', "BOOLEAN NOT NULL DEFAULT 1"),
        ('chats', 'username', "VARCHAR(30) NULL"),
        ('chat_members', 'muted', "BOOLEAN NOT NULL DEFAULT 0"),
        ('chat_members', 'archived', "BOOLEAN NOT NULL DEFAULT 0"),
        ('chat_members', 'permissions', "TEXT NULL"),
        ('chat_members', 'draft', "TEXT NULL"),
        ('chat_members', 'slow_mode_last', "DATETIME NULL"),
        ('chats', 'slow_mode', "INTEGER NOT NULL DEFAULT 0"),
        ('messages', 'fwd_from_id', "INTEGER NULL"),
        ('messages', 'fwd_from_name', "VARCHAR(60) NOT NULL DEFAULT ''"),
        ('users', 'read_receipts', "BOOLEAN NOT NULL DEFAULT 1"),
        ('users', 'show_online', "BOOLEAN NOT NULL DEFAULT 1"),
        ('users', 'theme', "VARCHAR(10) NOT NULL DEFAULT 'dark'"),
        ('gifs', 'kind', "VARCHAR(10) NOT NULL DEFAULT 'gif'"),
        ('users', 'session_ver', "INTEGER NOT NULL DEFAULT 0"),
        ('users', 'is_bot', "BOOLEAN NOT NULL DEFAULT 0"),
        ('messages', 'buttons', "TEXT NULL"),
        ('bots', 'commands', "TEXT NULL"),
        ('messages', 'client_msg_id', "VARCHAR(40) NULL"),
    ]
    with db.engine.connect() as conn:
        for table, col, coldef in spec:
            exists = conn.execute(
                text(
                    "SELECT COUNT(*) FROM information_schema.columns "
                    "WHERE table_schema = DATABASE() AND table_name = :t AND column_name = :c"
                ),
                {"t": table, "c": col},
            ).scalar()
            if not exists:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {col} {coldef}"))
        conn.commit()


CHAT_USERNAME_RE = re.compile(r'^[a-z][a-z0-9_]{2,29}$')
RESERVED_USERNAMES = {
    'admin', 'nakheyr', 'nakhir', 'support', 'group', 'channel', 'settings',
    'login', 'register', 'logout', 'profile', 'api', 'files', 'static', 'chat',
}


def username_taken(name, user_id=None, chat_id=None):
    name = (name or '').lower()
    if not name:
        return False
    u = User.query.filter(db.func.lower(User.username) == name).first()
    if u and (user_id is None or u.id != user_id):
        return True
    c = Chat.query.filter(db.func.lower(Chat.username) == name).first()
    if c and (chat_id is None or c.id != chat_id):
        return True
    return False


def _slugify(name):
    return re.sub(r'[^a-z0-9_]', '', (name or '').lower())


def generate_chat_username(name, chat_type):
    base = _slugify(name)[:26]
    if not base or not base[0].isalpha():
        base = ('g' if chat_type == 'group' else 'c') + base
    base = base[:28]
    candidate = base
    while len(candidate) < 3 or username_taken(candidate):
        candidate = base[:24] + secrets.token_hex(2)
    return candidate


def _ensure_chat_usernames():
    from sqlalchemy import text
    with db.engine.connect() as conn:
        indexed = conn.execute(text(
            "SELECT COUNT(*) FROM information_schema.statistics "
            "WHERE table_schema = DATABASE() AND table_name = 'chats' "
            "AND index_name = 'ix_chats_username' AND non_unique = 0"
        )).scalar()
    if not indexed:
        with db.engine.begin() as conn:
            try:
                conn.execute(text("CREATE UNIQUE INDEX ix_chats_username ON chats (username)"))
            except Exception:
                pass


def _ensure_poll_tables():
    from sqlalchemy import text
    with db.engine.begin() as conn:
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS polls (
              id INT AUTO_INCREMENT PRIMARY KEY,
              chat_id INT NOT NULL,
              message_id INT NOT NULL,
              question VARCHAR(300) NOT NULL DEFAULT '',
              options TEXT NOT NULL,
              multi BOOLEAN NOT NULL DEFAULT 0,
              closed BOOLEAN NOT NULL DEFAULT 0,
              created_by INT NULL,
              created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
              INDEX ix_polls_chat_id (chat_id),
              INDEX ix_polls_message_id (message_id)
            ) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci
        """))
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS poll_votes (
              id INT AUTO_INCREMENT PRIMARY KEY,
              poll_id INT NOT NULL,
              user_id INT NOT NULL,
              option_index INT NOT NULL,
              created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
              UNIQUE KEY uq_poll_vote (poll_id, user_id, option_index),
              INDEX ix_poll_votes_poll_id (poll_id),
              INDEX ix_poll_votes_user_id (user_id)
            ) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci
        """))
        has_col = conn.execute(text(
            "SELECT COUNT(*) FROM information_schema.columns "
            "WHERE table_schema = DATABASE() AND table_name = 'polls' AND column_name = 'expires_at'"
        )).scalar()
        if not has_col:
            conn.execute(text(
                "ALTER TABLE polls ADD COLUMN expires_at DATETIME NULL AFTER closed"
            ))


def current_user():
    uid = session.get('user_id')
    if not uid:
        return None
    user = User.query.get(uid)
    if not user:
        session.pop('user_id', None)
        return None
    if user.session_ver is not None and session.get('session_ver') != user.session_ver:
        session.pop('user_id', None)
        session.pop('session_ver', None)
        session.pop('session_key', None)
        return None
    key = session.get('session_key')
    if not key:
        key = open_user_session(user)
        if key:
            session['session_key'] = key
    else:
        if not _session_key_exists(user.id, key):
            session.pop('user_id', None)
            session.pop('session_ver', None)
            session.pop('session_key', None)
            return None
        touch_user_session(user.id, key)
    return user


_SESSION_TOUCH = {}
_SESSION_EXISTS = {}
_SESSION_EXISTS_TTL = 30


def _session_key_exists(user_id, key):
    hit = _SESSION_EXISTS.get((user_id, key))
    if hit and hit[1] > time.time():
        return hit[0]
    row = UserSession.query.filter_by(user_id=user_id, key=key).first()
    ok = row is not None
    if len(_SESSION_EXISTS) > 4000:
        _SESSION_EXISTS.clear()
    _SESSION_EXISTS[(user_id, key)] = (ok, time.time() + _SESSION_EXISTS_TTL)
    return ok


def touch_user_session(user_id, key):
    now = datetime.utcnow()
    last = _SESSION_TOUCH.get(key)
    if last and (now - last).total_seconds() < 45:
        return
    _SESSION_TOUCH[key] = now
    db.session.execute(
        db.update(UserSession)
        .where(UserSession.user_id == user_id, UserSession.key == key)
        .values(last_active_at=now)
    )
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()


def open_user_session(user, ua=None, ip=None):
    from flask import request as _rq
    try:
        ua = ua if ua is not None else (_rq.headers.get('User-Agent') or '')
        ip = ip if ip is not None else (_rq.headers.get('X-Forwarded-For', '') or _rq.remote_addr or '')
        ip = ip.split(',')[0].strip()
    except Exception:
        ua, ip = ua or '', ip or ''
    key = secrets.token_urlsafe(32)
    row = UserSession(user_id=user.id, key=key, user_agent=(ua or '')[:300], ip=(ip or '')[:64])
    db.session.add(row)
    try:
        db.session.commit()
        _SESSION_TOUCH[key] = datetime.utcnow()
    except Exception:
        db.session.rollback()
        return None
    return key


def close_user_session(user_id, key):
    if not key:
        return False
    row = UserSession.query.filter_by(user_id=user_id, key=key).first()
    if not row:
        return False
    db.session.delete(row)
    db.session.commit()
    _SESSION_TOUCH.pop(key, None)
    _SESSION_EXISTS.pop((user_id, key), None)
    return True


def close_other_user_sessions(user_id, keep_key):
    q = UserSession.query.filter(UserSession.user_id == user_id)
    if keep_key:
        q = q.filter(UserSession.key != keep_key)
    rows = q.all()
    for r in rows:
        _SESSION_TOUCH.pop(r.key, None)
        _SESSION_EXISTS.pop((user_id, r.key), None)
        db.session.delete(r)
    db.session.commit()
    return len(rows)


def rotate_user_session(user, old_key):
    close_user_session(user.id, old_key)
    return open_user_session(user)


def device_label(ua):
    ua = (ua or '').lower()
    if not ua:
        return 'دستگاه ناشناس'
    os_name = 'دستگاه'
    if 'android' in ua:
        os_name = 'اندروید'
    elif 'iphone' in ua or 'ipad' in ua or 'ios' in ua:
        os_name = 'آیفون' if 'ipad' not in ua else 'آیپد'
    elif 'windows' in ua:
        os_name = 'ویندوز'
    elif 'mac os' in ua or 'macintosh' in ua:
        os_name = 'مک'
    elif 'linux' in ua:
        os_name = 'لینوکس'
    browser = 'مرورگر'
    if 'edg/' in ua:
        browser = 'Edge'
    elif 'opr/' in ua or 'opera' in ua:
        browser = 'Opera'
    elif 'firefox' in ua:
        browser = 'Firefox'
    elif 'chrome' in ua or 'crios' in ua:
        browser = 'Chrome'
    elif 'safari' in ua:
        browser = 'Safari'
    return f'{browser} · {os_name}'


def require_auth(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        user = current_user()
        if not user:
            nxt = request.path
            if request.query_string:
                nxt += '?' + request.query_string.decode()
            return redirect(url_for('login', next=nxt))
        if user.is_banned:
            flash('حساب شما مسدود شده است.', 'error')
            return redirect(url_for('login'))
        return fn(*args, **kwargs)
    return wrapper


def require_admin(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        user = current_user()
        if not user or not user.is_admin:
            abort(403)
        return fn(*args, **kwargs)
    return wrapper


def save_avatar(filename):
    ext = filename.rsplit('.', 1)[-1].lower() if '.' in filename else ''
    if ext not in AVATAR_EXT:
        return ''
    user = current_user()
    fname = f'{user.id}_{secrets.token_hex(4)}.{ext}'
    target = current_app.config['AVATAR_DIR']
    os.makedirs(target, exist_ok=True)
    request.files['avatar'].save(os.path.join(target, fname))
    return fname


def mp4_has_audio(path):
    import struct
    try:
        with open(path, 'rb') as fh:
            data = fh.read()
    except OSError:
        return False
    n = len(data)

    def box_bounds(off):
        if off + 8 > n:
            return None
        btype = data[off + 4:off + 8]
        size = struct.unpack('>I', data[off:off + 4])[0]
        hdr = 8
        if size == 1:
            if off + 16 > n:
                return None
            size = struct.unpack('>Q', data[off + 8:off + 16])[0]
            hdr = 16
        elif size == 0:
            size = n - off
        size = max(size, hdr)
        return btype, off + hdr, off + size

    def track_has_audio(trak_body, trak_end):
        o2 = trak_body
        while o2 + 8 <= trak_end:
            t2 = box_bounds(o2)
            if t2 is None:
                break
            if t2[0] == b'mdia':
                o3 = t2[1]
                e3 = t2[2]
                while o3 + 8 <= e3:
                    t3 = box_bounds(o3)
                    if t3 is None:
                        break
                    if t3[0] == b'hdlr':
                        h = data[t3[1] + 8:t3[1] + 12]
                        if h == b'soun':
                            return True
                        break
                    o3 = t3[2]
            o2 = t2[2]
        return False

    off = 0
    while off + 8 <= n:
        bt = box_bounds(off)
        if bt is None:
            break
        btype, body, end = bt
        if btype == b'moov':
            o2 = body
            while o2 + 8 <= end:
                t2 = box_bounds(o2)
                if t2 is None:
                    break
                if t2[0] == b'trak' and track_has_audio(t2[1], t2[2]):
                    return True
                o2 = t2[2]
            return False
        off = end
    return False


def save_upload_file(file):
    if not allowed_upload(file.filename):
        return None
    if file.content_length and file.content_length > MAX_FILE_MB * 1024 * 1024:
        return None
    user = current_user()
    safe_name = re.sub(r'[^\w.\-]', '_', file.filename)[:60]
    fname = f'{secrets.token_hex(4)}_{safe_name}'
    target = os.path.join(current_app.config['UPLOAD_DIR'], str(user.id))
    os.makedirs(target, exist_ok=True)
    dest = os.path.join(target, fname)
    file.save(dest)
    if os.path.getsize(dest) > MAX_FILE_MB * 1024 * 1024:
        try:
            os.remove(dest)
        except OSError:
            pass
        return None
    return f'{user.id}/{fname}'


def is_blocked(a, b):
    return Block.query.filter(
        db.or_(
            db.and_(Block.user_id == a, Block.blocked_user_id == b),
            db.and_(Block.user_id == b, Block.blocked_user_id == a)
        )
    ).first() is not None


PERMISSION_KEYS = [
    'send_messages',
    'send_media',
    'add_members',
    'pin_messages',
    'delete_messages',
    'manage_members',
]

PERMISSION_LABELS = {
    'send_messages': 'ارسال پیام',
    'send_media': 'ارسال عکس و فایل',
    'add_members': 'افزودن عضو',
    'pin_messages': 'پین کردن پیام',
    'delete_messages': 'حذف پیام دیگران',
    'manage_members': 'مدیریت اعضا',
}


def default_perms(role):
    if role in ('owner', 'admin'):
        return {k: True for k in PERMISSION_KEYS}
    return {
        'send_messages': True,
        'send_media': True,
        'add_members': False,
        'pin_messages': False,
        'delete_messages': False,
        'manage_members': False,
    }


def member_perms(member):
    if not member:
        return default_perms('member')
    base = default_perms(member.role)
    if member.role == 'owner':
        return base
    for k, v in member.perm_dict().items():
        if k in PERMISSION_KEYS:
            base[k] = bool(v)
    return base


def get_or_create_dm(user_a, user_b):
    chat = Chat.query.filter(
        Chat.chat_type == 'dm',
        Chat.members.any(ChatMember.user_id == user_a.id),
        Chat.members.any(ChatMember.user_id == user_b.id),
    ).first()
    if chat:
        return chat, False
    lock_key = f'dm:{min(user_a.id, user_b.id)}:{max(user_a.id, user_b.id)}'
    with _DM_LOCKS.setdefault(lock_key, __import__('threading').Lock()):
        chat = Chat.query.filter(
            Chat.chat_type == 'dm',
            Chat.members.any(ChatMember.user_id == user_a.id),
            Chat.members.any(ChatMember.user_id == user_b.id),
        ).first()
        if chat:
            return chat, False
        chat = Chat(chat_type='dm')
        db.session.add(chat)
        db.session.flush()
        db.session.add_all([
            ChatMember(chat_id=chat.id, user_id=user_a.id),
            ChatMember(chat_id=chat.id, user_id=user_b.id),
        ])
        db.session.commit()
        return chat, True


_DM_LOCKS = {}


def create_group(owner, name, description, member_ids, is_public=True):
    chat = Chat(chat_type='group', name=name, description=description, owner_id=owner.id,
                is_public=is_public)
    db.session.add(chat)
    db.session.flush()
    db.session.add(ChatMember(chat_id=chat.id, user_id=owner.id, role='owner'))
    for uid in set(member_ids):
        if uid != owner.id:
            db.session.add(ChatMember(chat_id=chat.id, user_id=uid, role='member'))
    db.session.commit()
    return chat


def create_channel(owner, name, description, is_public=True):
    chat = Chat(chat_type='channel', name=name, description=description, owner_id=owner.id,
                is_public=is_public)
    db.session.add(chat)
    db.session.flush()
    db.session.add(ChatMember(chat_id=chat.id, user_id=owner.id, role='owner'))
    db.session.commit()
    return chat


def save_chat_avatar(owner, filename):
    ext = filename.rsplit('.', 1)[-1].lower() if '.' in filename else ''
    if ext not in AVATAR_EXT:
        return ''
    fname = f'chat_{owner.id}_{secrets.token_hex(4)}.{ext}'
    target = current_app.config['AVATAR_DIR']
    os.makedirs(target, exist_ok=True)
    request.files['avatar'].save(os.path.join(target, fname))
    return fname


def list_owner_avatars(owner_type, owner_id):
    return (Avatar.query
            .filter_by(owner_type=owner_type, owner_id=owner_id)
            .order_by(Avatar.created_at.desc(), Avatar.id.desc())
            .all())


def recompute_owner_primary(owner_type, owner_id):
    avs = list_owner_avatars(owner_type, owner_id)
    prim = next((a.path for a in avs if a.is_primary), None)
    if prim is None:
        prim = avs[0].path if avs else ''
        if avs:
            for a in avs:
                a.is_primary = (a.path == prim)
    target = User.query.get(owner_id) if owner_type == 'user' else Chat.query.get(owner_id)
    if target is not None:
        target.avatar = prim
    db.session.commit()


def add_owner_avatar(owner_type, owner_id, filename):
    a = Avatar(owner_type=owner_type, owner_id=owner_id, path=filename,
               is_primary=True, created_at=datetime.utcnow())
    db.session.add(a)
    db.session.flush()
    Avatar.query.filter(Avatar.owner_type == owner_type, Avatar.owner_id == owner_id,
                       Avatar.id != a.id).update({'is_primary': False})
    db.session.commit()
    recompute_owner_primary(owner_type, owner_id)
    return a


def set_owner_avatar_primary(owner_type, owner_id, avatar_id):
    Avatar.query.filter(Avatar.owner_type == owner_type, Avatar.owner_id == owner_id,
                       Avatar.is_primary.is_(True)).update({'is_primary': False})
    a = Avatar.query.get(avatar_id)
    if a and a.owner_type == owner_type and a.owner_id == owner_id:
        a.is_primary = True
    db.session.flush()
    recompute_owner_primary(owner_type, owner_id)
    return a


def delete_owner_avatar(owner_type, owner_id, avatar_id):
    a = Avatar.query.get(avatar_id)
    if not a or a.owner_type != owner_type or a.owner_id != owner_id:
        return False
    path = a.path
    db.session.delete(a)
    db.session.flush()
    recompute_owner_primary(owner_type, owner_id)
    target_file = os.path.join(current_app.config['AVATAR_DIR'], path)
    if os.path.exists(target_file):
        try:
            os.remove(target_file)
        except OSError:
            pass
    return True


def owner_avatar_gallery(owner_type, owner_id):
    return [a.to_dict() for a in list_owner_avatars(owner_type, owner_id)]


def _backfill_avatars():
    for u in User.query.filter(User.avatar.isnot(None), User.avatar != '').all():
        if not Avatar.query.filter_by(owner_type='user', owner_id=u.id, path=u.avatar).first():
            db.session.add(Avatar(owner_type='user', owner_id=u.id, path=u.avatar,
                                  is_primary=True, created_at=datetime.utcnow()))
    for c in Chat.query.filter(Chat.avatar.isnot(None), Chat.avatar != '').all():
        if not Avatar.query.filter_by(owner_type='chat', owner_id=c.id, path=c.avatar).first():
            db.session.add(Avatar(owner_type='chat', owner_id=c.id, path=c.avatar,
                                  is_primary=True, created_at=datetime.utcnow()))
    db.session.commit()


def chat_display_name(chat, viewer, members=None):
    if chat.chat_type == 'dm':
        ms = chat.members if members is None else members
        other = next((m.user for m in ms if m.user_id != viewer.id), None)
        return other.public_name if other else 'ذخیره‌شده‌ها'
    return chat.name or 'گروه'


def get_or_create_notes(user):
    chat = Chat.query.filter(
        Chat.chat_type == 'dm',
        Chat.members.any(ChatMember.user_id == user.id),
        ~Chat.members.any(ChatMember.user_id != user.id),
    ).first()
    if chat:
        return chat, False
    with _DM_LOCKS.setdefault(f'notes:{user.id}', threading.Lock()):
        chat = Chat.query.filter(
            Chat.chat_type == 'dm',
            Chat.members.any(ChatMember.user_id == user.id),
            ~Chat.members.any(ChatMember.user_id != user.id),
        ).first()
        if chat:
            return chat, False
        chat = Chat(chat_type='dm')
        db.session.add(chat)
        db.session.flush()
        db.session.add(ChatMember(chat_id=chat.id, user_id=user.id))
        db.session.commit()
        return chat, True


def snippet(content, msg_type='text'):
    if msg_type == 'image':
        return 'تصویر'
    if msg_type == 'video':
        return 'ویدیو'
    if msg_type == 'audio':
        return 'پیام صوتی'
    if msg_type == 'file':
        return 'فایل'
    text = (content or '').replace('\n', ' ')
    if msg_type == 'system':
        return text[:60] + ('…' if len(text) > 60 else '')
    return text[:40] + ('…' if len(text) > 40 else '')


def user_chats(user_id):
    q = Chat.query.filter(
        Chat.chat_type == 'dm',
        Chat.members.any(ChatMember.user_id == user_id),
    ).all()
    owned = Chat.query.filter(
        Chat.chat_type.in_(['group', 'channel']),
        db.or_(
            Chat.owner_id == user_id,
            Chat.members.any(ChatMember.user_id == user_id),
        ),
    ).all()
    seen = {c.id for c in q}
    q += [c for c in owned if c.id not in seen]
    return q


def unread_counts(user):
    chats = user_chats(user.id)
    if not chats:
        return []
    uid = user.id
    chat_ids = [c.id for c in chats]
    hidden_ids = {row[0] for row in db.session.execute(
        db.select(HiddenMessage.message_id).filter_by(user_id=uid)
    ).all()}
    unread_stmt = db.select(Message.chat_id, db.func.count(Message.id)).select_from(Message)
    unread_stmt = unread_stmt.filter(
        Message.chat_id.in_(chat_ids),
        Message.deleted.is_(False),
        Message.sender_id != uid,
        Message.msg_type != 'system',
        db.or_(
            Message.read_by.is_(None),
            Message.read_by == '',
            Message.read_by == '[]',
            ~db.func.json_contains(Message.read_by, uid),
        ),
    )
    if hidden_ids:
        unread_stmt = unread_stmt.filter(~Message.id.in_(sorted(hidden_ids)))
    unread_by_chat = {}
    for cid, cnt in db.session.execute(unread_stmt.group_by(Message.chat_id)).all():
        unread_by_chat[cid] = cnt
    members_by_chat = {}
    my_member = {}
    mem_rows = db.session.execute(
        db.select(ChatMember)
        .where(ChatMember.chat_id.in_(chat_ids))
        .options(joinedload(ChatMember.user))
    ).scalars().all()
    for m in mem_rows:
        members_by_chat.setdefault(m.chat_id, []).append(m)
        if m.user_id == user.id:
            my_member[m.chat_id] = m
    peer_ids = {
        m.user.id for chat in chats
        if chat.chat_type == 'dm'
        for m in members_by_chat.get(chat.id, [])
        if m.user_id != uid and m.user
    }
    blocked_peers = set()
    if peer_ids:
        block_rows = db.session.execute(
            db.select(Block.user_id, Block.blocked_user_id).filter(
                db.or_(
                    Block.user_id == uid,
                    db.and_(Block.blocked_user_id == uid, Block.user_id.in_(peer_ids))
                )
            )
        ).all()
        for r in block_rows:
            if r[0] == uid:
                blocked_peers.add(r[1])
            else:
                blocked_peers.add(r[0])
    last_q = db.select(db.func.max(Message.id)).filter(
        Message.chat_id.in_(chat_ids),
        Message.deleted.is_(False),
    )
    if hidden_ids:
        last_q = last_q.filter(~Message.id.in_(hidden_ids))
    max_ids = [row[0] for row in db.session.execute(
        last_q.group_by(Message.chat_id)
    ).all()]
    lasts = {}
    if max_ids:
        for m in Message.query.filter(Message.id.in_(max_ids)).all():
            lasts[m.chat_id] = m
    out = []
    for chat in chats:
        members = members_by_chat.get(chat.id, [])
        last = lasts.get(chat.id)
        last_text = ''
        if last:
            sender = next((m.user for m in members if m.user_id == last.sender_id), None)
            if last.msg_type == 'system':
                prefix = ''
            elif last.sender_id == uid:
                prefix = 'شما · ' if chat.chat_type != 'dm' else ''
            elif sender and chat.chat_type != 'dm':
                prefix = f'{sender.public_name} · '
            else:
                prefix = ''
            if (last.msg_type != 'system' and last.sender_id != uid and user.username
                    and ('@' + user.username).lower() in (last.content or '').lower()):
                prefix = '@شما · '
            last_text = prefix + snippet(last.content, last.msg_type)
        peer_username = ''
        peer_id = None
        peer_online = False
        blocked = False
        is_notes = chat.chat_type == 'dm' and all(m.user_id == uid for m in members)
        if chat.chat_type == 'dm' and not is_notes:
            other = next((m.user for m in members if m.user_id != uid), None)
            peer_username = other.username if other else ''
            peer_id = other.id if other else None
            blocked = bool(other and other.id in blocked_peers)
            if other and user.show_online:
                peer_online = bool(other.show_online and other.status == 'online')
        out.append({
            'chat_id': chat.id,
            'chat_type': chat.chat_type,
            'name': chat_display_name(chat, user, members),
            'peer_username': peer_username,
            'peer_id': peer_id,
            'peer_online': peer_online,
            'blocked': blocked,
            'is_notes': is_notes,
            'avatar': chat.avatar_url,
            'is_public': bool(chat.is_public),
            'owner_id': chat.owner_id,
            'last': last_text,
            'last_at': last.created_at.isoformat() if last else '',
            'unread': unread_by_chat.get(chat.id, 0),
            'muted': bool(my_member.get(chat.id) and my_member[chat.id].muted),
            'archived': bool(my_member.get(chat.id) and my_member[chat.id].archived),
        })
    out.sort(key=lambda x: x['last_at'], reverse=True)
    return out


def update_streak(user):
    today = date.today()
    last = user.last_streak_day.date() if user.last_streak_day else None
    if last == today:
        return
    if last == today - timedelta(days=1):
        user.streak_days += 1
    else:
        user.streak_days = 1
    user.last_streak_day = datetime.utcnow()


def bump_online(user):
    user.status = 'online'
    user.last_seen = datetime.utcnow()
    update_streak(user)
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()


def avatar_html(user, size=''):
    from markupsafe import escape
    import os as _os
    cls = f'avatar {size}'.strip()
    if isinstance(user, dict):
        av = user.get('avatar', '')
        name = (user.get('display_name') or '?').strip()
        fname = av.rsplit('/', 1)[-1] if av else ''
        file_ok = av and _avatar_file_ok(fname)
    else:
        av = user.avatar_url
        name = (getattr(user, 'public_name', None) or getattr(user, 'name', None) or '?').strip()
        file_ok = user.avatar and _avatar_file_ok(user.avatar)
    initial = escape(name[:1])
    alt = escape(name).replace('"', '&quot;')
    url = escape(av).replace('"', '&quot;')
    inner = f'<span class="av-init">{initial}</span><img src="{url}" alt="{alt}">' if file_ok else initial
    return f'<div class="{cls}">{inner}</div>'


def _avatar_file_ok(fname):
    import os
    from flask import current_app
    if not fname:
        return False
    try:
        return os.path.isfile(os.path.join(current_app.config['AVATAR_DIR'], fname))
    except Exception:
        return True


def admin_stats():
    start = datetime.combine(date.today(), datetime.min.time())
    users_total = db.session.execute(db.select(db.func.count(User.id))).scalar() or 0
    user_flags = {
        (bool(r[0]), bool(r[1])): (r[2] or 0)
        for r in db.session.execute(db.select(User.is_banned, User.is_admin, db.func.count(User.id)).group_by(User.is_banned, User.is_admin))
    }
    active = user_flags.get((False, False), 0)
    msgs_total = db.session.execute(db.select(db.func.count(Message.id))).scalar() or 0
    today_msgs = db.session.execute(
        db.select(db.func.count(Message.id)).filter(Message.created_at >= start)
    ).scalar() or 0
    chat_counts = {r[0]: (r[1] or 0) for r in db.session.execute(
        db.select(Chat.chat_type, db.func.count(Chat.id)).group_by(Chat.chat_type)
    )}
    rep_counts = {r[0]: (r[1] or 0) for r in db.session.execute(
        db.select(Report.status, db.func.count(Report.id)).group_by(Report.status)
    )}
    return {
        'users': users_total,
        'active': active,
        'admins': user_flags.get((False, True), 0) + user_flags.get((True, True), 0),
        'messages': msgs_total,
        'groups': chat_counts.get('group', 0),
        'channels': chat_counts.get('channel', 0),
        'reports': rep_counts.get('open', 0),
        'reports_all': sum(rep_counts.values()),
        'banned': user_flags.get((True, False), 0) + user_flags.get((True, True), 0),
        'today_msgs': today_msgs,
    }


def delete_user_account(uid, reassign_to=None):
    chat_ids = [cid for (cid,) in db.session.query(ChatMember.chat_id).filter_by(user_id=uid).all()]
    dm_chat_ids = []
    if chat_ids:
        dm_chat_ids = [cid for (cid,) in db.session.query(Chat.id).filter(
            Chat.id.in_(chat_ids), Chat.chat_type == 'dm').all()]
    msg_q = Message.query.filter(Message.sender_id == uid)
    if dm_chat_ids:
        msg_q = Message.query.filter(db.or_(Message.sender_id == uid, Message.chat_id.in_(dm_chat_ids)))
    msg_ids = [mid for (mid,) in msg_q.with_entities(Message.id).all()]
    if msg_ids:
        Report.query.filter(Report.message_id.in_(msg_ids)).update(
            {'message_id': None}, synchronize_session=False)
        HiddenMessage.query.filter(HiddenMessage.message_id.in_(msg_ids)).delete(
            synchronize_session=False)
        poll_ids = [p[0] for p in db.session.query(Poll.id).filter(
            Poll.message_id.in_(msg_ids)).all()]
        if poll_ids:
            PollVote.query.filter(PollVote.poll_id.in_(poll_ids)).delete(
                synchronize_session=False)
            Poll.query.filter(Poll.id.in_(poll_ids)).delete(synchronize_session=False)
    if dm_chat_ids:
        HiddenMessage.query.filter(HiddenMessage.chat_id.in_(dm_chat_ids)).delete(
            synchronize_session=False)
    HiddenMessage.query.filter_by(user_id=uid).delete(synchronize_session=False)
    Chat.query.filter_by(owner_id=uid).update({'owner_id': reassign_to}, synchronize_session=False)
    if dm_chat_ids:
        for c in Chat.query.filter(Chat.id.in_(dm_chat_ids)).all():
            db.session.delete(c)
        db.session.flush()
    Message.query.filter_by(sender_id=uid).delete(synchronize_session=False)
    ChatMember.query.filter_by(user_id=uid).delete(synchronize_session=False)
    PollVote.query.filter_by(user_id=uid).delete(synchronize_session=False)
    Poll.query.filter_by(created_by=uid).update(
        {'created_by': None}, synchronize_session=False)
    Gif.query.filter_by(user_id=uid).delete(synchronize_session=False)
    db.session.execute(
        db.text("DELETE FROM hangman_games WHERE host_id = :uid"), {"uid": uid})
    Block.query.filter(db.or_(Block.user_id == uid, Block.blocked_user_id == uid)).delete(
        synchronize_session=False)
    UserSession.query.filter_by(user_id=uid).delete(synchronize_session=False)
    Report.query.filter(db.or_(Report.reporter_id == uid, Report.reported_id == uid)).delete(
        synchronize_session=False)
    u = User.query.get(uid)
    if u:
        db.session.delete(u)
    db.session.commit()


def chat_label(chat, viewer_id=None):
    if not chat:
        return ''
    if chat.chat_type == 'dm':
        other = next((m.user for m in chat.members if m.user_id != viewer_id), None)
        return other.public_name if other else 'پیوی'
    return chat.name or ('گروه' if chat.chat_type == 'group' else 'کانال')
