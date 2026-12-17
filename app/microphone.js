(() => {
  const STORAGE_KEY = "alfred.microphoneDeviceId";

  const getStoredId = () => {
    try {
      return window.localStorage.getItem(STORAGE_KEY) || "";
    } catch {
      return "";
    }
  };

  const setStoredId = (deviceId) => {
    const normalized = !deviceId || deviceId === "default" ? "" : String(deviceId);
    try {
      if (normalized) {
        window.localStorage.setItem(STORAGE_KEY, normalized);
      } else {
        window.localStorage.removeItem(STORAGE_KEY);
      }
    } catch {
      // Ignore storage failures in restricted contexts.
    }
    return normalized;
  };

  const mediaDevices = navigator.mediaDevices;
  const origEnumerateDevices =
    mediaDevices && typeof mediaDevices.enumerateDevices === "function"
      ? mediaDevices.enumerateDevices.bind(mediaDevices)
      : null;
  const origGetUserMedia =
    mediaDevices && typeof mediaDevices.getUserMedia === "function"
      ? mediaDevices.getUserMedia.bind(mediaDevices)
      : null;

  const listRawAudioInputs = async () => {
    if (!origEnumerateDevices) return [];
    const devices = await origEnumerateDevices();
    return devices.filter((device) => device && device.kind === "audioinput");
  };

  const pickPreferredAudioInput = (audioInputs) => {
    const withId = audioInputs.filter((device) => device && device.deviceId);
    if (withId.length === 0) return [];
    const preferredId = getStoredId();
    if (preferredId) {
      const exact = withId.find((device) => device.deviceId === preferredId);
      if (exact) return [exact];
    }
    const defaultDevice = withId.find((device) => device.deviceId === "default");
    return [defaultDevice || withId[0]];
  };

  if (mediaDevices && origEnumerateDevices) {
    mediaDevices.enumerateDevices = async function alfredEnumerateDevices() {
      const devices = await origEnumerateDevices();
      const nonAudio = devices.filter((device) => !device || device.kind !== "audioinput");
      const audioInputs = devices.filter((device) => device && device.kind === "audioinput");
      return [...nonAudio, ...pickPreferredAudioInput(audioInputs)];
    };
  }

  if (mediaDevices && origGetUserMedia) {
    mediaDevices.getUserMedia = async function alfredGetUserMedia(constraints) {
      if (!constraints || !constraints.audio) {
        return origGetUserMedia(constraints);
      }
      const preferredId = getStoredId();
      const next = { ...constraints };
      if (preferredId) {
        const baseAudio = typeof constraints.audio === "object" ? { ...constraints.audio } : {};
        next.audio = { ...baseAudio, deviceId: { ideal: preferredId } };
      } else if (typeof constraints.audio === "object") {
        const baseAudio = { ...constraints.audio };
        // Gradio may retain an earlier device constraint after Settings resets it.
        delete baseAudio.deviceId;
        next.audio = Object.keys(baseAudio).length > 0 ? baseAudio : true;
      }
      return origGetUserMedia(next);
    };
  }

  const updateStatus = (text) => {
    const el = document.getElementById("alfred-mic-status");
    if (el) el.textContent = text;
  };

  const populateSelector = async ({ requestPermission = false } = {}) => {
    const select = document.getElementById("alfred-mic-select");
    if (!select) return;

    if (!origEnumerateDevices) {
      select.disabled = true;
      updateStatus("Microphone selection requires HTTPS or localhost.");
      return;
    }

    if (requestPermission && origGetUserMedia) {
      try {
        const stream = await origGetUserMedia({ audio: true });
        stream.getTracks().forEach((track) => track.stop());
      } catch {
        updateStatus("Microphone permission denied; chat will use the browser default.");
      }
    }

    let inputs = [];
    try {
      inputs = await listRawAudioInputs();
    } catch {
      updateStatus("Could not list microphones; chat will use the browser default.");
      return;
    }

    const storedId = getStoredId();
    const seen = new Set();
    const options = [{ value: "", label: "System default microphone" }];
    let unnamedCount = 0;

    for (const device of inputs) {
      const id = device.deviceId || "";
      if (!id || id === "default" || seen.has(id)) continue;
      seen.add(id);
      if (!device.label) unnamedCount += 1;
      const label = device.label || `Microphone ${options.length}`;
      options.push({ value: id, label });
    }

    if (storedId && !seen.has(storedId)) {
      options.push({ value: storedId, label: "Saved microphone (currently unavailable)" });
    }

    select.innerHTML = "";
    for (const opt of options) {
      const el = document.createElement("option");
      el.value = opt.value;
      el.textContent = opt.label;
      select.appendChild(el);
    }
    select.disabled = false;
    select.value = storedId;

    if (storedId && !seen.has(storedId)) {
      updateStatus("Saved microphone unavailable. Chat will use the browser default.");
    } else if (storedId) {
      const active = options.find((o) => o.value === storedId);
      updateStatus(`Active in chat: ${active ? active.label : "Custom microphone"}.`);
    } else if (options.length === 1 || unnamedCount > 0) {
      updateStatus("Chat uses the system default microphone. Click Refresh to detect named devices.");
    } else {
      updateStatus(
        `Chat uses the system default microphone (${options.length - 1} devices available).`
      );
    }
  };

  const bindControls = () => {
    const select = document.getElementById("alfred-mic-select");
    const refresh = document.getElementById("alfred-mic-refresh");
    if (select && !select.dataset.alfredBound) {
      select.dataset.alfredBound = "1";
      select.addEventListener("change", () => {
        const saved = setStoredId(select.value);
        const label =
          select.options[select.selectedIndex]?.textContent || "System default microphone";
        updateStatus(
          saved
            ? `Saved for chat voice input: ${label}.`
            : "Chat voice input will use the system default microphone."
        );
      });
      populateSelector();
    }
    if (refresh && !refresh.dataset.alfredBound) {
      refresh.dataset.alfredBound = "1";
      refresh.addEventListener("click", () => {
        populateSelector({ requestPermission: true });
      });
    }
  };

  window.alfredMicrophone = {
    storageKey: STORAGE_KEY,
    getSelectedDeviceId: getStoredId,
    setSelectedDeviceId: setStoredId,
    listRawAudioInputs,
    refresh: (opts) => populateSelector(opts),
  };

  if (mediaDevices && typeof mediaDevices.addEventListener === "function") {
    mediaDevices.addEventListener("devicechange", () => populateSelector());
  }

  const observer = new MutationObserver(() => bindControls());
  const startObserving = () => {
    bindControls();
    if (document.body) {
      observer.observe(document.body, { childList: true, subtree: true });
    }
  };
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", startObserving, { once: true });
  } else {
    startObserving();
  }
})();
