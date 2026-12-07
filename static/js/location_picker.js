(function () {
  window.initFoodoraXLocationPicker = function (cfg) {
    const mapEl = document.getElementById(cfg.mapId || "picker-map");
    if (!mapEl || typeof L === "undefined") return;

    const startLat = parseFloat(cfg.defaultLat) || 12.9716;
    const startLon = parseFloat(cfg.defaultLon) || 77.5946;

    const map = L.map(cfg.mapId || "picker-map").setView([startLat, startLon], 12);
    L.tileLayer(cfg.tileUrl || "https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
      maxZoom: 19,
      attribution: cfg.attribution || "&copy; OpenStreetMap contributors",
    }).addTo(map);

    let marker = null;
    let accuracyCircle = null;

    const latInput = document.getElementById(cfg.latId || "latitude");
    const lonInput = document.getElementById(cfg.lonId || "longitude");
    const accInput = document.getElementById(cfg.accuracyId || "location_accuracy_meters");
    const formattedInput = document.getElementById(cfg.formattedId || "formatted_address");
    const addressInput = document.getElementById(cfg.addressId || "address");
    const pincodeInput = document.getElementById(cfg.pincodeId || "pincode");
    const statusEl = document.getElementById(cfg.statusId || "picker-status");
    const gpsBtn = document.getElementById(cfg.gpsBtnId || "btn-gps-locate");
    const searchBtn = document.getElementById(cfg.searchBtnId || "btn-geo-search");
    const searchInput = document.getElementById(cfg.searchInputId || "geo-search-query");

    function setStatus(msg, isError) {
      if (!statusEl) return;
      statusEl.textContent = msg;
      statusEl.style.color = isError ? "#ca4754" : "#939598";
    }

    function placeMarker(lat, lon, accuracyMeters) {
      if (latInput) latInput.value = Number(lat).toFixed(6);
      if (lonInput) lonInput.value = Number(lon).toFixed(6);
      if (accInput && accuracyMeters != null) {
        accInput.value = Math.round(accuracyMeters);
      }

      if (marker) {
        marker.setLatLng([lat, lon]);
      } else {
        marker = L.marker([lat, lon], { draggable: true }).addTo(map);
        marker.on("dragend", function () {
          const pos = marker.getLatLng();
          placeMarker(pos.lat, pos.lng, null);
          reverseLookup(pos.lat, pos.lng);
        });
      }

      if (accuracyCircle) {
        map.removeLayer(accuracyCircle);
        accuracyCircle = null;
      }
      if (accuracyMeters && accuracyMeters > 0) {
        accuracyCircle = L.circle([lat, lon], {
          radius: accuracyMeters,
          color: "#e2b714",
          fillColor: "#e2b714",
          fillOpacity: 0.14,
          weight: 1,
        }).addTo(map);
      }
    }

    async function reverseLookup(lat, lon) {
      setStatus("Resolving selected pin address...", false);
      try {
        const res = await fetch(
          `/api/geo/reverse?lat=${encodeURIComponent(lat)}&lon=${encodeURIComponent(lon)}`
        );
        const body = await res.json();
        if (!res.ok) {
          setStatus((body.error && body.error.message) || "Could not resolve address for pin.", true);
          return;
        }
        const data = body.data || {};
        if (formattedInput && data.formatted_address) {
          formattedInput.value = data.formatted_address;
        }
        if (addressInput && data.formatted_address && !addressInput.value.trim()) {
          addressInput.value = data.formatted_address;
        } else if (addressInput && data.formatted_address && cfg.overwriteAddress) {
          addressInput.value = data.formatted_address;
        }
        if (pincodeInput && data.pincode) {
          pincodeInput.value = data.pincode;
        }
        setStatus("Pin locked: " + (data.formatted_address || `${lat.toFixed(4)}, ${lon.toFixed(4)}`), false);
      } catch (_err) {
        setStatus("Reverse lookup failed; coordinates are still pinned.", true);
      }
    }

    map.on("click", function (ev) {
      placeMarker(ev.latlng.lat, ev.latlng.lng, null);
      reverseLookup(ev.latlng.lat, ev.latlng.lng);
    });

    if (gpsBtn) {
      gpsBtn.addEventListener("click", function () {
        if (!navigator.geolocation) {
          setStatus("GPS geolocation is unavailable in this browser. Click or search on the map instead.", true);
          return;
        }
        if (!window.isSecureContext && location.hostname !== "localhost" && location.hostname !== "127.0.0.1") {
          setStatus("GPS requires HTTPS or localhost. Please click on the map or search your pincode.", true);
          return;
        }
        setStatus("Detecting high-accuracy GPS location...", false);
        navigator.geolocation.getCurrentPosition(
          function (pos) {
            const lat = pos.coords.latitude;
            const lon = pos.coords.longitude;
            const acc = pos.coords.accuracy;
            map.setView([lat, lon], 16);
            placeMarker(lat, lon, acc);
            reverseLookup(lat, lon);
          },
          function (err) {
            setStatus(
              `GPS unavailable (${err.message || "permission denied"}). Click or drag the pin on the map manually.`,
              true
            );
          },
          { enableHighAccuracy: true, timeout: 10000, maximumAge: 0 }
        );
      });
    }

    if (searchBtn && searchInput) {
      searchBtn.addEventListener("click", async function () {
        const q = (searchInput.value || "").trim();
        if (q.length < 2) {
          setStatus("Enter an area, street, or 6-digit pincode to search.", true);
          return;
        }
        setStatus("Searching location...", false);
        try {
          const res = await fetch(`/api/geo/search?q=${encodeURIComponent(q)}`);
          const body = await res.json();
          const results = (body.data && body.data.results) || [];
          if (!res.ok || results.length === 0) {
            setStatus("No matching location found; try refining or clicking the map.", true);
            return;
          }
          const top = results[0];
          map.setView([top.lat, top.lon], 15);
          placeMarker(top.lat, top.lon, null);
          if (formattedInput) formattedInput.value = top.display_name;
          if (addressInput && cfg.overwriteAddress) addressInput.value = top.display_name;
          if (pincodeInput && top.pincode) pincodeInput.value = top.pincode;
          setStatus("Snapped pin to: " + top.display_name, false);
        } catch (_err) {
          setStatus("Search request failed. Please click on the map manually.", true);
        }
      });
    }

    // Ensure Leaflet renders tiles properly when revealed inside multi-step wizards
    setTimeout(() => map.invalidateSize(), 250);
    return map;
  };
})();
