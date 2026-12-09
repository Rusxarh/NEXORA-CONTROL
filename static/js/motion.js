/*
 * motion.js — animaciones de NEXORA CONTROL (usa GSAP, servido desde
 * /static/js/vendor/gsap.min.js; sin CDN).
 *
 * Slide pill tipo "gota": UNA píldora del tamaño completo del contenedor,
 * recortada con clip-path: inset(... round 14px). Al moverse, el borde
 * delantero llega primero (0,36 s, power3.out) y el trasero lo sigue más
 * lento (0,55 s, power3.inOut).
 *   - Menú lateral (eje y): al tocar un ítem empieza la gota; la página
 *     nueva la repite desde el ítem anterior (se guarda en sessionStorage).
 *   - Selectores segmentados [data-segmented] (eje x): Consulta
 *     "RGM / Judicial / RGM + Judicial" e Inicio → Actividad.
 * Con prefers-reduced-motion la píldora se coloca sin animar.
 *
 * Además: animaciones de entrada del Inicio (entrada()).
 * Expone window.NxMotion = { placePill, slidePill, segmentado, entrada, refrescar }.
 */
(function () {
  'use strict';

  var gsap = window.gsap || null;
  var STATE = new WeakMap();
  var CLAVE = 'nx-pill-desde';
  var VIGENCIA_MS = 4000;
  var registrados = [];

  function sinMovimiento() {
    return !gsap || (window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);
  }

  function edgesOf(box, el) {
    var W = box.offsetWidth, H = box.offsetHeight;
    return {
      t: el.offsetTop, l: el.offsetLeft,
      r: W - (el.offsetLeft + el.offsetWidth),
      b: H - (el.offsetTop + el.offsetHeight)
    };
  }
  function clip(e) {
    return 'inset(' + e.t + 'px ' + e.r + 'px ' + e.b + 'px ' + e.l + 'px round 14px)';
  }
  function pintar(pill, e) {
    if (gsap) gsap.set(pill, { clipPath: clip(e) });
    else pill.style.clipPath = clip(e);
    pill.style.opacity = '1';
  }

  /** Coloca la píldora sobre `target` sin animar. */
  function placePill(pill, target) {
    var st = edgesOf(pill.parentElement, target);
    if (gsap) gsap.killTweensOf(STATE.get(pill) || {});
    STATE.set(pill, st);
    pintar(pill, st);
  }

  /** Mueve la píldora hasta `target` con el efecto gota (axis 'y' o 'x'). */
  function slidePill(pill, target, axis) {
    axis = axis || 'y';
    if (sinMovimiento()) { placePill(pill, target); return; }
    var to = edgesOf(pill.parentElement, target);
    var st = STATE.get(pill) || { t: to.t, l: to.l, r: to.r, b: to.b };
    STATE.set(pill, st);
    var paint = function () { pintar(pill, st); };
    var ab = axis === 'y' ? ['t', 'b'] : ['l', 'r'];
    var forward = axis === 'y' ? to.t > st.t : to.l > st.l;
    var lead = forward ? ab[1] : ab[0];
    var trail = forward ? ab[0] : ab[1];
    gsap.killTweensOf(st);
    var v1 = {}; v1[lead] = to[lead];
    var v2 = {}; v2[trail] = to[trail];
    gsap.to(st, Object.assign(v1, { duration: 0.36, ease: 'power3.out', onUpdate: paint }));
    gsap.to(st, Object.assign(v2, { duration: 0.55, ease: 'power3.inOut', onUpdate: paint }));
    var cross = axis === 'y' ? ['l', 'r'] : ['t', 'b'];
    var v3 = {}; v3[cross[0]] = to[cross[0]]; v3[cross[1]] = to[cross[1]];
    gsap.to(st, Object.assign(v3, { duration: 0.4, ease: 'power3.out', onUpdate: paint }));
  }

  // ------------------------------------------------------------ menú lateral (y)

  function menu(nav) {
    var pill = nav.querySelector('.nx-pill');
    if (!pill) return;

    function real() { return nav.querySelector('.nx-nav-item[aria-current="page"]'); }
    function marcar(item) {
      nav.querySelectorAll('.nx-nav-item').forEach(function (it) { it.classList.toggle('es-activo', it === item); });
    }
    function refrescar() {
      var a = real();
      marcar(a);
      if (a) placePill(pill, a); else pill.style.opacity = '0';
    }

    var activo = real();
    if (!activo) { pill.style.opacity = '0'; }
    else {
      var desde = null;
      try {
        desde = JSON.parse(sessionStorage.getItem(CLAVE) || 'null');
        sessionStorage.removeItem(CLAVE);
      } catch (e) { desde = null; }
      var previo = desde && Date.now() - desde.ts < VIGENCIA_MS
        ? nav.querySelector('.nx-nav-item[data-nav="' + desde.nav + '"]') : null;
      if (previo && previo !== activo && !sinMovimiento()) {
        placePill(pill, previo);
        slidePill(pill, activo, 'y');
      } else {
        placePill(pill, activo);
      }
    }

    nav.addEventListener('click', function (e) {
      var item = e.target.closest('.nx-nav-item');
      if (!item || e.defaultPrevented || e.button !== 0 || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return;
      var actual = nav.querySelector('.nx-nav-item.es-activo');
      if (!actual || actual === item) return;
      marcar(item);
      slidePill(pill, item, 'y');
      try {
        sessionStorage.setItem(CLAVE, JSON.stringify({ nav: actual.getAttribute('data-nav'), ts: Date.now() }));
      } catch (err) { /* sin sessionStorage: la página nueva coloca la píldora sin animar */ }
    });

    registrados.push(refrescar);
  }

  // ------------------------------------------------------- selectores segmentados (x)

  /**
   * <div data-segmented> <span class="nx-seg-pill"></span> <button data-seg>…</button> … </div>
   * El activo lleva .es-activo (y aria-checked). onCambio(boton) al elegir otro.
   */
  function segmentado(caja, onCambio) {
    var pill = caja.querySelector('.nx-seg-pill');
    var botones = Array.prototype.slice.call(caja.querySelectorAll('[data-seg]'));
    if (!pill || !botones.length) return;
    function activo() { return caja.querySelector('[data-seg].es-activo') || botones[0]; }
    function marcar(b) {
      botones.forEach(function (x) {
        x.classList.toggle('es-activo', x === b);
        if (x.hasAttribute('aria-checked')) x.setAttribute('aria-checked', x === b ? 'true' : 'false');
      });
    }
    marcar(activo());
    placePill(pill, activo());
    botones.forEach(function (b) {
      b.addEventListener('click', function () {
        if (b === activo()) return;
        marcar(b);
        slidePill(pill, b, 'x');
        if (onCambio) onCambio(b);
      });
    });
    registrados.push(function () { placePill(pill, activo()); });
  }

  // ------------------------------------------------------- entrada del Inicio

  /**
   * Tarjetas [data-entrada] con stagger (opacity 0→1, y 12→0, 0,4 s), barras
   * [data-crece] crecen desde 0 (ancho o alto según data-crece="x|y") y
   * números [data-cuenta] cuentan desde 0.
   */
  function entrada(raiz) {
    raiz = raiz || document;
    if (sinMovimiento()) return;
    var tarjetas = raiz.querySelectorAll('[data-entrada]');
    if (tarjetas.length) gsap.from(tarjetas, { opacity: 0, y: 12, duration: 0.4, ease: 'power2.out', stagger: 0.06, clearProps: 'opacity,transform' });
    crecer(raiz);
    raiz.querySelectorAll('[data-cuenta]').forEach(function (el) {
      var fin = parseFloat(el.getAttribute('data-cuenta'));
      if (!isFinite(fin) || fin <= 0) return;
      var miles = el.getAttribute('data-miles') !== null;
      var o = { v: 0 };
      gsap.to(o, {
        v: fin, duration: 0.9, ease: 'power2.out',
        onUpdate: function () {
          var n = Math.round(o.v);
          el.textContent = miles ? n.toLocaleString('es-CO') : String(n);
        }
      });
    });
  }

  /** Barras que crecen desde 0 (también al cambiar el rango de Actividad). */
  function crecer(raiz) {
    if (sinMovimiento()) return;
    var x = raiz.querySelectorAll('[data-crece="x"]');
    var y = raiz.querySelectorAll('[data-crece="y"]');
    if (x.length) gsap.from(x, { scaleX: 0, transformOrigin: 'left center', duration: 0.7, ease: 'power3.out', stagger: 0.04, clearProps: 'transform' });
    if (y.length) gsap.from(y, { scaleY: 0, transformOrigin: 'center bottom', duration: 0.6, ease: 'power3.out', stagger: 0.015, clearProps: 'transform' });
  }

  // ------------------------------------------------------------ arranque

  function refrescar() { registrados.forEach(function (f) { f(); }); }

  var espera;
  window.addEventListener('resize', function () { clearTimeout(espera); espera = setTimeout(refrescar, 120); });
  if (document.fonts && document.fonts.ready) document.fonts.ready.then(refrescar);
  window.addEventListener('pageshow', function (e) { if (e.persisted) refrescar(); });

  function iniciar() {
    document.querySelectorAll('[data-slide-pill]').forEach(menu);
    document.querySelectorAll('[data-segmented]').forEach(function (c) {
      if (!c.hasAttribute('data-segmented-manual')) segmentado(c);
    });
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', iniciar);
  else iniciar();

  window.NxMotion = { placePill: placePill, slidePill: slidePill, segmentado: segmentado, entrada: entrada, crecer: crecer, refrescar: refrescar };
})();
