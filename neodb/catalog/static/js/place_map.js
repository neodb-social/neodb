// Maps of places, drawn with MapLibre GL JS. Nothing is requested from the
// map library, style or tile servers until the visitor presses "Show map",
// or has ticked "Always show maps", which only this browser remembers.
(function () {
  if (window.neodbPlaceMap) return;
  window.neodbPlaceMap = true;
  const ALWAYS = "always_show_maps";
  let library = null;

  function loadLibrary(box) {
    if (window.maplibregl) return Promise.resolve();
    if (!library) {
      library = new Promise((resolve, reject) => {
        const css = document.createElement("link");
        css.rel = "stylesheet";
        css.href = box.dataset.mapCss;
        document.head.appendChild(css);
        const script = document.createElement("script");
        script.src = box.dataset.mapLib;
        script.onload = () => resolve();
        script.onerror = () => {
          library = null;
          script.remove();
          css.remove();
          reject(new Error("map library not loaded"));
        };
        document.head.appendChild(script);
      });
    }
    return library;
  }

  function prefers(query) {
    return window.matchMedia && window.matchMedia(query).matches;
  }

  function isDark() {
    const theme = document.documentElement.getAttribute("data-theme");
    if (theme === "dark" || theme === "light") return theme === "dark";
    return prefers("(prefers-color-scheme: dark)");
  }

  // points on both sides of the antimeridian are drawn on one side of it
  function positions(features) {
    const points = features.map((f) => f.geometry.coordinates.slice(0, 2));
    const lons = points.map((p) => p[0]);
    const span = Math.max(...lons) - Math.min(...lons);
    const shifted = lons.map((x) => (x < 0 ? x + 360 : x));
    if (span > 180 && Math.max(...shifted) - Math.min(...shifted) < span) {
      points.forEach((p, i) => { p[0] = shifted[i]; });
    }
    return points;
  }

  // titles are edited by members, so they only go in as text
  function markerElement(props) {
    const el = document.createElement(props.url ? "a" : "span");
    el.className = "place-map-marker";
    // with no role of its own, MapLibre gives the marker the role of a button
    if (props.url) {
      el.href = props.url;
      el.setAttribute("role", "link");
    } else {
      el.setAttribute("role", "img");
    }
    el.setAttribute("aria-label", props.title);
    el.title = props.title;
    const icon = document.createElement("i");
    icon.className = "fa-solid fa-location-dot";
    icon.setAttribute("aria-hidden", "true");
    el.appendChild(icon);
    return el;
  }

  function render(box) {
    const data = JSON.parse(box.querySelector('script[type="application/json"]').textContent);
    const canvas = box.querySelector(".place-map-canvas");
    const points = positions(data.features);
    canvas.hidden = false;
    const options = {
      container: canvas,
      style: (isDark() && box.dataset.mapStyleDark) || box.dataset.mapStyle,
      attributionControl: { compact: false },
      scrollZoom: false,
      dragRotate: false,
      pitchWithRotate: false,
      touchPitch: false,
      fadeDuration: prefers("(prefers-reduced-motion: reduce)") ? 0 : 300,
      locale: {
        "Map.Title": box.dataset.mapLabel,
        "NavigationControl.ZoomIn": box.dataset.zoomIn,
        "NavigationControl.ZoomOut": box.dataset.zoomOut,
      },
    };
    if (points.length === 1) {
      options.center = points[0];
      options.zoom = 15;
    } else {
      const bounds = new maplibregl.LngLatBounds(points[0], points[0]);
      points.forEach((p) => bounds.extend(p));
      options.bounds = bounds;
      options.fitBoundsOptions = { padding: 40, maxZoom: 15 };
    }
    const map = new maplibregl.Map(options);
    map.addControl(new maplibregl.NavigationControl({ showCompass: false }));
    data.features.forEach((f, i) => {
      new maplibregl.Marker({ element: markerElement(f.properties), anchor: "bottom" })
        .setLngLat(points[i])
        .addTo(map);
    });
  }

  function show(box) {
    if (box.dataset.shown) return;
    box.dataset.shown = "1";
    const button = box.querySelector(".place-map-show");
    const error = box.querySelector(".place-map-error");
    button.disabled = true;
    button.setAttribute("aria-busy", "true");
    error.hidden = true;
    loadLibrary(box)
      .then(() => {
        render(box);
        button.hidden = true;
      })
      .catch(() => {
        delete box.dataset.shown;
        box.querySelector(".place-map-canvas").hidden = true;
        button.disabled = false;
        button.removeAttribute("aria-busy");
        error.hidden = false;
      });
  }

  function remembered() {
    try {
      return localStorage.getItem(ALWAYS) === "1";
    } catch (e) {
      return false;
    }
  }

  function remember(on) {
    try {
      if (on) localStorage.setItem(ALWAYS, "1");
      else localStorage.removeItem(ALWAYS);
    } catch (e) {
      // a browser that keeps no storage asks each time
    }
  }

  function init() {
    document.querySelectorAll(".place-map").forEach((box) => {
      if (box.dataset.ready) return;
      box.dataset.ready = "1";
      const always = box.querySelector(".place-map-always");
      always.checked = remembered();
      box.querySelector(".place-map-controls").hidden = false;
      box.querySelector(".place-map-show").addEventListener("click", () => show(box));
      always.addEventListener("change", () => {
        remember(always.checked);
        if (always.checked) show(box);
      });
      if (always.checked) show(box);
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
