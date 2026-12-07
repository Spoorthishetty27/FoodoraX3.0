(function () {
  const dataEl = document.getElementById("foodorax-map-data");
  const mapEl = document.getElementById("foodorax-map");
  if (!dataEl || !mapEl || typeof L === "undefined") {
    return;
  }

  const mapData = JSON.parse(dataEl.textContent || "{}");
  const cfg = mapData.map_config || {};
  const csrfMeta = document.querySelector('meta[name="csrf-token"]');
  const csrfToken = csrfMeta ? csrfMeta.getAttribute("content") : "";

  const ownAddr = mapData.own_address;
  const startLat =
    ownAddr && ownAddr.latitude != null ? ownAddr.latitude : cfg.default_lat || 12.9716;
  const startLon =
    ownAddr && ownAddr.longitude != null ? ownAddr.longitude : cfg.default_lon || 77.5946;

  const map = L.map("foodorax-map").setView([startLat, startLon], ownAddr ? 13 : 11);

  L.tileLayer(cfg.tile_url || "https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
    maxZoom: 19,
    attribution: cfg.attribution || "&copy; OpenStreetMap contributors",
  }).addTo(map);

  function buildPopupNode(title, lines) {
    const wrapper = document.createElement("div");
    const heading = document.createElement("strong");
    heading.textContent = title;
    wrapper.appendChild(heading);
    lines.forEach((line) => {
      if (!line) return;
      const p = document.createElement("div");
      p.textContent = line;
      wrapper.appendChild(p);
    });
    return wrapper;
  }

  if (ownAddr && ownAddr.latitude != null && ownAddr.longitude != null) {
    const orgName = mapData.own_organisation
      ? mapData.own_organisation.name
      : "Your Location";
    L.circleMarker([ownAddr.latitude, ownAddr.longitude], {
      radius: 9,
      color: "#182A36",
      fillColor: "#D66B4D",
      fillOpacity: 0.9,
      weight: 2,
    })
      .addTo(map)
      .bindPopup(
        buildPopupNode(orgName + " (Your Address)", [
          ownAddr.area_locality + ", " + ownAddr.city,
          "PIN: " + ownAddr.pin_code,
        ])
      );
  }

  (mapData.verified_ngos || []).forEach((ngo) => {
    L.circleMarker([ngo.latitude, ngo.longitude], {
      radius: 8,
      color: "#182A36",
      fillColor: "#A8AD8B",
      fillOpacity: 0.9,
      weight: 2,
    })
      .addTo(map)
      .bindPopup(
        buildPopupNode(ngo.name + " (Verified NGO)", [
          ngo.area_locality + ", " + ngo.city + " " + ngo.pin_code,
          ngo.max_capacity_portions
            ? "Capacity: " + ngo.max_capacity_portions + " portions"
            : "",
        ])
      );
  });

  (mapData.admin_donor_locations || []).forEach((donor) => {
    L.circleMarker([donor.latitude, donor.longitude], {
      radius: 7,
      color: "#182A36",
      fillColor: "#D9AD65",
      fillOpacity: 0.85,
      weight: 2,
    })
      .addTo(map)
      .bindPopup(
        buildPopupNode(donor.name + " (Donor)", [
          donor.area_locality + ", " + donor.city,
        ])
      );
  });

  (mapData.active_donations || []).forEach((don) => {
    if (don.latitude == null || don.longitude == null) return;
    const isExact = Boolean(don.exact_location_shared);
    L.circleMarker([don.latitude, don.longitude], {
      radius: isExact ? 8 : 10,
      color: "#e2b714",
      fillColor: "#e2b714",
      fillOpacity: isExact ? 0.9 : 0.35,
      weight: 2,
    })
      .addTo(map)
      .bindPopup(
        buildPopupNode(don.food_name + " (Surplus Batch)", [
          (don.remaining_meals != null && don.total_meals != null)
            ? don.remaining_meals + " of " + don.total_meals + " meals left"
            : "",
          don.meal_claim_status ? "Batch: " + don.meal_claim_status.replace(/_/g, " ") : "",
          don.formatted_address
            ? don.formatted_address
            : (don.pincode ? "Zone PIN: " + don.pincode + " (exact pin after claim)" : ""),
        ])
      );
  });

  let pinMarker = null;
  const statusEl = document.getElementById("pin-helper-status");

  function setStatus(text) {
    if (statusEl) {
      statusEl.textContent = text;
    }
  }

  function fillAddressForm(postal) {
    const fields = [
      "building_or_org_name",
      "street_address",
      "area_locality",
      "landmark",
      "city",
      "state",
      "pin_code",
      "country",
    ];
    fields.forEach((key) => {
      const input = document.getElementById(key);
      if (input && postal[key]) {
        input.value = postal[key];
      }
    });
  }

  async function reverseGeocodePin(lat, lon) {
    setStatus("Converting selected map position into a postal address...");
    try {
      const res = await fetch("/api/locations/reverse-geocode", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-CSRFToken": csrfToken,
        },
        body: JSON.stringify({ latitude: lat, longitude: lon }),
      });
      const body = await res.json();
      if (!res.ok) {
        setStatus((body.error && body.error.message) || "Unable to resolve pin.");
        return;
      }
      fillAddressForm(body.data.postal_address || {});
      setStatus("Address fields pre-filled from pin. Review and click Save & Geocode Address.");
    } catch (_err) {
      setStatus("Could not reach the reverse-geocoding service.");
    }
  }

  // Optional map pin selection (only when address form is present)
  if (document.getElementById("postal-address-form")) {
    map.on("click", function (ev) {
      const lat = ev.latlng.lat;
      const lon = ev.latlng.lng;
      if (pinMarker) {
        pinMarker.setLatLng([lat, lon]);
      } else {
        pinMarker = L.marker([lat, lon]).addTo(map);
      }
      reverseGeocodePin(lat, lon);
    });
  }

  const currentLocBtn = document.getElementById("btn-current-location");
  if (currentLocBtn) {
    currentLocBtn.addEventListener("click", function () {
      if (!navigator.geolocation) {
        setStatus("Browser location is not supported on this device.");
        return;
      }
      setStatus("Requesting browser location permission...");
      navigator.geolocation.getCurrentPosition(
        function (pos) {
          const lat = pos.coords.latitude;
          const lon = pos.coords.longitude;
          map.setView([lat, lon], 15);
          if (pinMarker) {
            pinMarker.setLatLng([lat, lon]);
          } else {
            pinMarker = L.marker([lat, lon]).addTo(map);
          }
          reverseGeocodePin(lat, lon);
        },
        function () {
          setStatus("Location permission was denied or unavailable. Enter postal fields manually.");
        },
        { timeout: 8000 }
      );
    });
  }

  const nearbyBtn = document.getElementById("btn-find-nearby");
  const nearbyContainer = document.getElementById("nearby-ngo-results");
  if (nearbyBtn && nearbyContainer) {
    nearbyBtn.addEventListener("click", async function () {
      const radiusInput = document.getElementById("search-radius-km");
      const radius = radiusInput ? radiusInput.value : "15";
      nearbyContainer.textContent = "Searching verified NGOs...";
      try {
        const res = await fetch(
          "/api/locations/nearby-ngos?radius_km=" + encodeURIComponent(radius)
        );
        const body = await res.json();
        nearbyContainer.textContent = "";
        if (!res.ok) {
          const msg = document.createElement("p");
          msg.className = "muted";
          msg.textContent =
            (body.error && body.error.message) || "Unable to search nearby NGOs.";
          nearbyContainer.appendChild(msg);
          return;
        }
        const ngos = (body.data && body.data.nearby_ngos) || [];
        if (ngos.length === 0) {
          const empty = document.createElement("p");
          empty.className = "muted";
          empty.textContent = "No verified, active NGOs found within " + radius + " km.";
          nearbyContainer.appendChild(empty);
          return;
        }
        ngos.forEach((item) => {
          const card = document.createElement("div");
          card.className = "ngo-item";
          const title = document.createElement("strong");
          title.textContent =
            item.name + " — ~" + item.approximate_distance_km + " km away";
          const meta = document.createElement("div");
          meta.className = "muted";
          meta.textContent =
            item.address.area_locality +
            ", " +
            item.address.city +
            " (" +
            item.address.pin_code +
            ")" +
            (item.max_capacity_portions
              ? " · Capacity: " + item.max_capacity_portions + " portions"
              : "");
          card.appendChild(title);
          card.appendChild(meta);
          nearbyContainer.appendChild(card);
        });
      } catch (_err) {
        nearbyContainer.textContent = "Network error while searching nearby NGOs.";
      }
    });
  }
})();
