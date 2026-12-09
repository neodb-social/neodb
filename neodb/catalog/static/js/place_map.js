// Maps of places, drawn with MapLibre GL JS. Nothing is requested from the
// map library, style or tile servers until the visitor presses "Show map",
// or has ticked "Always show maps", which only this browser remembers. A map
// marked manual, such as one of the places near the browser, waits for a
// press in any case.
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

  function setOpen(box, open) {
    const button = box.querySelector(".place-map-show");
    box.querySelector(".place-map-canvas").hidden = !open;
    button.setAttribute("aria-expanded", open ? "true" : "false");
    button.querySelector("span").textContent = open
      ? button.dataset.hideLabel
      : button.dataset.showLabel;
  }

  function failed(box) {
    if (box.placeMap) box.placeMap.remove();
    box.placeMap = null;
    setOpen(box, false);
    box.querySelector(".place-map-error").hidden = false;
  }

  function render(box) {
    const data = JSON.parse(box.querySelector('script[type="application/json"]').textContent);
    const canvas = box.querySelector(".place-map-canvas");
    const error = box.querySelector(".place-map-error");
    const points = positions(data.features);
    setOpen(box, true);
    const options = {
      container: canvas,
      style: (isDark() && box.dataset.mapStyleDark) || box.dataset.mapStyle,
      attributionControl: { compact: false },
      // one finger and the wheel scroll the page; two fingers, or the wheel
      // with a modifier key, move the map
      cooperativeGestures: true,
      dragRotate: false,
      pitchWithRotate: false,
      touchPitch: false,
      fadeDuration: prefers("(prefers-reduced-motion: reduce)") ? 0 : 300,
      locale: {
        "Map.Title": box.dataset.mapLabel,
        "NavigationControl.ZoomIn": box.dataset.zoomIn,
        "NavigationControl.ZoomOut": box.dataset.zoomOut,
        "CooperativeGesturesHandler.WindowsHelpText": box.dataset.helpWindows,
        "CooperativeGesturesHandler.MacHelpText": box.dataset.helpMac,
        "CooperativeGesturesHandler.MobileHelpText": box.dataset.helpMobile,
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
    box.placeMap = map;
    // a style that does not load leaves no map; a tile that does not load
    // names its source, and the rest of the map stays
    let loaded = false;
    map.once("load", () => { loaded = true; });
    map.on("error", (e) => {
      error.hidden = false;
      if (!loaded && !e.sourceId) failed(box);
    });
    map.addControl(new maplibregl.NavigationControl({ showCompass: false }));
    data.features.forEach((f, i) => {
      new maplibregl.Marker({ element: markerElement(f.properties), anchor: "bottom" })
        .setLngLat(points[i])
        .addTo(map);
    });
  }

  // the button stays, and keeps the focus, as "Hide map" once the map shows
  function toggle(box) {
    const button = box.querySelector(".place-map-show");
    if (box.placeMap) {
      const open = box.querySelector(".place-map-canvas").hidden;
      setOpen(box, open);
      if (open) box.placeMap.resize();
      return;
    }
    if (box.dataset.loading) return;
    box.dataset.loading = "1";
    button.setAttribute("aria-busy", "true");
    box.querySelector(".place-map-error").hidden = true;
    loadLibrary(box)
      .then(() => render(box))
      .catch(() => failed(box))
      .finally(() => {
        delete box.dataset.loading;
        button.removeAttribute("aria-busy");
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
      box.querySelector(".place-map-show").addEventListener("click", () => toggle(box));
      always.addEventListener("change", () => {
        remember(always.checked);
        if (always.checked && !box.placeMap) toggle(box);
      });
      if (always.checked && !box.dataset.mapManual) toggle(box);
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
  // maps that come in a partial
  document.addEventListener("htmx:load", init);
  document.addEventListener("htmx:beforeCleanupElement", (e) => {
    const box = e.target;
    if (box.placeMap) {
      box.placeMap.remove();
      box.placeMap = null;
    }
  });
})();
