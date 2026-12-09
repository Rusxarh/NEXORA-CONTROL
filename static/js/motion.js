/*
 * motion.js — animaciones del layout de NEXORA CONTROL.
 *
 * slidePill(nav): la píldora clara del ítem activo del menú NO salta de golpe.
 *   1. Al tocar otro ítem, la píldora se ESTIRA desde el ítem actual hasta
 *      cubrir también el nuevo (como una gota que se alarga).
 *   2. La página nueva arranca con la píldora estirada (se guarda en
 *      sessionStorage) y la ENCOGE hasta quedar solo sobre el ítem activo.
 *   Así se ve continua aunque el navegador cambie de página entre los dos pasos.
 *   Con "reducir movimiento" en el sistema, la píldora se coloca sin animar.
 *
 * Sin dependencias. Expone window.NxMotion = { slidePill, refrescar }.
 */
(function () {
  'use strict';

  var CLAVE = 'nx-pill-estirada';
  var VIGENCIA_MS = 4000; // una píldora estirada más vieja que esto no se usa
  var ESTIRAR_MS = 200;
  var ENCOGER_MS = 380;
  var instancias = [];

  function sinMovimiento() {
    return window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  }

  /** Posición de un ítem dentro del nav (top/height en px, sin transformaciones). */
  function caja(item) {
    return { top: item.offsetTop, height: item.offsetHeight };
  }

  function colocar(pill, r, ms, curva) {
    pill.style.transition = ms
      ? 'top ' + ms + 'ms ' + curva + ', height ' + ms + 'ms ' + curva + ', opacity 160ms ease'
      : 'none';
    pill.style.top = r.top + 'px';
    pill.style.height = r.height + 'px';
    pill.style.opacity = '1';
  }

  function leerEstirada(nav) {
    try {
      var g = JSON.parse(sessionStorage.getItem(CLAVE) || 'null');
      sessionStorage.removeItem(CLAVE);
      if (!g || Date.now() - g.ts > VIGENCIA_MS || g.nav !== nav.id) return null;
      return g;
    } catch (e) {
      return null;
    }
  }

  function slidePill(nav) {
    var pill = nav.querySelector('.nx-pill');
    if (!pill) return null;
    if (!nav.id) nav.id = 'nx-nav-' + instancias.length;

    function activo() {
      return nav.querySelector('.nx-nav-item.es-activo');
    }

    function refrescar() {
      // El ítem de la página (aria-current) manda; deshace un clic previo si se volvió atrás.
      var real = nav.querySelector('.nx-nav-item[aria-current="page"]');
      nav.querySelectorAll('.nx-nav-item').forEach(function (it) { it.classList.toggle('es-activo', it === real); });
      var a = activo();
      if (!a) { pill.style.opacity = '0'; return; }
      colocar(pill, caja(a), 0);
    }

    // 2) Al cargar: venir estirada (si se tocó un ítem en la página anterior) y encoger.
    var a = activo();
    if (!a) {
      pill.style.opacity = '0';
    } else {
      var destino = caja(a);
      var g = sinMovimiento() ? null : leerEstirada(nav);
      if (g) {
        colocar(pill, { top: g.top, height: g.height }, 0);
        void pill.offsetHeight; // fija el punto de partida antes de animar
        requestAnimationFrame(function () {
          colocar(pill, destino, ENCOGER_MS, 'cubic-bezier(.22,1.25,.36,1)');
        });
      } else {
        colocar(pill, destino, 0);
      }
    }

    // 1) Al tocar un ítem: estirar hacia él y recordar la forma estirada.
    nav.addEventListener('click', function (e) {
      var item = e.target.closest('.nx-nav-item');
      if (!item || e.defaultPrevented || e.button !== 0 || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return;
      var actual = activo();
      if (!actual || actual === item) return;
      var r1 = caja(actual);
      var r2 = caja(item);
      var top = Math.min(r1.top, r2.top);
      var estirada = { top: top, height: Math.max(r1.top + r1.height, r2.top + r2.height) - top };
      actual.classList.remove('es-activo');
      item.classList.add('es-activo');
      if (sinMovimiento()) return;
      colocar(pill, estirada, ESTIRAR_MS, 'cubic-bezier(.4,0,.2,1)');
      try {
        sessionStorage.setItem(CLAVE, JSON.stringify({ nav: nav.id, top: estirada.top, height: estirada.height, ts: Date.now() }));
      } catch (err) { /* sin sessionStorage: la página nueva coloca la píldora sin animar */ }
    });

    var inst = { refrescar: refrescar };
    instancias.push(inst);
    return inst;
  }

  function refrescarTodo() {
    instancias.forEach(function (i) { i.refrescar(); });
  }

  // Si cambia el tamaño (fuentes cargadas, girar el teléfono), la píldora se re-coloca.
  var espera;
  window.addEventListener('resize', function () {
    clearTimeout(espera);
    espera = setTimeout(refrescarTodo, 120);
  });
  if (document.fonts && document.fonts.ready) document.fonts.ready.then(refrescarTodo);

  // Al volver con el botón "atrás" (bfcache) la página se restaura tal cual: re-colocar.
  window.addEventListener('pageshow', function (e) { if (e.persisted) refrescarTodo(); });

  function iniciar() {
    document.querySelectorAll('[data-slide-pill]').forEach(slidePill);
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', iniciar);
  else iniciar();

  window.NxMotion = { slidePill: slidePill, refrescar: refrescarTodo };
})();
