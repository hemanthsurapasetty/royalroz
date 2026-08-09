from dotenv import load_dotenv
load_dotenv()  # loads variables from a local .env file, if present — has no
                # effect in production, where the host sets real env vars

from flask import (Flask, render_template, request, redirect, url_for,
                   flash, jsonify, session, send_file)
import os, json, hashlib, secrets, io
import psycopg2
import psycopg2.extras
import psycopg2.extensions

# Templates do string slicing on timestamps (e.g. created_at[:16]) — that
# worked with sqlite because it stores TIMESTAMP as plain text. Postgres
# returns real datetime objects by default, which aren't sliceable. Rather
# than touch every template, tell psycopg2 to hand back the raw text form
# for timestamp columns, so existing slicing keeps working unchanged.
_TIMESTAMP_AS_STRING = psycopg2.extensions.new_type(
    (1114, 1184), 'TIMESTAMP_AS_STRING', lambda value, cur: value
)
psycopg2.extensions.register_type(_TIMESTAMP_AS_STRING)
from datetime import datetime
from functools import wraps

# ── pip install reportlab  (run once if not installed) ──
from reportlab.lib.pagesizes import A4
from reportlab.lib import colors
from reportlab.lib.units import mm
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer, HRFlowable
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.enums import TA_CENTER, TA_RIGHT, TA_LEFT

# ── pip install authlib requests  (run this once if not already installed) ──
from authlib.integrations.flask_client import OAuth

app = Flask(__name__)

# ── SECRET KEY ───────────────────────────────────────────────
# MUST be set via environment variable in production. No hardcoded fallback:
# a fixed secret baked into source code lets anyone forge session cookies
# (including admin sessions). If it's missing, we generate a random one for
# this process so the app still runs, but sessions will NOT persist across
# restarts until you set SECRET_KEY yourself.
app.secret_key = os.environ.get('SECRET_KEY')
if not app.secret_key:
    app.secret_key = secrets.token_hex(32)
    print('WARNING: SECRET_KEY env var not set. Using a temporary random key '
          'for this process — all sessions will be invalidated on restart. '
          'Set SECRET_KEY in your environment before deploying to production.')

# ── GOOGLE OAUTH CONFIG ──────────────────────────────────────
# Credentials must come from environment variables — never hardcode them.
# If you're reading this because credentials were previously hardcoded here:
# rotate that client secret in Google Cloud Console, it is compromised.
GOOGLE_CLIENT_ID     = os.environ.get('GOOGLE_CLIENT_ID')
GOOGLE_CLIENT_SECRET = os.environ.get('GOOGLE_CLIENT_SECRET')

oauth = OAuth(app)
google = None
if GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET:
    google = oauth.register(
        name='google',
        client_id=GOOGLE_CLIENT_ID,
        client_secret=GOOGLE_CLIENT_SECRET,
        server_metadata_url='https://accounts.google.com/.well-known/openid-configuration',
        client_kwargs={'scope': 'openid email profile'},
    )
else:
    print('NOTICE: GOOGLE_CLIENT_ID/GOOGLE_CLIENT_SECRET not set — '
          '"Sign in with Google" will be disabled until you set them.')

DATABASE_URL = os.environ.get('DATABASE_URL')
if not DATABASE_URL:
    raise RuntimeError(
        'DATABASE_URL is not set. Copy your Supabase connection string '
        '(Project Settings > Database > Connection string > URI) into the '
        'DATABASE_URL environment variable before starting the app.'
    )

# ── DB HELPERS ──────────────────────────────────────────────
class _CursorWrapper:
    """Wraps a psycopg2 cursor so call sites written for sqlite3 (which use
    '?' placeholders and get dict-like Row objects back) keep working
    unmodified against Postgres."""
    def __init__(self, cursor):
        self._cursor = cursor

    def fetchone(self):
        return self._cursor.fetchone()

    def fetchall(self):
        return self._cursor.fetchall()

    @property
    def lastrowid(self):
        # Postgres has no lastrowid; callers rely on a RETURNING id column
        # instead — see the .fetchone()['id'] pattern used at insert sites.
        row = self._cursor.fetchone()
        return row['id'] if row else None

class _ConnWrapper:
    """Wraps a psycopg2 connection so it can be used the same way the old
    sqlite3.Connection was: db.execute(sql, params) directly, with '?'
    placeholders, returning dict-like rows."""
    def __init__(self, conn):
        self._conn = conn

    def execute(self, query, params=()):
        query = query.replace('?', '%s')
        cur = self._conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute(query, params)
        return _CursorWrapper(cur)

    def commit(self):
        self._conn.commit()

    def close(self):
        self._conn.close()

def get_db():
    conn = psycopg2.connect(DATABASE_URL)
    return _ConnWrapper(conn)

from werkzeug.security import generate_password_hash, check_password_hash

def hash_password(pw):
    # Salted, slow hash (pbkdf2-sha256 by default) instead of raw SHA-256.
    return generate_password_hash(pw)

def verify_password(stored_hash, pw):
    """Check a password against a stored hash. Also accepts the old
    unsalted-SHA-256 format for any rows created before this fix, so
    existing accounts aren't locked out — but new/changed passwords
    always get the salted hash."""
    if not stored_hash:
        return False
    try:
        return check_password_hash(stored_hash, pw)
    except Exception:
        # Not a werkzeug-format hash — fall back to legacy sha256 check.
        return stored_hash == hashlib.sha256(pw.encode()).hexdigest()

def init_db():
    conn = psycopg2.connect(DATABASE_URL)
    cur = conn.cursor()
    cur.execute('''
        CREATE TABLE IF NOT EXISTS contacts (
            id SERIAL PRIMARY KEY,
            name TEXT NOT NULL,
            email TEXT NOT NULL,
            phone TEXT,
            message TEXT NOT NULL,
            status TEXT DEFAULT 'new',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS bookings (
            id SERIAL PRIMARY KEY,
            name TEXT NOT NULL,
            email TEXT NOT NULL,
            phone TEXT NOT NULL,
            service TEXT NOT NULL,
            package_name TEXT NOT NULL,
            event_date TEXT NOT NULL,
            venue TEXT,
            guests TEXT,
            notes TEXT,
            amount REAL,
            status TEXT DEFAULT 'pending',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS orders (
            id SERIAL PRIMARY KEY,
            name TEXT NOT NULL,
            email TEXT NOT NULL,
            phone TEXT NOT NULL,
            address TEXT NOT NULL,
            city TEXT NOT NULL,
            pincode TEXT NOT NULL,
            items TEXT NOT NULL,
            subtotal REAL NOT NULL,
            total REAL NOT NULL,
            payment_method TEXT DEFAULT 'cod',
            status TEXT DEFAULT 'pending',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS gallery (
            id SERIAL PRIMARY KEY,
            title TEXT,
            category TEXT DEFAULT 'general',
            image_url TEXT NOT NULL,
            featured INTEGER DEFAULT 0,
            sort_order INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS testimonials (
            id SERIAL PRIMARY KEY,
            name TEXT NOT NULL,
            role TEXT,
            rating INTEGER DEFAULT 5,
            text TEXT NOT NULL,
            approved INTEGER DEFAULT 1,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS admins (
            id SERIAL PRIMARY KEY,
            username TEXT UNIQUE NOT NULL,
            password TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS users (
            id SERIAL PRIMARY KEY,
            name TEXT NOT NULL,
            email TEXT UNIQUE NOT NULL,
            phone TEXT,
            password TEXT,
            auth_provider TEXT DEFAULT 'email',
            google_id TEXT,
            avatar TEXT,
            is_active INTEGER DEFAULT 1,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS staff (
            id SERIAL PRIMARY KEY,
            name TEXT NOT NULL,
            email TEXT UNIQUE NOT NULL,
            phone TEXT,
            password TEXT NOT NULL,
            role TEXT DEFAULT 'staff',
            permissions TEXT DEFAULT 'orders,bookings,messages',
            is_active INTEGER DEFAULT 1,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS billing_items (
            id SERIAL PRIMARY KEY,
            name TEXT NOT NULL,
            category TEXT DEFAULT 'general',
            price REAL NOT NULL,
            unit TEXT DEFAULT 'piece',
            description TEXT,
            is_active INTEGER DEFAULT 1,
            sort_order INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS bills (
            id SERIAL PRIMARY KEY,
            bill_number TEXT UNIQUE NOT NULL,
            customer_name TEXT NOT NULL,
            customer_phone TEXT,
            customer_email TEXT,
            items TEXT NOT NULL,
            subtotal REAL NOT NULL,
            discount REAL DEFAULT 0,
            total REAL NOT NULL,
            payment_method TEXT DEFAULT 'cash',
            status TEXT DEFAULT 'paid',
            notes TEXT,
            created_by TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
    ''')
    conn.commit()
    cur.close()
    conn.close()
    seed_data()

def seed_data():
    """Insert starter gallery/testimonial/billing-item rows exactly once.
    Guarded by a row-count check (rather than sqlite's old INSERT OR IGNORE,
    which had no real unique key to dedupe on and would have quietly
    duplicated these rows on every app restart)."""
    db = get_db()

    if db.execute('SELECT COUNT(*) AS c FROM gallery').fetchone()['c'] == 0:
        db.execute('''
            INSERT INTO gallery (title, category, image_url, featured, sort_order) VALUES
            ('Wedding Bliss', 'wedding', '/static/wedding.jpg', 1, 1),
            ('Event Coverage', 'events', '/static/events.jpg', 1, 2),
            ('Portrait Session', 'portraits', '/static/portraits.jpg', 1, 3),
            ('Slide 1', 'wedding', '/static/slide1.jpg', 0, 4),
            ('Slide 2', 'events', '/static/slide2.jpg', 0, 5),
            ('Slide 3', 'portraits', '/static/slide3.jpg', 0, 6)
        ''')

    if db.execute('SELECT COUNT(*) AS c FROM testimonials').fetchone()['c'] == 0:
        db.execute('''
            INSERT INTO testimonials (name, role, rating, text) VALUES
            ('GM Guna Sekhar', 'Wedding Client', 5, 'Royal Roz captured our wedding perfectly. Every single frame was a masterpiece — the emotion, the colour, the timing. Couldn''t have asked for better.'),
            ('Revanth Royal', 'Events Client', 5, 'The most professional photography team in Pileru. Punctual, creative, and the editing quality is simply outstanding. Highly recommended!'),
            ('Virat Kohli', 'Portrait Client', 5, 'Loved the creativity and attention to detail. Our portrait session was an incredible experience and the photos blew us away!'),
            ('Hemanth Royal', 'Wedding Client', 5, 'Royal Roz made our wedding day even more special. The photos and video were beyond our expectations. Truly gifted artists.')
        ''')

    if db.execute('SELECT COUNT(*) AS c FROM billing_items').fetchone()['c'] == 0:
        db.execute('''
            INSERT INTO billing_items (name, category, price, unit, description, sort_order) VALUES
            ('Passport Size Photo (6 pcs)', 'photos', 60, 'set', 'Standard passport size 35x45mm, 6 pieces', 1),
            ('Passport Size Photo (12 pcs)', 'photos', 100, 'set', 'Standard passport size 35x45mm, 12 pieces', 2),
            ('4x6 Print', 'photos', 15, 'piece', 'Standard 4x6 inch photo print', 3),
            ('5x7 Print', 'photos', 25, 'piece', '5x7 inch photo print', 4),
            ('6x8 Print', 'photos', 35, 'piece', '6x8 inch photo print', 5),
            ('8x10 Print', 'photos', 60, 'piece', '8x10 inch photo print', 6),
            ('10x12 Print', 'photos', 80, 'piece', '10x12 inch photo print', 7),
            ('12x16 Print', 'photos', 120, 'piece', '12x16 inch photo print', 8),
            ('A4 Print', 'photos', 40, 'piece', 'A4 size photo print', 9),
            ('A3 Print', 'photos', 80, 'piece', 'A3 size photo print', 10),
            ('Student ID Card', 'id_cards', 50, 'piece', 'Printed student ID card with lamination', 11),
            ('Employee ID Card', 'id_cards', 80, 'piece', 'Employee ID card with lamination', 12),
            ('ID Card Lamination', 'id_cards', 20, 'piece', 'Lamination only for existing card', 13),
            ('Small Photo Frame (5x7)', 'frames', 150, 'piece', 'Wooden photo frame 5x7 inch', 14),
            ('Medium Photo Frame (8x10)', 'frames', 250, 'piece', 'Wooden photo frame 8x10 inch', 15),
            ('Large Photo Frame (12x16)', 'frames', 450, 'piece', 'Wooden photo frame 12x16 inch', 16),
            ('Panoramic Frame', 'frames', 600, 'piece', 'Wide panoramic display frame', 17),
            ('Photo Album (20 pages)', 'albums', 500, 'piece', 'Standard photo album, 20 pages', 18),
            ('Wedding Album (40 pages)', 'albums', 1500, 'piece', 'Premium wedding album, 40 pages', 19),
            ('Photo Mug', 'gifts', 350, 'piece', 'Ceramic mug with custom photo print', 20),
            ('Photo Keychain', 'gifts', 80, 'piece', 'Custom photo keychain', 21),
            ('Photo Calendar', 'gifts', 600, 'piece', '12-month wall calendar with photos', 22),
            ('Canvas Print (12x16)', 'canvas', 800, 'piece', 'Gallery-wrapped canvas 12x16 inch', 23),
            ('Canvas Print (16x20)', 'canvas', 1200, 'piece', 'Gallery-wrapped canvas 16x20 inch', 24),
            ('Photo Editing (Basic)', 'editing', 100, 'photo', 'Basic retouch and colour correction', 25),
            ('Photo Editing (Advanced)', 'editing', 300, 'photo', 'Advanced editing and compositing', 26),
            ('USB Drive (Photos)', 'digital', 200, 'piece', 'Photos delivered on branded USB', 27),
            ('Digital Delivery', 'digital', 50, 'session', 'Photos via Google Drive or WeTransfer', 28)
        ''')

    db.commit()
    db.close()

def ensure_admin_account():
    """Create the initial admin account if one doesn't exist yet.
    Password comes from ADMIN_PASSWORD env var if set; otherwise a random
    one is generated and printed ONCE to the console. Change it via the
    admin panel after first login either way — this is a bootstrap step,
    not a long-term credential."""
    db = get_db()
    existing = db.execute('SELECT id FROM admins LIMIT 1').fetchone()
    if existing:
        db.close()
        return
    pw = os.environ.get('ADMIN_PASSWORD')
    generated = False
    if not pw:
        pw = secrets.token_urlsafe(12)
        generated = True
    db.execute('INSERT INTO admins (username, password) VALUES (?, ?)',
               ('admin', hash_password(pw)))
    db.commit()
    db.close()
    if generated:
        print('=' * 60)
        print('First-run: created admin account')
        print('  username: admin')
        print(f'  password: {pw}')
        print('This password is shown only once. Log in and change it '
              '(or set ADMIN_PASSWORD in your environment) before '
              'going live.')
        print('=' * 60)

init_db()
ensure_admin_account()

# ── PRODUCTS DATA ────────────────────────────────────────────
PRODUCTS = {
    'frames': {
        'id': 'frames', 'name': 'Classic Photo Frame', 'subtitle': 'Premium Wood Collection',
        'price': 599, 'original_price': 799,
        'image': '/static/frame.jpg',
        'desc': 'Handcrafted premium wooden photo frame with UV-protective glass.',
        'features': ['Premium teak wood finish', 'UV-protective glass', 'Available in 5×7, 8×10, 12×16 inches', 'Wall-mount & table-top ready', 'Ships in 5–7 business days'],
        'category': 'frames'
    },
    'albums': {
        'id': 'albums', 'name': 'Luxury Wedding Album', 'subtitle': 'Leather Bound Memories',
        'price': 3000, 'original_price': 3999,
        'image': '/static/album.jpg',
        'desc': 'Exquisitely crafted leather-bound wedding album with 50 lay-flat pages.',
        'features': ['Genuine leather cover', '50 lay-flat pages', 'Archival quality print', 'Custom embossing available', 'Velvet gift box included'],
        'category': 'albums'
    },
    'gifts': {
        'id': 'gifts', 'name': 'Custom Gift Frame', 'subtitle': 'Personalised For You',
        'price': 799, 'original_price': 999,
        'image': '/static/gifts.jpg',
        'desc': 'Personalized photo gifts crafted with love.',
        'features': ['Fully customizable design', 'High-res print quality', 'Various size options', 'Gift wrapping included', 'Express delivery available'],
        'category': 'gifts'
    },
    'canvas': {
        'id': 'canvas', 'name': 'Canvas Wall Print', 'subtitle': 'Gallery-Grade Artwork',
        'price': 1299, 'original_price': 1699,
        'image': '/static/wedding.jpg',
        'desc': 'Transform your favourite photos into stunning gallery-grade canvas prints.',
        'features': ['Gallery-wrapped canvas', 'Fade-resistant inks', 'Available 12×16 to 24×36 inches', 'Sturdy pine frame backing', 'Ready to hang'],
        'category': 'canvas'
    },
    'mugs': {
        'id': 'mugs', 'name': 'Photo Mug', 'subtitle': 'Start The Day Right',
        'price': 349, 'original_price': 449,
        'image': '/static/portraits.jpg',
        'desc': 'Premium ceramic photo mugs are dishwasher-safe and sublimation-printed.',
        'features': ['Premium ceramic', 'Dishwasher-safe', '11oz capacity', 'Full-wrap print available', 'Great as a gift'],
        'category': 'mugs'
    },
    'calendar': {
        'id': 'calendar', 'name': 'Photo Calendar', 'subtitle': '12 Months of Memories',
        'price': 599, 'original_price': 799,
        'image': '/static/events.jpg',
        'desc': 'A beautiful 12-month wall calendar featuring your most treasured photos.',
        'features': ['12 custom photos', 'A3 size', 'Premium coated paper', 'Spiral-bound', 'Personalized dates & events'],
        'category': 'calendar'
    },
}

PACKAGES = {
    'wedding': [
        {'id': 'wedding-basic', 'name': 'Basic', 'price': 25000, 'per': 'session',
         'features': ['4 hours coverage', '1 photographer', '200 edited photos', 'Online gallery', '2-week delivery']},
        {'id': 'wedding-premium', 'name': 'Premium', 'price': 50000, 'per': 'day', 'featured': True,
         'features': ['Full day (8 hrs)', '2 photographers', '500 edited photos', 'Cinematic highlight video', 'Drone aerial shots', 'Premium album']},
        {'id': 'wedding-luxury', 'name': 'Luxury', 'price': 90000, 'per': 'event',
         'features': ['2-day coverage', '3 photographers + videographer', 'Unlimited edited photos', 'Full cinematic film', 'Drone + candid', 'Luxury album + frames', '1-week delivery']},
    ],
    'events': [
        {'id': 'events-basic', 'name': 'Basic', 'price': 15000, 'per': 'session',
         'features': ['3 hours coverage', '1 photographer', '150 edited photos', 'Online gallery', '10-day delivery']},
        {'id': 'events-premium', 'name': 'Premium', 'price': 30000, 'per': 'day', 'featured': True,
         'features': ['Full day coverage', '2 photographers', '350 edited photos', 'Event highlight video', 'Same-day sneak peek', 'Online gallery']},
        {'id': 'events-luxury', 'name': 'Luxury', 'price': 55000, 'per': 'event',
         'features': ['Multi-session coverage', '3 photographers', 'Unlimited photos', 'Full cinematic video', 'Drone shots', 'Premium photo book']},
    ],
    'portraits': [
        {'id': 'portraits-basic', 'name': 'Basic', 'price': 5000, 'per': 'session',
         'features': ['1 hour session', '30 edited photos', '2 outfit changes', 'Online gallery', '1-week delivery']},
        {'id': 'portraits-premium', 'name': 'Premium', 'price': 12000, 'per': 'session', 'featured': True,
         'features': ['2 hour session', '80 edited photos', '4 outfit changes', 'Hair & makeup tips', 'Premium prints included', 'Online gallery']},
        {'id': 'portraits-luxury', 'name': 'Luxury', 'price': 22000, 'per': 'session',
         'features': ['Half-day session', 'Unlimited edited photos', 'Multiple locations', 'Professional styling tips', 'Luxury album', 'Canvas print included']},
    ],
}

# ── AUTH DECORATORS ──────────────────────────────────────────
def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not session.get('admin_logged_in'):
            flash('Please login to access the admin panel.')
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated

def staff_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not session.get('staff_logged_in') and not session.get('admin_logged_in'):
            flash('Please login to continue.')
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated

def admin_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not session.get('admin_logged_in'):
            flash('Admin access required.')
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated

# ── CART HELPERS ─────────────────────────────────────────────
def get_cart():
    return session.get('cart', {})

def save_cart(cart):
    session['cart'] = cart
    session.modified = True

# ── BILL NUMBER GENERATOR ────────────────────────────────────
def gen_bill_number():
    now = datetime.now()
    return f"RRZ-{now.strftime('%Y%m%d')}-{secrets.token_hex(3).upper()}"

# ── PUBLIC ROUTES ────────────────────────────────────────────
@app.route('/')
def home():
    db = get_db()
    testimonials = db.execute('SELECT * FROM testimonials WHERE approved=1 ORDER BY id DESC LIMIT 6').fetchall()
    gallery = db.execute('SELECT * FROM gallery WHERE featured=1 ORDER BY sort_order LIMIT 6').fetchall()
    db.close()
    return render_template('index.html', testimonials=testimonials, gallery=gallery)

@app.route('/contact', methods=['GET', 'POST'])
def contact():
    if request.method == 'POST':
        name    = request.form.get('name','').strip()
        email   = request.form.get('email','').strip()
        phone   = request.form.get('phone','').strip()
        message = request.form.get('message','').strip()
        if name and email and message:
            db = get_db()
            db.execute('INSERT INTO contacts (name,email,phone,message) VALUES (?,?,?,?)',
                       (name, email, phone, message))
            db.commit(); db.close()
            flash("Message sent successfully! We'll get back to you within 24 hours.")
        return redirect(url_for('contact'))
    return render_template('contact.html')

@app.route('/services')
def services_page():
    return render_template('services.html')

@app.route('/services/<service>')
def services(service):
    packages = PACKAGES.get(service, PACKAGES['wedding'])
    return render_template('packages.html', service=service, packages=packages)

@app.route('/package/<name>')
def package_detail(name):
    pkg = None
    for svc, pkgs in PACKAGES.items():
        for p in pkgs:
            if p['id'] == name or p['name'].lower() == name.lower():
                pkg = p; pkg['service'] = svc; break
    if not pkg:
        pkg = {'id': name, 'name': name.capitalize(), 'price': 50000, 'per': 'event',
               'service': 'wedding', 'features': ['Full day coverage', 'Drone aerial photography',
               'Candid & portrait sessions', 'Cinematic highlight video', 'Premium leather album',
               '500+ edited photographs', 'Private online gallery', '2-week delivery']}
    return render_template('package_detail.html', pkg=pkg)

@app.route('/book', methods=['GET', 'POST'])
def book():
    if request.method == 'POST':
        data = {k: request.form.get(k, '').strip() for k in
                ['name','email','phone','service','package_name','event_date','venue','guests','notes']}
        amount = 0
        for svc, pkgs in PACKAGES.items():
            for p in pkgs:
                if p['name'].lower() == data['package_name'].lower() and svc == data['service']:
                    amount = p['price']
        if data['name'] and data['email'] and data['phone']:
            db = get_db()
            db.execute('''INSERT INTO bookings
                (name,email,phone,service,package_name,event_date,venue,guests,notes,amount)
                VALUES (?,?,?,?,?,?,?,?,?,?)''',
                (data['name'], data['email'], data['phone'], data['service'],
                 data['package_name'], data['event_date'], data['venue'],
                 data['guests'], data['notes'], amount))
            db.commit(); db.close()
            flash("Booking confirmed! We'll contact you within 24 hours to finalise the details.")
            return redirect(url_for('book'))
    service = request.args.get('service', 'wedding')
    package = request.args.get('package', '')
    all_packages = {svc: pkgs for svc, pkgs in PACKAGES.items()}
    return render_template('book.html', service=service, package=package,
                           packages=all_packages, PACKAGES=PACKAGES)

@app.route('/gallery')
def gallery():
    db = get_db()
    category = request.args.get('category', 'all')
    if category == 'all':
        photos = db.execute('SELECT * FROM gallery ORDER BY sort_order').fetchall()
    else:
        photos = db.execute('SELECT * FROM gallery WHERE category=? ORDER BY sort_order', (category,)).fetchall()
    db.close()
    return render_template('gallery.html', photos=photos, active_cat=category)

@app.route('/products')
def products():
    return render_template('products.html', products=list(PRODUCTS.values()))

@app.route('/products/<name>')
def product_detail(name):
    product = PRODUCTS.get(name)
    if not product:
        product = {'id': name, 'name': name.capitalize(), 'subtitle': 'Premium Quality',
                   'price': 2500, 'original_price': 2999, 'image': '/static/frame.jpg',
                   'desc': 'Premium quality product.', 'features': [], 'category': 'general'}
    related = [p for p in PRODUCTS.values() if p['id'] != name][:3]
    return render_template('product_detail.html', product=product, related=related)

@app.route('/cart')
def cart():
    cart = get_cart()
    items = []
    subtotal = 0
    for pid, qty in cart.items():
        p = PRODUCTS.get(pid)
        if p:
            item = dict(p); item['qty'] = qty; item['line_total'] = p['price'] * qty
            items.append(item); subtotal += item['line_total']
    return render_template('cart.html', items=items, subtotal=subtotal,
                           shipping=0 if subtotal >= 1999 else 99,
                           total=subtotal if subtotal >= 1999 else subtotal + 99)

@app.route('/cart/add/<product_id>', methods=['POST'])
def cart_add(product_id):
    cart = get_cart()
    qty = int(request.form.get('qty', 1))
    cart[product_id] = cart.get(product_id, 0) + qty
    save_cart(cart)
    flash('Added to cart!')
    next_url = request.form.get('next') or request.referrer or url_for('products')
    return redirect(next_url)

@app.route('/cart/update', methods=['POST'])
def cart_update():
    cart = get_cart()
    product_id = request.form.get('product_id')
    qty = int(request.form.get('qty', 1))
    if qty <= 0:
        cart.pop(product_id, None)
    else:
        cart[product_id] = qty
    save_cart(cart)
    return redirect(url_for('cart'))

@app.route('/cart/remove/<product_id>')
def cart_remove(product_id):
    cart = get_cart()
    cart.pop(product_id, None)
    save_cart(cart)
    return redirect(url_for('cart'))

@app.route('/cart/count')
def cart_count():
    return jsonify({'count': sum(get_cart().values())})

@app.route('/checkout', methods=['GET', 'POST'])
def checkout():
    cart = get_cart()
    if not cart:
        flash('Your cart is empty.')
        return redirect(url_for('products'))
    items = []
    subtotal = 0
    for pid, qty in cart.items():
        p = PRODUCTS.get(pid)
        if p:
            item = dict(p); item['qty'] = qty; item['line_total'] = p['price'] * qty
            items.append(item); subtotal += item['line_total']
    shipping = 0 if subtotal >= 1999 else 99
    total = subtotal + shipping
    if request.method == 'POST':
        data = {k: request.form.get(k, '').strip() for k in
                ['name','email','phone','address','city','pincode','payment_method']}
        if data['name'] and data['email'] and data['phone'] and data['address']:
            items_json = json.dumps([{'id': i['id'], 'name': i['name'], 'qty': i['qty'], 'price': i['price']} for i in items])
            db = get_db()
            cur = db.execute('''INSERT INTO orders
                (name,email,phone,address,city,pincode,items,subtotal,total,payment_method)
                VALUES (?,?,?,?,?,?,?,?,?,?) RETURNING id''',
                (data['name'], data['email'], data['phone'], data['address'],
                 data['city'], data['pincode'], items_json, subtotal, total, data['payment_method']))
            order_id = cur.lastrowid
            db.commit(); db.close()
            session['cart'] = {}
            return redirect(url_for('order_confirm', order_id=order_id))
    return render_template('checkout.html', items=items, subtotal=subtotal,
                           shipping=shipping, total=total)

@app.route('/order/confirm/<int:order_id>')
def order_confirm(order_id):
    db = get_db()
    order = db.execute('SELECT * FROM orders WHERE id=?', (order_id,)).fetchone()
    db.close()
    if not order:
        return redirect(url_for('home'))
    items = json.loads(order['items'])
    return render_template('order_confirm.html', order=order, items=items)

# ── AUTH — UNIFIED LOGIN ─────────────────────────────────────
@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        identifier = request.form.get('identifier', '').strip()
        password   = request.form.get('password', '')
        db = get_db()

        # 1 ── Try admin (username match)
        admin = db.execute(
            'SELECT * FROM admins WHERE username=?', (identifier,)
        ).fetchone()
        if admin and verify_password(admin['password'], password):
            db.close()
            session['admin_logged_in'] = True
            session['admin_username']  = identifier
            return redirect(url_for('admin'))

        # 2 ── Try staff (email match)
        staff = db.execute(
            'SELECT * FROM staff WHERE email=? AND is_active=1',
            (identifier.lower(),)
        ).fetchone()
        if staff and verify_password(staff['password'], password):
            db.close()
            session['staff_logged_in']   = True
            session['staff_id']          = staff['id']
            session['staff_name']        = staff['name']
            session['staff_role']        = staff['role']
            session['staff_permissions'] = (
                staff['permissions'].split(',') if staff['permissions'] else []
            )
            return redirect(url_for('staff_dashboard'))

        # 3 ── Try customer (email match)
        user = db.execute(
            'SELECT * FROM users WHERE email=? AND is_active=1',
            (identifier.lower(),)
        ).fetchone()
        if user and verify_password(user['password'], password):
            db.close()
            session['user_logged_in'] = True
            session['user_id']        = user['id']
            session['user_name']      = user['name']
            session['user_email']     = user['email']
            flash(f"Welcome back, {user['name']}!")
            return redirect(url_for('home'))

        db.close()
        flash('Invalid credentials. Please try again.')
        return redirect(url_for('login'))

    return render_template('login.html')


# Keep old URLs working — redirect to unified login
@app.route('/staff/login', methods=['GET', 'POST'])
def staff_login():
    return redirect(url_for('login'))

@app.route('/user/login', methods=['GET', 'POST'])
def user_login():
    return redirect(url_for('login'))


@app.route('/logout')
def logout():
    session.clear()
    return redirect(url_for('home'))

@app.route('/user/logout')
def user_logout():
    for k in ['user_logged_in', 'user_id', 'user_name', 'user_email']:
        session.pop(k, None)
    return redirect(url_for('home'))

@app.route('/staff/logout')
def staff_logout():
    for k in ['staff_logged_in', 'staff_id', 'staff_name',
              'staff_role', 'staff_permissions']:
        session.pop(k, None)
    return redirect(url_for('home'))

# ── AUTH — SIGNUP ────────────────────────────────────────────
@app.route('/signup', methods=['GET', 'POST'])
def signup():
    if request.method == 'POST':
        name     = request.form.get('name', '').strip()
        email    = request.form.get('email', '').strip().lower()
        phone    = request.form.get('phone', '').strip()
        password = request.form.get('password', '')
        confirm  = request.form.get('confirm_password', '')
        if not name or not email or not password:
            flash('Please fill in all required fields.')
            return redirect(url_for('signup'))
        if password != confirm:
            flash('Passwords do not match.')
            return redirect(url_for('signup'))
        if len(password) < 6:
            flash('Password must be at least 6 characters.')
            return redirect(url_for('signup'))
        db = get_db()
        existing = db.execute('SELECT id FROM users WHERE email=?', (email,)).fetchone()
        if existing:
            db.close()
            flash('An account with this email already exists. Please login.')
            return redirect(url_for('login'))
        db.execute('INSERT INTO users (name, email, phone, password, auth_provider) VALUES (?,?,?,?,?)',
                   (name, email, phone, hash_password(password), 'email'))
        db.commit(); db.close()
        flash('Account created successfully! Please login.')
        return redirect(url_for('login'))
    return render_template('signup.html')

# ── GOOGLE OAUTH ROUTES ──────────────────────────────────────
@app.route('/auth/google')
def google_auth():
    if not google:
        flash('Google sign-in is not configured on this server.')
        return redirect(url_for('login'))
    # Make sure this redirect URI is added in your Google Cloud Console:
    # http://localhost:5000/auth/google/callback  (for local dev)
    # https://yourdomain.com/auth/google/callback (for production)
    redirect_uri = url_for('google_callback', _external=True)
    return google.authorize_redirect(redirect_uri)

@app.route('/auth/google/callback')
def google_callback():
    if not google:
        flash('Google sign-in is not configured on this server.')
        return redirect(url_for('login'))
    try:
        token = google.authorize_access_token()
        user_info = token.get('userinfo')
        if not user_info:
            flash('Google sign-in failed. Could not retrieve user info.')
            return redirect(url_for('login'))

        google_id = user_info.get('sub')
        email     = user_info.get('email', '').lower()
        name      = user_info.get('name', '')
        avatar    = user_info.get('picture', '')

        db = get_db()

        # Check if user already exists by google_id or email
        user = db.execute(
            'SELECT * FROM users WHERE google_id=? OR email=?', (google_id, email)
        ).fetchone()

        if user:
            # Update google_id and avatar in case they signed up via email before
            db.execute(
                'UPDATE users SET google_id=?, avatar=?, auth_provider=? WHERE id=?',
                (google_id, avatar, 'google', user['id'])
            )
            db.commit()
            user_id   = user['id']
            user_name = user['name']
        else:
            # New user — create account automatically
            cur = db.execute(
                'INSERT INTO users (name, email, google_id, avatar, auth_provider, password) VALUES (?,?,?,?,?,?) RETURNING id',
                (name, email, google_id, avatar, 'google', None)
            )
            user_id   = cur.lastrowid
            db.commit()
            user_name = name

        db.close()

        session['user_logged_in'] = True
        session['user_id']        = user_id
        session['user_name']      = user_name
        session['user_email']     = email
        flash(f"Welcome, {user_name}! You're signed in with Google.")
        return redirect(url_for('home'))

    except Exception as e:
        flash(f'Google sign-in error: {str(e)}')
        return redirect(url_for('login'))

# ── STAFF ROUTES ─────────────────────────────────────────────
@app.route('/staff')
@staff_required
def staff_dashboard():
    perms = session.get('staff_permissions', [])
    db = get_db()
    stats = {}
    if 'orders' in perms or session.get('admin_logged_in'):
        stats['orders'] = db.execute('SELECT COUNT(*) as c FROM orders').fetchone()['c']
        stats['pending_orders'] = db.execute("SELECT COUNT(*) as c FROM orders WHERE status='pending'").fetchone()['c']
    if 'bookings' in perms or session.get('admin_logged_in'):
        stats['bookings'] = db.execute('SELECT COUNT(*) as c FROM bookings').fetchone()['c']
        stats['pending_bookings'] = db.execute("SELECT COUNT(*) as c FROM bookings WHERE status='pending'").fetchone()['c']
    if 'messages' in perms or session.get('admin_logged_in'):
        stats['new_messages'] = db.execute("SELECT COUNT(*) as c FROM contacts WHERE status='new'").fetchone()['c']
    if 'billing' in perms or session.get('admin_logged_in'):
        stats['bills_today'] = db.execute("SELECT COUNT(*) as c FROM bills WHERE created_at::date = CURRENT_DATE").fetchone()['c']
        stats['revenue_today'] = db.execute("SELECT COALESCE(SUM(total),0) as r FROM bills WHERE created_at::date = CURRENT_DATE").fetchone()['r']
    recent_orders = []
    recent_bookings = []
    if 'orders' in perms or session.get('admin_logged_in'):
        recent_orders = db.execute('SELECT * FROM orders ORDER BY created_at DESC LIMIT 5').fetchall()
    if 'bookings' in perms or session.get('admin_logged_in'):
        recent_bookings = db.execute('SELECT * FROM bookings ORDER BY created_at DESC LIMIT 5').fetchall()
    db.close()
    return render_template('staff_dashboard.html', stats=stats, perms=perms,
                           recent_orders=recent_orders, recent_bookings=recent_bookings)

@app.route('/staff/orders')
@staff_required
def staff_orders():
    db = get_db()
    orders = db.execute('SELECT * FROM orders ORDER BY created_at DESC').fetchall()
    orders_with_items = []
    for o in orders:
        d = dict(o)
        d['items_parsed'] = json.loads(o['items'])
        orders_with_items.append(d)
    db.close()
    return render_template('staff_orders.html', orders=orders_with_items)

@app.route('/staff/bookings')
@staff_required
def staff_bookings():
    db = get_db()
    bookings = db.execute('SELECT * FROM bookings ORDER BY created_at DESC').fetchall()
    db.close()
    return render_template('staff_bookings.html', bookings=bookings)

@app.route('/staff/messages')
@staff_required
def staff_messages():
    db = get_db()
    messages = db.execute('SELECT * FROM contacts ORDER BY created_at DESC').fetchall()
    db.execute("UPDATE contacts SET status='read' WHERE status='new'")
    db.commit(); db.close()
    return render_template('staff_messages.html', messages=messages)

@app.route('/staff/billing')
@staff_required
def staff_billing():
    db = get_db()
    bill_items = db.execute('SELECT * FROM billing_items WHERE is_active=1 ORDER BY category, sort_order').fetchall()
    bills_today = db.execute(
        "SELECT * FROM bills WHERE created_at::date = CURRENT_DATE ORDER BY created_at DESC"
    ).fetchall()
    # Rows are plain dicts here (via Postgres), so `row.items` in a template
    # would resolve to the dict.items() method rather than the 'items'
    # column. Pre-compute a count under a non-colliding key instead.
    bills_today = [dict(b, item_count=len(json.loads(b['items']))) for b in bills_today]
    categories = {}
    for item in bill_items:
        cat = item['category']
        if cat not in categories:
            categories[cat] = []
        categories[cat].append(dict(item))
    db.close()
    return render_template('staff_billing.html', categories=categories, bills_today=bills_today)

@app.route('/staff/billing/create', methods=['POST'])
@staff_required
def create_bill():
    customer_name  = request.form.get('customer_name', '').strip()
    customer_phone = request.form.get('customer_phone', '').strip()
    customer_email = request.form.get('customer_email', '').strip()
    items_json     = request.form.get('items_json', '[]')
    discount       = float(request.form.get('discount', 0) or 0)
    payment_method = request.form.get('payment_method', 'cash')
    notes          = request.form.get('notes', '').strip()

    try:
        items = json.loads(items_json)
    except:
        items = []

    if not customer_name or not items:
        flash('Customer name and at least one item are required.')
        return redirect(url_for('staff_billing'))

    subtotal = sum(i['qty'] * i['price'] for i in items)
    total    = max(0, subtotal - discount)
    bill_num = gen_bill_number()
    staff_id = session.get('staff_id') or session.get('admin_username', 'admin')

    db = get_db()
    cur = db.execute('''INSERT INTO bills
        (bill_number, customer_name, customer_phone, customer_email, items, subtotal, discount, total, payment_method, notes, created_by)
        VALUES (?,?,?,?,?,?,?,?,?,?,?) RETURNING id''',
        (bill_num, customer_name, customer_phone, customer_email,
         json.dumps(items), subtotal, discount, total, payment_method, notes, str(staff_id)))
    bill_id = cur.lastrowid
    db.commit(); db.close()

    return redirect(url_for('view_bill', bill_id=bill_id))

@app.route('/staff/billing/bill/<int:bill_id>')
@staff_required
def view_bill(bill_id):
    db = get_db()
    bill = db.execute('SELECT * FROM bills WHERE id=?', (bill_id,)).fetchone()
    db.close()
    if not bill:
        flash('Bill not found.')
        return redirect(url_for('staff_billing'))
    bill = dict(bill)
    bill['items_parsed'] = json.loads(bill['items'])
    return render_template('bill_view.html', bill=bill)

@app.route('/staff/billing/history')
@staff_required
def billing_history():
    db = get_db()
    bills = db.execute('SELECT * FROM bills ORDER BY created_at DESC LIMIT 100').fetchall()
    bills = [dict(b, item_count=len(json.loads(b['items']))) for b in bills]
    db.close()
    return render_template('billing_history.html', bills=bills)

@app.route('/staff/billing/bill/<int:bill_id>/pdf')
@staff_required
def download_bill_pdf(bill_id):
    """Generate and return a professional PDF receipt."""
    db = get_db()
    bill = db.execute('SELECT * FROM bills WHERE id=?', (bill_id,)).fetchone()
    db.close()
    if not bill:
        flash('Bill not found.')
        return redirect(url_for('staff_billing'))

    bill = dict(bill)
    bill['items_parsed'] = json.loads(bill['items'])

    # ── Colour palette matching Royal Roz dark theme ──
    GOLD       = colors.HexColor('#C9A84C')
    DARK_BG    = colors.HexColor('#0c0c0e')
    DARK_CARD  = colors.HexColor('#14141a')
    WHITE      = colors.white
    MUTED      = colors.HexColor('#8888aa')
    GREEN      = colors.HexColor('#22c55e')

    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf, pagesize=A4,
        leftMargin=18*mm, rightMargin=18*mm,
        topMargin=14*mm, bottomMargin=14*mm,
    )

    # ── Styles ──
    def sty(name, **kw):
        defaults = dict(fontName='Helvetica', fontSize=10,
                        textColor=WHITE, leading=14)
        defaults.update(kw)
        return ParagraphStyle(name, **defaults)

    s_studio  = sty('studio',  fontSize=22, fontName='Helvetica-Bold',
                    textColor=GOLD, alignment=TA_CENTER, leading=26)
    s_addr    = sty('addr',    fontSize=8,  textColor=MUTED, alignment=TA_CENTER)
    s_receipt = sty('receipt', fontSize=9,  fontName='Helvetica-Bold',
                    textColor=DARK_BG, alignment=TA_CENTER)
    s_label   = sty('label',   fontSize=8,  textColor=MUTED)
    s_value   = sty('value',   fontSize=8,  textColor=WHITE, fontName='Helvetica-Bold', alignment=TA_RIGHT)
    s_item    = sty('item',    fontSize=9,  textColor=WHITE)
    s_item_sub= sty('itemsub', fontSize=7,  textColor=MUTED)
    s_total_l = sty('totl',    fontSize=13, fontName='Helvetica-Bold', textColor=WHITE)
    s_total_r = sty('totr',    fontSize=13, fontName='Helvetica-Bold', textColor=GOLD, alignment=TA_RIGHT)
    s_thanks  = sty('thanks',  fontSize=8,  textColor=MUTED, alignment=TA_CENTER)
    s_brand2  = sty('brand2',  fontSize=10, fontName='Helvetica-Bold',
                    textColor=WHITE, alignment=TA_CENTER)

    W = A4[0] - 36*mm   # usable width

    story = []

    # ── Header block (dark background table) ──
    header_data = [
        [Paragraph('ROYAL ROZ STUDIOS', s_studio)],
        [Paragraph('L.B.S Road, Pileru, Andhra Pradesh  |  +91 90105 09505', s_addr)],
        [Paragraph('RECEIPT', s_receipt)],
    ]
    header_tbl = Table(header_data, colWidths=[W])
    header_tbl.setStyle(TableStyle([
        ('BACKGROUND',  (0,0), (-1,-1), DARK_CARD),
        ('TOPPADDING',  (0,0), (0,0),   14),
        ('BOTTOMPADDING',(0,0),(0,0),   4),
        ('TOPPADDING',  (0,1), (0,1),   2),
        ('BOTTOMPADDING',(0,1),(0,1),   8),
        ('TOPPADDING',  (0,2), (0,2),   0),
        ('BOTTOMPADDING',(0,2),(0,2),   10),
        ('ROWBACKGROUNDS',(0,2),(0,2),  [GOLD]),
        ('LEFTPADDING', (0,2), (0,2),  W//2 - 20),
        ('RIGHTPADDING',(0,2), (0,2),  W//2 - 20),
        ('ROUNDEDCORNERS', [6]),
    ]))
    story.append(header_tbl)
    story.append(Spacer(1, 6))

    # ── Bill meta (2-column grid) ──
    meta_rows = [
        [Paragraph('Bill No', s_label),  Paragraph(bill['bill_number'],         s_value)],
        [Paragraph('Date',    s_label),  Paragraph(bill['created_at'][:16],     s_value)],
        [Paragraph('Customer',s_label),  Paragraph(bill['customer_name'],        s_value)],
    ]
    if bill.get('customer_phone'):
        meta_rows.append([Paragraph('Phone', s_label), Paragraph(bill['customer_phone'], s_value)])
    meta_rows.append([Paragraph('Payment', s_label),
                      Paragraph(bill['payment_method'].title(),
                                sty('pm', fontSize=8, textColor=GOLD,
                                    fontName='Helvetica-Bold', alignment=TA_RIGHT))])

    meta_tbl = Table(meta_rows, colWidths=[W*0.35, W*0.65])
    meta_tbl.setStyle(TableStyle([
        ('BACKGROUND',   (0,0), (-1,-1), DARK_CARD),
        ('LINEBELOW',    (0,0), (-1,-2), 0.3, colors.HexColor('#2a2a3a')),
        ('TOPPADDING',   (0,0), (-1,-1), 5),
        ('BOTTOMPADDING',(0,0), (-1,-1), 5),
        ('LEFTPADDING',  (0,0), (-1,-1), 10),
        ('RIGHTPADDING', (0,0), (-1,-1), 10),
    ]))
    story.append(meta_tbl)
    story.append(Spacer(1, 8))

    # ── Items header ──
    story.append(
        Table([[Paragraph('ITEMS', sty('ih', fontSize=7, textColor=MUTED,
                                       fontName='Helvetica-Bold'))]],
              colWidths=[W],
              style=[('BACKGROUND',(0,0),(-1,-1), DARK_CARD),
                     ('TOPPADDING',(0,0),(-1,-1), 8),
                     ('BOTTOMPADDING',(0,0),(-1,-1), 4),
                     ('LEFTPADDING',(0,0),(-1,-1), 10)])
    )

    # ── Item rows ──
    for item in bill['items_parsed']:
        line_total = item['qty'] * item['price']
        name_para  = Paragraph(item['name'], s_item)
        sub_para   = Paragraph(f"Rs.{item['price']:.0f} x {item['qty']}", s_item_sub)
        price_para = Paragraph(f"Rs.{line_total:,.0f}",
                               sty('ip', fontSize=9, textColor=GOLD,
                                   fontName='Helvetica-Bold', alignment=TA_RIGHT))
        row_tbl = Table(
            [[name_para, price_para],
             [sub_para,  '']],
            colWidths=[W*0.75, W*0.25]
        )
        row_tbl.setStyle(TableStyle([
            ('BACKGROUND',   (0,0), (-1,-1), DARK_CARD),
            ('LINEBELOW',    (0,0), (-1,-1), 0.3, colors.HexColor('#2a2a3a')),
            ('TOPPADDING',   (0,0), (-1,-1), 6),
            ('BOTTOMPADDING',(0,0), (-1,-1), 2),
            ('LEFTPADDING',  (0,0), (-1,-1), 10),
            ('RIGHTPADDING', (0,0), (-1,-1), 10),
            ('VALIGN',       (0,0), (-1,-1), 'MIDDLE'),
        ]))
        story.append(row_tbl)

    story.append(Spacer(1, 4))

    # ── Totals ──
    totals_data = [
        [Paragraph('Subtotal', sty('sl', fontSize=9, textColor=MUTED)),
         Paragraph(f"Rs.{bill['subtotal']:,.0f}",
                   sty('sr', fontSize=9, textColor=MUTED, alignment=TA_RIGHT))],
    ]
    if bill.get('discount') and bill['discount'] > 0:
        totals_data.append([
            Paragraph('Discount', sty('dl', fontSize=9, textColor=GREEN)),
            Paragraph(f"- Rs.{bill['discount']:,.0f}",
                      sty('dr', fontSize=9, textColor=GREEN, alignment=TA_RIGHT)),
        ])
    totals_tbl = Table(totals_data, colWidths=[W*0.6, W*0.4])
    totals_tbl.setStyle(TableStyle([
        ('BACKGROUND',   (0,0), (-1,-1), DARK_CARD),
        ('TOPPADDING',   (0,0), (-1,-1), 5),
        ('BOTTOMPADDING',(0,0), (-1,-1), 5),
        ('LEFTPADDING',  (0,0), (-1,-1), 10),
        ('RIGHTPADDING', (0,0), (-1,-1), 10),
    ]))
    story.append(totals_tbl)

    # Grand total row
    grand_tbl = Table(
        [[Paragraph('Total', s_total_l),
          Paragraph(f"Rs.{bill['total']:,.0f}", s_total_r)]],
        colWidths=[W*0.6, W*0.4]
    )
    grand_tbl.setStyle(TableStyle([
        ('BACKGROUND',   (0,0), (-1,-1), DARK_CARD),
        ('LINEABOVE',    (0,0), (-1,-1), 1.5, GOLD),
        ('TOPPADDING',   (0,0), (-1,-1), 10),
        ('BOTTOMPADDING',(0,0), (-1,-1), 10),
        ('LEFTPADDING',  (0,0), (-1,-1), 10),
        ('RIGHTPADDING', (0,0), (-1,-1), 10),
    ]))
    story.append(grand_tbl)

    if bill.get('notes'):
        story.append(Spacer(1, 6))
        note_tbl = Table(
            [[Paragraph(f"Note: {bill['notes']}",
                        sty('note', fontSize=8, textColor=MUTED))]],
            colWidths=[W]
        )
        note_tbl.setStyle(TableStyle([
            ('BACKGROUND',   (0,0), (-1,-1), DARK_BG),
            ('TOPPADDING',   (0,0), (-1,-1), 8),
            ('BOTTOMPADDING',(0,0), (-1,-1), 8),
            ('LEFTPADDING',  (0,0), (-1,-1), 10),
            ('RIGHTPADDING', (0,0), (-1,-1), 10),
        ]))
        story.append(note_tbl)

    # ── Footer ──
    story.append(Spacer(1, 10))
    footer_data = [
        [Paragraph('Thank you for choosing', s_thanks)],
        [Paragraph('Royal Roz Studios', s_brand2)],
        [Paragraph('info@royalroz.com  |  +91 90105 09505', s_thanks)],
    ]
    footer_tbl = Table(footer_data, colWidths=[W])
    footer_tbl.setStyle(TableStyle([
        ('BACKGROUND',   (0,0), (-1,-1), DARK_CARD),
        ('LINEABOVE',    (0,0), (-1,-1), 0.5, colors.HexColor('#2a2a3a')),
        ('TOPPADDING',   (0,0), (-1,-1), 8),
        ('BOTTOMPADDING',(0,0), (-1,-1), 8),
    ]))
    story.append(footer_tbl)

    # ── Build ──
    doc.build(story)
    buf.seek(0)
    filename = f"RoyalRoz_{bill['bill_number']}.pdf"
    return send_file(buf, mimetype='application/pdf',
                     as_attachment=True, download_name=filename)


@app.route('/staff/billing/bill/<int:bill_id>/whatsapp')
@staff_required
def whatsapp_bill(bill_id):
    """Open WhatsApp with a pre-filled text message for the bill."""
    db = get_db()
    bill = db.execute('SELECT * FROM bills WHERE id=?', (bill_id,)).fetchone()
    db.close()
    if not bill:
        return jsonify({'error': 'Bill not found'})
    bill = dict(bill)
    bill['items_parsed'] = json.loads(bill['items'])

    lines = [
        "*Royal Roz Studios — Bill Receipt* 📸",
        f"Bill No: {bill['bill_number']}",
        f"Date: {bill['created_at'][:10]}",
        f"Customer: {bill['customer_name']}",
        "",
        "*Items:*",
    ]
    for item in bill['items_parsed']:
        lines.append(f"  {item['name']} x{item['qty']} = Rs.{item['qty']*item['price']:.0f}")
    lines += ["", f"Subtotal: Rs.{bill['subtotal']:.0f}"]
    if bill.get('discount') and bill['discount']:
        lines.append(f"Discount: -Rs.{bill['discount']:.0f}")
    lines += [
        f"*Total: Rs.{bill['total']:.0f}*",
        f"Payment: {bill['payment_method'].title()}",
        "",
        "_For a detailed PDF receipt, ask our staff._",
        "",
        "Thank you for visiting Royal Roz Studios!",
        "L.B.S Road, Pileru, AP | +91 90105 09505",
    ]

    import urllib.parse
    msg = '\n'.join(lines)
    phone = bill.get('customer_phone', '').replace('+', '').replace(' ', '').replace('-', '')
    if phone and not phone.startswith('91'):
        phone = '91' + phone
    wa_url = (f"https://wa.me/{phone}?text={urllib.parse.quote(msg)}"
              if phone else
              f"https://api.whatsapp.com/send?text={urllib.parse.quote(msg)}")
    return redirect(wa_url)

# ── ADMIN ROUTES ─────────────────────────────────────────────
@app.route('/admin')
@login_required
def admin():
    db = get_db()
    stats = {
        'messages':         db.execute('SELECT COUNT(*) as c FROM contacts').fetchone()['c'],
        'new_messages':     db.execute("SELECT COUNT(*) as c FROM contacts WHERE status='new'").fetchone()['c'],
        'bookings':         db.execute('SELECT COUNT(*) as c FROM bookings').fetchone()['c'],
        'pending_bookings': db.execute("SELECT COUNT(*) as c FROM bookings WHERE status='pending'").fetchone()['c'],
        'orders':           db.execute('SELECT COUNT(*) as c FROM orders').fetchone()['c'],
        'pending_orders':   db.execute("SELECT COUNT(*) as c FROM orders WHERE status='pending'").fetchone()['c'],
        'revenue':          db.execute("SELECT COALESCE(SUM(total),0) as r FROM orders WHERE status!='cancelled'").fetchone()['r'],
        'users':            db.execute('SELECT COUNT(*) as c FROM users').fetchone()['c'],
        'staff':            db.execute('SELECT COUNT(*) as c FROM staff').fetchone()['c'],
        'bills_revenue':    db.execute("SELECT COALESCE(SUM(total),0) as r FROM bills WHERE status='paid'").fetchone()['r'],
    }
    recent_bookings = db.execute('SELECT * FROM bookings ORDER BY created_at DESC LIMIT 5').fetchall()
    recent_orders   = db.execute('SELECT * FROM orders ORDER BY created_at DESC LIMIT 5').fetchall()
    db.close()
    return render_template('admin.html', stats=stats,
                           recent_bookings=recent_bookings, recent_orders=recent_orders)

@app.route('/admin/messages')
@login_required
def admin_messages():
    db = get_db()
    messages = db.execute('SELECT * FROM contacts ORDER BY created_at DESC').fetchall()
    db.execute("UPDATE contacts SET status='read' WHERE status='new'")
    db.commit(); db.close()
    return render_template('admin_messages.html', messages=messages)

@app.route('/admin/bookings')
@login_required
def admin_bookings():
    db = get_db()
    bookings = db.execute('SELECT * FROM bookings ORDER BY created_at DESC').fetchall()
    db.close()
    return render_template('admin_bookings.html', bookings=bookings)

@app.route('/admin/bookings/<int:bid>/status', methods=['POST'])
@login_required
def booking_status(bid):
    status = request.form.get('status')
    db = get_db()
    db.execute('UPDATE bookings SET status=? WHERE id=?', (status, bid))
    db.commit(); db.close()
    return redirect(url_for('admin_bookings'))

@app.route('/admin/orders')
@login_required
def admin_orders():
    db = get_db()
    orders = db.execute('SELECT * FROM orders ORDER BY created_at DESC').fetchall()
    orders_with_items = []
    for o in orders:
        d = dict(o); d['items_parsed'] = json.loads(o['items'])
        orders_with_items.append(d)
    db.close()
    return render_template('admin_orders.html', orders=orders_with_items)

@app.route('/admin/orders/<int:oid>/status', methods=['POST'])
@login_required
def order_status(oid):
    status = request.form.get('status')
    db = get_db()
    db.execute('UPDATE orders SET status=? WHERE id=?', (status, oid))
    db.commit(); db.close()
    return redirect(url_for('admin_orders'))

@app.route('/admin/gallery')
@login_required
def admin_gallery():
    db = get_db()
    photos = db.execute('SELECT * FROM gallery ORDER BY sort_order').fetchall()
    db.close()
    return render_template('admin_gallery.html', photos=photos)

@app.route('/admin/gallery/add', methods=['POST'])
@login_required
def gallery_add():
    title     = request.form.get('title', '')
    category  = request.form.get('category', 'general')
    image_url = request.form.get('image_url', '')
    featured  = 1 if request.form.get('featured') else 0
    if image_url:
        db = get_db()
        db.execute('INSERT INTO gallery (title,category,image_url,featured) VALUES (?,?,?,?)',
                   (title, category, image_url, featured))
        db.commit(); db.close()
    return redirect(url_for('admin_gallery'))

@app.route('/admin/gallery/delete/<int:gid>')
@login_required
def gallery_delete(gid):
    db = get_db()
    db.execute('DELETE FROM gallery WHERE id=?', (gid,))
    db.commit(); db.close()
    return redirect(url_for('admin_gallery'))

# ── ADMIN USER MANAGEMENT ─────────────────────────────────────
@app.route('/admin/users')
@login_required
def admin_users():
    db = get_db()
    users = db.execute('SELECT * FROM users ORDER BY created_at DESC').fetchall()
    db.close()
    return render_template('admin_users.html', users=users)

@app.route('/admin/users/<int:uid>/toggle', methods=['POST'])
@login_required
def toggle_user(uid):
    db = get_db()
    user = db.execute('SELECT is_active FROM users WHERE id=?', (uid,)).fetchone()
    if user:
        db.execute('UPDATE users SET is_active=? WHERE id=?', (0 if user['is_active'] else 1, uid))
        db.commit()
    db.close()
    return redirect(url_for('admin_users'))

@app.route('/admin/users/<int:uid>/delete', methods=['POST'])
@login_required
def delete_user(uid):
    db = get_db()
    db.execute('DELETE FROM users WHERE id=?', (uid,))
    db.commit(); db.close()
    flash('User deleted.')
    return redirect(url_for('admin_users'))

# ── ADMIN STAFF MANAGEMENT ─────────────────────────────────────
@app.route('/admin/staff')
@login_required
def admin_staff():
    db = get_db()
    staff_list = db.execute('SELECT * FROM staff ORDER BY created_at DESC').fetchall()
    db.close()
    return render_template('admin_staff.html', staff_list=staff_list)

@app.route('/admin/staff/add', methods=['POST'])
@login_required
def add_staff():
    name        = request.form.get('name', '').strip()
    email       = request.form.get('email', '').strip().lower()
    phone       = request.form.get('phone', '').strip()
    password    = request.form.get('password', '')
    role        = request.form.get('role', 'staff')
    permissions = ','.join(request.form.getlist('permissions'))
    if not name or not email or not password:
        flash('Name, email and password are required.')
        return redirect(url_for('admin_staff'))
    db = get_db()
    try:
        db.execute('INSERT INTO staff (name,email,phone,password,role,permissions) VALUES (?,?,?,?,?,?)',
                   (name, email, phone, hash_password(password), role, permissions))
        db.commit()
        flash('Staff member added successfully.')
    except Exception as e:
        flash('Email already exists.')
    db.close()
    return redirect(url_for('admin_staff'))

@app.route('/admin/staff/<int:sid>/edit', methods=['POST'])
@login_required
def edit_staff(sid):
    name        = request.form.get('name', '').strip()
    phone       = request.form.get('phone', '').strip()
    role        = request.form.get('role', 'staff')
    permissions = ','.join(request.form.getlist('permissions'))
    password    = request.form.get('password', '').strip()
    db = get_db()
    if password:
        db.execute('UPDATE staff SET name=?,phone=?,role=?,permissions=?,password=? WHERE id=?',
                   (name, phone, role, permissions, hash_password(password), sid))
    else:
        db.execute('UPDATE staff SET name=?,phone=?,role=?,permissions=? WHERE id=?',
                   (name, phone, role, permissions, sid))
    db.commit(); db.close()
    flash('Staff updated.')
    return redirect(url_for('admin_staff'))

@app.route('/admin/staff/<int:sid>/toggle', methods=['POST'])
@login_required
def toggle_staff(sid):
    db = get_db()
    s = db.execute('SELECT is_active FROM staff WHERE id=?', (sid,)).fetchone()
    if s:
        db.execute('UPDATE staff SET is_active=? WHERE id=?', (0 if s['is_active'] else 1, sid))
        db.commit()
    db.close()
    return redirect(url_for('admin_staff'))

@app.route('/admin/staff/<int:sid>/delete', methods=['POST'])
@login_required
def delete_staff(sid):
    db = get_db()
    db.execute('DELETE FROM staff WHERE id=?', (sid,))
    db.commit(); db.close()
    flash('Staff deleted.')
    return redirect(url_for('admin_staff'))

# ── ADMIN BILLING ITEMS MANAGEMENT ───────────────────────────
@app.route('/admin/billing-items')
@login_required
def admin_billing_items():
    db = get_db()
    items = db.execute('SELECT * FROM billing_items ORDER BY category, sort_order').fetchall()
    db.close()
    return render_template('admin_billing_items.html', items=items)

@app.route('/admin/billing-items/add', methods=['POST'])
@login_required
def add_billing_item():
    data = {k: request.form.get(k, '').strip() for k in ['name','category','price','unit','description']}
    if data['name'] and data['price']:
        db = get_db()
        db.execute('INSERT INTO billing_items (name,category,price,unit,description) VALUES (?,?,?,?,?)',
                   (data['name'], data['category'], float(data['price']), data['unit'], data['description']))
        db.commit(); db.close()
        flash('Item added.')
    return redirect(url_for('admin_billing_items'))

@app.route('/admin/billing-items/<int:iid>/edit', methods=['POST'])
@login_required
def edit_billing_item(iid):
    data = {k: request.form.get(k, '').strip() for k in ['name','category','price','unit','description']}
    db = get_db()
    db.execute('UPDATE billing_items SET name=?,category=?,price=?,unit=?,description=? WHERE id=?',
               (data['name'], data['category'], float(data['price']), data['unit'], data['description'], iid))
    db.commit(); db.close()
    flash('Item updated.')
    return redirect(url_for('admin_billing_items'))

@app.route('/admin/billing-items/<int:iid>/toggle', methods=['POST'])
@login_required
def toggle_billing_item(iid):
    db = get_db()
    item = db.execute('SELECT is_active FROM billing_items WHERE id=?', (iid,)).fetchone()
    if item:
        db.execute('UPDATE billing_items SET is_active=? WHERE id=?', (0 if item['is_active'] else 1, iid))
        db.commit()
    db.close()
    return redirect(url_for('admin_billing_items'))

@app.route('/admin/billing-items/<int:iid>/delete', methods=['POST'])
@login_required
def delete_billing_item(iid):
    db = get_db()
    db.execute('DELETE FROM billing_items WHERE id=?', (iid,))
    db.commit(); db.close()
    flash('Item deleted.')
    return redirect(url_for('admin_billing_items'))

@app.route('/admin/bills')
@login_required
def admin_bills():
    db = get_db()
    bills = db.execute('SELECT * FROM bills ORDER BY created_at DESC').fetchall()
    total_revenue = db.execute("SELECT COALESCE(SUM(total),0) as r FROM bills WHERE status='paid'").fetchone()['r']
    db.close()
    return render_template('admin_bills.html', bills=bills, total_revenue=total_revenue)

# ── API ENDPOINTS ─────────────────────────────────────────────
@app.route('/api/billing-items')
@staff_required
def api_billing_items():
    db = get_db()
    items = db.execute('SELECT * FROM billing_items WHERE is_active=1 ORDER BY category, sort_order').fetchall()
    db.close()
    return jsonify([dict(i) for i in items])

@app.route('/api/cart/count')
def api_cart_count():
    return jsonify({'count': sum(get_cart().values())})

# ── CONTEXT PROCESSOR ────────────────────────────────────────
@app.context_processor
def inject_globals():
    return {
        'cart_count':      sum(get_cart().values()),
        'user_logged_in':  session.get('user_logged_in', False),
        'user_name':       session.get('user_name', ''),
        'staff_logged_in': session.get('staff_logged_in', False),
        'staff_name':      session.get('staff_name', ''),
        'admin_logged_in': session.get('admin_logged_in', False),
    }

if __name__ == '__main__':
    debug_mode = os.environ.get('FLASK_DEBUG', '0') == '1'
    port = int(os.environ.get('PORT', 5000))
    app.run(host='0.0.0.0', port=port, debug=debug_mode)