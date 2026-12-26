if (location.hostname === "127.0.0.1" && location.pathname === "/bootstrap") {
  const token = new URLSearchParams(location.search).get("token");
  const status = document.getElementById("status");
  const showStatus = (text) => {
    if (status) {
      status.textContent = text;
    }
  };
  showStatus("Connecting to the napi-py native host...");
  if (token) {
    chrome.runtime.sendMessage({
      type: "bridge-bootstrap",
      bridgeUrl: location.origin,
      token
    }, (response) => {
      const runtimeError = chrome.runtime.lastError;
      if (runtimeError) {
        showStatus("Could not connect to napi-py: " + runtimeError.message);
      } else if (response && response.connected) {
        showStatus("Connected to napi-py.");
      } else {
        showStatus("Could not connect to napi-py: " + (response && response.error ? response.error : "unknown error"));
      }
    });
  } else {
    showStatus("Could not connect to napi-py: missing bridge token.");
  }
}
