(function () {
  'use strict';

  // 1. Hydrate authentic iOS status bars & Telegram iOS bottom composer bars
  var STATUS_ICONS =
    '<svg width="16" height="11" viewBox="0 0 16 11" fill="currentColor" aria-hidden="true">' +
      '<rect x="0.5" y="7" width="2.6" height="3.5" rx="0.8"/>' +
      '<rect x="4.5" y="5" width="2.6" height="5.5" rx="0.8"/>' +
      '<rect x="8.5" y="2.8" width="2.6" height="7.7" rx="0.8"/>' +
      '<rect x="12.5" y="0.6" width="2.6" height="9.9" rx="0.8"/>' +
    '</svg>' +
    '<svg width="15" height="11" viewBox="0 0 16 12" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" aria-hidden="true">' +
      '<path d="M1.5 4.2C5.2 1.1 10.8 1.1 14.5 4.2"/>' +
      '<path d="M4 6.9C6.3 5 9.7 5 12 6.9"/>' +
      '<circle cx="8" cy="10" r="1.15" fill="currentColor" stroke="none"/>' +
    '</svg>' +
    '<svg width="24" height="12" viewBox="0 0 25 12" fill="none" aria-hidden="true">' +
      '<rect x="0.75" y="0.75" width="20.5" height="10.5" rx="3" stroke="currentColor" stroke-opacity="0.4" stroke-width="1.2"/>' +
      '<rect x="2.4" y="2.4" width="15.8" height="7.2" rx="1.6" fill="currentColor"/>' +
      '<path d="M22.6 4.2v3.6c.8-.35 1.3-1 1.3-1.8s-.5-1.45-1.3-1.8z" fill="currentColor" fill-opacity="0.45"/>' +
    '</svg>';

  document.querySelectorAll('.ios-status').forEach(function (el) {
    el.innerHTML =
      '<span>9:41</span>' +
      '<div class="ios-island"><span class="ios-lens"></span></div>' +
      '<span class="ios-icons">' + STATUS_ICONS + '</span>';
  });

  document.querySelectorAll('.tgi-composer').forEach(function (el) {
    el.innerHTML =
      '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21.44 11.05l-9.19 9.19a6 6 0 0 1-8.49-8.49l9.19-9.19a4 4 0 0 1 5.66 5.66l-9.2 9.19a2 2 0 0 1-2.83-2.83l8.49-8.48"/></svg>' +
      '<div class="tgi-input"><span>消息</span><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M8.5 14.5c1 1.5 2.2 2 3.5 2s2.5-.5 3.5-2"/><circle cx="9" cy="10" r="1" fill="currentColor"/><circle cx="15" cy="10" r="1" fill="currentColor"/></svg></div>' +
      '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="9" y="3" width="6" height="11" rx="3"/><path d="M5 10.5v.5a7 7 0 0 0 14 0v-.5M12 18v3"/></svg>';
  });

  // 2. Mobile Navigation Drawer
  var menuBtn = document.getElementById('menuBtn');
  var drawer = document.getElementById('mobileDrawer');
  if (menuBtn && drawer) {
    menuBtn.addEventListener('click', function () {
      var open = drawer.classList.toggle('open');
      menuBtn.setAttribute('aria-expanded', open ? 'true' : 'false');
    });
    drawer.querySelectorAll('a').forEach(function (link) {
      link.addEventListener('click', function () {
        drawer.classList.remove('open');
        menuBtn.setAttribute('aria-expanded', 'false');
      });
    });
  }

  // 3. Hero View Switcher (Mobile Real-View vs Desktop Split-View)
  document.querySelectorAll('[data-hero-tab]').forEach(function (btn) {
    btn.addEventListener('click', function () {
      var target = btn.getAttribute('data-hero-tab');
      document.querySelectorAll('[data-hero-tab]').forEach(function (b) {
        var active = b === btn;
        b.classList.toggle('active', active);
        b.setAttribute('aria-selected', active ? 'true' : 'false');
      });
      document.querySelectorAll('[data-hero-view]').forEach(function (panel) {
        panel.hidden = panel.getAttribute('data-hero-view') !== target;
      });
    });
  });

  // 4. Bot Commands Cheatsheet Tabs (Chat Commands vs Private Bot Commands)
  document.querySelectorAll('[data-cmd-tab]').forEach(function (btn) {
    btn.addEventListener('click', function () {
      var target = btn.getAttribute('data-cmd-tab');
      document.querySelectorAll('[data-cmd-tab]').forEach(function (b) {
        var active = b === btn;
        b.classList.toggle('active', active);
        b.setAttribute('aria-selected', active ? 'true' : 'false');
      });
      document.querySelectorAll('[data-cmd-panel]').forEach(function (panel) {
        panel.hidden = panel.getAttribute('data-cmd-panel') !== target;
      });
    });
  });

  // 5. One-click Copy Buttons
  function copyText(text) {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      return navigator.clipboard.writeText(text);
    }
    return new Promise(function (resolve) {
      var ta = document.createElement('textarea');
      ta.value = text;
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      document.body.appendChild(ta);
      ta.select();
      try { document.execCommand('copy'); } catch (e) {}
      document.body.removeChild(ta);
      resolve();
    });
  }

  document.querySelectorAll('[data-copy]').forEach(function (btn) {
    btn.addEventListener('click', function () {
      var text = btn.getAttribute('data-copy') || '';
      var orig = btn.textContent;
      copyText(text).then(function () {
        btn.classList.add('copied');
        btn.textContent = '已复制';
        setTimeout(function () {
          btn.classList.remove('copied');
          btn.textContent = orig;
        }, 1800);
      });
    });
  });

  // 6. Image Lightbox for real Pillow PNG cards
  var lb = document.getElementById('lightbox');
  var lbImg = document.getElementById('lightboxImg');
  var lbCap = document.getElementById('lightboxCap');
  var lbClose = document.getElementById('lightboxClose');

  function closeLightbox() {
    if (!lb) return;
    lb.classList.remove('open');
    lb.setAttribute('aria-hidden', 'true');
  }

  if (lb && lbImg && lbCap) {
    document.querySelectorAll('img[data-zoom]').forEach(function (img) {
      img.addEventListener('click', function () {
        lbImg.src = img.src;
        lbImg.alt = img.alt || '';
        lbCap.textContent = img.getAttribute('data-zoom') || img.alt || '';
        lb.classList.add('open');
        lb.setAttribute('aria-hidden', 'false');
      });
    });
    if (lbClose) lbClose.addEventListener('click', closeLightbox);
    lb.addEventListener('click', function (e) {
      if (e.target === lb) closeLightbox();
    });
    document.addEventListener('keydown', function (e) {
      if (e.key === 'Escape') closeLightbox();
    });
  }

  // 7. Highlight active navigation anchor on scroll
  var navAnchors = Array.prototype.slice.call(document.querySelectorAll('.nav-links a[href^="#"]'));
  var sections = navAnchors
    .map(function (a) { return document.querySelector(a.getAttribute('href')); })
    .filter(Boolean);

  if ('IntersectionObserver' in window && sections.length) {
    var io = new IntersectionObserver(function (entries) {
      entries.forEach(function (entry) {
        if (!entry.isIntersecting) return;
        var id = '#' + entry.target.id;
        navAnchors.forEach(function (a) {
          a.classList.toggle('active', a.getAttribute('href') === id);
        });
      });
    }, { rootMargin: '-25% 0px -65% 0px' });

    sections.forEach(function (sec) { io.observe(sec); });
  }
})();
