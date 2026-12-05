import os
import re
import json
import time
import hmac
import sys
import shutil
import secrets
import socket
import gzip
import threading
import ipaddress
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from datetime import datetime, timedelta, timezone

from werkzeug.exceptions import HTTPException
from flask import (
    Flask, render_template, request, redirect, url_for, session,
    flash, abort, jsonify, send_from_directory, current_app
)
from flask_socketio import SocketIO, emit, join_room
from sqlalchemy.orm import joinedload

from config import MYSQL_CONFIG, SECRET_KEY, ADMIN_USERNAME, ADMIN_DISPLAY_NAME
from models.models import (
    db, User, Chat, ChatMember, Message, Report, Block, HiddenMessage, Poll, PollVote, Avatar, Gif,
    Bot, BotUpdate, ScheduledMessage, UserSession, Article,
)
from func import (
    init_db, current_user, require_auth, require_admin, save_avatar, save_upload_file,
    kind_for, INLINE_UNSAFE_EXT, mp4_has_audio, AUDIO_EXT,
    is_blocked, get_or_create_dm, create_group, create_channel, chat_display_name,
    user_chats, unread_counts, admin_stats, bump_online, avatar_html, save_chat_avatar,
    username_taken, RESERVED_USERNAMES,
    get_or_create_notes, delete_user_account, chat_label,
    member_perms, default_perms, PERMISSION_KEYS, PERMISSION_LABELS,
    add_owner_avatar, set_owner_avatar_primary, delete_owner_avatar, owner_avatar_gallery,
    AVATAR_EXT, open_user_session, close_user_session, close_other_user_sessions,
    rotate_user_session, device_label,
    IMAGE_EXT, VIDEO_EXT, AUDIO_EXT, DOC_EXT, ARCHIVE_EXT, CODE_EXT,
)

BASE = os.path.dirname(os.path.abspath(__file__))
UPLOAD_DIR = os.path.join(BASE, 'uploads')
AVATAR_DIR = os.path.join(UPLOAD_DIR, 'avatar')

app = Flask(__name__, static_folder='static', template_folder='templates')
app.config['SECRET_KEY'] = SECRET_KEY
app.config['SQLALCHEMY_DATABASE_URI'] = MYSQL_CONFIG
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
app.config['MAX_CONTENT_LENGTH'] = 60 * 1024 * 1024
app.config['UPLOAD_DIR'] = UPLOAD_DIR
app.config['AVATAR_DIR'] = AVATAR_DIR
app.config['TEMPLATES_AUTO_RELOAD'] = True
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(days=30)
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'

db.init_app(app)
socketio = SocketIO(app, cors_allowed_origins='*')
USER_SOCKETS = {}

with app.app_context():
    init_db()
    try:
        User.query.filter(User.status == 'online').update({'status': 'offline'}, synchronize_session=False)
        db.session.commit()
    except Exception:
        db.session.rollback()


def ensure_csrf_token():
    if '_csrf' not in session:
        session['_csrf'] = secrets.token_urlsafe(32)
    return session['_csrf']


@app.before_request
def csrf_guard():
    ensure_csrf_token()
    if request.method != 'POST':
        return
    ep = request.endpoint or ''
    if ep.startswith('socketio') or request.path.startswith('/socket.io'):
        return
    if request.path.startswith('/bot/api/'):
        return
    if ep == 'api_upload' and request.form.get('kind') == 'audio':
        return
    if ep == 'api_send_message' and (request.get_json(silent=True) or {}).get('msg_type') == 'audio':
        return
    token = request.headers.get('X-CSRF-Token')
    if token is None:
        token = request.form.get('csrf_token')
    if token is None:
        try:
            token = (request.get_json(silent=True) or {}).get('csrf_token')
        except Exception:
            token = None
    if not hmac.compare_digest(token or '', session.get('_csrf') or ''):
        if (ep or '').startswith('api_') or (ep or '').startswith('admin_'):
            return jsonify(ok=False, error='توکن CSRF نامعتبره. صفحه رو رفرش کن'), 403
        abort(403)


@app.context_processor
def inject_csrf():
    return {'csrf_token': ensure_csrf_token()}


@app.before_request
def touch_online():
    if request.endpoint == 'static':
        return
    user = current_user()
    if not user or user.is_banned:
        return
    now = datetime.utcnow()
    if user.status == 'online' and user.last_seen and (now - user.last_seen).total_seconds() < 20:
        return
    user.status = 'online'
    user.last_seen = now
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()


@app.errorhandler(403)
@app.errorhandler(404)
@app.errorhandler(405)
@app.errorhandler(500)
def handle_http_error(e):
    if (request.endpoint or '').startswith('api_') or request.path.startswith('/api') or request.path.startswith('/bot/api'):
        if isinstance(e, HTTPException):
            return jsonify(ok=False, error=e.name), e.code
    page = {
        403: ('دسترسی غیرمجاز', 'یا لاگین نکرده‌ای یا دسترسی به این بخش نداری.'),
        404: ('چیزی پیدا نشد', 'این آدرس وجود نداره یا جابه‌جا شده.'),
        405: ('روش مجاز نیست', 'این روش درخواست اینجا مجاز نیست.'),
        500: ('خطای سرور', 'مشکلی از سمت ما پیش اومد. بعدا دوباره امتحان کن.'),
    }.get(e.code, ('خطا', str(e)))
    title, desc = page
    return render_template('error.html', code=e.code, title=title, desc=desc), e.code


class SessionExpired(HTTPException):
    code = 419
    description = 'نشست منقضی شد'


@app.errorhandler(SessionExpired)
def handle_session_expired(e):
    if request.path.startswith('/api') or request.path.startswith('/bot/api'):
        return jsonify(ok=False, error='نشست منقضی شد — صفحه رو رفرش کن'), 419
    return render_template('error.html', code=419, title='نشست منقضی شد', desc='صفحه رو یک‌بار رفرش کن و دوباره تلاش کن.'), 419


def can_view_chat(user, chat):
    if user.is_admin:
        return True
    member = ChatMember.query.filter_by(chat_id=chat.id, user_id=user.id).first() is not None
    if member:
        return True
    if chat.chat_type in ('group', 'channel'):
        return bool(chat.is_public)
    return False


def chat_member_ids(chat_id):
    return [m.user_id for m in ChatMember.query.filter_by(chat_id=chat_id)]


def chat_users(chat):
    return [m.user for m in chat.members if m.user]


def my_role_in(user, chat):
    m = ChatMember.query.filter_by(chat_id=chat.id, user_id=user.id).first()
    return m.role if m else None


@app.route('/')
@require_auth
def home():
    user = current_user()
    return render_template('chat.html', chat=None, user=user,
                           messages=[], members=[], role=None)


@app.route('/login', methods=['GET', 'POST'])
def login():
    def safe_next(target):
        return target if target and target.startswith('/') and not target.startswith('//') else None
    if current_user():
        return redirect(safe_next(request.args.get('next')) or url_for('home'))
    if request.method == 'POST':
        username = (request.form.get('username') or '').strip().lower()
        password = request.form.get('password') or ''
        user = User.query.filter_by(username=username).first()
        if not user or not user.check_password(password):
            flash('نام کاربری یا پسورد اشتباهه.', 'error')
            return render_template('login.html', next=safe_next(request.form.get('next')) or '')
        if user.is_banned:
            flash('اکانت شما توسط ادمین مسدود شده است.', 'error')
            return render_template('login.html', next=safe_next(request.form.get('next')) or '')
        if user.is_bot:
            flash('ربات‌ها از API استفاده می‌کنن — لاگین ندارن.', 'error')
            return render_template('login.html', next=safe_next(request.form.get('next')) or '')
        session['user_id'] = user.id
        session['session_ver'] = user.session_ver or 0
        session['session_key'] = open_user_session(user) or ''
        session.permanent = True
        bump_online(user)
        flash(f'خوش برگشتی {user.public_name}!', 'success')
        return redirect(safe_next(request.form.get('next')) or url_for('home'))
    return render_template('login.html', next=safe_next(request.args.get('next')) or '')


@app.route('/register', methods=['GET', 'POST'])
def register():
    if current_user():
        return redirect(url_for('home'))
    if request.method == 'POST':
        username = (request.form.get('username') or '').strip().lower()
        display = (request.form.get('display_name') or '').strip()
        password = request.form.get('password') or ''
        if not re.match(r'^[a-z0-9_]{3,30}$', username):
            flash('نام کاربری: ۳ تا ۳۰ حرف انگلیسی، عدد یا _', 'error')
            return render_template('register.html')
        if len(display) < 2:
            flash('نام نمایشی باید حداقل ۲ حرف باشد.', 'error')
            return render_template('register.html')
        if len(password) < 6:
            flash('پسورد حداقل ۶ کاراکتر باشد.', 'error')
            return render_template('register.html')
        if username in RESERVED_USERNAMES or username_taken(username):
            flash('این نام کاربری قبلا گرفته شده.', 'error')
            return render_template('register.html')
        user = User(username=username, display_name=display)
        user.set_password(password)
        db.session.add(user)
        db.session.commit()
        session['user_id'] = user.id
        session['session_ver'] = user.session_ver or 0
        session['session_key'] = open_user_session(user) or ''
        session.permanent = True
        bump_online(user)
        flash(f'خوش اومدی {display}!', 'success')
        return redirect(url_for('home'))
    return render_template('register.html')


@app.route('/logout', methods=['GET', 'POST'])
def logout():
    user = current_user()
    if user:
        close_user_session(user.id, session.get('session_key'))
        user.status = 'offline'
        user.last_seen = datetime.utcnow()
        user.session_ver = (user.session_ver or 0) + 1
        db.session.commit()
    session.clear()
    return redirect(url_for('login'))


@app.route('/chat/<int:chat_id>')
@require_auth
def chat_page(chat_id):
    user = current_user()
    chat = db.session.execute(
        db.select(Chat).where(Chat.id == chat_id)
        .options(joinedload(Chat.members).joinedload(ChatMember.user))
    ).scalars().first()
    if not chat or not can_view_chat(user, chat):
        abort(404)
    msgs = []
    for m in Message.query.filter_by(chat_id=chat.id, deleted=False).order_by(Message.id.desc()).limit(50).all()[::-1]:
        msgs.append(m.to_dict(user.id))
    _attach_polls_to_messages(msgs, user)
    members = [{**m.user.to_public(), 'role': m.role, 'title': m.title or ''} for m in chat.members if m.user]
    membership = ChatMember.query.filter_by(chat_id=chat.id, user_id=user.id).first()
    return render_template('chat.html', chat=chat, user=user, messages=msgs,
                           members=members, role=my_role_in(user, chat),
                           draft=(membership.draft if membership else '') or '')


@app.route('/chat/<username>')
@require_auth
def chat_page_by_username(username):
    user = current_user()
    if username.isdigit():
        chat = Chat.query.get(int(username))
    else:
        chat = Chat.query.filter(db.func.lower(Chat.username) == username.lower()).first()
    if not chat or chat.chat_type == 'dm':
        abort(404)
    if not can_view_chat(user, chat):
        flash('این گپ خصوصیه. برای ورود باید دعوت بشی.', 'error')
        return redirect(url_for('home'))
    return redirect(url_for('chat_page', chat_id=chat.id))


@app.route('/api/search')
@require_auth
def api_search():
    user = current_user()
    q = (request.args.get('q') or '').strip().lower()
    users = []
    chats = []
    if q:
        users = User.query.filter(
            db.or_(
                db.func.lower(User.username).like(f'%{q}%'),
                db.func.lower(User.display_name).like(f'%{q}%'),
            ),
        ).limit(8).all()
        if q in ADMIN_DISPLAY_NAME.lower() or q in ADMIN_USERNAME:
            admin = User.query.filter_by(username=ADMIN_USERNAME).first()
            if admin and admin not in users:
                users.insert(0, admin)
        public_q = Chat.query.filter(
            Chat.chat_type.in_(['group', 'channel']),
            Chat.is_public.is_(True),
            db.or_(
                db.func.lower(Chat.name).like(f'%{q}%'),
                db.func.lower(Chat.username).like(f'%{q}%'),
                db.func.lower(Chat.description).like(f'%{q}%'),
            ),
        ).limit(8).all()
        known = Chat.query.filter(
            Chat.chat_type.in_(['group', 'channel']),
            db.or_(
                db.func.lower(Chat.name).like(f'%{q}%'),
                db.func.lower(Chat.username).like(f'%{q}%'),
            ),
            Chat.members.any(ChatMember.user_id == user.id),
        ).limit(8).all()
        seen = set()
        for c in list(public_q) + list(known):
            if c.id in seen:
                continue
            if not can_view_chat(user, c):
                continue
            seen.add(c.id)
            chats.append(c)
    return jsonify({
        'users': [u.to_public() for u in users if not u.is_banned],
        'chats': [{
            'id': c.id,
            'chat_type': c.chat_type,
            'name': c.name,
            'username': c.username or '',
            'is_public': bool(c.is_public),
            'is_member': (ChatMember.query.filter_by(chat_id=c.id, user_id=user.id).first() is not None) or user.is_admin,
        } for c in chats],
    })


@app.route('/api/user/by-username', methods=['POST'])
@require_auth
def api_user_by_username():
    user = current_user()
    data = request.get_json(silent=True) or {}
    uname = (data.get('username') or '').strip().lower()
    target = User.query.filter_by(username=uname).first()
    if not target or target.id == user.id:
        return jsonify(ok=False, error='کاربر پیدا نشد')
    if target.is_banned:
        return jsonify(ok=False, error='کاربر مسدود شده')
    if is_blocked(user.id, target.id):
        return jsonify(ok=False, error='کاربر رو بلاک کرده، نمی‌تونی DM بزنی')
    return jsonify(ok=True, user=target.to_public())


@app.route('/api/dm', methods=['POST'])
@require_auth
def api_dm():
    user = current_user()
    data = request.get_json(silent=True) or {}
    peer = User.query.get(int(data.get('user_id') or 0))
    if not peer:
        return jsonify(ok=False, error='کاربر پیدا نشد')
    if peer.id == user.id:
        return jsonify(ok=False, error='با خودت چی می‌خوای گپ بزنی؟')
    if is_blocked(user.id, peer.id):
        return jsonify(ok=False, error='تو یا کاربر مقابل، همدیگه رو بلاک کرده.')
    chat, created = get_or_create_dm(user, peer)
    start_sent = False
    if created and (peer.is_bot or user.is_bot):
        starter, bot_peer = (user, peer) if peer.is_bot else (peer, user)
        bot = Bot.query.filter_by(user_id=bot_peer.id, is_active=True).first()
        if bot:
            m = Message(chat_id=chat.id, sender_id=starter.id, msg_type='text', content='/start')
            db.session.add(m)
            db.session.commit()
            payload = m.to_dict(starter.id)
            socketio.emit('new_message', payload, room=f'user:{starter.id}')
            socketio.emit('new_message', payload, room=f'user:{bot_peer.id}')
            _enqueue_bot_updates(chat, starter.id, m.to_dict(None))
            start_sent = True
    return jsonify(ok=True, chat_id=chat.id, created=created, start_sent=start_sent)


@app.route('/api/notes', methods=['POST'])
@require_auth
def api_notes():
    user = current_user()
    chat, created = get_or_create_notes(user)
    return jsonify(ok=True, chat_id=chat.id, created=created)


@app.route('/api/draft', methods=['POST'])
@require_auth
def api_draft():
    user = current_user()
    data = request.get_json(silent=True) or {}
    try:
        chat_id = int(data.get('chat_id') or 0)
    except (TypeError, ValueError):
        return jsonify(ok=False, error='گپ معتبر نیست')
    text = str(data.get('text') or '')[:2000]
    m = ChatMember.query.filter_by(chat_id=chat_id, user_id=user.id).first()
    if not m:
        return jsonify(ok=False, error='عضو این گپ نیستی')
    m.draft = text
    db.session.commit()
    return jsonify(ok=True, draft=text)


@app.route('/api/group/create', methods=['POST'])
@require_auth
def api_group_create():
    user = current_user()
    data = request.get_json(silent=True) or {}
    name = (data.get('name') or '').strip()
    if len(name) < 2:
        return jsonify(ok=False, error='نام گروه حداقل ۲ حرف')
    member_ids = [int(x) for x in data.get('members', []) if int(x) != user.id]
    is_public = data.get('is_public', True)
    g = create_group(user, name, data.get('description', ''), member_ids, is_public)
    return jsonify(ok=True, chat_id=g.id, is_public=is_public)


@app.route('/api/channel/create', methods=['POST'])
@require_auth
def api_channel_create():
    user = current_user()
    data = request.get_json(silent=True) or {}
    name = (data.get('name') or '').strip()
    if len(name) < 2:
        return jsonify(ok=False, error='نام کانال حداقل ۲ حرف')
    is_public = data.get('is_public', True)
    c = create_channel(user, name, data.get('description', ''), is_public)
    return jsonify(ok=True, chat_id=c.id, is_public=is_public)


@app.route('/api/chat/<int:chat_id>/settings', methods=['POST'])
@require_auth
def api_chat_settings(chat_id):
    user = current_user()
    chat = Chat.query.get(chat_id)
    if not chat or chat.chat_type == 'dm':
        return jsonify(ok=False, error='این گپ قابل تغییر نیست')
    role = my_role_in(user, chat)
    data = request.get_json(silent=True) or {}
    wants_visibility = 'is_public' in data
    wants_edit = any(k in data for k in ('name', 'description'))
    wants_slow = 'slow_mode' in data
    if wants_visibility and role not in ('owner', 'admin') and not user.is_admin:
        return jsonify(ok=False, error='تغییر نوع گپ فقط برای صاحب و ادمین گپ')
    if wants_edit and role not in ('owner', 'admin') and not user.is_admin:
        return jsonify(ok=False, error='تغییر نام و توضیح فقط برای صاحب و ادمین گپ')
    if wants_slow and role not in ('owner', 'admin') and not user.is_admin:
        return jsonify(ok=False, error='تغییر حالت آهسته فقط برای صاحب و ادمین گپ')
    noun = 'کانال' if chat.chat_type == 'channel' else 'گروه'
    old_name = chat.name
    old_desc = chat.description or ''
    old_public = bool(chat.is_public)
    changed = False
    if 'name' in data:
        new_name = (data.get('name') or '').strip()
        if len(new_name) < 2:
            return jsonify(ok=False, error='نام حداقل ۲ حرف')
        chat.name = new_name[:60]
        changed = True
    if 'description' in data:
        chat.description = (data.get('description') or '').strip()[:200]
        changed = True
    if wants_visibility:
        chat.is_public = bool(data.get('is_public'))
        changed = True
    if 'slow_mode' in data:
        try:
            chat.slow_mode = max(0, min(3600, int(data.get('slow_mode') or 0)))
        except (TypeError, ValueError):
            return jsonify(ok=False, error='مقدار حالت آهسته معتبر نیست')
        changed = True
        if not chat.slow_mode:
            ChatMember.query.filter_by(chat_id=chat.id).update({'slow_mode_last': None})
    if changed:
        db.session.commit()
        for mid in chat_member_ids(chat.id):
            socketio.emit('chat_meta', chat.to_public(user), room=f'user:{mid}')
        if chat.name != old_name:
            post_system_message(chat, user, f'نام {noun} از «{old_name}» به «{chat.name}» تغییر کرد')
        if (chat.description or '') != old_desc:
            post_system_message(chat, user, f'توضیحات {noun} تغییر کرد')
        if bool(chat.is_public) != old_public:
            state = 'عمومی' if chat.is_public else 'خصوصی'
            post_system_message(chat, user, f'{noun} {state} شد')
    return jsonify(ok=True, chat=chat.to_public(user), role=role)


def post_system_message(chat, actor, text):
    m = Message(chat_id=chat.id, sender_id=actor.id, msg_type='system', content=text)
    db.session.add(m)
    db.session.commit()
    payload = m.to_dict(actor.id)
    for mid in chat_member_ids(chat.id):
        if mid != actor.id:
            socketio.emit('new_message', payload, room=f'user:{mid}')
    return payload


@app.route('/api/chat/<int:chat_id>/members', methods=['GET', 'POST'])
@require_auth
def api_members(chat_id):
    user = current_user()
    chat = Chat.query.get(chat_id)
    if not chat or not can_view_chat(user, chat):
        abort(404)
    if request.method == 'POST':
        data = request.get_json(silent=True) or {}
        action = data.get('action')
        target = int(data.get('user_id') or 0)
        role = my_role_in(user, chat)
        if action == 'kick':
            if role not in ('owner', 'admin') or target == user.id:
                return jsonify(ok=False, error='دسترسی نداری')
            if chat.owner_id == target:
                return jsonify(ok=False, error='صاحب گروه قابل اخراج نیست')
            if not ChatMember.query.filter_by(chat_id=chat.id, user_id=target).first():
                return jsonify(ok=False, error='این کاربر عضو این گپ نیست')
            tuser = User.query.get(target)
            tname = tuser.public_name if tuser else 'کاربر'
            ChatMember.query.filter_by(chat_id=chat.id, user_id=target).delete()
            db.session.commit()
            noun = 'کانال' if chat.chat_type == 'channel' else 'گروه'
            post_system_message(chat, user, f'«{tname}» توسط «{user.public_name}» از {noun} حذف شد')
            socketio.emit('you_were_removed',
                          {'chat_id': chat.id, 'name': chat.name, 'by': user.public_name},
                          room=f'user:{target}')
            for mid in chat_member_ids(chat.id):
                socketio.emit('chat_meta', chat.to_public(user), room=f'user:{mid}')
            _enqueue_chat_event(chat, 'member_left',
                                {'chat': chat.to_public(user),
                                 'user': tuser.to_public() if tuser else None,
                                 'by': user.public_name})
            return jsonify(ok=True)
        if action == 'leave':
            if chat.owner_id == user.id:
                return jsonify(ok=False, error='صاحب نمی‌تونه گروه رو ترک کنه. اول مالکیت رو منتقل کن.')
            if not ChatMember.query.filter_by(chat_id=chat.id, user_id=user.id).first():
                return jsonify(ok=False, error='تو این گپ عضو نیستی')
            ChatMember.query.filter_by(chat_id=chat.id, user_id=user.id).delete()
            db.session.commit()
            noun = 'کانال' if chat.chat_type == 'channel' else 'گروه'
            post_system_message(chat, user, f'«{user.public_name}» از {noun} خارج شد')
            for mid in chat_member_ids(chat.id):
                socketio.emit('chat_meta', chat.to_public(user), room=f'user:{mid}')
            _enqueue_chat_event(chat, 'member_left',
                                {'chat': chat.to_public(user), 'user': user.to_public()})
            return jsonify(ok=True)
        if action == 'promote':
            if role != 'owner':
                return jsonify(ok=False, error='فقط صاحب گروه')
            if target == chat.owner_id:
                return jsonify(ok=False, error='صاحب گروه قابل تغییر نقش نیست. اول مالکیت رو منتقل کن')
            m = ChatMember.query.filter_by(chat_id=chat.id, user_id=target).first()
            if not m:
                return jsonify(ok=False, error='عضو نیست')
            m.role = 'admin'
            m.set_permissions({})
            db.session.commit()
            return jsonify(ok=True, role=m.role)
        if action == 'demote':
            if role != 'owner':
                return jsonify(ok=False, error='فقط صاحب گروه')
            if target == chat.owner_id:
                return jsonify(ok=False, error='این عضو مالک گروهه')
            m = ChatMember.query.filter_by(chat_id=chat.id, user_id=target).first()
            if not m or m.role != 'admin':
                return jsonify(ok=False, error='این عضو مدیر نیست')
            m.role = 'member'
            m.set_permissions({})
            db.session.commit()
            return jsonify(ok=True, role=m.role)
        if action == 'title':
            if role not in ('owner', 'admin'):
                return jsonify(ok=False, error='فقط صاحب و ادمین می‌تونن لقب بذارن')
            new_title = (data.get('title') or '').strip()[:30]
            m = ChatMember.query.filter_by(chat_id=chat.id, user_id=target).first()
            if not m:
                return jsonify(ok=False, error='عضو نیست')
            m.title = new_title
            db.session.commit()
            return jsonify(ok=True, title=m.title)
        if action == 'permissions':
            if target == user.id:
                return jsonify(ok=False, error='مجوزهای خودت رو نمی‌تونی تغییر بدی')
            if role not in ('owner', 'admin'):
                return jsonify(ok=False, error='دسترسی نداری')
            m = ChatMember.query.filter_by(chat_id=chat.id, user_id=target).first()
            if not m:
                return jsonify(ok=False, error='عضو نیست')
            if m.role == 'owner':
                return jsonify(ok=False, error='مجوزهای مالک قابل تغییر نیست')
            if role == 'admin' and m.role != 'member':
                return jsonify(ok=False, error='فقط می‌تونی اعضای عادی رو مدیریت کنی')
            if 'title' in data:
                m.title = (data.get('title') or '').strip()[:30]
            perms = data.get('permissions')
            if isinstance(perms, dict):
                if role == 'owner':
                    allowed_keys = set(PERMISSION_KEYS)
                else:
                    me_member = ChatMember.query.filter_by(chat_id=chat.id, user_id=user.id).first()
                    myp = member_perms(me_member)
                    allowed_keys = {k for k in PERMISSION_KEYS if myp.get(k)}
                cur = m.perm_dict()
                for k, v in perms.items():
                    if k not in PERMISSION_KEYS:
                        continue
                    if k not in allowed_keys:
                        return jsonify(ok=False, error='این مجوز رو خودت نداری که بدی')
                    cur[k] = bool(v)
                m.set_permissions(cur)
            db.session.commit()
            return jsonify(ok=True, title=m.title, permissions=member_perms(m))
        if action == 'add':
            if role not in ('owner', 'admin'):
                return jsonify(ok=False, error='دسترسی نداری')
            if not ChatMember.query.filter_by(chat_id=chat.id, user_id=target).first():
                tuser = User.query.get(target)
                tname = tuser.public_name if tuser else 'کاربر'
                db.session.add(ChatMember(chat_id=chat.id, user_id=target, role='member'))
                db.session.commit()
                noun = 'کانال' if chat.chat_type == 'channel' else 'گروه'
                post_system_message(chat, user, f'«{tname}» توسط «{user.public_name}» به {noun} اضافه شد')
                if tuser:
                    _enqueue_chat_event(chat, 'member_joined',
                                        {'chat': chat.to_public(user), 'user': tuser.to_public()})
            return jsonify(ok=True)
        if action == 'transfer':
            if role != 'owner':
                return jsonify(ok=False, error='فقط صاحب گروه')
            tuser = User.query.get(target)
            tname = tuser.public_name if tuser else 'کاربر'
            m = ChatMember.query.filter_by(chat_id=chat.id, user_id=user.id).first()
            m.role = 'admin'
            t = ChatMember.query.filter_by(chat_id=chat.id, user_id=target).first()
            if not t:
                return jsonify(ok=False, error='هدف عضو نیست')
            t.role = 'owner'
            chat.owner_id = target
            db.session.commit()
            noun = 'کانال' if chat.chat_type == 'channel' else 'گروه'
            post_system_message(chat, user, f'مالکیت {noun} به «{tname}» منتقل شد')
            return jsonify(ok=True)
        return jsonify(ok=False, error='عملیات نامعتبر')
    return jsonify(members=[
        {**m.user.to_public(), 'role': m.role, 'title': m.title or '',
         'permissions': member_perms(m)}
        for m in chat.members if m.user
    ])


@app.route('/api/chat/<int:chat_id>/avatar', methods=['POST'])
@require_auth
def api_chat_avatar(chat_id):
    user = current_user()
    chat = Chat.query.get(chat_id)
    if not chat or chat.chat_type == 'dm':
        return jsonify(ok=False, error='این گپ قابل تغییر نیست')
    role = my_role_in(user, chat)
    if role not in ('owner', 'admin') and not user.is_admin:
        return jsonify(ok=False, error='دسترسی نداری')
    noun = 'کانال' if chat.chat_type == 'channel' else 'گروه'
    remove_id = request.form.get('remove')
    primary_id = request.form.get('primary')
    if remove_id:
        ok = delete_owner_avatar('chat', chat.id, int(remove_id))
        for mid in chat_member_ids(chat.id):
            socketio.emit('chat_meta', chat.to_public(user), room=f'user:{mid}')
        return jsonify(ok=ok, avatar=chat.avatar_url)
    if primary_id:
        ok = set_owner_avatar_primary('chat', chat.id, int(primary_id)) is not None
        for mid in chat_member_ids(chat.id):
            socketio.emit('chat_meta', chat.to_public(user), room=f'user:{mid}')
        return jsonify(ok=ok, avatar=chat.avatar_url)
    if request.form.get('delete') == '1':
        prim = Avatar.query.filter_by(owner_type='chat', owner_id=chat.id, is_primary=True).first()
        if prim:
            delete_owner_avatar('chat', chat.id, prim.id)
        else:
            chat.avatar = ''
            db.session.commit()
        for mid in chat_member_ids(chat.id):
            socketio.emit('chat_meta', chat.to_public(user), room=f'user:{mid}')
        post_system_message(chat, user, f'عکس {noun} حذف شد')
        return jsonify(ok=True, avatar=chat.avatar_url)
    f = request.files.get('avatar')
    if not f or not f.filename:
        return jsonify(ok=False, error='فایلی دریافت نشد')
    fname = save_chat_avatar(user, f.filename)
    if not fname:
        return jsonify(ok=False, error='فرمت عکس مجاز نیست')
    add_owner_avatar('chat', chat.id, fname)
    for mid in chat_member_ids(chat.id):
        socketio.emit('chat_meta', chat.to_public(user), room=f'user:{mid}')
    post_system_message(chat, user, f'عکس {noun} تغییر کرد')
    return jsonify(ok=True, avatar=chat.avatar_url)


@app.route('/api/chat/<int:chat_id>/delete', methods=['POST'])
@require_auth
def api_chat_delete(chat_id):
    user = current_user()
    chat = Chat.query.get(chat_id)
    if not chat:
        return jsonify(ok=False, error='گپ پیدا نشد')
    if chat.chat_type == 'dm':
        is_member = ChatMember.query.filter_by(chat_id=chat.id, user_id=user.id).first() is not None
        if not is_member and not user.is_admin:
            return jsonify(ok=False, error='دسترسی نداری')
    else:
        role = my_role_in(user, chat)
        if role != 'owner' and not user.is_admin:
            return jsonify(ok=False, error='فقط صاحب گروه / کانال می‌تونه حذفش کنه')
    for m in chat.messages:
        Report.query.filter_by(message_id=m.id).update({'message_id': None})
        if m.file_path:
            p = os.path.join(app.config['UPLOAD_DIR'], m.file_path)
            if os.path.exists(p):
                os.remove(p)
    if chat.avatar:
        p = os.path.join(app.config['AVATAR_DIR'], chat.avatar)
        if os.path.exists(p):
            os.remove(p)
    member_ids = chat_member_ids(chat.id)
    HiddenMessage.query.filter_by(chat_id=chat.id).delete()
    ScheduledMessage.query.filter_by(chat_id=chat.id).delete(synchronize_session=False)
    Report.query.filter_by(chat_id=chat.id).update({'chat_id': None}, synchronize_session=False)
    poll_ids = [p[0] for p in db.session.query(Poll.id).filter(Poll.chat_id == chat.id).all()]
    if poll_ids:
        PollVote.query.filter(PollVote.poll_id.in_(poll_ids)).delete(synchronize_session=False)
        Poll.query.filter(Poll.id.in_(poll_ids)).delete(synchronize_session=False)
    db.session.execute(
        db.text("DELETE FROM hangman_games WHERE chat_id = :cid"), {"cid": chat.id})
    db.session.delete(chat)
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        return jsonify(ok=False, error='حذف کامل نشد')
    for mid in member_ids:
        socketio.emit('chat_deleted', {'chat_id': chat.id}, room=f'user:{mid}')
    return jsonify(ok=True)


@app.route('/api/message/send', methods=['POST'])
@require_auth
def api_send_message():
    user = current_user()
    data = request.get_json(silent=True) or {}
    chat = Chat.query.get(int(data.get('chat_id') or 0))
    if not chat or not can_view_chat(user, chat):
        return jsonify(ok=False, error='دسترسی نداری')
    if chat.chat_type != 'dm' and not user.is_admin:
        if not ChatMember.query.filter_by(chat_id=chat.id, user_id=user.id).first():
            if chat.is_public:
                db.session.add(ChatMember(chat_id=chat.id, user_id=user.id, role='member'))
                db.session.flush()
                _enqueue_chat_event(chat, 'member_joined',
                                    {'chat': chat.to_public(user), 'user': user.to_public()})
            else:
                return jsonify(ok=False, error='دسترسی نداری')
    member = ChatMember.query.filter_by(chat_id=chat.id, user_id=user.id).first()
    role = member.role if member else None
    if chat.chat_type == 'dm':
        peer = next((m.user for m in chat.members if m.user_id != user.id), None)
        if peer and is_blocked(user.id, peer.id):
            return jsonify(ok=False, error='کاربر رو بلاک کردی — تا وقتی باز نکنی نمی‌تونی پیام بدی')
    if chat.chat_type == 'channel':
        if chat.owner_id != user.id and role != 'admin':
            return jsonify(ok=False, error='در کانال فقط ادمین‌ها پیام می‌فرستن')
    if chat.slow_mode and not user.is_admin and chat.owner_id != user.id and role != 'admin':
        if member and member.slow_mode_last:
            wait = (datetime.utcnow() - member.slow_mode_last).total_seconds()
            remain = chat.slow_mode - wait
            if remain > 0:
                secs = int(remain)
                if secs >= 60:
                    mins, sec = secs // 60, secs % 60
                    wait_txt = (f'{mins} دقیقه و {sec} ثانیه' if sec else f'{mins} دقیقه')
                else:
                    wait_txt = f'{secs} ثانیه'
                return jsonify(ok=False, error=f'حالت آهسته فعاله — {wait_txt} صبر کن')
    msg_type = data.get('msg_type', 'text')
    if msg_type not in ('text', 'image', 'video', 'audio', 'file', 'gif'):
        msg_type = 'file'
    if chat.chat_type == 'group' and not user.is_admin:
        if member and role not in ('owner', 'admin'):
            p = member_perms(member)
            need = 'send_media' if msg_type != 'text' else 'send_messages'
            if not p.get(need, False):
                return jsonify(ok=False, error='اجازهٔ ارسال پیام در این گروه رو نداری')
    content = (data.get('content') or '').strip()
    if chat.chat_type == 'group' and msg_type == 'text' and content == 'حذف کل پیام ها':
        if not (user.is_admin or role in ('owner', 'admin')):
            return jsonify(ok=False, error='فقط مالک یا ادمین گروه می‌تونه همه پیام‌ها رو حذف کنه')
        wiped = Message.query.filter_by(chat_id=chat.id, deleted=False).all()
        for m in wiped:
            m.deleted = True
            m.content = ''
            m.pinned = False
        db.session.flush()
        m = Message(chat_id=chat.id, sender_id=None, msg_type='system',
                    content='کل پیام‌های گروه شما حذف شد')
        db.session.add(m)
        db.session.commit()
        payload = m.to_dict(user.id)
        for mid in chat_member_ids(chat.id):
            socketio.emit('chat_wiped', {'chat_id': chat.id, 'message': payload}, room=f'user:{mid}')
        return jsonify(ok=True, message=payload, wiped=True, count=len(wiped))
    file_path = data.get('file_path') or ''
    file_name = (data.get('file_name') or '')[:160]
    client_msg_id = (data.get('client_msg_id') or '').strip()
    if client_msg_id and len(client_msg_id) > 40:
        client_msg_id = client_msg_id[:40]
    if client_msg_id:
        dup = Message.query.filter_by(chat_id=chat.id, sender_id=user.id, client_msg_id=client_msg_id).first()
        if dup and not dup.deleted:
            payload = dup.to_dict(user.id)
            _attach_polls_to_messages([payload], user)
            return jsonify(ok=True, message=payload, deduped=True)
    if msg_type == 'text' and not content:
        return jsonify(ok=False, error='پیام خالی')
    if msg_type != 'text':
        if not file_path:
            return jsonify(ok=False, error='فایلی آتچ نشده')
        if not re.match(r'^\d+/[A-Za-z0-9._\-]+$', file_path):
            return jsonify(ok=False, error='مسیر فایل نامعتبره')
        if not os.path.isfile(os.path.join(app.config['UPLOAD_DIR'], file_path)):
            return jsonify(ok=False, error='فایل پیدا نشد')
    m = Message(chat_id=chat.id, sender_id=user.id, msg_type=msg_type,
                content=content, file_name=file_name, file_path=file_path,
                reply_to=data.get('reply_to') or None, client_msg_id=client_msg_id or None)
    db.session.add(m)
    if chat.slow_mode and member and not user.is_admin and role not in ('owner', 'admin'):
        member.slow_mode_last = datetime.utcnow()
    db.session.commit()
    _enqueue_bot_updates(chat, user.id, m.to_dict(None))
    payload = m.to_dict(user.id)
    _attach_polls_to_messages([payload], user)
    for mid in chat_member_ids(chat.id):
        if mid != user.id:
            socketio.emit('new_message', payload, room=f'user:{mid}')
    return jsonify(ok=True, message=payload)


@app.route('/api/message/schedule', methods=['POST'])
@require_auth
def api_message_schedule():
    user = current_user()
    data = request.get_json(silent=True) or {}
    chat = Chat.query.get(int(data.get('chat_id') or 0))
    if not chat or not can_view_chat(user, chat):
        return jsonify(ok=False, error='دسترسی نداری')
    if chat.chat_type != 'dm' and not user.is_admin:
        if not ChatMember.query.filter_by(chat_id=chat.id, user_id=user.id).first():
            if chat.is_public:
                db.session.add(ChatMember(chat_id=chat.id, user_id=user.id, role='member'))
                db.session.flush()
                _enqueue_chat_event(chat, 'member_joined',
                                    {'chat': chat.to_public(user), 'user': user.to_public()})
            else:
                return jsonify(ok=False, error='دسترسی نداری')
    member = ChatMember.query.filter_by(chat_id=chat.id, user_id=user.id).first()
    role = member.role if member else None
    if chat.chat_type == 'dm':
        peer = next((m.user for m in chat.members if m.user_id != user.id), None)
        if peer and is_blocked(user.id, peer.id):
            return jsonify(ok=False, error='کاربر رو بلاک کردی — تا وقتی باز نکنی نمی‌تونی پیام بدی')
    if chat.chat_type == 'channel':
        if chat.owner_id != user.id and role != 'admin':
            return jsonify(ok=False, error='در کانال فقط ادمین‌ها پیام می‌فرستن')
    msg_type = data.get('msg_type', 'text')
    if msg_type not in ('text', 'image', 'video', 'audio', 'file', 'gif'):
        msg_type = 'file'
    if chat.chat_type == 'group' and not user.is_admin:
        if member and role not in ('owner', 'admin'):
            p = member_perms(member)
            need = 'send_media' if msg_type != 'text' else 'send_messages'
            if not p.get(need, False):
                return jsonify(ok=False, error='اجازهٔ ارسال پیام در این گروه رو نداری')
    content = (data.get('content') or '').strip()
    file_path = data.get('file_path') or ''
    file_name = (data.get('file_name') or '')[:160]
    if msg_type == 'text' and not content:
        return jsonify(ok=False, error='پیام خالی')
    if msg_type != 'text':
        if not file_path:
            return jsonify(ok=False, error='فایلی آتچ نشده')
        if not re.match(r'^\d+/[A-Za-z0-9._\-]+$', file_path):
            return jsonify(ok=False, error='مسیر فایل نامعتبره')
        if not os.path.isfile(os.path.join(app.config['UPLOAD_DIR'], file_path)):
            return jsonify(ok=False, error='فایل پیدا نشد')
    raw = (data.get('send_at') or '').strip()
    try:
        when = datetime.fromisoformat(raw)
    except (ValueError, TypeError):
        return jsonify(ok=False, error='زمان نامعتبره')
    if when.tzinfo is not None:
        when = when.astimezone(timezone.utc).replace(tzinfo=None)
    now = datetime.utcnow()
    if when <= now + timedelta(seconds=15):
        return jsonify(ok=False, error='زمان باید حداقل ۱۵ ثانیه بعد از الان باشه')
    if when > now + timedelta(days=31):
        return jsonify(ok=False, error='زمان‌بندی تا ۳۰ روز بعد مجازه')
    pending_count = ScheduledMessage.query.filter_by(user_id=user.id, status='pending').count()
    if pending_count >= 20:
        return jsonify(ok=False, error='حداکثر ۲۰ پیام زمان‌دار هم‌زمان')
    s = ScheduledMessage(user_id=user.id, chat_id=chat.id, msg_type=msg_type,
                         content=content, file_path=file_path, file_name=file_name,
                         reply_to=data.get('reply_to') or None, send_at=when, status='pending')
    db.session.add(s)
    db.session.commit()
    socketio.emit('schedule_update', {'action': 'created', 'chat_id': chat.id}, room=f'user:{user.id}')
    return jsonify(ok=True, id=s.id, send_at=when.isoformat())


@app.route('/api/message/scheduled')
@require_auth
def api_message_scheduled():
    user = current_user()
    chat_id = request.args.get('chat_id', type=int)
    q = ScheduledMessage.query.filter_by(user_id=user.id, status='pending')
    if chat_id:
        q = q.filter_by(chat_id=chat_id)
    rows = q.order_by(ScheduledMessage.send_at.asc()).all()
    return jsonify(ok=True, items=[s.to_dict() for s in rows])


@app.route('/api/message/schedule/<int:sid>/cancel', methods=['POST'])
@require_auth
def api_message_schedule_cancel(sid):
    user = current_user()
    s = ScheduledMessage.query.get(sid)
    if not s or s.user_id != user.id:
        return jsonify(ok=False, error='موردی پیدا نشد')
    if s.status != 'pending':
        return jsonify(ok=False, error='این پیام زمان‌دار معتبر نیست')
    s.status = 'cancelled'
    db.session.commit()
    socketio.emit('schedule_update', {'action': 'cancelled', 'chat_id': s.chat_id, 'id': sid},
                  room=f'user:{user.id}')
    return jsonify(ok=True)


@app.route('/api/message/schedule/<int:sid>', methods=['POST'])
@require_auth
def api_message_schedule_update(sid):
    user = current_user()
    s = ScheduledMessage.query.get(sid)
    if not s or s.user_id != user.id:
        return jsonify(ok=False, error='موردی پیدا نشد')
    if s.status != 'pending':
        return jsonify(ok=False, error='این پیام زمان‌دار معتبر نیست')
    data = request.get_json(silent=True) or {}
    if 'send_at' in data:
        raw = (data.get('send_at') or '').strip()
        try:
            when = datetime.fromisoformat(raw)
        except (ValueError, TypeError):
            return jsonify(ok=False, error='زمان نامعتبره')
        if when.tzinfo is not None:
            when = when.astimezone(timezone.utc).replace(tzinfo=None)
        now = datetime.utcnow()
        if when <= now + timedelta(seconds=15):
            return jsonify(ok=False, error='زمان باید حداقل ۱۵ ثانیه بعد از الان باشه')
        if when > now + timedelta(days=31):
            return jsonify(ok=False, error='زمان‌بندی تا ۳۰ روز بعد مجازه')
        s.send_at = when
    if 'content' in data:
        c = (data.get('content') or '').strip()
        if s.msg_type == 'text' and not c:
            return jsonify(ok=False, error='متن پیام نمی‌تونه خالی باشه')
        s.content = c
    db.session.commit()
    socketio.emit('schedule_update', {'action': 'updated', 'chat_id': s.chat_id, 'id': sid},
                  room=f'user:{user.id}')
    return jsonify(ok=True, send_at=s.send_at.isoformat())


def _clean_reaction(value):
    if not isinstance(value, str):
        return ''
    value = value.strip()
    if not value or len(value) > 24:
        return ''
    if any(ch in value for ch in '<>&"\'`'):
        return ''
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        return ''
    return value


@app.route('/api/message/react', methods=['POST'])
@require_auth
def api_react():
    user = current_user()
    data = request.get_json(silent=True) or {}
    m = Message.query.get(int(data.get('message_id') or 0))
    if not m:
        abort(404)
    chat = Chat.query.get(m.chat_id)
    if not chat or not can_view_chat(user, chat):
        return jsonify(ok=False, error='دسترسی نداری'), 403
    if chat.chat_type != 'dm' and not user.is_admin:
        if not ChatMember.query.filter_by(chat_id=chat.id, user_id=user.id).first():
            return jsonify(ok=False, error='عضو این گپ نیستی'), 403
    emoji = _clean_reaction(data.get('emoji'))
    if not emoji:
        return jsonify(ok=False, error='ایموجی بی‌مورد')
    current = m.react_dict()
    key = str(user.id)
    if current.get(key) == emoji:
        current.pop(key)
    else:
        current[key] = emoji
    m.set_reactions(current)
    db.session.commit()
    for mid in chat_member_ids(m.chat_id):
        socketio.emit('reaction', {
            'message_id': m.id,
            'reactions': m.react_dict(),
            'my_reaction': m.react_dict().get(str(mid)),
        }, room=f'user:{mid}')
    _enqueue_chat_event(chat, 'message_reaction',
                        {'chat_id': m.chat_id, 'message_id': m.id,
                         'reaction': m.react_dict().get(key, ''),
                         'user': user.to_public()})
    return jsonify(ok=True, reactions=m.react_dict())


@app.route('/api/message/edit', methods=['POST'])
@require_auth
def api_edit_message():
    user = current_user()
    data = request.get_json(silent=True) or {}
    m = Message.query.get(int(data.get('message_id') or 0))
    if not m or m.sender_id != user.id:
        return jsonify(ok=False, error='دسترسی نداری')
    m.content = (data.get('content') or '').strip()
    m.is_edited = True
    db.session.commit()
    for mid in chat_member_ids(m.chat_id):
        socketio.emit('message_edited', {'message_id': m.id, 'content': m.content},
                      room=f'user:{mid}')
    chat = Chat.query.get(m.chat_id)
    if chat:
        _enqueue_chat_event(chat, 'edited_message', m.to_dict(None), m.sender_id)
    return jsonify(ok=True, content=m.content)


@app.route('/api/message/delete', methods=['POST'])
@require_auth
def api_delete_message():
    user = current_user()
    data = request.get_json(silent=True) or {}
    m = Message.query.get(int(data.get('message_id') or 0))
    if not m:
        abort(404)
    allowed = m.sender_id == user.id or user.is_admin
    if not allowed and m.msg_type == 'system':
        schat = Chat.query.get(m.chat_id)
        allowed = bool(schat) and (schat.owner_id == user.id or my_role_in(user, schat) == 'admin')
    if allowed and m.sender_id == user.id and not user.is_admin:
        schat = Chat.query.get(m.chat_id)
        if schat and schat.chat_type != 'dm' and not my_role_in(user, schat):
            allowed = False
    if not allowed:
        return jsonify(ok=False, error='دسترسی نداری')
    m.deleted = True
    db.session.commit()
    for mid in chat_member_ids(m.chat_id):
        socketio.emit('message_deleted', {'message_id': m.id}, room=f'user:{mid}')
    return jsonify(ok=True)


@app.route('/api/message/restore', methods=['POST'])
@require_auth
def api_restore_message():
    user = current_user()
    data = request.get_json(silent=True) or {}
    m = Message.query.get(int(data.get('message_id') or 0))
    if not m or m.sender_id != user.id or not m.deleted:
        return jsonify(ok=False, error='دسترسی نداری')
    m.deleted = False
    db.session.commit()
    for mid in chat_member_ids(m.chat_id):
        payload = m.to_dict(mid)
        _attach_polls_to_messages([payload], mid)
        socketio.emit('message_restored', {'chat_id': m.chat_id, 'message': payload},
                      room=f'user:{mid}')
    return jsonify(ok=True)


def _emit_new_message(m):
    payload = m.to_dict(m.sender_id)
    _attach_polls_to_messages([payload], m.sender_id)
    for mid in chat_member_ids(m.chat_id):
        if mid != m.sender_id:
            socketio.emit('new_message', payload, room=f'user:{mid}')
    return payload


def _can_write_chat(user, chat):
    if user.is_admin:
        return True
    if chat.chat_type == 'dm':
        return True
    if not ChatMember.query.filter_by(chat_id=chat.id, user_id=user.id).first() and not chat.is_public:
        return False
    if chat.chat_type == 'channel':
        role = my_role_in(user, chat)
        return chat.owner_id == user.id or role == 'admin'
    return True


@app.route('/api/message/forward', methods=['POST'])
@require_auth
def api_forward_message():
    user = current_user()
    data = request.get_json(silent=True) or {}
    src = Message.query.get(int(data.get('message_id') or 0))
    if not src or src.deleted:
        return jsonify(ok=False, error='پیام پیدا نشد')
    src_chat = Chat.query.get(src.chat_id)
    if not src_chat or not can_view_chat(user, src_chat):
        return jsonify(ok=False, error='دسترسی نداری')
    target = Chat.query.get(int(data.get('chat_id') or 0))
    if not target or not can_view_chat(user, target):
        return jsonify(ok=False, error='گپ مقصد پیدا نشد')
    if not _can_write_chat(user, target):
        return jsonify(ok=False, error='دسترسی برای ارسال در مقصد نداری')
    if target.chat_type == 'dm':
        peer = next((m.user for m in target.members if m.user_id != user.id), None)
        if peer and is_blocked(user.id, peer.id):
            return jsonify(ok=False, error='کاربر رو بلاک کردی — اول بازش کن')
    if target.chat_type != 'dm' and not ChatMember.query.filter_by(chat_id=target.id, user_id=user.id).first():
        db.session.add(ChatMember(chat_id=target.id, user_id=user.id, role='member'))
        db.session.flush()
    sender = User.query.get(src.sender_id) if src.sender_id else None
    m = Message(chat_id=target.id, sender_id=user.id, msg_type=src.msg_type,
                content=src.content, file_name=src.file_name, file_path=src.file_path,
                fwd_from_id=src.sender_id, fwd_from_name=(sender.public_name if sender else ''))
    db.session.add(m)
    db.session.flush()
    src_poll = _find_poll_for_message(src.chat_id, src.id)
    if src_poll:
        new_poll = Poll(chat_id=target.id, message_id=m.id, question=src_poll.question,
                        options=src_poll.options_list(), multi=bool(src_poll.multi),
                        closed=bool(src_poll.closed), created_by=user.id,
                        expires_at=src_poll.expires_at)
        new_poll.set_options(src_poll.options_list())
        db.session.add(new_poll)
    db.session.commit()
    payload = _emit_new_message(m)
    return jsonify(ok=True, message=payload, chat_id=target.id)


@app.route('/api/message/save', methods=['POST'])
@require_auth
def api_save_message():
    user = current_user()
    data = request.get_json(silent=True) or {}
    src = Message.query.get(int(data.get('message_id') or 0))
    if not src or src.deleted:
        return jsonify(ok=False, error='پیام پیدا نشد')
    src_chat = Chat.query.get(src.chat_id)
    if not src_chat or not can_view_chat(user, src_chat):
        return jsonify(ok=False, error='دسترسی نداری')
    chat, _ = get_or_create_notes(user)
    sender = User.query.get(src.sender_id) if src.sender_id else None
    m = Message(chat_id=chat.id, sender_id=user.id, msg_type=src.msg_type,
                content=src.content, file_name=src.file_name, file_path=src.file_path,
                fwd_from_id=src.sender_id, fwd_from_name=(sender.public_name if sender else ''))
    db.session.add(m)
    db.session.commit()
    return jsonify(ok=True, chat_id=chat.id, message=m.to_dict(user.id))


@app.route('/api/message/hide', methods=['POST'])
@require_auth
def api_hide_message():
    user = current_user()
    data = request.get_json(silent=True) or {}
    m = Message.query.get(int(data.get('message_id') or 0))
    if not m:
        abort(404)
    if not HiddenMessage.query.filter_by(user_id=user.id, message_id=m.id).first():
        db.session.add(HiddenMessage(user_id=user.id, chat_id=m.chat_id, message_id=m.id))
        db.session.commit()
    return jsonify(ok=True)


@app.route('/api/chat/<int:chat_id>/clear', methods=['POST'])
@require_auth
def api_clear_history(chat_id):
    user = current_user()
    chat = Chat.query.get(chat_id)
    if not chat or not can_view_chat(user, chat):
        abort(404)
    data = request.get_json(silent=True) or {}
    everyone = bool(data.get('for_everyone'))
    role = my_role_in(user, chat)
    if everyone:
        allowed = user.is_admin or role in ('owner', 'admin') or chat.chat_type == 'dm'
        if not allowed:
            return jsonify(ok=False, error='فقط مدیر گپ می‌تونه برای همه پاک کنه')
        msgs = Message.query.filter_by(chat_id=chat.id, deleted=False).all()
        for m in msgs:
            m.deleted = True
            m.content = ''
        db.session.commit()
        for mid in chat_member_ids(chat.id):
            socketio.emit('chat_cleared', {'chat_id': chat.id}, room=f'user:{mid}')
        return jsonify(ok=True, for_everyone=True, count=len(msgs))
    existing = {row[0] for row in db.session.execute(
        db.select(HiddenMessage.message_id).filter_by(user_id=user.id)
    ).all()}
    added = 0
    for m in Message.query.filter_by(chat_id=chat.id, deleted=False).all():
        if m.id not in existing:
            db.session.add(HiddenMessage(user_id=user.id, chat_id=chat.id, message_id=m.id))
            added += 1
    db.session.commit()
    return jsonify(ok=True, for_everyone=False, count=added)


@app.route('/api/chat/<int:chat_id>/prefs', methods=['POST'])
@require_auth
def api_chat_prefs(chat_id):
    user = current_user()
    chat = Chat.query.get(chat_id)
    if not chat or not can_view_chat(user, chat):
        abort(404)
    m = ChatMember.query.filter_by(chat_id=chat_id, user_id=user.id).first()
    if not m:
        return jsonify(ok=False, error='عضو این گپ نیستی')
    data = request.get_json(silent=True) or {}
    if 'muted' in data:
        m.muted = bool(data['muted'])
    if 'archived' in data:
        m.archived = bool(data['archived'])
    db.session.commit()
    socketio.emit('conv_prefs', {'chat_id': chat.id, 'muted': bool(m.muted),
                                  'archived': bool(m.archived)}, room=f'user:{user.id}')
    return jsonify(ok=True, muted=bool(m.muted), archived=bool(m.archived))


@app.route('/api/mark-read', methods=['POST'])
@require_auth
def api_mark_read():
    user = current_user()
    data = request.get_json(silent=True) or {}
    chat = Chat.query.get(int(data.get('chat_id') or 0))
    if not chat or not can_view_chat(user, chat):
        abort(404)
    msgs = Message.query.filter(
        Message.chat_id == chat.id, Message.deleted.is_(False), Message.sender_id != user.id
    ).all()
    changed = False
    for m in msgs:
        if user.id not in m.read_ids():
            m.set_read(user.id)
            changed = True
    last_read_id = max((m.id for m in msgs), default=0)
    if changed and user.read_receipts:
        db.session.commit()
        for mid in chat_member_ids(chat.id):
            if mid != user.id:
                socketio.emit('read_recept', {'chat_id': chat.id, 'user_id': user.id,
                                              'last_id': last_read_id},
                              room=f'user:{mid}')
    elif changed:
        db.session.commit()
    socketio.emit('chat_read', {'chat_id': chat.id, 'last_id': last_read_id},
                  room=f'user:{user.id}')
    return jsonify(ok=True)


@app.route('/api/upload', methods=['POST'])
@require_auth
def api_upload():
    f = request.files.get('file')
    if not f or not f.filename:
        return jsonify(ok=False, error='فایلی آپلود نشد')
    path = save_upload_file(f)
    if not path:
        return jsonify(ok=False, error='فرمت یا حجم فایل مجاز نیست (حداکثر ۵۰ مگ).')
    kind = kind_for(f.filename, f.mimetype)
    if request.form.get('kind') == 'audio':
        ext = f.filename.rsplit('.', 1)[-1].lower() if '.' in f.filename else ''
        if ext in (AUDIO_EXT | {'webm', 'oga', 'opus', 'webma'}):
            kind = 'audio'
    return jsonify(ok=True, file_path=path, file_name=f.filename, kind=kind,
                   file_url=f'/files/{path}')


@app.route('/api/chat/<int:chat_id>/search', methods=['GET'])
@require_auth
def api_chat_message_search(chat_id):
    user = current_user()
    chat = db.session.execute(
        db.select(Chat).where(Chat.id == chat_id)
        .options(joinedload(Chat.members).joinedload(ChatMember.user))
    ).scalars().first()
    if not chat or not can_view_chat(user, chat):
        abort(404)
    q = request.args.get('q', '').strip()
    limit = max(1, min(int(request.args.get('limit', 30) or 30), 50))
    if len(q) < 2:
        return jsonify(ok=True, matches=[])
    qq = '%' + q.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'
    rows = (Message.query
            .filter(Message.chat_id == chat.id,
                    Message.deleted == False,
                    db.or_(Message.content.like(qq, escape='\\'),
                           Message.file_name.like(qq, escape='\\')))
            .order_by(Message.id.desc()).limit(limit).all())
    matches = []
    for m in rows:
        raw = (m.content or m.file_name or '').strip()
        matches.append({
            'id': m.id, 'msg_type': m.msg_type, 'sender_id': m.sender_id,
            'created_at': m.created_at.isoformat() if m.created_at else None,
            'file_name': m.file_name or '',
            'snippet': raw[:80] + ('…' if len(raw) > 80 else ''),
        })
    return jsonify(ok=True, matches=matches)


@app.route('/api/chat/<int:chat_id>/messages/around', methods=['GET'])
@require_auth
def api_chat_messages_around(chat_id):
    user = current_user()
    chat = db.session.execute(
        db.select(Chat).where(Chat.id == chat_id)
        .options(joinedload(Chat.members).joinedload(ChatMember.user))
    ).scalars().first()
    if not chat or not can_view_chat(user, chat):
        abort(404)
    mid = int(request.args.get('mid') or 0)
    limit = max(1, min(int(request.args.get('limit', 20) or 20), 40))
    base = Message.query.filter(Message.chat_id == chat.id, Message.deleted == False)
    if mid:
        base = base.filter(Message.id <= mid)
    msgs = [m.to_dict(user.id) for m in base.order_by(Message.id.desc()).limit(limit).all()][::-1]
    _attach_polls_to_messages(msgs, user)
    return jsonify(ok=True, messages=msgs)


@app.route('/api/gifs', methods=['GET'])
@require_auth
def api_gifs_list():
    user = current_user()
    gifs = Gif.query.filter_by(user_id=user.id).order_by(Gif.created_at.desc()).all()
    return jsonify(ok=True, gifs=[g.to_dict() for g in gifs])


@app.route('/api/gifs', methods=['POST'])
@require_auth
def api_gifs_add():
    user = current_user()
    f = request.files.get('file')
    if not f or not f.filename:
        return jsonify(ok=False, error='گیفی انتخاب نشده')
    name, _ = os.path.splitext(f.filename)
    ext = f.filename.rsplit('.', 1)[-1].lower() if '.' in f.filename else ''
    if ext == 'gif':
        kind = 'gif'
    elif ext == 'mp4':
        kind = 'video'
    else:
        return jsonify(ok=False, error='فقط فایل GIF یا MP4 مجازه')
    path = save_upload_file(f)
    if not path:
        return jsonify(ok=False, error='فرمت یا حجم فایل مجاز نیست (حداکثر ۵۰ مگ).')
    if kind == 'video' and mp4_has_audio(os.path.join(current_app.config['UPLOAD_DIR'], path)):
        try:
            os.remove(os.path.join(current_app.config['UPLOAD_DIR'], path))
        except OSError:
            pass
        return jsonify(ok=False, error='ویدیو صدا نداره که گیف بشه — MP4 بدون صدا انتخاب کن')
    g = Gif(user_id=user.id, name=re.sub(r'[^\w.\-]', '_', name)[:60] or f'gif-{path}',
            file_path=path, kind=kind)
    db.session.add(g)
    db.session.commit()
    return jsonify(ok=True, gif=g.to_dict())


@app.route('/api/gifs/<int:gif_id>', methods=['DELETE'])
@require_auth
def api_gifs_del(gif_id):
    user = current_user()
    g = Gif.query.filter_by(id=gif_id, user_id=user.id).first()
    if not g:
        return jsonify(ok=False, error='گیف پیدا نشد')
    db.session.delete(g)
    db.session.flush()
    in_use = Message.query.filter(Message.file_path == g.file_path,
                                 Message.msg_type.in_(['image', 'gif']),
                                 Message.deleted == False).first() is not None
    if not in_use:
        try:
            os.remove(os.path.join(current_app.config['UPLOAD_DIR'], g.file_path))
        except OSError:
            pass
    db.session.commit()
    return jsonify(ok=True)


@app.route('/api/block', methods=['POST'])
@require_auth
def api_block():
    user = current_user()
    data = request.get_json(silent=True) or {}
    target = int(data.get('user_id') or 0)
    if target == user.id:
        return jsonify(ok=False, error='خودت رو نمی‌تونی بلاک کنی')
    existing = Block.query.filter_by(user_id=user.id, blocked_user_id=target).first()
    if existing:
        Block.query.filter_by(user_id=user.id, blocked_user_id=target).delete()
        db.session.commit()
        return jsonify(ok=True, blocked=False)
    db.session.add(Block(user_id=user.id, blocked_user_id=target))
    db.session.commit()
    return jsonify(ok=True, blocked=True)


@app.route('/api/blocks', methods=['GET'])
@require_auth
def api_blocks():
    user = current_user()
    ids = [b.blocked_user_id for b in Block.query.filter_by(user_id=user.id).all()]
    users = User.query.filter(User.id.in_(ids)).all() if ids else []
    return jsonify(ok=True, users=[u.to_public() for u in users])


@app.route('/api/report', methods=['POST'])
@require_auth
def api_report():
    user = current_user()
    data = request.get_json(silent=True) or {}
    try:
        target = int(data.get('user_id') or 0)
    except (TypeError, ValueError):
        target = 0
    try:
        chat_target = int(data.get('chat_id') or 0)
    except (TypeError, ValueError):
        chat_target = 0
    reason = (data.get('reason') or '').strip()[:300]
    if not reason:
        return jsonify(ok=False, error='دلیل رو بنویس')
    chat = None
    reported = None
    if chat_target and not target:
        chat = Chat.query.get(chat_target)
        if not chat or chat.chat_type == 'dm' or not can_view_chat(user, chat):
            return jsonify(ok=False, error='گپ معتبر نیست')
    else:
        reported = User.query.get(target)
        if not target or not reported or reported.id == user.id:
            return jsonify(ok=False, error='کاربر معتبر نیست')
    message_id = data.get('message_id') or None
    if message_id:
        try:
            msg = Message.query.get(int(message_id))
        except (TypeError, ValueError):
            msg = None
        msg_chat = Chat.query.get(msg.chat_id) if msg else None
        if not msg or not msg_chat or not can_view_chat(user, msg_chat):
            return jsonify(ok=False, error='پیام گزارش معتبر نیست')
        if reported and msg.sender_id != reported.id:
            return jsonify(ok=False, error='پیام گزارش معتبر نیست')
        if chat and msg_chat.id != chat.id:
            return jsonify(ok=False, error='پیام گزارش معتبر نیست')
        message_id = msg.id
    db.session.add(Report(reporter_id=user.id, reported_id=reported.id if reported else None,
                          target_type='chat' if chat else 'user',
                          chat_id=chat.id if chat else None,
                          message_id=message_id, reason=reason))
    db.session.commit()
    flash('گزارشتت ثبت شد. ادمین‌ها بررسی می‌کنن.', 'success')
    return jsonify(ok=True)


@app.route('/api/profile', methods=['POST'])
@require_auth
def api_profile():
    user = current_user()
    data = request.get_json(silent=True) or {}
    if data.get('display_name') and not user.is_config_admin:
        user.display_name = data['display_name'].strip()[:60]
    if 'bio' in data and not user.is_config_admin:
        user.bio = (data['bio'] or '').strip()[:200]
    if 'read_receipts' in data:
        user.read_receipts = bool(data['read_receipts'])
    if 'show_online' in data:
        user.show_online = bool(data['show_online'])
    if 'theme' in data:
        t = str(data.get('theme') or 'dark')
        user.theme = t if t in ('dark', 'light', 'auto') else 'dark'
    if 'username' in data:
        new_username = (data.get('username') or '').strip().lower()
        if not re.match(r'^[a-z0-9_]{3,30}$', new_username):
            return jsonify(ok=False, error='نام کاربری: ۳ تا ۳۰ حرف انگلیسی، عدد یا _')
        if new_username != user.username:
            if new_username in RESERVED_USERNAMES and not user.is_admin:
                return jsonify(ok=False, error='این نام کاربری رزرو شده')
            if username_taken(new_username, user_id=user.id):
                return jsonify(ok=False, error='این نام کاربری قبلا گرفته شده')
            user.username = new_username
    db.session.commit()
    if 'show_online' in data:
        seen = set()
        for c in user_chats(user.id):
            for mid in chat_member_ids(c.id):
                if mid != user.id and mid not in seen:
                    seen.add(mid)
                    socketio.emit('presence_update', {
                        'user_id': user.id,
                        'status': 'online' if user.show_online else 'offline',
                        'last_seen': user.last_seen.isoformat() if user.last_seen else None,
                        'hiding': not user.show_online,
                    }, room=f'user:{mid}')
    socketio.emit('profile_updated', user.to_self(), room=f'user:{user.id}')
    return jsonify(ok=True, profile=user.to_self())


@app.route('/api/chat/<int:chat_id>/articles')
@require_auth
def api_articles(chat_id):
    user = current_user()
    chat = Chat.query.get(chat_id)
    if not chat or not can_view_chat(user, chat):
        abort(404)
    rows = Article.query.filter_by(chat_id=chat.id).order_by(Article.created_at.desc()).limit(100).all()
    return jsonify(ok=True, articles=[a.to_dict() for a in rows])


@app.route('/api/articles/<int:aid>')
@require_auth
def api_article_get(aid):
    user = current_user()
    a = Article.query.get(aid)
    if not a:
        abort(404)
    chat = Chat.query.get(a.chat_id)
    if not chat or not can_view_chat(user, chat):
        abort(404)
    return jsonify(ok=True, article=a.to_dict(full=True))


@app.route('/api/chat/<int:chat_id>/articles', methods=['POST'])
@require_auth
def api_article_save(chat_id):
    user = current_user()
    chat = Chat.query.get(chat_id)
    if not chat or not can_view_chat(user, chat):
        return jsonify(ok=False, error='دسترسی نداری')
    role = my_role_in(user, chat)
    if not (user.is_admin or chat.owner_id == user.id or role == 'admin'):
        return jsonify(ok=False, error='فقط صاحب یا ادمین می‌تونه مقاله بذاره')
    data = request.get_json(silent=True) or {}
    title = (data.get('title') or '').strip()[:120]
    body = (data.get('body') or '').strip()[:20000]
    cover = (data.get('cover') or '').strip()[:200]
    if cover:
        if not re.match(r'^\d+/[A-Za-z0-9._\-]+$', cover) or not os.path.isfile(os.path.join(app.config['UPLOAD_DIR'], cover)):
            return jsonify(ok=False, error='کاور مقاله معتبر نیست')
    if not title:
        return jsonify(ok=False, error='عنوان مقاله رو بنویس')
    if not body:
        return jsonify(ok=False, error='متن مقاله خالیه')
    aid = int(data.get('id') or 0)
    if aid:
        a = Article.query.get(aid)
        if not a or a.chat_id != chat.id:
            return jsonify(ok=False, error='مقاله پیدا نشد')
        if not (user.is_admin or a.author_id == user.id or chat.owner_id == user.id):
            return jsonify(ok=False, error='دسترسی نداری')
        a.title, a.body, a.cover = title, body, cover
        a.updated_at = datetime.utcnow()
    else:
        a = Article(chat_id=chat.id, author_id=user.id, title=title, body=body, cover=cover)
        db.session.add(a)
    db.session.commit()
    for mid in chat_member_ids(chat.id):
        socketio.emit('article_update', {'chat_id': chat.id, 'article': a.to_dict()}, room=f'user:{mid}')
    return jsonify(ok=True, article=a.to_dict())


@app.route('/api/articles/<int:aid>/delete', methods=['POST'])
@require_auth
def api_article_delete(aid):
    user = current_user()
    a = Article.query.get(aid)
    if not a:
        return jsonify(ok=False, error='مقاله پیدا نشد')
    chat = Chat.query.get(a.chat_id)
    if not chat:
        return jsonify(ok=False, error='گپ پیدا نشد')
    role = my_role_in(user, chat)
    if not (user.is_admin or chat.owner_id == user.id or role == 'admin' or a.author_id == user.id):
        return jsonify(ok=False, error='دسترسی نداری')
    db.session.delete(a)
    db.session.commit()
    for mid in chat_member_ids(chat.id):
        socketio.emit('article_update', {'chat_id': chat.id, 'deleted': aid}, room=f'user:{mid}')
    return jsonify(ok=True)


@app.route('/api/sessions')
@require_auth
def api_sessions():
    user = current_user()
    cur = session.get('session_key') or ''
    rows = UserSession.query.filter_by(user_id=user.id).order_by(UserSession.last_active_at.desc()).all()
    out = []
    for r in rows:
        d = r.to_dict(cur)
        d['device'] = device_label(r.user_agent)
        out.append(d)
    return jsonify(ok=True, sessions=out, current=cur)


@app.route('/api/sessions/<key>/close', methods=['POST'])
@require_auth
def api_session_close(key):
    user = current_user()
    cur = session.get('session_key') or ''
    row = UserSession.query.filter_by(user_id=user.id, key=key).first()
    if not row:
        return jsonify(ok=False, error='این سشن پیدا نشد')
    is_current = key == cur
    close_user_session(user.id, key)
    if is_current:
        session.clear()
    return jsonify(ok=True, current_closed=is_current)


@app.route('/api/sessions/close-others', methods=['POST'])
@require_auth
def api_sessions_close_others():
    user = current_user()
    n = close_other_user_sessions(user.id, session.get('session_key') or '')
    return jsonify(ok=True, closed=n)


@app.route('/api/sessions/rotate', methods=['POST'])
@require_auth
def api_session_rotate():
    user = current_user()
    old = session.get('session_key') or ''
    new_key = rotate_user_session(user, old)
    if not new_key:
        return jsonify(ok=False, error='تغییر سشن انجام نشد')
    session['session_key'] = new_key
    return jsonify(ok=True, key=new_key)


@app.route('/api/password', methods=['POST'])
@require_auth
def api_password():
    user = current_user()
    data = request.get_json(silent=True) or {}
    current = data.get('current') or ''
    new = data.get('new') or ''
    if user.is_config_admin:
        return jsonify(ok=False, error='رمز ادمین از config.py خونده می‌شه و از اینجا قابل تغییر نیست')
    if not user.check_password(current):
        return jsonify(ok=False, error='رمز فعلی اشتباهه')
    if len(new) < 6:
        return jsonify(ok=False, error='رمز جدید باید حداقل ۶ کاراکتر باشه')
    if new == current:
        return jsonify(ok=False, error='رمز جدید باید با رمز فعلی فرق کنه')
    user.set_password(new)
    user.session_ver = (user.session_ver or 0) + 1
    db.session.commit()
    session['session_ver'] = user.session_ver
    return jsonify(ok=True)


@app.route('/api/account/delete', methods=['POST'])
@require_auth
def api_account_delete():
    user = current_user()
    data = request.get_json(silent=True) or {}
    if user.is_config_admin:
        return jsonify(ok=False, error='اکانت ادمین اصلی قابل حذف نیست')
    if not user.check_password(data.get('password') or ''):
        return jsonify(ok=False, error='رمز اشتباهه')
    uid = user.id
    session.pop('user_id', None)
    delete_user_account(uid)
    return jsonify(ok=True)


@app.route('/api/avatar', methods=['POST'])
@require_auth
def api_avatar():
    user = current_user()
    remove_id = request.form.get('remove')
    primary_id = request.form.get('primary')
    if remove_id:
        ok = delete_owner_avatar('user', user.id, int(remove_id))
        socketio.emit('profile_updated', user.to_public(), room=f'user:{user.id}')
        return jsonify(ok=ok, avatar=user.avatar_url)
    if primary_id:
        ok = set_owner_avatar_primary('user', user.id, int(primary_id)) is not None
        socketio.emit('profile_updated', user.to_public(), room=f'user:{user.id}')
        return jsonify(ok=ok, avatar=user.avatar_url)
    if request.form.get('delete') == '1':
        prim = Avatar.query.filter_by(owner_type='user', owner_id=user.id, is_primary=True).first()
        if prim:
            delete_owner_avatar('user', user.id, prim.id)
        else:
            user.avatar = ''
            db.session.commit()
        socketio.emit('profile_updated', user.to_public(), room=f'user:{user.id}')
        return jsonify(ok=True, avatar=user.avatar_url)
    f = request.files.get('avatar')
    if not f or not f.filename:
        return jsonify(ok=False, error='فایلی دریافت نشد')
    fname = save_avatar(f.filename)
    if not fname:
        return jsonify(ok=False, error='فرمت عکس مجاز نیست')
    add_owner_avatar('user', user.id, fname)
    socketio.emit('profile_updated', user.to_public(), room=f'user:{user.id}')
    return jsonify(ok=True, avatar=user.avatar_url)


@app.route('/api/avatar/all')
@require_auth
def api_avatar_all():
    user = current_user()
    return jsonify(ok=True, avatars=owner_avatar_gallery('user', user.id))


@app.route('/api/user/<int:uid>/avatars')
@require_auth
def api_user_avatars(uid):
    target = User.query.get(uid)
    if not target:
        return jsonify(ok=False, error='کاربر پیدا نشد')
    return jsonify(ok=True, avatars=owner_avatar_gallery('user', uid))


@app.route('/api/chat/<int:chat_id>/avatars')
@require_auth
def api_chat_avatars(chat_id):
    user = current_user()
    chat = Chat.query.get(chat_id)
    if not chat or not can_view_chat(user, chat):
        return jsonify(ok=False, error='دسترسی نداری')
    return jsonify(ok=True, avatars=owner_avatar_gallery('chat', chat.id))


@app.route('/files/avatar/<path:fname>')
def static_avatar(fname):
    ext = fname.rsplit('.', 1)[-1].lower() if '.' in fname else ''
    if ext in INLINE_UNSAFE_EXT:
        abort(404)
    resp = send_from_directory(app.config['AVATAR_DIR'], fname, max_age=0)
    resp.headers['X-Content-Type-Options'] = 'nosniff'
    resp.headers['Content-Security-Policy'] = "default-src 'none'; style-src 'unsafe-inline'; sandbox"
    resp.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    return resp


@app.route('/files/<path:fname>')
def static_files(fname):
    user = current_user()
    if not user:
        abort(403)
    base = os.path.abspath(app.config['UPLOAD_DIR'])
    target = os.path.abspath(os.path.join(base, fname))
    if not target.startswith(base + os.sep) or not os.path.isfile(target):
        abort(404)
    uid_part = fname.split('/')[0]
    allowed = user.is_admin or (uid_part.isdigit() and int(uid_part) == user.id)
    if not allowed:
        msg = Message.query.filter_by(file_path=fname).first()
        allowed = bool(msg and can_view_chat(user, msg.chat))
    if not allowed:
        abort(403)
    resp = send_from_directory(app.config['UPLOAD_DIR'], fname, max_age=0)
    resp.headers['X-Content-Type-Options'] = 'nosniff'
    resp.cache_control.public = False
    resp.cache_control.private = True
    resp.cache_control.max_age = 0
    resp.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    ext = fname.rsplit('.', 1)[-1].lower() if '.' in fname else ''
    if ext in INLINE_UNSAFE_EXT:
        resp.headers['Content-Disposition'] = 'attachment'
    return resp


@app.route('/api/message/pin', methods=['POST'])
@require_auth
def api_pin_message():
    user = current_user()
    data = request.get_json(silent=True) or {}
    m = Message.query.get(int(data.get('message_id') or 0))
    if not m:
        abort(404)
    if m.deleted:
        return jsonify(ok=False, error='پیام حذف شده پین نمی‌شه')
    chat = Chat.query.get(m.chat_id)
    role = my_role_in(user, chat)
    if chat.chat_type == 'dm':
        allowed = can_view_chat(user, chat)
    else:
        allowed = user.is_admin or role in ('owner', 'admin') or \
            (m.sender_id == user.id and role is not None)
    if not allowed:
        return jsonify(ok=False, error='دسترسی نداری')
    new_pin = not m.pinned
    m.pinned = new_pin
    db.session.commit()
    for mid in chat_member_ids(m.chat_id):
        socketio.emit('message_pinned', {'message_id': m.id, 'pinned': m.pinned, 'chat_id': m.chat_id}, room=f'user:{mid}')
    return jsonify(ok=True, pinned=m.pinned)


@app.route('/api/message/bulk-delete', methods=['POST'])
@require_auth
def api_bulk_delete():
    user = current_user()
    data = request.get_json(silent=True) or {}
    ids = [int(x) for x in data.get('ids', [])]
    if not ids:
        return jsonify(ok=False, error='پیامی انتخاب نشده')
    if len(ids) > 50:
        return jsonify(ok=False, error='حداکثر ۵۰ پیام در یک بار')
    q = Message.query.filter(Message.id.in_(ids), Message.sender_id == user.id)
    changed = 0
    for m in q.all():
        m.deleted = True
        m.content = ''
        changed += 1
        for mid in chat_member_ids(m.chat_id):
            socketio.emit('message_deleted', {'message_id': m.id}, room=f'user:{mid}')
    db.session.commit()
    return jsonify(ok=True, deleted=changed)


@app.route('/api/chat/<int:chat_id>/pinned')
@require_auth
def api_pinned(chat_id):
    user = current_user()
    chat = Chat.query.get(chat_id)
    if not chat or not can_view_chat(user, chat):
        abort(404)
    q = Message.query.filter_by(chat_id=chat.id, pinned=True, deleted=False)
    hidden = [row[0] for row in db.session.execute(
        db.select(HiddenMessage.message_id).filter_by(user_id=user.id)
    ).all()]
    if hidden:
        q = q.filter(~Message.id.in_(hidden))
    rows = q.order_by(Message.id.desc()).all()
    members = {x.id: x for x in chat_users(chat)}
    pins = [{'m': m.to_dict(user.id),
             'sender': (members[m.sender_id].to_public() if m.sender_id in members else None)}
            for m in rows]
    return jsonify(pins=pins, count=len(pins))


@app.route('/api/chat/<int:chat_id>/pins/clear', methods=['POST'])
@require_auth
def api_clear_pins(chat_id):
    user = current_user()
    chat = Chat.query.get(chat_id)
    if not chat or not can_view_chat(user, chat):
        abort(404)
    role = my_role_in(user, chat)
    if chat.chat_type == 'dm':
        allowed = True
    else:
        allowed = user.is_admin or role in ('owner', 'admin')
    if not allowed:
        return jsonify(ok=False, error='دسترسی نداری')
    n = Message.query.filter(Message.chat_id == chat.id, Message.pinned.is_(True)).update(
        {'pinned': False}, synchronize_session=False)
    db.session.commit()
    if n:
        for mid in chat_member_ids(chat.id):
            socketio.emit('message_pinned', {'cleared': True, 'chat_id': chat.id}, room=f'user:{mid}')
    return jsonify(ok=True, cleared=n)


def _find_poll_for_message(chat_id, message_id):
    return Poll.query.filter_by(chat_id=chat_id, message_id=message_id).first()


def _attach_polls_to_messages(messages, user):
    if not messages:
        return
    viewer_id = getattr(user, 'id', user)
    ids = [m['id'] for m in messages]
    polls = Poll.query.filter(
        Poll.chat_id.in_([messages[0]['chat_id']]),
        Poll.message_id.in_(ids),
    ).all()
    by_msg = {}
    for p in polls:
        by_msg[p.message_id] = p.to_dict(viewer_id)
    for m in messages:
        m['poll'] = by_msg.get(m['id'])


def _poll_vote_payload(poll, voter_id):
    d = poll.to_dict(voter_id)
    return {
        'poll_id': poll.id,
        'chat_id': poll.chat_id,
        'message_id': poll.message_id,
        'question': d['question'],
        'options': d['options'],
        'multi': d['multi'],
        'closed': d['closed'],
        'counts': d['counts'],
        'total': d['total'],
        'voters': d['voters'],
        'my_votes': d['my_votes'],
    }


@app.route('/api/poll/create', methods=['POST'])
@require_auth
def api_poll_create():
    user = current_user()
    data = request.get_json(silent=True) or {}
    chat = Chat.query.get(int(data.get('chat_id') or 0))
    if not chat or not can_view_chat(user, chat):
        return jsonify(ok=False, error='دسترسی نداری')
    if chat.chat_type == 'dm':
        return jsonify(ok=False, error='نظرسنجی در پیوی نمی‌شه بفرستی. اول بفرست یه گپ یا گروه، بعد فوروارد کن')
    if chat.chat_type == 'group' and not user.is_admin:
        member = ChatMember.query.filter_by(chat_id=chat.id, user_id=user.id).first()
        if member and member.role not in ('owner', 'admin'):
            p = member_perms(member)
            if not p.get('send_messages', False):
                return jsonify(ok=False, error='اجازهٔ ارسال پیام در این گروه رو نداری')
    if chat.chat_type == 'channel':
        role = my_role_in(user, chat)
        if chat.owner_id != user.id and role != 'admin':
            return jsonify(ok=False, error='در کانال فقط ادمین‌ها می‌تونن نظرسنجی بسازن')

    question = (data.get('question') or '').strip()
    if len(question) < 2:
        return jsonify(ok=False, error='سوال حداقل ۲ حرف')
    raw_opts = data.get('options') or []
    opts = []
    for o in raw_opts:
        o = str(o or '').strip()
        if o and o not in opts:
            opts.append(o[:80])
    if len(opts) < 2 or len(opts) > 6:
        return jsonify(ok=False, error='بین ۲ تا ۶ گزینه لازم داری')
    multi = bool(data.get('multi'))

    expires = data.get('expires')
    expires_at = None
    if expires in ('1d', '3d', '1w'):
        from datetime import timedelta
        days = {'1d': 1, '3d': 3, '1w': 7}[expires]
        expires_at = datetime.utcnow() + timedelta(days=days)

    m = Message(chat_id=chat.id, sender_id=user.id, msg_type='text', content=question)
    db.session.add(m)
    db.session.commit()

    poll = Poll(chat_id=chat.id, message_id=m.id, question=question,
                options=opts, multi=multi, created_by=user.id, expires_at=expires_at)
    poll.set_options(opts)
    db.session.add(poll)
    db.session.commit()

    payload = m.to_dict(user.id)
    payload['poll'] = poll.to_dict(user.id)
    for mid in chat_member_ids(chat.id):
        if mid != user.id:
            socketio.emit('new_message', payload, room=f'user:{mid}')
    return jsonify(ok=True, message=payload, poll=poll.to_dict(user.id))


@app.route('/api/poll/<int:poll_id>/vote', methods=['POST'])
@require_auth
def api_poll_vote(poll_id):
    user = current_user()
    data = request.get_json(silent=True) or {}
    poll = Poll.query.get(poll_id)
    if not poll:
        return jsonify(ok=False, error='نظرسنجی پیدا نشد')
    if poll.closed or poll.is_expired():
        return jsonify(ok=False, error='این نظرسنجی بسته شده')
    chat = Chat.query.get(poll.chat_id)
    if not chat or not can_view_chat(user, chat):
        return jsonify(ok=False, error='دسترسی نداری')
    if not user.is_admin and not ChatMember.query.filter_by(chat_id=chat.id, user_id=user.id).first():
        return jsonify(ok=False, error='عضو این گپ نیستی')

    opts = poll.options_list()
    incoming = data.get('options')
    if isinstance(incoming, (int, str)):
        incoming = [incoming]
    if not isinstance(incoming, list):
        return jsonify(ok=False, error='گزینهٔ معتبر نیست')
    try:
        picks = [int(x) for x in incoming]
    except (ValueError, TypeError):
        return jsonify(ok=False, error='گزینهٔ معتبر نیست')
    picks = sorted(set(p for p in picks if 0 <= p < len(opts)))
    if not picks:
        return jsonify(ok=False, error='گزینهٔ معتبر نیست')
    if not poll.multi:
        picks = picks[:1]

    existing = {v.option_index for v in PollVote.query.filter_by(poll_id=poll.id, user_id=user.id).all()}
    if poll.multi:
        for idx in picks:
            if idx not in existing:
                db.session.add(PollVote(poll_id=poll.id, user_id=user.id, option_index=idx))
        for v in list(PollVote.query.filter_by(poll_id=poll.id, user_id=user.id).all()):
            if v.option_index not in picks:
                db.session.delete(v)
    else:
        pick = picks[0]
        PollVote.query.filter_by(poll_id=poll.id, user_id=user.id).delete()
        db.session.add(PollVote(poll_id=poll.id, user_id=user.id, option_index=pick))
    db.session.commit()

    payload = _poll_vote_payload(poll, user.id)
    payload['voter'] = user.to_public()
    for mid in chat_member_ids(poll.chat_id):
        socketio.emit('poll_vote', payload, room=f'user:{mid}')
    _enqueue_chat_event(chat, 'poll_vote', {**poll.to_dict(None), 'user': user.to_public()})
    return jsonify(ok=True, **payload)


@app.route('/api/poll/<int:poll_id>/revoke', methods=['POST'])
@require_auth
def api_poll_revoke(poll_id):
    user = current_user()
    poll = Poll.query.get(poll_id)
    if not poll:
        return jsonify(ok=False, error='نظرسنجی پیدا نشد')
    if poll.closed or poll.is_expired():
        return jsonify(ok=False, error='این نظرسنجی بسته شده')
    chat = Chat.query.get(poll.chat_id)
    if not chat or not can_view_chat(user, chat):
        return jsonify(ok=False, error='دسترسی نداری')
    if not user.is_admin and not ChatMember.query.filter_by(chat_id=chat.id, user_id=user.id).first():
        return jsonify(ok=False, error='عضو این گپ نیستی')
    PollVote.query.filter_by(poll_id=poll.id, user_id=user.id).delete(synchronize_session=False)
    db.session.commit()
    payload = _poll_vote_payload(poll, user.id)
    payload['voter'] = user.to_public()
    for mid in chat_member_ids(poll.chat_id):
        socketio.emit('poll_revoke', payload, room=f'user:{mid}')
    return jsonify(ok=True, **payload)


@app.route('/api/poll/<int:poll_id>/close', methods=['POST'])
@require_auth
def api_poll_close(poll_id):
    user = current_user()
    poll = Poll.query.get(poll_id)
    if not poll:
        return jsonify(ok=False, error='نظرسنجی پیدا نشد')
    chat = Chat.query.get(poll.chat_id)
    role = my_role_in(user, chat)
    allowed = user.is_admin or role in ('owner', 'admin') or poll.created_by == user.id
    if not allowed:
        return jsonify(ok=False, error='دسترسی نداری')
    poll.closed = not poll.closed
    db.session.commit()
    payload = _poll_vote_payload(poll, user.id)
    for mid in chat_member_ids(poll.chat_id):
        socketio.emit('poll_state', payload, room=f'user:{mid}')
    _enqueue_chat_event(chat, 'poll', poll.to_dict(None))
    return jsonify(ok=True, **payload)


@app.route('/api/poll/<int:poll_id>/voters')
@require_auth
def api_poll_voters(poll_id):
    user = current_user()
    poll = Poll.query.get(poll_id)
    if not poll:
        return jsonify(ok=False, error='نظرسنجی پیدا نشد')
    chat = Chat.query.get(poll.chat_id)
    if not chat or not can_view_chat(user, chat):
        return jsonify(ok=False, error='دسترسی نداری')
    if chat.chat_type != 'group':
        return jsonify(ok=False, error='نمایش رأی‌دهندگان فقط برای گروه‌هاست')
    voters = poll.voter_details()
    return jsonify(ok=True, poll_id=poll.id, voters=voters)


@app.route('/api/chat/<int:chat_id>/join', methods=['POST'])
@require_auth
def api_join_chat(chat_id):
    user = current_user()
    chat = Chat.query.get(chat_id)
    if not chat or chat.chat_type == 'dm':
        return jsonify(ok=False, error='دسترسی نداری')
    if not chat.is_public and user.id != chat.owner_id and not user.is_admin:
        existing = ChatMember.query.filter_by(chat_id=chat.id, user_id=user.id).first()
        if existing is None:
            return jsonify(ok=False, error='این گپ خصوصی است. منتظر دعوت صاحب بمان.')
    if not ChatMember.query.filter_by(chat_id=chat.id, user_id=user.id).first():
        db.session.add(ChatMember(chat_id=chat.id, user_id=user.id, role='member'))
        db.session.commit()
        noun = 'کانال' if chat.chat_type == 'channel' else 'گروه'
        post_system_message(chat, user, f'«{user.public_name}» به {noun} پیوست')
        _enqueue_chat_event(chat, 'member_joined',
                            {'chat': chat.to_public(user), 'user': user.to_public()})
        return jsonify(ok=True, joined=True)
    return jsonify(ok=True, joined=False)


@app.route('/api/conversations')
@require_auth
def api_conversations():
    user = current_user()
    return jsonify(conversations=unread_counts(user))


@app.route('/profile/<username>')
@require_auth
def profile(username):
    user = current_user()
    target = User.query.filter_by(username=username).first()
    if not target or target.id == user.id:
        abort(404)
    blocked = is_blocked(user.id, target.id)
    my_blocks = [str(b.blocked_user_id) for b in Block.query.filter_by(user_id=user.id).all()]
    return render_template('profile.html', target=target.to_public(user), me=user,
                           blocked=blocked, my_blocks=my_blocks)


@app.route('/api/messages/<int:chat_id>')
@require_auth
def api_messages(chat_id):
    user = current_user()
    chat = Chat.query.get(chat_id)
    if not chat or not can_view_chat(user, chat):
        abort(404)
    before = request.args.get('before', type=int)
    first = bool(request.args.get('first'))
    hidden = [row[0] for row in db.session.execute(
        db.select(HiddenMessage.message_id).filter_by(user_id=user.id)
    ).all()]
    q = Message.query.filter_by(chat_id=chat.id, deleted=False)
    if hidden:
        q = q.filter(~Message.id.in_(hidden))
    if first:
        msgs = q.order_by(Message.id.asc()).limit(50).all()
    elif before:
        q = q.filter(Message.id < before)
        msgs = q.order_by(Message.id.desc()).limit(50).all()[::-1]
    else:
        msgs = q.order_by(Message.id.desc()).limit(50).all()[::-1]
    members = [{**m.user.to_public(), 'role': m.role, 'title': m.title or ''} for m in chat.members if m.user]
    membership = ChatMember.query.filter_by(chat_id=chat.id, user_id=user.id).first()
    joined = membership is not None or user.is_admin
    out_msgs = [m.to_dict(user.id) for m in msgs]
    _attach_polls_to_messages(out_msgs, user)
    return jsonify(
        messages=out_msgs,
        chat=chat.to_public(user),
        role=my_role_in(user, chat),
        members=members,
        joined=joined,
        draft=(membership.draft if membership else '') or '',
    )


_LINK_PREVIEWS = {}
_LINK_PREVIEW_TTL = 600
_LINK_FAILS = {}


class _SafeRedirector(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        p = urllib.parse.urlparse(newurl)
        if p.scheme not in ('http', 'https') or not p.hostname:
            return None
        host = p.hostname.lower()
        if host == 'localhost' or host.endswith('.local'):
            return None
        try:
            ip = ipaddress.ip_address(socket.gethostbyname(host))
        except (socket.gaierror, ValueError, OSError):
            return None
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_LINK_OPENER = urllib.request.build_opener(_SafeRedirector())


class _OgParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title = ''
        self.og = {}
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == 'title':
            self._in_title = True
        if tag == 'meta':
            name = (a.get('property') or a.get('name') or '').lower()
            if name in ('og:title', 'og:description', 'og:image', 'og:site_name',
                       'twitter:title', 'twitter:description', 'twitter:image'):
                v = (a.get('content') or '').strip()
                if v:
                    self.og[name] = v

    def handle_endtag(self, tag):
        if tag == 'title':
            self._in_title = False

    def handle_data(self, data):
        if self._in_title and not self.title:
            self.title = data.strip()


def _link_preview_meta(raw, base_url):
    p = _OgParser()
    try:
        p.feed(raw.decode('utf-8', 'ignore')[:200000])
    except Exception:
        pass
    out = {'title': (p.og.get('og:title') or p.title or '').strip()[:140]}
    out['desc'] = (p.og.get('og:description') or p.og.get('twitter:description') or '').strip()[:220]
    img = p.og.get('og:image') or p.og.get('twitter:image') or ''
    if img:
        img = urllib.parse.urljoin(base_url, img)
        if not img.startswith(('http://', 'https://')):
            img = ''
    out['image'] = img[:500]
    return out


@app.route('/api/link-preview')
@require_auth
def api_link_preview():
    u = request.args.get('url', '')
    p = urllib.parse.urlparse(u)
    if p.scheme not in ('http', 'https') or not p.netloc:
        return jsonify(ok=False)
    host = (p.hostname or '').lower()
    if host in ('localhost',) or host.endswith('.local'):
        return jsonify(ok=False)
    try:
        infos = socket.getaddrinfo(host, p.port or (443 if p.scheme == 'https' else 80), type=socket.IPPROTO_TCP)
    except Exception:
        return jsonify(ok=False)
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
            if (ip.is_private or ip.is_loopback or ip.is_link_local
                    or ip.is_reserved or ip.is_unspecified or ip.is_multicast):
                return jsonify(ok=False)
        except ValueError:
            continue
    now = time.time()
    hit = _LINK_PREVIEWS.get(u)
    if hit and now - hit[0] < _LINK_PREVIEW_TTL:
        return jsonify(ok=True, **hit[1])
    if now - _LINK_FAILS.get(u, 0) < 20:
        return jsonify(ok=False)
    try:
        req = urllib.request.Request(u, headers={
            'User-Agent': 'Mozilla/5.0 (compatible; Nakheyr/1.0)',
            'Accept-Encoding': 'gzip',
        })
        with _LINK_OPENER.open(req, timeout=6) as r:
            raw = r.read(400000)
            if (r.headers.get('Content-Encoding') or '').lower() == 'gzip':
                raw = gzip.decompress(raw)
        meta = _link_preview_meta(raw, u)
        _LINK_PREVIEWS[u] = (now, meta)
        if len(_LINK_PREVIEWS) > 300:
            _LINK_PREVIEWS.pop(next(iter(_LINK_PREVIEWS)))
        return jsonify(ok=True, **meta)
    except Exception:
        _LINK_FAILS[u] = now
        if len(_LINK_FAILS) > 300:
            _LINK_FAILS.pop(next(iter(_LINK_FAILS)))
        return jsonify(ok=False)


BOT_API_RATE = 30
LIMIT_BOTS_PER_USER = 60
_BOT_API_HITS = {}


def bot_api_check(bot):
    now = time.time()
    hits = _BOT_API_HITS.get(bot.id, [])
    hits = [t for t in hits if now - t < 1.0]
    if len(hits) >= BOT_API_RATE:
        return False
    hits.append(now)
    _BOT_API_HITS[bot.id] = hits
    return True


def bot_auth(token):
    bot = Bot.query.filter_by(token=token).first()
    if not bot:
        return None, None, jsonify(ok=False, error='invalid_token'), 404
    if not bot.is_active:
        return bot, None, jsonify(ok=False, error='bot_disabled'), 403
    if not bot_api_check(bot):
        return bot, None, jsonify(ok=False, error='rate_limited'), 429
    return bot, User.query.get(bot.user_id), None, 200


def _deliver_bot_webhook(bot, upayload):
    if not bot.webhook_url:
        return
    try:
        req = urllib.request.Request(
            bot.webhook_url,
            data=json.dumps(upayload, ensure_ascii=False).encode('utf-8'),
            headers={'Content-Type': 'application/json'},
            method='POST',
        )
        urllib.request.urlopen(req, timeout=5)
    except Exception:
        pass


def _enqueue_chat_event(chat, key, value, sender_id=None):
    bots = Bot.query.filter(Bot.is_active.is_(True)).all()
    added = []
    for b in bots:
        if sender_id is not None and b.user_id == sender_id:
            continue
        if not ChatMember.query.filter_by(chat_id=chat.id, user_id=b.user_id).first():
            continue
        db.session.add(BotUpdate(bot_id=b.id,
                                 payload=json.dumps({key: value}, ensure_ascii=False)))
        added.append((b, {key: value}))
    if not added:
        return
    db.session.flush()
    for b, payload in added:
        row = BotUpdate.query.filter_by(bot_id=b.id, consumed=False).order_by(BotUpdate.id.desc()).first()
        if row:
            data = json.loads(row.payload or '{}')
            data['update_id'] = row.id
            _deliver_bot_webhook(b, data)
    db.session.commit()


def _enqueue_bot_updates(chat, sender_id, payload):
    _enqueue_chat_event(chat, 'message', payload, sender_id)


_SCHEDULER_STARTED = False


def _deliver_due_schedules():
    now = datetime.utcnow()
    rows = ScheduledMessage.query.filter_by(status='pending') \
        .filter(ScheduledMessage.send_at <= now).all()
    if not rows:
        return
    for s in rows:
        chat = Chat.query.get(s.chat_id)
        user = User.query.get(s.user_id)
        if not chat:
            s.status = 'failed'
            continue
        if not user or user.is_banned:
            s.status = 'failed'
            continue
        if chat.chat_type == 'channel':
            m = ChatMember.query.filter_by(chat_id=chat.id, user_id=user.id).first()
            if chat.owner_id != user.id and (not m or m.role != 'admin'):
                s.status = 'failed'
                continue
        if chat.chat_type == 'dm':
            peer = next((mm.user for mm in chat.members if mm.user_id != user.id), None)
            if peer and is_blocked(user.id, peer.id):
                s.status = 'failed'
                continue
        if s.msg_type != 'text':
            if not s.file_path or not os.path.isfile(os.path.join(app.config['UPLOAD_DIR'], s.file_path)):
                s.status = 'failed'
                continue
        try:
            msg = Message(chat_id=chat.id, sender_id=user.id, msg_type=s.msg_type,
                          content=s.content, file_path=s.file_path, file_name=s.file_name,
                          reply_to=s.reply_to)
            db.session.add(msg)
            db.session.flush()
            s.status = 'sent'
            db.session.commit()
            payload = msg.to_dict(user.id)
            _attach_polls_to_messages([payload], user)
            _enqueue_bot_updates(chat, user.id, payload)
            for mid in chat_member_ids(chat.id):
                if mid != user.id:
                    socketio.emit('new_message', payload, room=f'user:{mid}')
            socketio.emit('schedule_update', {'action': 'delivered', 'chat_id': chat.id, 'id': s.id},
                     room=f'user:{user.id}')
        except Exception:
            db.session.rollback()
            s.status = 'failed'
            db.session.commit()


def start_scheduler():
    global _SCHEDULER_STARTED
    if _SCHEDULER_STARTED:
        return
    _SCHEDULER_STARTED = True
    def loop():
        while True:
            time.sleep(3)
            try:
                with app.app_context():
                    _deliver_due_schedules()
            except Exception:
                pass
    threading.Thread(target=loop, daemon=True).start()


@app.route('/bots')
@require_auth
def bots_page():
    me = current_user()
    bots = Bot.query.filter_by(owner_id=me.id).order_by(Bot.id.desc()).all()
    items = []
    for b in bots:
        u = User.query.get(b.user_id)
        items.append({'bot': b.to_dict(with_token=True), 'user': u.to_public() if u else None})
    return render_template('bots.html', me=me, bots=items)


@app.route('/api/bot/create', methods=['POST'])
@require_auth
def api_bot_create():
    me = current_user()
    data = request.get_json(silent=True) or {}
    if Bot.query.filter_by(owner_id=me.id).count() >= LIMIT_BOTS_PER_USER:
        return jsonify(ok=False, error=f'حداکثر {LIMIT_BOTS_PER_USER} ربات در هر اکانت مجازه')
    name = (data.get('name') or '').strip()[:60]
    if not name:
        return jsonify(ok=False, error='اسم ربات رو بنویس')
    slug = re.sub(r'[^a-z0-9]', '', name.lower())[:20] or 'nakheyr'
    candidate = f'{slug}_bot'
    while username_taken(candidate):
        candidate = f'{slug}_bot{secrets.randbelow(89) + 10}'
    bot_user = User(
        username=candidate,
        display_name=name,
        password_hash='',
        is_bot=True,
        status='offline',
        show_online=False,
        read_receipts=False,
    )
    bot_user.set_password(secrets.token_hex(24))
    db.session.add(bot_user)
    db.session.flush()
    bot = Bot(owner_id=me.id, user_id=bot_user.id, token=secrets.token_urlsafe(48))
    db.session.add(bot)
    db.session.commit()
    return jsonify(ok=True, bot=bot.to_dict(with_token=True), user=bot_user.to_public())


@app.route('/api/bot/<int:bid>/token', methods=['POST'])
@require_auth
def api_bot_token(bid):
    me = current_user()
    bot = Bot.query.get(bid)
    if not bot or bot.owner_id != me.id:
        return jsonify(ok=False, error='ربات پیدا نشد')
    bot.token = secrets.token_urlsafe(48)
    db.session.commit()
    return jsonify(ok=True, token=bot.token)


@app.route('/api/bot/<int:bid>/toggle', methods=['POST'])
@require_auth
def api_bot_toggle(bid):
    me = current_user()
    bot = Bot.query.get(bid)
    if not bot or bot.owner_id != me.id:
        return jsonify(ok=False, error='ربات پیدا نشد')
    bot.is_active = not bot.is_active
    db.session.commit()
    return jsonify(ok=True, is_active=bot.is_active)


@app.route('/api/bot/<int:bid>/webhook', methods=['POST'])
@require_auth
def api_bot_webhook(bid):
    me = current_user()
    bot = Bot.query.get(bid)
    if not bot or bot.owner_id != me.id:
        return jsonify(ok=False, error='ربات پیدا نشد')
    data = request.get_json(silent=True) or {}
    url = (data.get('url') or '').strip()[:300]
    if url and not (url.startswith('http://') or url.startswith('https://')):
        return jsonify(ok=False, error='آدرس وب‌هوک باید با http:// یا https:// شروع بشه')
    bot.webhook_url = url
    db.session.commit()
    return jsonify(ok=True, webhook_url=bot.webhook_url)


@app.route('/api/bot/<int:bid>/delete', methods=['POST'])
@require_auth
def api_bot_delete(bid):
    me = current_user()
    bot = Bot.query.get(bid)
    if not bot or bot.owner_id != me.id:
        return jsonify(ok=False, error='ربات پیدا نشد')
    BotUpdate.query.filter_by(bot_id=bot.id).delete()
    uid = bot.user_id
    db.session.delete(bot)
    db.session.commit()
    delete_user_account(uid)
    return jsonify(ok=True)


@app.route('/api/bot/<int:bid>/profile', methods=['POST'])
@require_auth
def api_bot_profile(bid):
    me = current_user()
    bot = Bot.query.get(bid)
    if not bot or bot.owner_id != me.id:
        return jsonify(ok=False, error='ربات پیدا نشد')
    data = request.get_json(silent=True) or {}
    bot_user = User.query.get(bot.user_id)
    if not bot_user:
        return jsonify(ok=False, error='ربات پیدا نشد')
    if 'name' in data:
        name = (data.get('name') or '').strip()[:60]
        if not name:
            return jsonify(ok=False, error='اسم ربات نمی‌تونه خالی باشه')
        bot_user.display_name = name
    if 'bio' in data:
        bot_user.bio = (data.get('bio') or '').strip()[:200]
    if 'username' in data:
        new_un = (data.get('username') or '').strip().lower()
        if not re.fullmatch(r'[a-z0-9_]{5,32}', new_un):
            return jsonify(ok=False, error='یوزرنیم باید ۵ تا ۳۲ کاراکتر (a-z، 0-9، _) باشه')
        if new_un in RESERVED_USERNAMES or username_taken(new_un, user_id=bot_user.id):
            return jsonify(ok=False, error='این یوزرنیم در دسترس نیست')
        bot_user.username = new_un
    db.session.commit()
    return jsonify(ok=True, user=bot_user.to_public())


@app.route('/api/bot/<int:bid>/avatar', methods=['POST'])
@require_auth
def api_bot_avatar(bid):
    me = current_user()
    bot = Bot.query.get(bid)
    if not bot or bot.owner_id != me.id:
        return jsonify(ok=False, error='ربات پیدا نشد')
    bot_user = User.query.get(bot.user_id)
    if not bot_user:
        return jsonify(ok=False, error='ربات پیدا نشد')
    if request.form.get('delete') == '1':
        prim = Avatar.query.filter_by(owner_type='user', owner_id=bot_user.id, is_primary=True).first()
        if prim:
            delete_owner_avatar('user', bot_user.id, prim.id)
        else:
            bot_user.avatar = ''
            db.session.commit()
        return jsonify(ok=True, avatar=bot_user.avatar_url)
    f = request.files.get('avatar')
    if not f or not f.filename:
        return jsonify(ok=False, error='فایلی دریافت نشد')
    ext = f.filename.rsplit('.', 1)[-1].lower() if '.' in f.filename else ''
    if ext not in AVATAR_EXT:
        return jsonify(ok=False, error='فرمت عکس مجاز نیست')
    fname = f'{bot_user.id}_{secrets.token_hex(4)}.{ext}'
    os.makedirs(app.config['AVATAR_DIR'], exist_ok=True)
    f.save(os.path.join(app.config['AVATAR_DIR'], fname))
    add_owner_avatar('user', bot_user.id, fname)
    return jsonify(ok=True, avatar=bot_user.avatar_url)


@app.route('/bot/api/<token>/getMe', methods=['GET'])
def bot_api_get_me(token):
    bot, bot_user, err, status = bot_auth(token)
    if err:
        return err, status
    return jsonify(ok=True, me={
        'id': bot_user.id,
        'username': bot_user.username,
        'name': bot_user.display_name,
        'bio': bot_user.bio or '',
        'is_bot': True,
        'commands': bot.commands_list(),
    })


def _norm_bot_buttons(data):
    rows = data.get('buttons')
    if rows is None:
        rm = data.get('reply_markup') or {}
        if isinstance(rm, dict):
            rows = rm.get('inline_keyboard')
    if not isinstance(rows, list):
        return []
    out = []
    for row in rows[:8]:
        if isinstance(row, dict):
            row = [row]
        if not isinstance(row, list):
            continue
        clean = []
        for b in row[:4]:
            if not isinstance(b, dict):
                continue
            text = str(b.get('text') or '').strip()[:64]
            if not text:
                continue
            item = {'text': text}
            url = str(b.get('url') or '').strip()
            cbd = b.get('data', b.get('callback_data'))
            if url.startswith('http://') or url.startswith('https://'):
                item['url'] = url[:500]
            elif cbd is not None:
                item['data'] = str(cbd)[:128]
            else:
                continue
            clean.append(item)
        if clean:
            out.append(clean)
    return out


@app.route('/bot/api/<token>/sendMessage', methods=['POST'])
def bot_api_send_message(token):
    bot, bot_user, err, status = bot_auth(token)
    if err:
        return err, status
    data = request.get_json(silent=True) or {}
    text = (data.get('text') or '').strip()[:4096]
    if not text:
        return jsonify(ok=False, error='text_required')
    chat, err = _bot_resolve_chat(bot_user, data)
    if err:
        return err
    if chat.chat_type == 'channel':
        return jsonify(ok=False, error='bots_cannot_post_channels')
    reply_to = data.get('reply_to') or None
    buttons = _norm_bot_buttons(data)
    m = Message(chat_id=chat.id, sender_id=bot_user.id, msg_type='text',
                content=text, reply_to=reply_to,
                buttons=json.dumps(buttons, ensure_ascii=False) if buttons else '')
    db.session.add(m)
    db.session.commit()
    payload = m.to_dict(None)
    _attach_polls_to_messages([payload], None)
    for mid in chat_member_ids(chat.id):
        socketio.emit('new_message', payload, room=f'user:{mid}')
    return jsonify(ok=True, message=payload)


@app.route('/bot/api/<token>/getUpdates', methods=['GET'])
def bot_api_get_updates(token):
    bot, bot_user, err, status = bot_auth(token)
    if err:
        return err, status
    try:
        offset = int(request.args.get('offset') or 0)
    except (TypeError, ValueError):
        offset = 0
    try:
        limit = min(int(request.args.get('limit') or 100), 100)
    except (TypeError, ValueError):
        limit = 100
    rows = BotUpdate.query.filter(
        BotUpdate.bot_id == bot.id,
        BotUpdate.id > offset,
        BotUpdate.consumed.is_(False),
    ).order_by(BotUpdate.id.asc()).limit(limit).all()
    out = []
    for r in rows:
        data = json.loads(r.payload or '{}')
        data['update_id'] = r.id
        data['message_id'] = data.get('message', {}).get('id')
        out.append(data)
        r.consumed = True
    if rows:
        db.session.commit()
    BotUpdate.query.filter(
        BotUpdate.consumed.is_(True),
        BotUpdate.created_at < datetime.utcnow() - timedelta(days=7),
    ).delete(synchronize_session=False)
    return jsonify(ok=True, updates=out, next_offset=(rows[-1].id if rows else offset))


@app.route('/bot/api/<token>/setWebhook', methods=['POST'])
def bot_api_set_webhook(token):
    bot, bot_user, err, status = bot_auth(token)
    if err:
        return err, status
    data = request.get_json(silent=True) or {}
    url = (data.get('url') or '').strip()[:300]
    if url and not (url.startswith('http://') or url.startswith('https://')):
        return jsonify(ok=False, error='invalid_webhook_url')
    bot.webhook_url = url
    db.session.commit()
    return jsonify(ok=True, webhook_url=bot.webhook_url)


@app.route('/bot/api/<token>/deleteWebhook', methods=['POST'])
def bot_api_delete_webhook(token):
    bot, bot_user, err, status = bot_auth(token)
    if err:
        return err, status
    bot.webhook_url = ''
    db.session.commit()
    return jsonify(ok=True, webhook_url='')


@app.route('/bot/api/<token>/answerCallbackQuery', methods=['POST'])
def bot_api_answer_callback(token):
    bot, bot_user, err, status = bot_auth(token)
    if err:
        return err, status
    data = request.get_json(silent=True) or {}
    text = (data.get('text') or '').strip()[:200]
    return jsonify(ok=True, answered=True, text=text)


def _bot_resolve_chat(bot_user, data):
    chat = None
    chat_id = data.get('chat_id')
    user_id = data.get('user_id')
    if chat_id:
        try:
            chat = Chat.query.get(int(chat_id))
        except (TypeError, ValueError):
            chat = None
        if not chat:
            return None, (jsonify(ok=False, error='chat_not_found'), 404)
        if not ChatMember.query.filter_by(chat_id=chat.id, user_id=bot_user.id).first():
            return None, (jsonify(ok=False, error='bot_not_member'), 403)
    elif user_id:
        try:
            target = User.query.get(int(user_id))
        except (TypeError, ValueError):
            target = None
        if not target or target.is_banned or target.is_bot:
            return None, (jsonify(ok=False, error='user_not_found'), 404)
        if is_blocked(target.id, bot_user.id):
            return None, (jsonify(ok=False, error='blocked'), 403)
        chat, _created = get_or_create_dm(bot_user, target)
    else:
        return None, (jsonify(ok=False, error='chat_id_or_user_id_required'), 400)
    return chat, None


def _bot_admin_err(chat):
    return (jsonify(ok=False, error='requires_admin'), 403)


def _bot_is_admin(bot_user, chat):
    if chat.chat_type == 'dm':
        return False
    role = my_role_in(bot_user, chat)
    return role in ('owner', 'admin') or chat.owner_id == bot_user.id


BOT_MEDIA_DL_BYTES = 50 * 1024 * 1024


def _bot_download_url(bot_user, url, allowed_exts):
    try:
        req = urllib.request.Request(url, headers={'User-Agent': 'NakheyrBot/1.0'})
        with urllib.request.urlopen(req, timeout=20) as resp:
            blob = resp.read(BOT_MEDIA_DL_BYTES + 1)
            cdisp = resp.headers.get('Content-Disposition') or ''
    except Exception:
        return None, None, 'media_download_failed'
    if len(blob) > BOT_MEDIA_DL_BYTES:
        return None, None, 'file_too_large'
    name = ''
    if 'filename=' in cdisp:
        name = cdisp.split('filename=', 1)[-1].strip().strip('"')
    if not name:
        name = url.split('?')[0].rstrip('/').rsplit('/', 1)[-1] or 'media'
    safe = re.sub(r'[^\w.\-]', '_', name)[:80] or 'media'
    ext = safe.rsplit('.', 1)[-1].lower() if '.' in safe else ''
    if ext not in allowed_exts:
        return None, None, 'file_type_not_allowed'
    fname = f'{secrets.token_hex(4)}_{safe}'
    target_dir = os.path.join(app.config['UPLOAD_DIR'], str(bot_user.id))
    os.makedirs(target_dir, exist_ok=True)
    with open(os.path.join(target_dir, fname), 'wb') as fh:
        fh.write(blob)
    return f'{bot_user.id}/{fname}', safe, None


def _bot_acquire_media(bot_user, data, allowed_exts):
    url = (data.get('url') or '').strip()
    fid = (data.get('file_id') or data.get('file_path') or '').strip()
    if url:
        if not (url.startswith('http://') or url.startswith('https://')):
            return None, None, (jsonify(ok=False, error='invalid_url'), 400)
        path, name, err = _bot_download_url(bot_user, url, allowed_exts)
        if err:
            status = {'media_download_failed': 502, 'file_too_large': 413}.get(err, 400)
            return None, None, (jsonify(ok=False, error=err), status)
        return path, name[:160], None
    if fid:
        if not re.match(r'^\d+/[A-Za-z0-9._\-]+$', fid):
            return None, None, (jsonify(ok=False, error='invalid_file_id'), 400)
        src = os.path.join(app.config['UPLOAD_DIR'], fid)
        if not os.path.isfile(src):
            return None, None, (jsonify(ok=False, error='file_not_found'), 404)
        ext = fid.rsplit('.', 1)[-1].lower() if '.' in fid else ''
        if ext not in allowed_exts:
            return None, None, (jsonify(ok=False, error='file_type_not_allowed'), 400)
        base = fid.rsplit('/', 1)[-1]
        if fid.split('/')[0] == str(bot_user.id):
            return fid, base[:160], None
        target_dir = os.path.join(app.config['UPLOAD_DIR'], str(bot_user.id))
        os.makedirs(target_dir, exist_ok=True)
        new_name = f'{secrets.token_hex(4)}_{base}'
        shutil.copyfile(src, os.path.join(target_dir, new_name))
        return f'{bot_user.id}/{new_name}', base[:160], None
    return None, None, (jsonify(ok=False, error='url_or_file_id_required'), 400)


def _bot_send_media(bot, bot_user, data, msg_type, allowed_exts):
    chat, err = _bot_resolve_chat(bot_user, data)
    if err:
        return err
    if chat.chat_type == 'channel':
        return jsonify(ok=False, error='bots_cannot_post_channels'), 403
    file_path, file_name, merr = _bot_acquire_media(bot_user, data, allowed_exts)
    if merr:
        return merr
    if msg_type == 'gif' and file_path.lower().endswith('.mp4'):
        if mp4_has_audio(os.path.join(app.config['UPLOAD_DIR'], file_path)):
            return jsonify(ok=False, error='gif_with_audio'), 400
    caption = (data.get('caption') or data.get('text') or '').strip()[:4096]
    buttons = _norm_bot_buttons(data)
    m = Message(chat_id=chat.id, sender_id=bot_user.id, msg_type=msg_type,
                content=caption, file_name=file_name, file_path=file_path,
                reply_to=data.get('reply_to') or None,
                buttons=json.dumps(buttons, ensure_ascii=False) if buttons else '')
    db.session.add(m)
    db.session.commit()
    payload = m.to_dict(None)
    _attach_polls_to_messages([payload], None)
    _enqueue_bot_updates(chat, bot_user.id, payload)
    for mid in chat_member_ids(chat.id):
        socketio.emit('new_message', payload, room=f'user:{mid}')
    return jsonify(ok=True, message=payload)


def _bot_group_post_guard(bot_user, chat):
    if chat.chat_type == 'dm':
        return None
    if chat.chat_type == 'channel':
        return (jsonify(ok=False, error='bots_cannot_post_channels'), 403)
    if not ChatMember.query.filter_by(chat_id=chat.id, user_id=bot_user.id).first():
        return (jsonify(ok=False, error='bot_not_member'), 403)
    return None


@app.route('/bot/api/<token>/sendPhoto', methods=['POST'])
def bot_api_send_photo(token):
    bot, bot_user, err, status = bot_auth(token)
    if err:
        return err, status
    return _bot_send_media(bot, bot_user, request.get_json(silent=True) or {}, 'image', IMAGE_EXT)


@app.route('/bot/api/<token>/sendVideo', methods=['POST'])
def bot_api_send_video(token):
    bot, bot_user, err, status = bot_auth(token)
    if err:
        return err, status
    return _bot_send_media(bot, bot_user, request.get_json(silent=True) or {}, 'video', VIDEO_EXT)


@app.route('/bot/api/<token>/sendAudio', methods=['POST'])
def bot_api_send_audio(token):
    bot, bot_user, err, status = bot_auth(token)
    if err:
        return err, status
    return _bot_send_media(bot, bot_user, request.get_json(silent=True) or {}, 'audio', AUDIO_EXT)


@app.route('/bot/api/<token>/sendVoice', methods=['POST'])
def bot_api_send_voice(token):
    bot, bot_user, err, status = bot_auth(token)
    if err:
        return err, status
    return _bot_send_media(bot, bot_user, request.get_json(silent=True) or {}, 'audio', AUDIO_EXT)


@app.route('/bot/api/<token>/sendDocument', methods=['POST'])
def bot_api_send_document(token):
    bot, bot_user, err, status = bot_auth(token)
    if err:
        return err, status
    return _bot_send_media(bot, bot_user, request.get_json(silent=True) or {}, 'file',
                           DOC_EXT | ARCHIVE_EXT | CODE_EXT)


@app.route('/bot/api/<token>/sendAnimation', methods=['POST'])
def bot_api_send_animation(token):
    bot, bot_user, err, status = bot_auth(token)
    if err:
        return err, status
    return _bot_send_media(bot, bot_user, request.get_json(silent=True) or {}, 'gif',
                           IMAGE_EXT | VIDEO_EXT)


@app.route('/bot/api/<token>/sendPoll', methods=['POST'])
def bot_api_send_poll(token):
    bot, bot_user, err, status = bot_auth(token)
    if err:
        return err, status
    data = request.get_json(silent=True) or {}
    chat, err2 = _bot_resolve_chat(bot_user, data)
    if err2:
        return err2
    if chat.chat_type == 'dm':
        return jsonify(ok=False, error='polls_not_allowed_in_dms'), 400
    if chat.chat_type == 'channel' and not _bot_is_admin(bot_user, chat):
        return jsonify(ok=False, error='requires_admin'), 403
    question = (data.get('question') or '').strip()
    if len(question) < 2:
        return jsonify(ok=False, error='question_too_short'), 400
    raw_opts = data.get('options') or []
    opts = []
    for o in raw_opts:
        o = str(o or '').strip()
        if o and o not in opts:
            opts.append(o[:80])
    if len(opts) < 2 or len(opts) > 6:
        return jsonify(ok=False, error='needs_2_to_6_options'), 400
    multi = bool(data.get('multi'))
    m = Message(chat_id=chat.id, sender_id=bot_user.id, msg_type='text', content=question[:300])
    db.session.add(m)
    db.session.commit()
    poll = Poll(chat_id=chat.id, message_id=m.id, question=question[:300],
                options=opts, multi=multi, created_by=bot_user.id)
    poll.set_options(opts)
    db.session.add(poll)
    db.session.commit()
    payload = m.to_dict(bot_user.id)
    payload['poll'] = poll.to_dict(bot_user.id)
    _enqueue_bot_updates(chat, bot_user.id, payload)
    for mid in chat_member_ids(chat.id):
        socketio.emit('new_message', payload, room=f'user:{mid}')
    return jsonify(ok=True, message=payload, poll=poll.to_dict(bot_user.id))


@app.route('/bot/api/<token>/editMessageText', methods=['POST'])
def bot_api_edit_message_text(token):
    bot, bot_user, err, status = bot_auth(token)
    if err:
        return err, status
    data = request.get_json(silent=True) or {}
    m = Message.query.get(int(data.get('message_id') or 0))
    if not m or m.deleted:
        return jsonify(ok=False, error='message_not_found'), 404
    chat = Chat.query.get(m.chat_id)
    guard = _bot_group_post_guard(bot_user, chat)
    if guard:
        return guard
    if m.sender_id != bot_user.id:
        return jsonify(ok=False, error='can_edit_own_messages'), 403
    text = (data.get('text') or '').strip()[:4096]
    if not text:
        return jsonify(ok=False, error='text_required'), 400
    m.content = text
    m.is_edited = True
    buttons = _norm_bot_buttons(data)
    m.buttons = json.dumps(buttons, ensure_ascii=False) if buttons else ''
    db.session.commit()
    payload = m.to_dict(None)
    for mid in chat_member_ids(m.chat_id):
        socketio.emit('message_edited', {'message_id': m.id, 'content': m.content},
                      room=f'user:{mid}')
    _enqueue_chat_event(chat, 'edited_message', payload, m.sender_id)
    return jsonify(ok=True, message=payload)


@app.route('/bot/api/<token>/deleteMessage', methods=['POST'])
def bot_api_delete_message(token):
    bot, bot_user, err, status = bot_auth(token)
    if err:
        return err, status
    data = request.get_json(silent=True) or {}
    m = Message.query.get(int(data.get('message_id') or 0))
    if not m or m.deleted:
        return jsonify(ok=False, error='message_not_found'), 404
    chat = Chat.query.get(m.chat_id)
    if chat.chat_type != 'dm' and not ChatMember.query.filter_by(chat_id=chat.id, user_id=bot_user.id).first():
        return jsonify(ok=False, error='bot_not_member'), 403
    allowed = m.sender_id == bot_user.id or (chat.chat_type != 'dm' and _bot_is_admin(bot_user, chat))
    if not allowed:
        return jsonify(ok=False, error='can_delete_own_messages'), 403
    m.deleted = True
    m.content = ''
    m.pinned = False
    db.session.commit()
    for mid in chat_member_ids(m.chat_id):
        socketio.emit('message_deleted', {'message_id': m.id}, room=f'user:{mid}')
    return jsonify(ok=True)


@app.route('/bot/api/<token>/getChat', methods=['POST'])
def bot_api_get_chat(token):
    bot, bot_user, err, status = bot_auth(token)
    if err:
        return err, status
    data = request.get_json(silent=True) or {}
    chat_id = data.get('chat_id')
    if not chat_id:
        return jsonify(ok=False, error='chat_id_required'), 400
    chat = Chat.query.get(int(chat_id or 0))
    if not chat:
        return jsonify(ok=False, error='chat_not_found'), 404
    if chat.chat_type != 'dm' and not ChatMember.query.filter_by(chat_id=chat.id, user_id=bot_user.id).first():
        return jsonify(ok=False, error='bot_not_member'), 403
    info = chat.to_public(bot_user)
    info['member_count'] = len(chat_member_ids(chat.id))
    return jsonify(ok=True, chat=info)


@app.route('/bot/api/<token>/getChatMembers', methods=['POST'])
def bot_api_get_chat_members(token):
    bot, bot_user, err, status = bot_auth(token)
    if err:
        return err, status
    data = request.get_json(silent=True) or {}
    chat = Chat.query.get(int(data.get('chat_id') or 0))
    if not chat:
        return jsonify(ok=False, error='chat_not_found'), 404
    if not ChatMember.query.filter_by(chat_id=chat.id, user_id=bot_user.id).first():
        return jsonify(ok=False, error='bot_not_member'), 403
    members = []
    for m in chat.members:
        if not m.user:
            continue
        u = m.user.to_public()
        u['role'] = m.role
        u['title'] = m.title or ''
        members.append(u)
    return jsonify(ok=True, members=members, count=len(members))


@app.route('/bot/api/<token>/getChatMember', methods=['POST'])
def bot_api_get_chat_member(token):
    bot, bot_user, err, status = bot_auth(token)
    if err:
        return err, status
    data = request.get_json(silent=True) or {}
    chat = Chat.query.get(int(data.get('chat_id') or 0))
    if not chat:
        return jsonify(ok=False, error='chat_not_found'), 404
    target = User.query.get(int(data.get('user_id') or 0))
    if not target:
        return jsonify(ok=False, error='user_not_found'), 404
    m = ChatMember.query.filter_by(chat_id=chat.id, user_id=target.id).first()
    if not m:
        return jsonify(ok=True, status='left', user=target.to_public())
    return jsonify(ok=True, status='member', user={**target.to_public(), 'role': m.role, 'title': m.title or ''})


@app.route('/bot/api/<token>/leaveChat', methods=['POST'])
def bot_api_leave_chat(token):
    bot, bot_user, err, status = bot_auth(token)
    if err:
        return err, status
    data = request.get_json(silent=True) or {}
    chat = Chat.query.get(int(data.get('chat_id') or 0))
    if not chat or chat.chat_type == 'dm':
        return jsonify(ok=False, error='chat_not_found'), 404
    if chat.owner_id == bot_user.id:
        return jsonify(ok=False, error='owner_cannot_leave'), 403
    if not ChatMember.query.filter_by(chat_id=chat.id, user_id=bot_user.id).first():
        return jsonify(ok=False, error='bot_not_member'), 403
    ChatMember.query.filter_by(chat_id=chat.id, user_id=bot_user.id).delete()
    db.session.commit()
    noun = 'کانال' if chat.chat_type == 'channel' else 'گروه'
    post_system_message(chat, bot_user, f'«{bot_user.public_name}» از {noun} خارج شد')
    for mid in chat_member_ids(chat.id):
        socketio.emit('chat_meta', chat.to_public(bot_user), room=f'user:{mid}')
    _enqueue_chat_event(chat, 'member_left',
                        {'chat': chat.to_public(bot_user), 'user': bot_user.to_public()})
    return jsonify(ok=True)


def _bot_member_op(bot_user, chat, data, op):
    if chat.chat_type == 'dm':
        return (jsonify(ok=False, error='not_a_group'), 400)
    if not _bot_is_admin(bot_user, chat):
        return _bot_admin_err(chat)
    target = int(data.get('user_id') or 0)
    tuser = User.query.get(target) if target else None
    tname = tuser.public_name if tuser else 'کاربر'
    target_member = ChatMember.query.filter_by(chat_id=chat.id, user_id=target).first()
    noun = 'کانال' if chat.chat_type == 'channel' else 'گروه'
    if op == 'kick':
        if not target_member:
            return jsonify(ok=False, error='user_not_member'), 404
        if chat.owner_id == target:
            return jsonify(ok=False, error='owner_cannot_be_kicked'), 403
        ChatMember.query.filter_by(chat_id=chat.id, user_id=target).delete()
        db.session.commit()
        post_system_message(chat, bot_user, f'«{tname}» توسط «{bot_user.public_name}» از {noun} حذف شد')
        socketio.emit('you_were_removed',
                      {'chat_id': chat.id, 'name': chat.name, 'by': bot_user.public_name},
                      room=f'user:{target}')
        for mid in chat_member_ids(chat.id):
            socketio.emit('chat_meta', chat.to_public(bot_user), room=f'user:{mid}')
        _enqueue_chat_event(chat, 'member_left',
                            {'chat': chat.to_public(bot_user),
                             'user': tuser.to_public() if tuser else None,
                             'by': bot_user.public_name})
        return jsonify(ok=True)
    if op == 'unban':
        if not tuser or tuser.is_banned:
            return jsonify(ok=False, error='user_not_found'), 404
        if target_member:
            return jsonify(ok=True)
        db.session.add(ChatMember(chat_id=chat.id, user_id=target, role='member'))
        db.session.commit()
        post_system_message(chat, bot_user, f'«{tname}» به {noun} اضافه شد')
        for mid in chat_member_ids(chat.id):
            socketio.emit('chat_meta', chat.to_public(bot_user), room=f'user:{mid}')
        _enqueue_chat_event(chat, 'member_joined',
                             {'chat': chat.to_public(bot_user), 'user': tuser.to_public()})
        return jsonify(ok=True)
    if op == 'promote':
        if my_role_in(bot_user, chat) != 'owner' and chat.owner_id != bot_user.id:
            return jsonify(ok=False, error='requires_owner'), 403
        if not target_member:
            return jsonify(ok=False, error='user_not_member'), 404
        if chat.owner_id == target:
            return jsonify(ok=False, error='owner_cannot_change_role'), 403
        make_admin = bool(data.get('is_admin'))
        target_member.role = 'admin' if make_admin else 'member'
        target_member.set_permissions({})
        db.session.commit()
        for mid in chat_member_ids(chat.id):
            socketio.emit('chat_meta', chat.to_public(bot_user), room=f'user:{mid}')
        return jsonify(ok=True, role=target_member.role)
    return jsonify(ok=False, error='unknown_op'), 400


@app.route('/bot/api/<token>/kickChatMember', methods=['POST'])
def bot_api_kick_chat_member(token):
    bot, bot_user, err, status = bot_auth(token)
    if err:
        return err, status
    data = request.get_json(silent=True) or {}
    chat = Chat.query.get(int(data.get('chat_id') or 0))
    if not chat:
        return jsonify(ok=False, error='chat_not_found'), 404
    out = _bot_member_op(bot_user, chat, data, 'kick')
    return out


@app.route('/bot/api/<token>/banChatMember', methods=['POST'])
def bot_api_ban_chat_member(token):
    bot, bot_user, err, status = bot_auth(token)
    if err:
        return err, status
    data = request.get_json(silent=True) or {}
    chat = Chat.query.get(int(data.get('chat_id') or 0))
    if not chat:
        return jsonify(ok=False, error='chat_not_found'), 404
    out = _bot_member_op(bot_user, chat, data, 'kick')
    return out


@app.route('/bot/api/<token>/unbanChatMember', methods=['POST'])
def bot_api_unban_chat_member(token):
    bot, bot_user, err, status = bot_auth(token)
    if err:
        return err, status
    data = request.get_json(silent=True) or {}
    chat = Chat.query.get(int(data.get('chat_id') or 0))
    if not chat:
        return jsonify(ok=False, error='chat_not_found'), 404
    out = _bot_member_op(bot_user, chat, data, 'unban')
    return out


@app.route('/bot/api/<token>/promoteChatMember', methods=['POST'])
def bot_api_promote_chat_member(token):
    bot, bot_user, err, status = bot_auth(token)
    if err:
        return err, status
    data = request.get_json(silent=True) or {}
    chat = Chat.query.get(int(data.get('chat_id') or 0))
    if not chat:
        return jsonify(ok=False, error='chat_not_found'), 404
    out = _bot_member_op(bot_user, chat, data, 'promote')
    return out


def _bot_chat_edit_op(bot_user, chat, data, key, field, min_len, max_len):
    if chat.chat_type == 'dm':
        return jsonify(ok=False, error='not_a_group'), 400
    if not _bot_is_admin(bot_user, chat):
        return _bot_admin_err(chat)
    value = (data.get(key) or '').strip()
    if len(value) < min_len:
        return jsonify(ok=False, error=f'{field}_too_short'), 400
    setattr(chat, field, value[:max_len])
    db.session.commit()
    for mid in chat_member_ids(chat.id):
        socketio.emit('chat_meta', chat.to_public(bot_user), room=f'user:{mid}')
    return jsonify(ok=True, chat=chat.to_public(bot_user))


@app.route('/bot/api/<token>/setChatTitle', methods=['POST'])
def bot_api_set_chat_title(token):
    bot, bot_user, err, status = bot_auth(token)
    if err:
        return err, status
    data = request.get_json(silent=True) or {}
    chat = Chat.query.get(int(data.get('chat_id') or 0))
    if not chat:
        return jsonify(ok=False, error='chat_not_found'), 404
    return _bot_chat_edit_op(bot_user, chat, data, 'title', 'name', 2, 60)


@app.route('/bot/api/<token>/setChatDescription', methods=['POST'])
def bot_api_set_chat_description(token):
    bot, bot_user, err, status = bot_auth(token)
    if err:
        return err, status
    data = request.get_json(silent=True) or {}
    chat = Chat.query.get(int(data.get('chat_id') or 0))
    if not chat:
        return jsonify(ok=False, error='chat_not_found'), 404
    return _bot_chat_edit_op(bot_user, chat, data, 'description', 'description', 0, 200)


def _bot_pin_op(bot_user, chat, data, pin_all):
    if not ChatMember.query.filter_by(chat_id=chat.id, user_id=bot_user.id).first():
        return jsonify(ok=False, error='bot_not_member'), 403
    if pin_all:
        if not _bot_is_admin(bot_user, chat):
            return _bot_admin_err(chat)
        Message.query.filter_by(chat_id=chat.id, pinned=True).update({'pinned': False},
                                                                     synchronize_session=False)
        db.session.commit()
        for mid in chat_member_ids(chat.id):
            socketio.emit('message_pinned', {'cleared': True, 'chat_id': chat.id}, room=f'user:{mid}')
        return jsonify(ok=True)
    m = Message.query.get(int(data.get('message_id') or 0))
    if not m or m.chat_id != chat.id or m.deleted:
        return jsonify(ok=False, error='message_not_found'), 404
    own = m.sender_id == bot_user.id
    allowed = _bot_is_admin(bot_user, chat) or (chat.chat_type == 'dm' or own)
    if not allowed:
        return _bot_admin_err(chat)
    m.pinned = True
    db.session.commit()
    for mid in chat_member_ids(chat.id):
        socketio.emit('message_pinned', {'message_id': m.id, 'pinned': True, 'chat_id': chat.id},
                      room=f'user:{mid}')
    return jsonify(ok=True, pinned=True)


@app.route('/bot/api/<token>/pinChatMessage', methods=['POST'])
def bot_api_pin_chat_message(token):
    bot, bot_user, err, status = bot_auth(token)
    if err:
        return err, status
    data = request.get_json(silent=True) or {}
    chat = Chat.query.get(int(data.get('chat_id') or 0))
    if not chat:
        return jsonify(ok=False, error='chat_not_found'), 404
    return _bot_pin_op(bot_user, chat, data, False)


@app.route('/bot/api/<token>/unpinChatMessage', methods=['POST'])
def bot_api_unpin_chat_message(token):
    bot, bot_user, err, status = bot_auth(token)
    if err:
        return err, status
    data = request.get_json(silent=True) or {}
    chat = Chat.query.get(int(data.get('chat_id') or 0))
    if not chat:
        return jsonify(ok=False, error='chat_not_found'), 404
    if data.get('message_id'):
        m = Message.query.get(int(data.get('message_id')))
        if not m or m.chat_id != chat.id:
            return jsonify(ok=False, error='message_not_found'), 404
        allowed = _bot_is_admin(bot_user, chat) or m.sender_id == bot_user.id or chat.chat_type == 'dm'
        if not allowed:
            return _bot_admin_err(chat)
        m.pinned = False
        db.session.commit()
        for mid in chat_member_ids(chat.id):
            socketio.emit('message_pinned', {'message_id': m.id, 'pinned': False, 'chat_id': chat.id},
                          room=f'user:{mid}')
        return jsonify(ok=True, pinned=False)
    return _bot_pin_op(bot_user, chat, data, True)


@app.route('/bot/api/<token>/sendChatAction', methods=['POST'])
def bot_api_send_chat_action(token):
    bot, bot_user, err, status = bot_auth(token)
    if err:
        return err, status
    data = request.get_json(silent=True) or {}
    chat = Chat.query.get(int(data.get('chat_id') or 0))
    if not chat:
        return jsonify(ok=False, error='chat_not_found'), 404
    if not ChatMember.query.filter_by(chat_id=chat.id, user_id=bot_user.id).first():
        return jsonify(ok=False, error='bot_not_member'), 403
    action = data.get('action') or 'typing'
    if action not in ('typing', 'record_audio', 'upload_photo', 'upload_video',
                      'upload_document', 'upload_audio'):
        action = 'typing'
    for mid in chat_member_ids(chat.id):
        if mid != bot_user.id:
            socketio.emit('typing', {'chat_id': chat.id, 'user_id': bot_user.id,
                                     'name': bot_user.public_name}, room=f'user:{mid}')
    return jsonify(ok=True)


@app.route('/bot/api/<token>/exportChatInviteLink', methods=['POST'])
def bot_api_export_chat_invite_link(token):
    bot, bot_user, err, status = bot_auth(token)
    if err:
        return err, status
    data = request.get_json(silent=True) or {}
    chat = Chat.query.get(int(data.get('chat_id') or 0))
    if not chat:
        return jsonify(ok=False, error='chat_not_found'), 404
    if not ChatMember.query.filter_by(chat_id=chat.id, user_id=bot_user.id).first():
        return jsonify(ok=False, error='bot_not_member'), 403
    link = f'/chat/{chat.username or chat.id}'
    return jsonify(ok=True, invite_link=request.host_url.rstrip('/') + link)


@app.route('/bot/api/<token>/setMyName', methods=['POST'])
def bot_api_set_my_name(token):
    bot, bot_user, err, status = bot_auth(token)
    if err:
        return err, status
    data = request.get_json(silent=True) or {}
    name = (data.get('name') or data.get('title') or '').strip()[:60]
    if not name:
        return jsonify(ok=False, error='name_required'), 400
    bot_user.display_name = name
    db.session.commit()
    return jsonify(ok=True)


@app.route('/bot/api/<token>/setMyDescription', methods=['POST'])
def bot_api_set_my_description(token):
    bot, bot_user, err, status = bot_auth(token)
    if err:
        return err, status
    data = request.get_json(silent=True) or {}
    bot_user.bio = (data.get('description') or data.get('bio') or '').strip()[:200]
    db.session.commit()
    return jsonify(ok=True)


BOT_COMMAND_RE = re.compile(r'^[a-z0-9_]{1,32}$')


@app.route('/bot/api/<token>/getMyCommands', methods=['GET'])
def bot_api_get_my_commands(token):
    bot, bot_user, err, status = bot_auth(token)
    if err:
        return err, status
    return jsonify(ok=True, commands=bot.commands_list())


@app.route('/bot/api/<token>/setMyCommands', methods=['POST'])
def bot_api_set_my_commands(token):
    bot, bot_user, err, status = bot_auth(token)
    if err:
        return err, status
    data = request.get_json(silent=True) or {}
    cmds = []
    for c in (data.get('commands') or [])[:25]:
        if not isinstance(c, dict):
            continue
        cmd = str(c.get('command') or '').strip().lower().lstrip('/')
        desc = str(c.get('description') or '').strip()[:64]
        if not BOT_COMMAND_RE.fullmatch(cmd):
            continue
        cmds.append({'command': cmd, 'description': desc})
    bot.set_commands(cmds)
    db.session.commit()
    return jsonify(ok=True, commands=cmds)


@app.route('/api/bot-callback', methods=['POST'])
@require_auth
def api_bot_callback():
    user = current_user()
    data = request.get_json(silent=True) or {}
    m = Message.query.get(int(data.get('message_id') or 0))
    if not m or m.deleted:
        return jsonify(ok=False, error='پیام پیدا نشد')
    chat = Chat.query.get(m.chat_id)
    if not chat or not can_view_chat(user, chat):
        return jsonify(ok=False, error='دسترسی نداری')
    sender = User.query.get(m.sender_id) if m.sender_id else None
    if not sender or not sender.is_bot:
        return jsonify(ok=False, error='این پیام از طرف ربات نیست')
    bot = Bot.query.filter_by(user_id=sender.id).first()
    if not bot or not bot.is_active:
        return jsonify(ok=False, error='ربات غیرفعاله')
    try:
        r = int(data.get('row') or 0)
        c = int(data.get('col') or 0)
    except (TypeError, ValueError):
        return jsonify(ok=False, error='دکمه نامعتبره')
    rows = m.buttons_list()
    if r < 0 or r >= len(rows) or c < 0 or c >= len(rows[r]):
        return jsonify(ok=False, error='دکمه نامعتبره')
    btn = rows[r][c]
    if btn.get('url'):
        return jsonify(ok=True, url=btn['url'])
    payload = {
        'callback_query': {
            'id': secrets.token_hex(8),
            'data': btn.get('data', ''),
            'from': user.to_public(),
            'message': {**m.to_dict(user.id), 'chat_id': m.chat_id},
        }
    }
    row = BotUpdate(bot_id=bot.id, payload=json.dumps(payload, ensure_ascii=False))
    db.session.add(row)
    db.session.commit()
    _deliver_bot_webhook(bot, {**payload, 'update_id': row.id})
    return jsonify(ok=True, data=btn.get('data', ''))


ADMIN_PAGE_SIZE = 25
ADMIN_USER_FILTERS = {'all', 'active', 'admin', 'banned'}


@app.route('/admin')
@require_admin
def admin_panel():
    stats = admin_stats()
    q = (request.args.get('q') or '').strip()
    ufilter = request.args.get('filter') or 'all'
    if ufilter not in ADMIN_USER_FILTERS:
        ufilter = 'all'
    try:
        page = max(1, int(request.args.get('page') or 1))
    except (TypeError, ValueError):
        page = 1
    rstatus = request.args.get('rstatus')
    if rstatus not in ('open', 'all'):
        rstatus = 'open'

    uq = User.query
    if q:
        like = f'%{q.lower()}%'
        uq = uq.filter(db.or_(
            db.func.lower(User.username).like(like),
            db.func.lower(User.display_name).like(like),
        ))
    if ufilter == 'active':
        uq = uq.filter(User.is_banned.is_(False), User.is_admin.is_(False))
    elif ufilter == 'admin':
        uq = uq.filter(User.is_admin.is_(True))
    elif ufilter == 'banned':
        uq = uq.filter(User.is_banned.is_(True))

    total_users = uq.count()
    pages = max(1, (total_users + ADMIN_PAGE_SIZE - 1) // ADMIN_PAGE_SIZE)
    page = min(page, pages)
    users = uq.order_by(User.id.desc()).offset((page - 1) * ADMIN_PAGE_SIZE).limit(ADMIN_PAGE_SIZE).all()

    rqc = Report.query.options(joinedload(Report.reporter), joinedload(Report.reported),
                               joinedload(Report.reported_chat)).order_by(Report.id.desc())
    if rstatus == 'open':
        rqc = rqc.filter_by(status='open')
    reports = rqc.limit(100).all()

    return render_template(
        'admin.html', stats=stats, users=users, reports=reports, me=current_user(),
        total_users=total_users, pages=pages, page=page, q=q,
        ufilter=ufilter, rstatus=rstatus,
    )


@app.route('/admin/user/<int:uid>/<action>', methods=['POST'])
@require_admin
def admin_action(uid, action):
    me = current_user()
    target = User.query.get(uid)
    if not target:
        abort(404)
    if uid == me.id:
        return jsonify(ok=False, error='روی خودت اقدام نمی‌تونی')
    if target.is_config_admin:
        return jsonify(ok=False, error='اکانت ادمین اصلی از config.py مدیریت می‌شه')
    if action == 'delete':
        delete_user_account(uid, reassign_to=me.id)
        socketio.emit('account_deleted', {'id': uid}, room=f'user:{uid}')
        return jsonify(ok=True, deleted=True)
    if action == 'ban':
        target.is_banned = not target.is_banned
        if target.is_banned:
            target.status = 'offline'
    elif action == 'admin':
        if target.is_admin:
            remaining = User.query.filter(
                User.is_admin.is_(True),
                User.username != ADMIN_USERNAME,
                User.id != target.id,
            ).count()
            if remaining == 0:
                return jsonify(ok=False, error='آخرین ادمین اصلی قابل حذف ادمینی نیست')
        target.is_admin = not target.is_admin
    else:
        return jsonify(ok=False, error='غیرمجاز')
    db.session.commit()
    if action == 'ban':
        socketio.emit('banned', {'reason': 'ادمین', 'banned': bool(target.is_banned)}, room=f'user:{uid}')
    socketio.emit('profile_updated', target.to_public(), room=f'user:{uid}')
    return jsonify(ok=True, user=target.to_public(),
                   state={'is_admin': bool(target.is_admin),
                          'is_banned': bool(target.is_banned)})


@app.route('/admin/user/<int:uid>/messages')
@require_admin
def admin_user_messages(uid):
    u = User.query.get(uid)
    if not u:
        abort(404)
    msgs = Message.query.options(
        joinedload(Message.chat).joinedload(Chat.members).joinedload(ChatMember.user)
    ).filter_by(sender_id=uid).order_by(Message.id.desc()).limit(150).all()
    out = []
    for m in msgs:
        out.append({
            'id': m.id,
            'content': m.content,
            'msg_type': m.msg_type,
            'file_name': m.file_name,
            'deleted': bool(m.deleted),
            'created_at': m.created_at.strftime('%Y-%m-%d %H:%M'),
            'chat': chat_label(m.chat, uid),
        })
    return jsonify(ok=True, user=u.to_public(), messages=out)


@app.route('/admin/report/<int:rid>/conversation')
@require_admin
def admin_report_conversation(rid):
    r = Report.query.get(rid)
    if not r:
        abort(404)
    chat = Chat.query.filter(
        Chat.chat_type == 'dm',
        Chat.members.any(ChatMember.user_id == r.reporter_id),
        Chat.members.any(ChatMember.user_id == r.reported_id),
    ).first()
    reporter = User.query.get(r.reporter_id)
    reported = User.query.get(r.reported_id) if r.reported_id else None
    if r.target_type == 'chat':
        target_chat = Chat.query.get(r.chat_id) if r.chat_id else None
        reporter_name = reporter.public_name if reporter else ''
        target_label = (f"{ 'کانال' if target_chat.chat_type == 'channel' else 'گروه' } «{ target_chat.name }»" if target_chat else 'گپ حذف‌شده')
        out = []
        if target_chat:
            msgs = Message.query.filter_by(chat_id=target_chat.id) \
                .order_by(Message.id.desc()).limit(200).all()
            sender_ids = {m.sender_id for m in msgs if m.sender_id}
            senders = {u.id: u.public_name for u in User.query.filter(User.id.in_(sender_ids)).all()} if sender_ids else {}
            for m in msgs:
                out.append({
                    'id': m.id,
                    'content': m.content,
                    'msg_type': m.msg_type,
                    'file_name': m.file_name,
                    'deleted': bool(m.deleted),
                    'created_at': m.created_at.strftime('%Y-%m-%d %H:%M'),
                    'sender': senders.get(m.sender_id, 'کاربر'),
                })
        return jsonify(ok=True, messages=out, reporter=reporter_name, reported=target_label)
    names = {
        r.reporter_id: reporter.public_name if reporter else 'کاربر حذف‌شده',
        r.reported_id: reported.public_name if reported else 'کاربر حذف‌شده',
    }
    out = []
    if chat:
        msgs = Message.query.filter_by(chat_id=chat.id) \
            .order_by(Message.id.desc()).limit(200).all()
        for m in msgs:
            out.append({
                'id': m.id,
                'content': m.content,
                'msg_type': m.msg_type,
                'file_name': m.file_name,
                'deleted': bool(m.deleted),
                'created_at': m.created_at.strftime('%Y-%m-%d %H:%M'),
                'sender': names.get(m.sender_id, 'کاربر'),
            })
    return jsonify(ok=True, messages=out,
                   reporter=reporter.public_name if reporter else '',
                   reported=reported.public_name if reported else '')


@app.route('/admin/report/<int:rid>/<action>', methods=['POST'])
@require_admin
def admin_report(rid, action):
    r = Report.query.get(rid)
    if not r:
        abort(404)
    if action == 'dismiss':
        r.status = 'dismissed'
        db.session.commit()
        return jsonify(ok=True, status='dismissed')
    if action == 'resolve':
        r.status = 'resolved'
        if r.target_type == 'chat':
            rchat = Chat.query.get(r.chat_id)
            target = User.query.get(rchat.owner_id) if rchat else None
        else:
            target = User.query.get(r.reported_id)
        if target and not target.is_config_admin:
            target.is_banned = True
            target.status = 'offline'
            db.session.commit()
            socketio.emit('banned', {'reason': 'گزارش', 'banned': True}, room=f'user:{target.id}')
        else:
            db.session.commit()
        return jsonify(ok=True, status='resolved')
    return jsonify(ok=False, error='عملیات نامعتبر')


@socketio.on('connect')
def on_connect():
    user = current_user()
    if not user:
        emit('auth_required')
        return
    first = not USER_SOCKETS.get(user.id)
    was_online = user.status == 'online'
    USER_SOCKETS.setdefault(user.id, set()).add(request.sid)
    join_room(f'user:{user.id}')
    for c in user_chats(user.id):
        join_room(f'chat:{c.id}')
    bump_online(user)
    if not user.show_online:
        return
    if first or not was_online:
        seen = set()
        for c in user_chats(user.id):
            for mid in chat_member_ids(c.id):
                if mid != user.id and mid not in seen:
                    seen.add(mid)
                    emit('presence_update', {'user_id': user.id, 'status': 'online'},
                         room=f'user:{mid}')


@socketio.on('disconnect')
def on_disconnect():
    user = current_user()
    if not user:
        return
    conns = USER_SOCKETS.get(user.id)
    if conns:
        conns.discard(request.sid)
        if conns:
            user.last_seen = datetime.utcnow()
            try:
                db.session.commit()
            except Exception:
                db.session.rollback()
            return
    user.status = 'offline'
    user.last_seen = datetime.utcnow()
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
    seen = set()
    for c in user_chats(user.id):
        for mid in chat_member_ids(c.id):
            if mid != user.id and mid not in seen:
                seen.add(mid)
                emit('presence_update', {'user_id': user.id, 'status': 'offline',
                                          'last_seen': user.last_seen.isoformat(),
                                          'hiding': not user.show_online},
                     room=f'user:{mid}')


@socketio.on('typing')
def on_typing(data):
    user = current_user()
    chat_id = data.get('chat_id')
    if not user or not chat_id:
        return
    try:
        chat_id = int(chat_id)
    except (TypeError, ValueError):
        return
    if not user.is_admin and not ChatMember.query.filter_by(chat_id=chat_id, user_id=user.id).first():
        return
    for mid in chat_member_ids(chat_id):
        if mid != user.id:
            emit('typing', {'chat_id': chat_id, 'user_id': user.id,
                            'name': user.public_name}, room=f'user:{mid}')


@socketio.on('stop_typing')
def on_stop_typing(data):
    user = current_user()
    chat_id = data.get('chat_id')
    if not user or not chat_id:
        return
    try:
        chat_id = int(chat_id)
    except (TypeError, ValueError):
        return
    if not user.is_admin and not ChatMember.query.filter_by(chat_id=chat_id, user_id=user.id).first():
        return
    for mid in chat_member_ids(chat_id):
        if mid != user.id:
            emit('stop_typing', {'chat_id': chat_id, 'user_id': user.id}, room=f'user:{mid}')


@app.context_processor
def inject_globals():
    user = current_user()
    return {'me': user, 'is_admin': bool(user and user.is_admin), 'avatar_html': avatar_html}


def _to_fa_time(dt):
    if not dt:
        return ''
    if isinstance(dt, str):
        dt = datetime.fromisoformat(dt)
    if dt.tzinfo is None:
        dt = dt.timestamp()
        return datetime.fromtimestamp(dt).astimezone().strftime('%H:%M')
    return dt.astimezone().strftime('%H:%M')


def _to_fa_day(dt):
    if not dt:
        return ''
    if isinstance(dt, str):
        dt = datetime.fromisoformat(dt)
    if dt.tzinfo is None:
        dt = datetime.fromtimestamp(dt.timestamp()).astimezone()
    now = datetime.now()
    if dt.date() == now.date():
        return 'امروز'
    if dt.date() == (now - __import__('datetime').timedelta(days=1)).date():
        return 'دیروز'
    return dt.strftime('%d/%m')


app.jinja_env.filters['fmt_time'] = _to_fa_time
app.jinja_env.filters['fmt_day'] = _to_fa_day


def _bi_icon(name, cls=''):
    from markupsafe import Markup
    return Markup(f'<svg class="bi-ic {cls}" aria-hidden="true" focusable="false"><use href="#{name}"></use></svg>')


app.jinja_env.globals['bi'] = _bi_icon


if __name__ == '__main__':
    start_scheduler()
    socketio.run(app, host='0.0.0.0', port=5000, debug=False,
                 allow_unsafe_werkzeug=True)
