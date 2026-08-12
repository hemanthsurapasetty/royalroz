/* ── NAVBAR SCROLL ─── */
const navbar = document.getElementById('navbar');
window.addEventListener('scroll', () => {
  if (!navbar) return;
  navbar.classList.toggle('scrolled', window.scrollY > 40);
});

/* ── MOBILE NAV ─── */
function toggleMenu() {
  document.querySelector('.mobile-nav')?.classList.toggle('open');
}

// Keep the menu open for interactions inside it, but dismiss it when the user
// taps anywhere else on the current page. The toggle is excluded so its normal
// open/close behavior remains unchanged.
document.addEventListener('click', event => {
  const menu = document.querySelector('.mobile-nav');
  const toggle = document.querySelector('.nav-toggle');
  if (!menu?.classList.contains('open') || menu.contains(event.target) || toggle?.contains(event.target)) return;
  menu.classList.remove('open');
});

/* ── HERO SLIDER ─── */
(function() {
  const slides = document.querySelectorAll('.hero-slide');
  const dots   = document.querySelectorAll('.hero-dot');
  if (!slides.length) return;
  let cur = 0;

  function go(n) {
    slides[cur].classList.remove('active');
    dots[cur]?.classList.remove('active');
    cur = (n + slides.length) % slides.length;
    slides[cur].classList.add('active');
    dots[cur]?.classList.add('active');
  }

  // expose for dot buttons
  window.goSlide = go;

  slides[0].classList.add('active');
  dots[0]?.classList.add('active');
  setInterval(() => go(cur + 1), 5000);
})();

/* ── TESTIMONIAL SLIDER ─── */
(function() {
  const track = document.querySelector('.testi-track');
  const cards = document.querySelectorAll('.testi-card');
  if (!track || !cards.length) return;
  let idx = 0;
  setInterval(() => {
    const vis = window.innerWidth >= 768 ? 2 : 1;
    idx = (idx + 1) > cards.length - vis ? 0 : idx + 1;
    track.style.transform = `translateX(-${(100 / vis) * idx}%)`;
  }, 4000);
})();

/* ── TEAM SWIPE (mobile) ─── */
(function() {
  const row = document.querySelector('.team-grid');
  if (!row) return;
  let i = 0;
  setInterval(() => {
    if (window.innerWidth > 768) return;
    const cards = row.querySelectorAll('.team-card');
    i = (i + 1) % cards.length;
    row.scrollTo({ left: i * row.offsetWidth, behavior: 'smooth' });
  }, 3000);
})();

/* ── FLASH MSG ─── */
(function() {
  const flash = document.getElementById('flash-msg');
  if (!flash) return;
  setTimeout(() => flash.classList.add('show'), 100);
  setTimeout(() => { flash.classList.remove('show'); setTimeout(() => flash.remove(), 400); }, 4000);
})();

/* ── CONTACT VALIDATE ─── */
function validateForm() {
  const n = document.querySelector('[name="name"]')?.value.trim();
  const e = document.querySelector('[name="email"]')?.value.trim();
  const m = document.querySelector('[name="message"]')?.value.trim();
  const popup = document.getElementById('popup');

  function showPopup(msg, type) {
    if (!popup) return;
    popup.textContent = msg;
    popup.className = 'popup show ' + type;
    setTimeout(() => popup.classList.remove('show'), 3500);
  }

  if (!n || !e || !m) { showPopup('Please fill in all required fields.', 'error'); return false; }
  if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(e)) { showPopup('Please enter a valid email address.', 'error'); return false; }
  return true;
}

/* ── SCROLL REVEAL ─── */
(function() {
  if (!window.IntersectionObserver) return;
  const els = document.querySelectorAll('.photo-card, .product-item, .pkg-card, .admin-card, .testi-inner, .stat');
  const obs = new IntersectionObserver(entries => {
    entries.forEach(e => {
      if (e.isIntersecting) {
        e.target.style.opacity = '1';
        e.target.style.transform = '';
        obs.unobserve(e.target);
      }
    });
  }, { threshold: 0.1 });
  els.forEach(el => {
    el.style.opacity = '0';
    el.style.transform = 'translateY(18px)';
    el.style.transition = 'opacity .55s ease, transform .55s ease';
    obs.observe(el);
  });
})();

/* ── CART QTY INLINE ─── */
function changeQty(delta) {
  const inp = document.getElementById('qty');
  if (!inp) return;
  let v = parseInt(inp.value) + delta;
  inp.value = Math.max(1, Math.min(10, v));
}

/* ── PAYMENT OPTION TOGGLE ─── */
function setPayment(el) {
  document.querySelectorAll('.payment-option').forEach(o => o.classList.remove('active'));
  el.closest('.payment-option').classList.add('active');
}
